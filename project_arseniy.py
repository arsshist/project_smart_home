import asyncio
import json
import os
import queue
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATABASE = ROOT / 'qt_smart_home.db'
DEVICES = {  # Поля кортежа: название, комната, тип, префикс команды Arduino и подпись пина
    'living': ('Основной свет детской', 'Детская', 'light', 'LIVING', 'D2'),
    'child_night': ('Ночник детской', 'Детская', 'night', 'CHILD_NIGHT', 'A3'),
    'bedroom': ('Основной свет спальни', 'Спальня', 'light', 'BEDROOM', 'D3'),
    'night': ('Ночник спальни', 'Спальня', 'night', 'NIGHT', 'D8'),
    'kitchen': ('Основной свет кухни', 'Кухня', 'light', 'KITCHEN', 'D4'),
    'kitchen_night1': ('Ночник кухни 1', 'Кухня', 'night', 'KITCHEN_NIGHT1', 'A1'),
    'kitchen_night2': ('Ночник кухни 2', 'Кухня', 'night', 'KITCHEN_NIGHT2', 'A2'),
    'curtains': ('Шторы кухни', 'Кухня', 'curtains', 'CURTAINS', 'D5'),
    'alarm': ('Охрана', 'Дом', 'security', 'ALARM', 'D9 — индикатор'),
}
LIGHTS = tuple(k for k, d in DEVICES.items() if d[2] in ('light', 'night'))  # items() даёт пары (ключ, описание). d[2] — тип. tuple() собирает ключи ламп и ночников
RESIDENTS = {
    'CD 4E 0F 06': 'Папа', 'D7 61 A2 64': 'Мама', 'F7 E3 36 B0': 'Сын',
}
SENSORS = {'kitchen': ('Кухня', 'D6'), 'living': ('Детская', 'A4'), 'bedroom': ('Спальня', 'A5')}



def device_matches(state, key, value):
    # state — отчёт Arduino, key — устройство, value — нужное состояние
    if key == 'curtains':
        target_angle = 0 if value else 120
        return state['angle'] == target_angle
    return state['values'].get(key) == value


