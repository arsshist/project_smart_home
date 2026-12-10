from pathlib import Path
import asyncio
import json
import os
import queue
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone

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
AWAY_ACTIONS = dict(dict.fromkeys(LIGHTS, 0), curtains=0, alarm=1)
MORNING_EMPTY_MESSAGE = 'Режим «Утро» доступен, только когда кто-то дома'
MORNING_ACTIONS = {'alarm': 0}
MORNING_ACTIONS.update({key: int(DEVICES[key][2] == 'light') for key in LIGHTS})
MORNING_ACTIONS['curtains'] = 1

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


def parse_pir(line):
    # PIR: движение на кухне, в детской, в спальне и готовность датчиков.
    parts = line.split()
    if len(parts) != 5 or parts[0] != 'PIR' or any(bit not in ('0', '1') for bit in parts[1:]):  # Проверяет число полей, заголовок и значения
        return None
    kitchen, living, bedroom, ready = (bit == '1' for bit in parts[1:])  # Срез [1:] пропускает заголовок. Четыре сравнения с '1' дают признаки движения и готовности
    return dict(motion=dict(kitchen=kitchen, living=living, bedroom=bedroom), ready=ready)  # Возвращает движение в отдельном вложенном словаре и флаг готовности датчиков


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
                self.store.db.execute("INSERT INTO qt_settings VALUES('sleep_since',?)",(str(self.sleep_since),))  # ? обозначает SQL-параметр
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
        # now — местные дата и время. Один вызов проверяет расписание и правила дома.
        now = now or datetime.now().astimezone()  # Если дату и время не передали, берёт текущее местное время
        if not self.engine.link.fresh():
            self.reset_observation()  # Сбрасывает движение, отсчёт тишины и таймеры
            self.error = 'Ожидание свежих данных Arduino'
            return

        count = self._update_presence(now)  # Обрабатывает приход и уход людей по RFID
        if self.clock() < self.next_tick:  # Сравнивает часы интервалов с ближайшим разрешённым временем проверки
            return
        self.next_tick = self.clock() + 1  # Разрешает следующий основной проход через секунду

        try:
            self.error = ''
            if self.mode == 'morning' and count == 0:
                self.mode_change('away', now, returning=False)
            if self.pending:  # pending означает, что выбранный режим ещё нужно применить к устройствам
                self.pending = not await self.apply_mode(now)  # await ждёт применения режима. Если вернулся False, pending остаётся True для повтора
                if self.pending:  # Если режим пока не применился, эта ветка завершит проход и оставит попытку на потом
                    return

            if self.mode == 'away':
                await self.apply_mode(now)  # В режиме away поддерживает выключенный свет и включённую охрану
                self.motion_events.clear()  
                return

            if self.mode == 'sleep':
                if not self._should_wake(now):  # _should_wake() проверяет время и движение
                    await self.apply_mode(now)  # Если сон продолжается, применяет настройки света и ночников для сна
                    self.motion_events.clear()
                    return
                self.mode_change('morning' if count > 0 else 'away', now, returning=False)
                self.pending = not await self.apply_mode(now)  # Сразу применяет выбранный режим
                return 

            night = now.hour >= 23 or now.hour < 7 
            await self._update_lights(night)

            if (
                night and count > 0
                and self.report_at is not None and self.clock() - self.report_at < 4  # Проверяет, что пригодный отчёт есть и с него прошло менее четырёх секунд
                and self.quiet_since is not None and self.clock() - self.quiet_since >= 600  # Проверяет, что был начат отсчёт тишины и накопилось хотя бы 600 секунд
            ):
                self.mode_change('sleep', now)
                self.pending = not await self.apply_mode(now)  # Сразу применяет сон. pending будет True, если настройки придётся применить повторно
        except (OSError, ValueError) as exc:
            self.error = str(exc)
            self.next_tick = self.clock() + 5  # Откладывает следующую попытку основного прохода на пять секунд
            if isinstance(exc, OSError):  # Проверяет тип ошибки
                self.engine.link.close()
                self.reset_observation()  # После сбоя очищает наблюдения
            self.store.log('Ошибка автоматики', self.error)

    def _update_presence(self, now):
        # now — время перехода режима. previous и count — прежнее и новое число людей
        previous = self.people
        for count in self.presence_events:  # Очередь сохраняет промежуточные события: 0 и 1 подряд покажут уход последнего и возвращение первого человека
            if self.people > 0 and count == 0:
                self.mode_change('away', now)
            elif self.people == 0 and count > 0:
                self.mode_change('home', now)
            self.people = count
        self.presence_events.clear()

        count = self.count_people()  # Сверяет подсчёт людей после событий с данными базы
        if count != self.people:
            if count == 0:
                self.mode_change('away', now)
            elif self.people == 0:
                self.mode_change('home', now)
            self.people = count
        if self.people != previous:
            self.save()
        return count


    # Пора ли выйти из «Сна»: движение в первые 30 минут сна
    # или день с 07:00 до 23:00 (в будни сам, в выходные только по движению).
    def _should_wake(self, now):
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

    # Свет по движению: включает свет комнаты на 120 секунд, потом выключает. Ночью — ночники.
    async def _update_lights(self, night):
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

    # Меняет режим после проверок. pending=True — режим ещё нужно применить к устройствам.
    def mode_change(self,mode,now=None,returning=True,disarm=True):
        now=now or datetime.now().astimezone()
        if mode not in self.NAMES:raise ValueError('Неизвестный режим')
        if mode == 'morning' and self.count_people() == 0:
            raise ValueError(MORNING_EMPTY_MESSAGE)
        # «Сон» только с 23:00 до 07:00, когда кто-то дома и режим не «Не дома».
        if mode == 'sleep' and (
            7 <= now.hour < 23 or self.count_people() == 0 or self.mode == 'away'
        ):
            raise ValueError('Сон доступен с 23:00 до 07:00, когда кто-то дома')
        # Начало сна сохраняется в базе, чтобы пережить перезапуск.
        if mode=='sleep' and self.mode!='sleep':
            self.sleep_since=now.timestamp()
            with self.store.db:
                self.store.db.execute("INSERT OR REPLACE INTO qt_settings VALUES('sleep_since',?)",(str(self.sleep_since),))
        self.mode=mode;self.pending=True;self.returning=returning;self.disarm=disarm
        self.manual_lights.clear()
        self.reset_observation();self.next_tick=0;self.save()
        self.store.log('Режим',self.NAMES[mode])

    # Приводит устройства к текущему режиму. False — применить не удалось (например, охрана ждёт прогрева).
    async def apply_mode(self,now):
        # «Не дома»: свет выключен, шторы закрыты, охрана включена.
        if self.mode=='away':
            return await self.values(AWAY_ACTIONS)
        # «Дома»: охрана снимается; при возвращении с 16:00 до 07:00 свет кухни на 2 минуты.
        if self.mode=='home':
            actions={'alarm':0} if self.disarm else {}
            if self.returning and (now.hour>=16 or now.hour<7):
                actions['kitchen']=1;self.off_at['kitchen']=self.clock()+120
            return await self.values(actions)
        # «Сон»: основной свет выключен, ночники детской и спальни горят; ночники кухни на 2 минуты после движения на кухне.
        if self.mode=='sleep':
            if self.engine.link.state['motion'].get('kitchen') or 'kitchen' in self.motion_events:
                self.kitchen_until=self.clock()+120
            kitchen_on=self.kitchen_until is not None and self.clock()<self.kitchen_until
            return await self.values(dict(living=0,bedroom=0,kitchen=0,child_night=1,night=1,
                                    kitchen_night1=int(kitchen_on),kitchen_night2=int(kitchen_on)))
        # «Утро»: основной свет включён, ночники выключены, шторы открыты, охрана снята.
        if self.mode=='morning':
            return await self.values(MORNING_ACTIONS)

    # Отправляет команды Arduino. Пропускает свет, включённый вручную, и уже выставленные устройства; охрана не включается до прогрева.
    async def values(self,values):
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

    # Сбрасывает отсчёт тишины, события движения и таймеры света.
    def reset_observation(self):
        self.quiet_since=None;self.report_at=None;self.motion_events=set();self.motion_seen={};self.off_at={};self.kitchen_until=None
        self.active_rooms = set()

    # Сколько жильцов сейчас дома по данным RFID в базе.
    def count_people(self):
        return sum(r['present'] for r in self.store.presence())

    # Сохраняет режим и число людей в базе, чтобы они пережили перезапуск.
    def save(self):
        # with — транзакция: запись применяется целиком.
        with self.store.db:
            self.store.db.execute(
                'UPDATE qt_auto SET enabled=1, mode=?, people=? WHERE id=1',
                (self.mode, self.people),
            )

# Данные автоматики для окна.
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
        await self.set_device(key,value)
        self.store.log('Команда отправлена', DEVICES[key][0] + ': ' + str(value))
        if key == 'alarm':
            self.auto.mode_change('away' if value else 'home', returning=False)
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
        if scene['name'] == self.auto.NAMES['morning'] and self.auto.count_people() == 0:
            raise ValueError(MORNING_EMPTY_MESSAGE)
        if scene['name'] == self.auto.NAMES['sleep']:
            if not self.link.fresh():
                raise ConnectionError('Нет свежих данных Arduino')
            self.auto.mode_change('sleep', returning=False)
            await self.run_actions(scene['name'], actions)
            return
        if scene['name'] == self.auto.NAMES['away'] and self.link.fresh() and not self.link.state['ready']:
            # Свет и шторы переключаются сразу, охрана включится после прогрева
            await self.run_actions(scene['name'], {key: value for key, value in actions.items() if key != 'alarm'}) # Собираем из них словарь без alarm, чтобы уже сейчас погасить свет и закрыть шторы.
            self.auto.mode_change('away', returning=False)
            return

        await self.run_actions(scene['name'], actions)  # Передаёт название для журнала и команды для отправки

        if scene['name'] == self.auto.NAMES['morning']:
            self.auto.mode_change('morning', returning=False)
        elif actions.get('alarm') == 1 and self.auto.mode != 'away':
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
        if 'curtains' in actions:
            ordered.append(('curtains', actions['curtains']))
        ordered += [(key, actions[key]) for key in LIGHTS if key in actions]# Перебираем лампы и ночники из LIGHTS. Если ключ есть в сценарии,добавляем в ordered пару (ключ устройства, значение из actions)
        if actions.get('alarm') == 1:
            ordered.append(('alarm', 1))
        sent = 0
        try:
            for key, value in ordered:
                await self.set_device(key, value)
                sent += 1
        except (ValueError, OSError) as exc:
            self.store.log('Сценарий прерван', f'{name}: {sent}/{len(ordered)}; {exc}')
            raise ValueError(f'Отправлено команд сценария: {sent}/{len(ordered)}. {exc}') from exc  # raise прерывает выполнение, а from exc сохраняет исходную причину для рабочего потока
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
                self.store.log('Охрана', 'Тревога' if state['triggered'] else 'Тревога снята')#Охрана — название события в журнале,а второй аргумент — подробности события
            self.triggered = state['triggered']
        if line.startswith('ERR '):
            self.store.log('Ошибка команды Arduino', line)
        if line.startswith('RFID:'):
            uid = line[5:].strip().upper()  # [5:] убирает RFID:, strip() удаляет пробелы по краям, upper() переводит UID в верхний регистр
            if uid in RESIDENTS and self.clock() - self.last_scan.get(uid, float('-inf')) >= 2:  # Пропускает повтор известного UID раньше двух секунд. Для первого раза берёт минус бесконечность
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
        self.on_line = on_line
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
        return dict(values=self.targets.copy(), angle=0 if self.targets['curtains'] else 120)  # copy() отделяет сохранённый отчёт от изменяемого словаря команд. Угол вычисляется по последнему состоянию штор

    async def write(self, text):
        # text — строка команды, data — её байты ASCII с переводом строки
        # written — число байтов, записанных в COM-порт вызовом в потоке пула
        if not self.connected():
            raise ConnectionError('Arduino не подключена')
        data = (text + '\n').encode('ascii')  # Добавляет перевод строки как границу команды и переводит текст в ASCII-байты
        written = await asyncio.to_thread(self.port.write, data)  # to_thread() записывает команду в отдельном потоке. await возвращает число записанных байтов
        if written != len(data):
            raise ConnectionError('Команда записана в COM-порт не полностью')
        # Даём UNO время прочитать команду, даже если в этот момент опрашивается RFID
        await asyncio.sleep(0.06)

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


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