class Automation:
    # self.engine          — общий контроллер Engine; через него вызываются команды Arduino
    # self.store           — объект работы с базой данных SQLite
    # self.clock           — функция времени для интервалов, задержек и проверки свежести
    # self.mode            — текущий режим: home, away, sleep или morning
    # self.people          — последнее учтённое количество людей дома
    # self.presence_events — список новых событий с количеством людей дома
    # self.pending         — нужно ли ещё применить выбранный режим к устройствам
    # self.returning       — связан ли переход домой с возвращением человека по RFID
    # self.disarm          — нужно ли отправить снятие охраны при применении режима home
    # self.quiet_since     — отметка clock, от которой отсчитывается тишина во всех комнатах
    # self.report_at       — отметка clock последнего пригодного отчёта для наблюдения
    # self.motion_events   — множество комнат с ещё не обработанными событиями движения
    # self.motion_seen     — словарь последних отметок движения: (clock, дата и время) по комнате
    # self.off_at          — словарь сроков clock для выключения света по комнатам
    # self.kitchen_until   — срок clock, до которого должны гореть ночники кухни; None без таймера
    # self.sleep_since     — календарное время начала сна в секундах timestamp; сохраняется в базе
    # self.next_tick       — отметка clock, раньше которой не выполнять основную проверку
    # self.error           — текст ошибки автоматики; пустая строка означает отсутствие сообщения

    NAMES=dict(home='Дома',away='Не дома',sleep='Сон',morning='Утро')

    def __init__(self,engine):
        # self — создаваемый объект Automation, engine — контроллер Engine
        # store работает с SQLite, clock измеряет интервалы, row хранит строку настроек
        # saved — сохранённое начало сна, sleep_since — эта отметка в секундах Unix
        # pending означает, что режим ещё предстоит применить.
        self.engine=engine;self.store=engine.store;self.clock=engine.clock
        row=self.store.db.execute('SELECT * FROM qt_auto WHERE id=1').fetchone()  # execute() выполняет SQL. fetchone() получает одну строку результата
        self.mode = row['mode']
        self.people = row['people']
        self.presence_events=[];self.pending=True;self.returning=False;self.disarm=True
        self.error = ''
        self.next_tick = 0
        self.manual_lights = set()
        saved=self.store.db.execute("SELECT value FROM qt_settings WHERE key='sleep_since'").fetchone()
        self.sleep_since=float(saved['value']) if saved else self.engine.wall_clock().timestamp()  # Читает начало сна из базы или получает отметку Unix через timestamp()
        if self.mode=='sleep' and saved is None:
            with self.store.db:
                self.store.db.execute("INSERT INTO qt_settings VALUES('sleep_since',?)",(str(self.sleep_since),))  # ? обозначает SQL-параметр. Запятая в (значение,) создаёт кортеж из одного элемента
        self.reset_observation()  # Создаёт пустые данные наблюдения: сбрасывает отсчёт тишины, события движения и таймеры света

    def observe(self,state):#запоминает движение и время тишины по новым показаниям Arduino
        # state — разобранный отчёт Arduino, ready — признак готовности датчиков
        # now — монотонная отметка времени. room — ключ комнаты, active — признак движения
        # quiet_since — начало тишины, report_at — последнее пригодное наблюдение
        # motion_events хранит ключи комнат, motion_seen — две отметки последнего движения по каждой
        now=self.clock()
        if not state['ready']:
            self.quiet_since=None;self.report_at=None;return
        if self.report_at is None or now-self.report_at>=4:
            self.quiet_since=now
        self.report_at=now
        active_rooms = {room for room, active in state['motion'].items() if active}  # Собирает множество комнат, где датчик показывает движение
        if active_rooms:
            self.quiet_since = now
        new_motion = active_rooms - self.active_rooms  # Разность множеств оставляет комнаты, где движение только появилось
        if new_motion and self.mode != 'away' and self.manual_lights:
            room_names = {SENSORS[room][0] for room in new_motion}  # Берёт название комнаты по индексу [0]
            self.manual_lights = {
                key for key in self.manual_lights if DEVICES[key][1] not in room_names  # Сохраняет ручные настройки ламп в комнатах без нового движения
            }
        self.active_rooms = active_rooms
        self.motion_events.update(active_rooms)
        for room in active_rooms:
            self.motion_seen[room] = (now, self.engine.wall_clock())  # Записывает две отметки последнего движения. Например,120.5 и местное время 10.12.2026 23:15

    async def tick(self, now=None):
        # now — местные дата и время. Один вызов проверяет расписание и правила дома
        now = now or datetime.now().astimezone()  # Если дату и время не передали, берёт текущее местное время
        if not self.engine.link.fresh():  # fresh() проверяет, открыт ли порт
            self.reset_observation()  # Сбрасывает движение, отсчёт тишины и таймеры
            self.error = 'Ожидание свежих данных Arduino'
            return

        count = self._update_presence(now)  # Обрабатывает приход и уход людей по RFID
        if self.clock() < self.next_tick:  # Сравнивает часы интервалов с ближайшим разрешённым временем проверки
            return
        self.next_tick = self.clock() + 1  # Разрешает следующий основной проход через секунду

        try:
            self.error = ''
            if self.pending:  # pending означает, что выбранный режим ещё нужно применить к устройствам
                self.pending = not await self.apply_mode(now)  # await ждёт применения режима. Если вернулся False, pending остаётся True для повтора
                if self.pending:  # Если режим пока не применился, эта ветка завершит проход и оставит попытку на потом
                    return

            if self.mode == 'away':
                await self.apply_mode(now)  # В режиме away поддерживает выключенный свет и включённую охрану
                self.motion_events.clear()
                return

            if self.mode == 'sleep':
                if not self._should_wake(now):  # should_wake() проверяет время и движение
                    await self.apply_mode(now)  # Если сон продолжается, применяет настройки света и ночников для сна
                    self.motion_events.clear()
                    return
                wake_motion = set(self.motion_events)  # Копирует события движения, чтобы сохранить их при смене режима
                self.mode_change('home', now, returning=False, disarm=False)
                await self.values({k: 0 for k in LIGHTS if DEVICES[k][2] == 'night'})  # Собирает словарь «ключ ночника → 0» и ждёт отправки команд
                self.motion_events.update(wake_motion)

            night = now.hour >= 23 or now.hour < 7
            await self._update_lights(night)  # Ждёт обработки движения и таймеров света с учётом времени суток

            if (  # Для сна нужны ночь, присутствие людей, свежие показания и десять минут тишины
                night and count > 0
                and self.report_at is not None and self.clock() - self.report_at < 4
                and self.quiet_since is not None and self.clock() - self.quiet_since >= 600
            ):
                self.mode_change('sleep', now)
                self.pending = not await self.apply_mode(now)
        except (OSError, ValueError) as exc:
            self.error = str(exc)
            self.next_tick = self.clock() + 5
            if isinstance(exc, OSError):  # Проверяет тип ошибки
                self.engine.link.close()
                self.reset_observation()  # После сбоя очищает наблюдения
            self.store.log('Ошибка автоматики', self.error)

    def _update_presence(self, now):
        # now — время перехода режима. previous и count — прежнее и новое число людей.
        previous = self.people
        for count in self.presence_events:  # Очередь сохраняет промежуточные события: 0 и 1 подряд покажут уход последнего и возвращение первого человека.
            if self.people > 0 and count == 0:
                self.mode_change('away', now)
            elif self.people == 0 and count > 0:
                self.mode_change('home', now)
            self.people = count
        self.presence_events.clear()

        count = self.count_people()  # Сверяет подсчёт людей после событий с данными базы.
        if count != self.people:
            if count == 0:
                self.mode_change('away', now)
            elif self.people == 0:
                self.mode_change('home', now)
            self.people = count
        if self.people != previous:
            self.save()
        return count

    def _should_wake(self, now):
        # elapsed — секунды с начала сна. stamp и seen — две отметки последнего движения.
        elapsed = now.timestamp() - self.sleep_since
        early_motion = 0 <= elapsed < 1800 and bool(self.motion_events)
        weekday = now.weekday()
        daytime_motion = any(
            seen.date() == now.date()
            and 7 <= seen.hour < 23
            and seen <= now
            and 0 <= self.clock() - stamp < 4
            for stamp, seen in self.motion_seen.values()
        )
        return early_motion or (
            7 <= now.hour < 23 and (weekday < 5 or daytime_motion)
        )

    async def _update_lights(self, night):
        # night означает время с 23:00 до 07:00.
        # off_at хранит сроки выключения по комнатам. У кухонных ночников свой общий срок.
        motions = set(self.motion_events)
        self.motion_events.clear()

        light_type = 'night' if night else 'light'
        for room in motions:
            self.off_at[room] = self.clock() + 120
            room_name = SENSORS[room][0]
            actions = {
                key: 1 for key, device in DEVICES.items()
                if device[1] == room_name and device[2] == light_type
            }
            if night:
                actions.update(kitchen_night1=1, kitchen_night2=1)
                self.kitchen_until = self.clock() + 120
            await self.values(actions)

        for room, until in list(self.off_at.items()):
            if self.clock() < until:
                continue
            room_name = SENSORS[room][0]
            actions = {
                key: 0 for key, device in DEVICES.items()
                if device[1] == room_name and device[2] in ('light', 'night')
            }
            if room == 'kitchen' and self.kitchen_until and self.clock() < self.kitchen_until:
                actions.pop('kitchen_night1', None)
                actions.pop('kitchen_night2', None)
            await self.values(actions)
            self.off_at.pop(room, None)

        if self.kitchen_until and self.clock() >= self.kitchen_until:
            await self.values({'kitchen_night1': 0, 'kitchen_night2': 0})
            self.kitchen_until = None

    def mode_change(self,mode,now=None,returning=True,disarm=True):#проверяет переход, меняет режим и сохраняет время начала сна.
        # mode — новый режим, now — местные дата и время.
        # returning — учитывать возвращение домой, disarm — разрешить снять охрану в режиме home.
        # sleep_since запоминает начало сна, pending отмечает необходимость применить режим.
        now=now or datetime.now().astimezone()
        if mode not in self.NAMES:raise ValueError('Неизвестный режим')
        if mode == 'sleep' and (
            7 <= now.hour < 23 or self.count_people() == 0 or self.mode == 'away'
        ):
            raise ValueError('Сон доступен с 23:00 до 07:00, когда кто-то дома')
        if mode=='sleep' and self.mode!='sleep':
            self.sleep_since=now.timestamp()
            with self.store.db:
                self.store.db.execute("INSERT OR REPLACE INTO qt_settings VALUES('sleep_since',?)",(str(self.sleep_since),))
        self.mode=mode;self.pending=True;self.returning=returning;self.disarm=disarm
        self.manual_lights.clear()
        self.reset_observation();self.next_tick=0;self.save()
        self.store.log('Режим',self.NAMES[mode])

    async def apply_mode(self,now):
        # now — местные дата и время. self.mode — текущий режим дома.
        # actions — словарь целевых состояний, kitchen_on — действителен ли таймер ночников кухни.
        # result — удалось ли применить команды режима «Утро».
        if self.mode=='away':
            return await self.values(dict(**{k:0 for k in LIGHTS},alarm=1))
        if self.mode=='home':
            actions={'alarm':0} if self.disarm else {}
            if self.returning and (now.hour>=16 or now.hour<7):
                actions['kitchen']=1;self.off_at['kitchen']=self.clock()+120
            return await self.values(actions)
        if self.mode=='sleep':
            if self.engine.link.state['motion'].get('kitchen') or 'kitchen' in self.motion_events:
                self.kitchen_until=self.clock()+120
            kitchen_on=self.kitchen_until is not None and self.clock()<self.kitchen_until
            return await self.values(dict(living=0,bedroom=0,kitchen=0,child_night=1,night=1,
                                    kitchen_night1=int(kitchen_on),kitchen_night2=int(kitchen_on)))
        if self.mode=='morning':
            result=await self.values(dict(living=0,bedroom=0,kitchen=0,child_night=1,night=1,kitchen_night1=1,kitchen_night2=0,curtains=1))
            for room in SENSORS:self.off_at[room]=self.clock()+120
            return result

    async def values(self,values):
        # values — словарь «ключ устройства → нужное значение 0 или 1».
        # key и value — очередное устройство и цель, state — последний отчёт Arduino.
        for key,value in values.items():
            if key in self.manual_lights:
                continue
            if not self.engine.link.fresh():raise ConnectionError('Нет свежих данных Arduino')
            state=self.engine.link.state
            if key=='alarm' and value and not state['ready']:
                self.error='Охрана ожидает окончания прогрева датчиков';return False
            if not device_matches(state, key, value):
                await self.engine.set_device(key,value)
        return True

    def reset_observation(self):
        # quiet_since и report_at — отметки начала тишины и последнего отчёта.
        # motion_events и motion_seen — комнаты с новым движением и время наблюдения.
        # off_at и kitchen_until — сроки выключения света. Все эти данные здесь сбрасываются.
        self.quiet_since=None;self.report_at=None;self.motion_events=set();self.motion_seen={};self.off_at={};self.kitchen_until=None
        self.active_rooms = set()

    def count_people(self):
        # r — запись одного жителя, present — флаг присутствия 0 или 1. Сумма даёт число людей дома.
        return sum(r['present'] for r in self.store.presence())

    def save(self):
        # mode и people — текущий режим и число людей для записи в SQLite.
        with self.store.db:
            self.store.db.execute(
                'UPDATE qt_auto SET enabled=1, mode=?, people=? WHERE id=1',
                (self.mode, self.people),
            )

    def snapshot(self):
        return dict(enabled=True, mode=self.mode, name=self.NAMES[self.mode], error=self.error)


class Engine:
    # self — текущий объект этого класса; self.имя — его атрибут
    # self.store      — объект базы данных: настройки, сценарии, присутствие и история
    # self.link       — объект SerialLink для общения с Arduino через COM-порт
    # self.auto       — объект Automation, который выполняет правила режимов
    # self.clock      — функция измерения времени для интервалов и тайм-аутов
    # self.wall_clock — функция получения местной даты и времени суток
    # self.last_scan  — словарь отметок clock последних принятых сканирований UID
    # self.triggered  — предыдущее состояние охранной тревоги для обнаружения её изменений

    def __init__(self, store, factory=None, clock=time.monotonic, wall_clock=None):  # factory создаёт порт clock измеряет интервалы wall_clock даёт календарное время
        # self — контроллер Engine, store — хранилище SQLite, factory — функция открытия порта
        # clock измеряет интервалы, wall_clock даёт местное время
        # last_scan хранит время последнего сканирования каждого UID
        self.store = store
        self.clock = clock
        self.wall_clock=wall_clock or (lambda:datetime.now().astimezone())  # lambda создаёт функцию, которая получит местное время при вызове
        self.last_scan = {}
        self.triggered = False
        self.link = SerialLink(self.on_line, factory, clock)  # Передаёт метод без скобок. SerialLink вызовет его, когда прочитает сообщение
        self.auto = Automation(self)  # Передаёт Automation текущий Engine для доступа к базе, часам и управлению Arduino

    async def manual_device(self,key,value):
        # key — ключ устройства, value — целевое состояние 0 или 1
        # DEVICES[key][0] — название устройства для записи в журнал после отправки
        await self.set_device(key,value)  # Ждёт записи команды в порт, прежде чем продолжить обработку ручного действия
        self.store.log('Команда отправлена', DEVICES[key][0] + ': ' + str(value))
        if key == 'alarm':
            self.auto.mode_change('away' if value else 'home', returning=False)  # Выбирает away при включении охраны и home при выключении. returning=False отключает приветственный свет
        elif key in LIGHTS:
            if self.auto.mode == 'sleep':
                self.auto.mode_change('home', returning=False)
            self.auto.manual_lights.add(key)  # Запоминает лампу под ручным управлением, чтобы автоматика сразу не изменила её состояние

    async def set_device(self, key, value):
        # key и value передаются в SerialLink. При ошибке связи контроллер закрывает COM-порт
        try:
            await self.link.set_device(key, value)
        except OSError:
            self.link.close()
            raise

    async def run_scene(self, ident):
        # ident — ID сценария, s — очередная запись из базы, scene — первый найденный сценарий
        scene = next((s for s in self.store.scenes() if s['id'] == ident), None)  # next() берёт первый сценарий с нужным id
        if scene is None:
            raise ValueError('Сценарий не найден')
        actions = scene['actions']  # Из записи сценария берёт словарь команд, например {'kitchen': 1, 'curtains': 1}
        await self.run_actions(scene['name'], actions)  # Передаёт название для журнала и команды для отправки. await ждёт завершения

        if actions.get('alarm') == 1 and self.auto.mode != 'away':
            self.auto.mode_change('away', returning=False)
        elif self.auto.mode == 'away' and actions.get('alarm') == 0:
            self.auto.mode_change('home', returning=False)
        elif self.auto.mode == 'sleep' and any(key in LIGHTS for key in actions):  # any() проверяет, есть ли среди ключей сценария хотя бы один ключ света
            self.auto.mode_change('home', returning=False, disarm=False)

    async def run_actions(self,name,actions):
        # name — название сценария, actions — словарь нужных состояний устройств
        # ordered — команды в порядке отправки
        # sent — число команд, записанных в COM-порт
        actions = validate_actions(actions)
        if not self.link.fresh():
            raise ConnectionError('Нет свежих данных Arduino')
        if actions.get('alarm') == 1 and not self.link.state['ready']:
            raise ValueError('Сценарий включает охрану. Сначала дождись прогрева 60 секунд')
        ordered = ([('alarm', 0)] if actions.get('alarm') == 0 else [])  # get() даёт None, если ключ отсутствует
        ordered += [(k, actions[k]) for k in DEVICES if k in actions and k != 'alarm']  # Добавляет остальные команды в порядке DEVICES, пропуская охрану
        if actions.get('alarm') == 1:
            ordered.append(('alarm', 1))
        sent = 0
        try:
            for key, value in ordered:
                await self.set_device(key, value)
                sent += 1
        except (ValueError, OSError) as exc:
            self.store.log('Сценарий прерван', f'{name}: {sent}/{len(ordered)}; {exc}')
            raise ValueError(f'Отправлено команд сценария: {sent}/{len(ordered)}. {exc}') from exc  # raise прерывает выполнение
        self.auto.manual_lights.difference_update(actions)  # difference_update() убирает из ручных исключений ключи устройств из сценария
        self.store.log('Команды сценария отправлены', name)

    def on_line(self, line, state):
        # line — строка Arduino, state — показания PIR с рабочими данными или None
        # uid — идентификатор RFID-брелока. last_scan[uid] хранит время принятого сканирования
        # triggered — последний признак сработавшей тревоги
        if line in ('READY 1', 'SAFE_OFF'):  # READY 1 означает запуск платы, SAFE_OFF — защитное выключение выходов
            self.triggered = False
            self.auto.manual_lights.clear()
            self.auto.reset_observation()
            self.auto.pending = True
        if state is not None:
            self.auto.observe(state)
            if state['triggered'] != self.triggered:
                self.store.log('Охрана', 'Тревога' if state['triggered'] else 'Тревога снята')
            self.triggered = state['triggered']
        if line.startswith('RFID:'):
            uid = line[5:].strip().upper()  #делает напимер CD FF GH KR
            if uid in RESIDENTS and self.clock() - self.last_scan.get(uid, float('-inf')) >= 2:  # Пропускает повтор известного UID раньше двух секунд
                self.last_scan[uid] = self.clock()
                self.store.scan(uid)
                self.auto.presence_events.append(sum(p['present'] for p in self.store.presence()))  # Складывает признаки присутствия 0 и 1 и добавляет число людей в очередь

    def snapshot(self):
        # Собирает для окна статус порта, свежий отчёт Arduino, присутствие и данные автоматики
        return dict(connected=self.link.connected(), fresh=self.link.fresh(),
                    state=self.link.state if self.link.fresh() else None,
                    connection=self.link.description, presence=self.store.presence(), scenes=self.store.scenes(), automation=self.auto.snapshot())