# Проверяет действия сценария: словарь не пустой, устройства известны, значения только 0 или 1.
def validate_actions(actions):
    if not isinstance(actions, dict) or not actions:
        raise ValueError('Выбери хотя бы одно действие сценария')
    if any(k not in DEVICES or type(v) is not int or v not in (0, 1) for k, v in actions.items()):
        raise ValueError('Сценарий содержит неизвестное устройство или состояние')
    return dict(actions)


# SQLite-хранилище: журнал, сценарии, присутствие, режим автоматики. Используется только из потока Worker.
class Store:
    """Used only from the serial worker; no shared SQLite connection with the GUI."""
    def __init__(self, path=DATABASE):
        self.path = Path(path).resolve()
        self.db = sqlite3.connect(self.path, timeout=5)
        self.db.row_factory = sqlite3.Row
        # Таблицы создаются при первом запуске; существующие данные не трогаются.
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS qt_events(
            id INTEGER PRIMARY KEY, at TEXT NOT NULL, action TEXT NOT NULL, details TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS qt_scenes(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, actions TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS qt_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS qt_presence(
            uid TEXT PRIMARY KEY, name TEXT NOT NULL, present INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT, CHECK(present IN (0,1)));
        CREATE TABLE IF NOT EXISTS qt_auto(
            id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER NOT NULL DEFAULT 1,
            mode TEXT NOT NULL DEFAULT 'home',people INTEGER NOT NULL DEFAULT 0);
        INSERT OR IGNORE INTO qt_auto(id) VALUES(1);
        UPDATE qt_auto SET enabled=1 WHERE id=1 AND enabled<>1;
        ''')
        # with self.db — одна транзакция: либо всё записалось, либо ничего.
        with self.db:
            for uid, name in RESIDENTS.items():
                self.db.execute('INSERT OR IGNORE INTO qt_presence(uid,name) VALUES(?,?)', (uid, name))
            # Первый запуск: создаётся сценарий «Дома». Метка seeded не даёт повторить.
            if not self.db.execute("SELECT 1 FROM qt_settings WHERE key='seeded'").fetchone():
                home = dict({key: int(DEVICES[key][2] == 'light') for key in LIGHTS}, curtains=1, alarm=0)
                self.db.execute('INSERT OR IGNORE INTO qt_scenes(name,actions) VALUES(?,?)', ('Дома', json.dumps(home)))
                self.db.execute("INSERT INTO qt_settings VALUES('seeded','1')")

            # Один раз: «Ночь» переименовывается в «Сон», обновляются «Сон», «Не дома», «Утро».
            if not self.db.execute("SELECT 1 FROM qt_settings WHERE key='scene_rules_v2'").fetchone():
                self.db.execute(
                    "UPDATE qt_scenes SET name='Сон' WHERE name='Ночь' "
                    "AND NOT EXISTS (SELECT 1 FROM qt_scenes WHERE name='Сон')"
                )
                sleep = dict(dict.fromkeys(LIGHTS, 0), child_night=1, night=1, curtains=0, alarm=0)
                scenes = [('Сон', sleep), ('Не дома', AWAY_ACTIONS), ('Утро', MORNING_ACTIONS)]
                for name, actions in scenes:
                    self.db.execute(
                        'INSERT INTO qt_scenes(name,actions) VALUES(?,?) '
                        'ON CONFLICT(name) DO UPDATE SET actions=excluded.actions',
                        (name, json.dumps(actions)),
                    )
                self.db.execute("INSERT INTO qt_settings VALUES('scene_rules_v2','1')")

    def close(self):
        self.db.close()

    # Пишет событие в журнал и хранит не больше 10000 последних записей.
    def log(self, action, details=''):
        with self.db:
            self.db.execute('INSERT INTO qt_events(at,action,details) VALUES(?,?,?)', (utcnow(), action, str(details)))
            self.db.execute('DELETE FROM qt_events WHERE id <= (SELECT MAX(id)-10000 FROM qt_events)')

    def history(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM qt_events ORDER BY id DESC LIMIT 500')]

    def scenes(self):
        return [dict(id=r['id'], name=r['name'], actions=json.loads(r['actions']))
                for r in self.db.execute('SELECT * FROM qt_scenes ORDER BY id')]

    def presence(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM qt_presence ORDER BY rowid')]

    # RFID: переключает «дома / не дома» и пишет событие в одной транзакции.
    def scan(self, uid):
        if uid not in RESIDENTS:
            return
        with self.db:
            self.db.execute('UPDATE qt_presence SET present=1-present,updated_at=? WHERE uid=?', (utcnow(), uid))
            row = self.db.execute('SELECT * FROM qt_presence WHERE uid=?', (uid,)).fetchone()
            self.db.execute('INSERT INTO qt_events(at,action,details) VALUES(?,?,?)',
                            (utcnow(), 'RFID', row['name'] + ': ' + ('дома' if row['present'] else 'не дома')))
            self.db.execute('DELETE FROM qt_events WHERE id <= (SELECT MAX(id)-10000 FROM qt_events)')


def run_gui(testing=False):
    from PySide6.QtCore import QThread, Signal, Qt, QTimer
    from PySide6.QtGui import QFont, QFontDatabase
    from PySide6.QtWidgets import (
        QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
        QComboBox, QTabWidget, QGroupBox, QScrollArea, QTableWidget,
        QTableWidgetItem, QHeaderView,
    )
    from serial.tools import list_ports

    # Окно только показывает данные и отправляет задания в Worker; с Arduino и базой напрямую не работает.
    class SmartHomeWindow(QWidget):
        def __init__(self, path=DATABASE, factory=None):
            super().__init__()
            self.setWindowTitle('Умный дом — самостоятельный Qt');self.resize(850,850)
            self.busy = False
            self.closing = False
            self.data = dict(connected=False, fresh=False, state=None, scenes=[], presence=[], connection='Не подключено')
            self.buttons = {}
            self.value_labels = {}
            root = QVBoxLayout(self)
            self.clock_label = QLabel()
            self.clock_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            root.addWidget(self.clock_label)
            self.clock_timer = QTimer(self)
            self.clock_timer.setInterval(1000)
            self.clock_timer.timeout.connect(self.update_clock)
            self.clock_timer.start()
            self.update_clock()

            bar = QHBoxLayout()
            bar.addWidget(QLabel('Arduino:'))
            self.port = QComboBox();self.port.setEditable(True);bar.addWidget(self.port)
            self.refresh_ports = QPushButton('Обновить порты');self.refresh_ports.clicked.connect(self.scan_ports);bar.addWidget(self.refresh_ports)
            self.connect_button = QPushButton('Подключить');self.connect_button.clicked.connect(self.connect_port);bar.addWidget(self.connect_button)
            self.disconnect_button = QPushButton('Отключить');self.disconnect_button.clicked.connect(lambda: self.submit('disconnect'));bar.addWidget(self.disconnect_button)
            root.addLayout(bar)
            self.tabs = QTabWidget();root.addWidget(self.tabs)
            scroll = QScrollArea();scroll.setWidgetResizable(True);control = QWidget();layout = QVBoxLayout(control)
            self.d9 = QLabel('Индикатор охраны: нет данных');layout.addWidget(self.d9)
            self.sensor_label = QLabel('Датчики: нет данных');self.sensor_label.setWordWrap(True);layout.addWidget(self.sensor_label)
            self.presence_label = QLabel('');self.presence_label.setWordWrap(True);layout.addWidget(self.presence_label)
            for room in ('Детская', 'Спальня', 'Кухня', 'Дом'):
                group = QGroupBox(room);group_layout = QVBoxLayout(group)
                for key, device in DEVICES.items():
                    if device[1] != room:
                        continue
                    row = QHBoxLayout();row.addWidget(QLabel(device[0]))
                    label = QLabel('Нет данных');row.addWidget(label);self.value_labels[key] = label
                    self.buttons[key] = []
                    for value in (1, 0):
                        text = ('Открыть' if value else 'Закрыть') if key == 'curtains' else ('Включить' if value else 'Выключить')
                        button = QPushButton(text)
                        button.clicked.connect(lambda checked=False, k=key, v=value: self.submit('device', key=k, value=v))
                        row.addWidget(button);self.buttons[key].append((button, value))
                    group_layout.addLayout(row)
                layout.addWidget(group)
            layout.addStretch();scroll.setWidget(control);self.tabs.addTab(scroll, 'Управление')
            history_page = QWidget();history_layout = QVBoxLayout(history_page)
            self.history_table = QTableWidget(0,4);self.history_table.setHorizontalHeaderLabels(['ID','Время','Событие','Подробности'])
            self.history_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            self.history_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch);history_layout.addWidget(self.history_table)
            self.history_button = QPushButton('Обновить историю');self.history_button.clicked.connect(lambda: self.submit('history'));history_layout.addWidget(self.history_button)
            self.tabs.addTab(history_page, 'История')
            auto_page = QWidget()
            auto_layout = QVBoxLayout(auto_page)
            mode_bar = QHBoxLayout()
            self.auto_mode_buttons = {}
            for mode, label in Automation.NAMES.items():
                button = QPushButton(label)
                button.setCheckable(True)
                button.clicked.connect(lambda checked=False, m=mode: self.submit('auto_mode', mode=m))
                mode_bar.addWidget(button)
                self.auto_mode_buttons[mode] = button
            auto_layout.addLayout(mode_bar)
            mode_description = QLabel(
                '<b>Дома</b> — свет включается по движению. При возвращении первого человека по RFID охрана снимается. '
                'С 16:00 до 07:00 свет кухни включается на 2 минуты.<br><br>'
                '<b>Не дома</b> — свет выключается, шторы закрываются. Охрана включается после прогрева датчиков.<br><br>'
                '<b>Сон</b> — с 23:00 до 07:00 включается после 10 минут без движения, если кто-то дома. '
                'Основной свет выключен, ночники детской и спальни горят. Ночники кухни включаются по движению.<br><br>'
                '<b>Утро</b> — доступно, когда кто-то дома. Снимает охрану, открывает шторы, включает основной свет '
                'во всех комнатах и выключает все ночники.<br>'
                'Пробуждение в будни — с 07:00, в выходные — по движению с 07:00. '
                'Движение в первые 30 минут сна тоже запускает пробуждение.'
            )
            mode_description.setWordWrap(True)
            auto_layout.addWidget(mode_description)
            self.auto_error = QLabel()
            self.auto_error.setWordWrap(True)
            self.auto_error.hide()
            auto_layout.addWidget(self.auto_error)
            auto_layout.addStretch()
            device_description = QLabel(
                '<b>Датчики и устройства по режимам</b><br>'
                'PIR-датчики движения стоят в детской, спальне и на кухне. '
                'RFID-брелоки отмечают приход и уход жильцов.<br>'
                '<b>Дома:</b> днём PIR включает основной свет своей комнаты на 2 минуты. '
                'Ночью он включает ночник своей комнаты и оба ночника кухни. '
                'Новое движение продлевает таймер.<br>'
                '<b>Не дома:</b> основной свет и ночники во всех комнатах выключены, шторы закрыты. '
                'После прогрева охрана включается, горит её индикатор. '
                'При движении срабатывает тревога: свет и индикатор мигают, зуммер пищит.<br>'
                '<b>Сон:</b> основной свет во всех комнатах выключен. Ночники детской и спальни горят. '
                'PIR кухни включает оба кухонных ночника на 2 минуты.<br>'
                '<b>Утро:</b> основной свет детской, спальни и кухни включён. '
                'Все ночники выключены, шторы открыты, охрана снята.'
            )
            device_description.setWordWrap(True)
            auto_layout.addWidget(device_description)
            self.tabs.addTab(auto_page, 'Автоматизация')

            self.connection_label = QLabel('Не подключено')
            self.connection_label.setWordWrap(True)
            root.addWidget(self.connection_label)
            self.message = QLabel()
            self.message.setWordWrap(True)
            self.message.setTextFormat(Qt.TextFormat.PlainText)
            root.addWidget(self.message)

            # Worker объявлен ниже, внутри run_gui (см. egor_worker.py). Его сигналы доходят до окна в главном потоке.
            self.worker = Worker(path, factory)
            self.worker.snapshot_ready.connect(self.render)
            self.worker.history_ready.connect(self.render_history)
            self.worker.result.connect(self.finished_job)
            self.worker.finished.connect(self.worker_finished)
            self.worker.start();self.scan_ports();self.refresh_enabled()
            self.flash = QTimer(self);self.flash.setInterval(250);self.flash.timeout.connect(self.refresh_alarm);self.flash.start()

        def scan_ports(self):
            current = self.port.currentText()
            self.port.clear()
            for info in list_ports.comports():
                self.port.addItem(info.device)
            if current:
                self.port.setCurrentText(current)
            elif not self.port.count():
                self.port.setEditText('COM3')

        def connect_port(self):
            self.submit('connect', port=self.port.currentText().strip())

        # Пока идёт задание (busy), новые не отправляются.
        def submit(self, kind, **data):
            if self.busy or self.closing or not self.worker.isRunning():
                return
            self.busy = True;self.message.setText('Выполняется…');self.refresh_enabled()
            self.worker.submit(kind, **data)

        def finished_job(self, message, ok):
            self.busy = False;self.message.setText(message)
            self.message.setStyleSheet('color:#246340' if ok else 'color:#a53636')
            self.refresh_enabled()

        # Перерисовывает окно по снимку данных от Worker.
        def render(self, data):
            self.data = data
            state = data['state']
            text = data['connection']
            if data['fresh']:
                text = 'Arduino подключена · 115200 · ' + ('датчики готовы' if state['ready'] else 'прогрев датчиков, до 60 секунд')
            self.connection_label.setText(text)
            for key, label in self.value_labels.items():
                if not state or key not in state['values']:
                    label.setText('Нет свежих данных');continue
                value = state['values'][key]
                if key == 'curtains':
                    label.setText('Состояние: ' + str(state['angle']) + '°')
                else:
                    label.setText('Состояние: включено' if value else 'Состояние: выключено')
            readings = []
            for room, (name, pin) in SENSORS.items():
                status = 'Нет свежих данных' if not state else 'Нет в прошивке' if room not in state['motion'] else 'Прогрев' if not state['ready'] else 'Движение' if state['motion'][room] else 'Нет движения'
                readings.append(name + ' ' + pin + ': ' + status)
            self.sensor_label.setText('\n'.join(readings))
            self.presence_label.setText('RFID, сохранённый статус: ' + ' · '.join(p['name'] + ' — ' + ('дома' if p['present'] else 'не дома') for p in data['presence']))
            error = data.get('automation', {}).get('error', '')
            self.auto_error.setText(error)
            self.auto_error.setVisible(bool(error))
            self.refresh_enabled();self.refresh_alarm()

        def refresh_enabled(self):
            state = self.data['state'];idle = not self.busy and not self.closing and self.worker.isRunning()
            fresh = bool(idle and self.data['fresh'] and state)
            for key, buttons in self.buttons.items():
                for button, value in buttons:
                    allowed = bool(fresh and key in state['values'])
                    if key == 'alarm' and value and state and not state['ready']:
                        allowed = False
                    button.setEnabled(allowed)
            self.connect_button.setEnabled(idle and not self.data['connected'])
            self.disconnect_button.setEnabled(idle and self.data['connected'])
            self.port.setEnabled(idle and not self.data['connected'])
            self.refresh_ports.setEnabled(idle)
            self.history_button.setEnabled(idle)
            current_mode = self.data.get('automation', {}).get('mode')
            for mode, button in self.auto_mode_buttons.items():
                button.setEnabled(fresh)
                button.setChecked(mode == current_mode)

        def update_clock(self):
            self.clock_label.setText(datetime.now().strftime('%H:%M:%S'))

        def refresh_alarm(self):
            state = self.data['state']
            alarm = bool(state and state['triggered'])
            phase = bool(int(time.monotonic()*4)%2)
            self.d9.setText('Индикатор охраны: ' + ('нет данных' if not state else 'мигает — ТРЕВОГА' if alarm else 'состояние: включён' if state['values']['alarm'] else 'состояние: выключен'))
            self.d9.setStyleSheet('background:#ffd269;color:#812020;padding:7px' if alarm and phase else '')
            for key, label in self.value_labels.items():
                flashing = alarm and (key in LIGHTS or key == 'alarm')
                label.setStyleSheet('background:#ffd269;color:#812020' if flashing and phase else '')
                if flashing:
                    label.setText('Тревога — мигает')

        def render_history(self, rows):
            self.history_table.setRowCount(len(rows))
            for row, record in enumerate(rows):
                stamp = datetime.fromisoformat(record['at']).astimezone().strftime('%d.%m.%Y %H:%M:%S')
                for column, value in enumerate((record['id'], stamp, record['action'], record['details'])):
                    self.history_table.setItem(row,column,QTableWidgetItem(str(value)))

        def worker_finished(self):
            self.busy = False
            data = dict(self.data, connected=False, fresh=False, state=None,
                        connection='Обмен с Arduino остановлен')
            self.render(data)
            if self.closing:
                self.close()

        # При закрытии сначала останавливается Worker, чтобы освободить COM-порт.
        def closeEvent(self, event):
            if self.worker.isRunning():
                self.closing = True;self.flash.stop();self.worker.stop.set();self.refresh_enabled()
                self.message.setText('Закрываю COM-порт…');event.ignore()
            else:
                event.accept()

    # ВСТАВКА: здесь внутрь run_gui подставляется class Worker из egor_worker.py
    # (после SmartHomeWindow, перед строкой app = QApplication...).

    # Рабочий поток: только он работает с Store, Engine и COM-портом.
    # Окно общается с ним через очередь заданий и сигналы.
    class Worker(QThread):
        # Сигналы в окно: снимок состояния, история, результат команды (текст, успех).
        snapshot_ready = Signal(dict)
        history_ready = Signal(list)
        result = Signal(str, bool)

        def __init__(self, path=DATABASE, factory=None):
            super().__init__()
            # Очередь заданий от окна; stop — флаг остановки потока.
            self.jobs = queue.Queue()
            self.stop = threading.Event()
            self.path, self.factory = path, factory

        # Вызывается из окна: кладёт задание в очередь.
        def submit(self, kind, **data):
            self.jobs.put((kind, data))

        # Поток запускает собственный цикл asyncio.
        def run(self):
            asyncio.run(self._run_async())

        # Цикл: задание из очереди -> опрос порта -> tick автоматики -> снимок окну, если он изменился.
        async def _run_async(self):
            store = None
            engine = None
            try:
                # Store и Engine создаются внутри потока: соединение SQLite не делится с окном.
                store = Store(self.path)
                engine = Engine(store, factory=self.factory)
                previous = None
                while not self.stop.is_set():
                    try:
                        kind, data = self.jobs.get_nowait()
                    except queue.Empty:
                        kind, data = None, {}
                    if kind:
                        try:
                            message = 'Готово'
                            # Виды заданий: connect, disconnect, device, run_scene, history, auto_mode.
                            if kind == 'connect':
                                engine.link.open(data['port'])
                                store.log('Подключение', data['port'] + ', 115200')
                                message = 'Порт открыт. Ожидаю состояния Arduino'
                            elif kind == 'disconnect':
                                engine.link.close()
                                store.log('Отключение', 'COM-порт освобождён')
                                message = 'COM-порт освобождён'
                            elif kind == 'device':
                                await engine.manual_device(data['key'], data['value'])
                                message = 'Команда отправлена'
                            elif kind == 'run_scene':
                                await engine.run_scene(data['id'])
                                message = 'Команды сценария отправлены'
                                if engine.auto.mode == 'away' and engine.link.fresh() and not engine.link.state['ready']:
                                    message = 'Свет и шторы настроены. Охрана включится после прогрева'
                            elif kind == 'history':
                                self.history_ready.emit(store.history())
                                message = 'История обновлена'
                            elif kind == 'auto_mode':
                                engine.auto.mode_change(data['mode'])
                                message = 'Режим выбран'
                            else:
                                raise ValueError('Неизвестная команда приложения')
                            self.result.emit(message, True)
                        # Ошибка задания: при ошибке порта связь закрывается, окно получает текст ошибки.
                        except (OSError, ValueError, sqlite3.Error) as exc:
                            if isinstance(exc, OSError) or isinstance(exc.__cause__, OSError):
                                engine.link.close()
                            message = str(exc)
                            store.log('Ошибка', message)
                            self.result.emit(message, False)
                    if self.stop.is_set():
                        break
                    try:
                        await engine.link.poll()
                    except (OSError, ValueError) as exc:
                        engine.link.close()
                        engine.link.description = 'Связь потеряна: ' + str(exc)
                        store.log('Ошибка связи', str(exc))
                        self.result.emit(str(exc), False)
                    await engine.auto.tick()
                    snapshot = engine.snapshot()
                    if snapshot != previous:
                        self.snapshot_ready.emit(snapshot)
                        previous = snapshot
                    # Короткая пауза, чтобы цикл не грузил процессор.
                    await asyncio.sleep(0.03)
            except Exception as exc:
                self.result.emit('Не удалось запустить Qt: ' + str(exc), False)
            # При остановке закрываем COM-порт и базу.
            finally:
                if engine:
                    engine.link.close()
                if store:
                    store.close()

    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyle('Fusion')
    family = 'Segoe UI'
    if sys.platform == 'win32':
        font_path = Path(os.environ.get('WINDIR', 'C:/Windows'))/'Fonts'/'segoeui.ttf'
        if font_path.is_file():
            ident = QFontDatabase.addApplicationFont(str(font_path))
            families = QFontDatabase.applicationFontFamilies(ident)
            if families:
                family = families[0]
    app.setFont(QFont(family, 10))
    # Для тестов возвращаем app и класс окна без запуска цикла Qt.
    if testing:
        return app, SmartHomeWindow
    window = SmartHomeWindow();window.show()
    return app.exec()


# Точка запуска: run_gui вызывается, когда все классы уже объявлены.
if __name__ == '__main__':
    try:
        sys.exit(run_gui())
    except ImportError as exc:
        print('Установи зависимости: python -m pip install -r requirements.txt\n', exc)
        sys.exit(1)