class SerialLink:
    # self — текущий объект этого класса; self.имя — его атрибут
    # self.port        — объект COM-порта; None, если соединения нет
    # self.decoder     — объект LineDecoder, собирающий полные строки из полученных байтов
    # self.state       — показания датчиков и последние отправленные цели
    # self.on_line     — сохранённый обработчик сообщений: метод Engine.on_line
    # self.factory     — способ создания настоящего или тестового последовательного порта
    # self.clock       — функция времени для измерения интервалов и тайм-аутов
    # self.opened_at   — отметка clock открытия COM-порта
    # self.received_at — время последнего сообщения PIR
    # self.last_ping   — время последнего PING для поддержания связи
    # self.description — текст состояния подключения для отображения в окне

    def __init__(self, on_line, factory=None, clock=time.monotonic):
        # self — объект SerialLink, on_line — обработчик полученных строк
        # factory открывает порт, clock измеряет интервалы
        # targets хранит команды, alarm_triggered — сообщение о тревоге
        self.on_line = on_line  # Сохраняет метод Engine.on_line. Здесь self — объект SerialLink
        self.factory = factory
        self.clock = clock
        self.port = None
        self.decoder = LineDecoder()
        self.state = None
        self.received_at = self.opened_at = self.last_ping = 0  # opened_at хранит начало ожидания, received_at — время PIR, last_ping — время отправки PING
        self.targets = dict.fromkeys(DEVICES, 0)  # fromkeys(DEVICES, 0) берёт все ключи DEVICES и даёт каждому 0
        self.alarm_triggered = False
        self.description = 'Не подключено'

    def open(self, name):
        # name — имя COM-порта. factory создает порт
        # opened_at — время открытия, last_ping — время сообщения PING
        self.close()
        if not str(name).strip():
            raise ValueError('Выбери COM-порт Arduino')
        factory = self.factory
        if factory is None:
            import serial
            factory = serial.Serial  # Если factory не передали, для открытия обычного порта используется serial.Serial
        try:
            # read() сразу возвращает доступные байты.
            self.port = factory(str(name), 115200, timeout=0, write_timeout=0.5)  # 115200 — скорость связи. timeout=0 отключает ожидание при чтении, write_timeout ограничивает запись
        except OSError as exc:
            raise ConnectionError(f'Не удалось открыть {name}. Проверь порт и USB; закрой сервер сайта, старый Qt и монитор порта. {exc}') from exc
        self.opened_at = self.clock()
        self.last_ping = self.opened_at - 1
        self.description = f'{name}, 115200 — ожидаю показания датчиков'

    def connected(self):
        return self.port is not None and self.port.is_open  #проверяет наличие порта и что он открыт

    def fresh(self):
        return bool(self.connected() and self.state is not None and self.clock() - self.received_at < 4)  # Свежий отчёт существует, порт открыт, с последнего PIR прошло меньше четырёх секунд

    def close(self):
        # Закрывает port и сбрасывает state и decoder
        if self.port is not None:
            try:
                self.port.close()
            except OSError:
                pass
        self.port = None
        self.state = None
        self.targets = dict.fromkeys(DEVICES, 0)  # При закрытии порта заново обнуляет запомненные цели всех устройств
        self.alarm_triggered = False
        self.decoder = LineDecoder()
        self.description = 'Не подключено'

    async def poll(self):
        # Читает сообщения платы и посылает PING без ожидания ответа
        if not self.connected():
            return
        self.read()
        if self.clock() - self.opened_at >= 2 and self.clock() - self.last_ping >= 1:  # Первый PING разрешён спустя две секунды от старта, следующие — с интервалом от секунды
            await self.write('PING')
            self.last_ping = self.clock()
        if self.clock() - (self.received_at if self.state is not None else self.opened_at) >= 5:  # Отсчитывает пять секунд от последнего PIR, а до первого отчёта — от opened_at
            raise ConnectionError('Arduino не присылает показания PIR. Проверь порт и версию прошивки')

    async def set_device(self, key, value):
        if key not in DEVICES or type(value) is not int or value not in (0, 1):  # Принимает известный ключ и целое число 0 или 1
            raise ValueError('Неизвестное устройство или состояние')
        self.read()
        if not self.fresh():
            raise ConnectionError('Нет свежих показаний Arduino. Проверь подключение')
        if key == 'alarm' and value and not self.state['ready']:  # Проверяет прогрев при включении охраны. При снятии охраны проверка ready пропускается
            raise ValueError('Дождись прогрева датчиков: 60 секунд после запуска Arduino')
        if key == 'curtains':
            suffix = '_OPEN' if value else '_CLOSE'
        else:
            suffix = '_ON' if value else '_OFF'
        command = DEVICES[key][3] + suffix  # Склеивает префикс из четвёртого поля DEVICES и суффикс, например KITCHEN_ON
        await self.write(command)
        self.targets[key] = value
        self.state = {**self.state, **self._output_targets()}  # Два ** распаковывают словари. Новые цели заменяют старые, показания PIR сохраняются

    def _output_targets(self):
        return dict(values=self.targets.copy(), angle=0 if self.targets['curtains'] else 120)  # copy() отделяет сохранённый отчёт от изменяемого словаря команд. Угол вычисляется по последней цели штор

    async def write(self, text):
        # text — строка команды, data — её байты ASCII с переводом строки
        # written — число байтов, записанных в COM-порт вызовом в потоке пула
        if not self.connected():
            raise ConnectionError('Arduino не подключена')
        data = (text + '\n').encode('ascii')  # Добавляет перевод строки как границу команды и переводит текст в ASCII-байты
        written = await asyncio.to_thread(self.port.write, data)  # to_thread() записывает команду в отдельном потоке. await возвращает число записанных байтов
        if written != len(data):
            raise ConnectionError('Команда записана в COM-порт не полностью')

    def read(self):
        # waiting — число доступных байтов за один проход, data — полученная порция
        # lines — собранные строки, readings — результат разбора датчиков PIR
        if not self.connected():
            return []
        waiting = min(self.port.in_waiting, 4096)  # in_waiting даёт объём очереди порта. min() ограничивает чтение до 4096 байтов
        if not waiting:
            return []
        data = self.port.read(waiting)
        lines = self.decoder.feed(data)  # feed() выдаёт полные строки и запоминает незаконченный хвост
        for line in lines:
            if line == 'READY 1':
                self.targets = dict.fromkeys(DEVICES, 0)  # После READY 1 сбрасывает цели устройств до нуля
                self.alarm_triggered = False
                self.state = None
                self.opened_at = self.clock()
                self.last_ping = self.opened_at - 1
            elif line == 'SAFE_OFF':
                curtains = self.targets['curtains']
                self.targets = dict.fromkeys(DEVICES, 0)  # После SAFE_OFF сначала обнуляет все цели
                self.targets['curtains'] = curtains
                self.alarm_triggered = False
                if self.state is not None:
                    self.state = {**self.state, **self._output_targets(), 'triggered': False}  # После SAFE_OFF обновляет цели и сбрасывает тревогу, сохраняя показания датчиков
            elif line in ('ALERT 0', 'ALERT 1'):
                self.alarm_triggered = line == 'ALERT 1'  

            readings = parse_pir(line)  # parse_pir() возвращает отчёт для корректного PIR и None для других строк
            if readings is not None:
                readings.update(self._output_targets(), triggered=self.alarm_triggered)  # update() дополняет отчёт последними целями устройств и признаком тревоги
                self.state = readings
                self.received_at = self.clock()
            self.on_line(line, readings)  # Вызывает сохранённый метод Engine.on_line со строкой и разобранным отчётом либо None
        return lines



class LineDecoder:
    # self — текущий объект этого класса; self.имя — его атрибут
    # self.pending — изменяемый буфер байтов незаконченной строки, тип bytearray
    # self.discard — нужно ли пропускать остаток слишком длинной строки до newline
    # pending здесь — буфер; в Automation.pending — логический флаг режима

    def __init__(self):
        self.pending = bytearray()  # bytearray() — изменяемый буфер байтов незаконченной строки
        self.discard = False

    def feed(self, data):
        # data — новая порция байтов, byte — очередной байт. Значение 10 означает конец строки
        # lines — готовые строки. Неполная строка остаётся в pending до следующего вызова
        lines = []
        for byte in data:
            if byte == 10:  # При переборе bytes байт выдаётся числом. 10 соот /n
                if not self.discard:
                    lines.append(self.pending.decode('ascii', errors='replace').strip())  # decode() превращает байты в текст, errors='replace' заменяет недопустимые байты, strip() очищает края
                self.pending.clear()
                self.discard = False
            elif not self.discard:
                if len(self.pending) < 512:
                    self.pending.append(byte)
                else:
                    self.pending.clear()
                    self.discard = True 
        return lines


def parse_pir(line):
    # PIR: движение на кухне, в детской, в спальне и готовность датчиков.
    parts = line.split()
    if len(parts) != 5 or parts[0] != 'PIR' or any(bit not in ('0', '1') for bit in parts[1:]):  # Проверяет число полей, заголовок и значения
        return None
    kitchen, living, bedroom, ready = (bit == '1' for bit in parts[1:])  # Срез [1:] пропускает заголовок. Четыре сравнения с '1' дают признаки движения и готовности
    return dict(motion=dict(kitchen=kitchen, living=living, bedroom=bedroom), ready=ready)  # Возвращает движение в отдельном вложенном словаре и флаг готовности датчиков


