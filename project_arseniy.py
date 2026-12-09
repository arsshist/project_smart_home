import json
import os
import queue
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATABASE = ROOT / 'qt_smart_home.db'
DEVICES = {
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
LIGHTS = tuple(k for k, d in DEVICES.items() if d[2] in ('light', 'night'))
RESIDENTS = {
    'CD 4E 0F 06': 'Папа', 'D7 61 A2 64': 'Мама', 'F7 E3 36 B0': 'Сын',
}
SENSORS = {'kitchen': ('Кухня', 'D6'), 'living': ('Детская', 'A4'), 'bedroom': ('Спальня', 'A5')}


class Automation:
    # self.engine          — общий контроллер Engine; через него вызываются команды Arduino.
    # self.store           — объект работы с базой данных SQLite.
    # self.clock           — функция времени для интервалов, задержек и проверки свежести.
    # self.enabled         — включена ли автоматика: True или False.
    # self.mode            — текущий режим: home, away, sleep или morning.
    # self.people          — последнее учтённое количество людей дома.
    # self.presence_events — список новых событий с количеством людей дома.
    # self.pending         — нужно ли ещё применить выбранный режим к устройствам.
    # self.returning       — связан ли переход домой с возвращением человека по RFID.
    # self.disarm          — нужно ли отправить снятие охраны при применении режима home.
    # self.quiet_since     — отметка clock, от которой отсчитывается тишина во всех комнатах.
    # self.report_at       — отметка clock последнего пригодного отчёта для наблюдения.
    # self.motion_events   — множество комнат с ещё не обработанными событиями движения.
    # self.motion_seen     — словарь последних отметок движения: (clock, дата и время) по комнате.
    # self.off_at          — словарь сроков clock для выключения света по комнатам.
    # self.kitchen_until   — срок clock, до которого должны гореть ночники кухни; None без таймера.
    # self.sleep_since     — календарное время начала сна в секундах timestamp; сохраняется в базе.
    # self.next_tick       — отметка clock, раньше которой не выполнять основную проверку.
    # self.alarm_runs      — множество обработанных будильников: (дата, ID), только до закрытия Qt.
    # self.wake_id         — номер команды WAKE для запуска обычного звукового будильника.
    # self.wake_until      — срок clock ожидаемого окончания обычного звонка для интерфейса.
    # self.error           — текст ошибки автоматики; пустая строка означает отсутствие сообщения.

    NAMES=dict(home='Дома',away='Не дома',sleep='Сон',morning='Утро')
    PEOPLE={'Сын':'living','Мама':'bedroom','Папа':'bedroom'}

    def __init__(self,engine):
        self.engine=engine;self.store=engine.store;self.clock=engine.clock
        row=self.store.db.execute('SELECT * FROM qt_auto WHERE id=1').fetchone()
        self.enabled=bool(row['enabled']);self.mode=row['mode'];self.people=row['people']
        self.presence_events=[];self.pending=True;self.returning=False;self.disarm=True
        self.error='';self.next_tick=0;self.wake_until=0
        self.alarm_runs=set();self.wake_id=time.time_ns()%((2**31)-1)
        saved=self.store.db.execute("SELECT value FROM qt_settings WHERE key='sleep_since'").fetchone()
        self.sleep_since=float(saved['value']) if saved else self.engine.wall_clock().timestamp()
        if self.mode=='sleep' and saved is None:
            with self.store.db:
                self.store.db.execute("INSERT INTO qt_settings VALUES('sleep_since',?)",(str(self.sleep_since),))
        self.reset_observation()

    def observe(self,state):#запоминает движение и время тишины по новым показаниям Arduino.
        now=self.clock()
        if not state['ready']:
            self.quiet_since=None;self.report_at=None;return
        if self.report_at is None or now-self.report_at>=4:
            self.quiet_since=now
        self.report_at=now
        if any(state['motion'].values()):self.quiet_since=now
        for room,active in state['motion'].items():
            if active:self.motion_events.add(room);self.motion_seen[room]=(now,self.engine.wall_clock())

    def tick(self,now=None):#проверяет условия режимов и управляет светом, присутствием и сном.
        now=now or datetime.now().astimezone()
        self.tick_alarms(now)
        if not self.enabled:
            self.presence_events.clear();return
        if not self.engine.link.fresh():
            self.reset_observation();self.error='Ожидание свежих данных Arduino';return
        old_people=self.people
        for count in self.presence_events:
            if self.people>0 and count==0:self.mode_change('away',now)
            elif self.people==0 and count>0:self.mode_change('home',now)
            self.people=count
        self.presence_events.clear()
        count=self.count_people()
        if count!=self.people:
            if count==0:self.mode_change('away',now)
            elif self.people==0:self.mode_change('home',now)
            self.people=count
        if self.people!=old_people:self.save()
        if self.clock()<self.next_tick:return
        self.next_tick=self.clock()+1
        try:
            self.error=''
            if self.pending:
                self.pending=not self.apply_mode(now)
                if self.pending:return
            if self.mode=='away':
                self.apply_mode(now);self.motion_events.clear();return
            if self.mode=='sleep':
                early_motion=0<=now.timestamp()-self.sleep_since<1800 and bool(self.motion_events)
                has_alarm=any(a['enabled'] and str(now.weekday()) in a['days'] for a in self.store.alarms())
                weekend_motion=any(seen.date()==now.date() and 7<=seen.hour<23 and seen<=now
                    and 0<=self.clock()-stamp<4 for stamp,seen in self.motion_seen.values())
                if early_motion or (not has_alarm and 7<=now.hour<23 and (now.weekday()<5 or weekend_motion)):
                    wake_motion=set(self.motion_events)
                    self.mode_change('home',now,returning=False,disarm=False)
                    self.values({k:0 for k in LIGHTS if DEVICES[k][2]=='night'})
                    self.motion_events.update(wake_motion)
                else:
                    self.apply_mode(now);self.motion_events.clear();return
            protected={w['room'] for w in self.work()}
            night=now.hour>=23 or now.hour<7
            motions=set(self.motion_events);self.motion_events.clear()
            for room in motions:
                self.off_at[room]=self.clock()+120
                if room in protected:continue
                keys=[k for k,d in DEVICES.items() if d[1]==SENSORS[room][0] and d[2]==('night' if night else 'light')]
                actions={k:1 for k in keys}
                if night:actions.update(kitchen_night1=1,kitchen_night2=1);self.kitchen_until=self.clock()+120
                self.values(actions)
            for room in protected:self.values({room:1})
            for room,until in list(self.off_at.items()):
                if self.clock()<until or room in protected:continue
                actions={k:0 for k,d in DEVICES.items() if d[1]==SENSORS[room][0] and d[2] in ('light','night')}
                if room=='kitchen' and self.kitchen_until and self.clock()<self.kitchen_until:
                    actions.pop('kitchen_night1',None);actions.pop('kitchen_night2',None)
                self.values(actions);self.off_at.pop(room,None)
            if self.kitchen_until and self.clock()>=self.kitchen_until:
                self.values(dict(kitchen_night1=0,kitchen_night2=0));self.kitchen_until=None
            if night and count>0 and not protected and self.report_at is not None and self.clock()-self.report_at<4 and self.quiet_since is not None and self.clock()-self.quiet_since>=600:
                self.mode_change('sleep',now);self.pending=not self.apply_mode(now)
        except (OSError,ValueError) as exc:
            self.error=str(exc);self.next_tick=self.clock()+5
            if isinstance(exc,OSError):self.engine.link.close();self.reset_observation()
            self.store.log('Ошибка автоматики',self.error)

    def enable(self,value,now=None):#включает или выключает автоматику и выбирает начальный режим.
        self.enabled=bool(value);self.people=self.count_people();self.presence_events.clear();self.reset_observation();self.next_tick=0
        if self.enabled:self.mode_change('home' if self.people else 'away',now,returning=bool(self.people))
        else:
            with self.store.db:self.store.db.execute('DELETE FROM qt_work')
        self.save();self.error=''
        self.store.log('Автоматика','Включена' if self.enabled else 'Выключена')

    def mode_change(self,mode,now=None,returning=True,disarm=True):#проверяет переход, меняет режим и сохраняет время начала сна.
        now=now or datetime.now().astimezone()
        if mode not in self.NAMES:raise ValueError('Неизвестный режим')
        if mode=='sleep' and (not (now.hour>=23 or now.hour<7) or self.count_people()==0 or self.work() or self.mode=='away'):
            raise ValueError('Сон: с 23:00 до 07:00, кто-то дома, выключена «Работа», режим не «Не дома»')
        if mode=='away':
            with self.store.db:self.store.db.execute('DELETE FROM qt_work')
        if mode=='sleep' and self.mode!='sleep':
            self.sleep_since=now.timestamp()
            with self.store.db:
                self.store.db.execute("INSERT OR REPLACE INTO qt_settings VALUES('sleep_since',?)",(str(self.sleep_since),))
        self.mode=mode;self.pending=True;self.returning=returning;self.disarm=disarm
        self.reset_observation();self.next_tick=0;self.save()
        self.store.log('Режим',self.NAMES[mode])

    def set_work(self,person,enabled):#включает или выключает «Работу», удерживающую свет нужной комнаты.
        if person not in self.PEOPLE:raise ValueError('Выбери человека')
        if not self.enabled:raise ValueError('Сначала включи автоматику')
        if enabled and (self.mode=='away' or not self.count_people()):raise ValueError('Для работы нужно быть дома и включить «Дома»')
        room=self.PEOPLE[person]
        with self.store.db:
            if enabled:self.store.db.execute('INSERT OR REPLACE INTO qt_work VALUES(?,?)',(person,room))
            else:self.store.db.execute('DELETE FROM qt_work WHERE person=?',(person,))
        if enabled and self.mode=='sleep':self.mode_change('home',returning=False)
        if not enabled and not any(w['room']==room for w in self.work()) and self.engine.link.fresh():
            self.values({room:0})
        self.next_tick=0;self.store.log('Работа',person+(': включена' if enabled else ': выключена'))

    def apply_mode(self,now):
        if self.mode=='away':
            return self.values(dict(**{k:0 for k in LIGHTS},alarm=1))
        if self.mode=='home':
            actions={'alarm':0} if self.disarm else {}
            if self.returning and (now.hour>=16 or now.hour<7):
                actions['kitchen']=1;self.off_at['kitchen']=self.clock()+120
            return self.values(actions)
        if self.mode=='sleep':
            if self.engine.link.state['motion'].get('kitchen') or 'kitchen' in self.motion_events:
                self.kitchen_until=self.clock()+120
            kitchen_on=self.kitchen_until is not None and self.clock()<self.kitchen_until
            return self.values(dict(living=0,bedroom=0,kitchen=0,child_night=1,night=1,
                                    kitchen_night1=int(kitchen_on),kitchen_night2=int(kitchen_on)))
        if self.mode=='morning':
            result=self.values(dict(living=0,bedroom=0,kitchen=0,child_night=1,night=1,kitchen_night1=1,kitchen_night2=0,curtains=1))
            for room in SENSORS:self.off_at[room]=self.clock()+120
            return result

    def values(self,values):
        state=self.engine.link.state
        for key,value in values.items():
            if not self.engine.link.fresh():raise ConnectionError('Нет свежих данных Arduino')
            state=self.engine.link.state
            if key=='alarm' and value and not state['ready']:
                self.error='Охрана ожидает окончания прогрева датчиков';return False
            current=state['values'][key]
            if key=='curtains':current=int(state['angle']==0) if value else int(state['angle']!=120)
            if current!=value:self.engine.set_device(key,value)
        return True

    def tick_alarms(self,now):
        for alarm in due_now(self.store.alarms(), now, self.alarm_runs):
            status, details = 'started', alarm['name']
            try:
                if not self.engine.link.fresh():
                    status = 'missed'
                else:
                    self.wake_id = self.wake_id % 2147483647 + 1
                    self.engine.link.sound(self.wake_id, alarm['seconds'])
                    self.wake_until = self.clock() + alarm['seconds']
                    if self.enabled and self.mode != 'away':
                        if now.hour < 16:
                            self.mode_change('morning', now, returning=False, disarm=False)
                        elif self.mode == 'sleep':
                            self.mode_change('home', now, returning=False, disarm=False)
                            self.values({k:0 for k in LIGHTS if DEVICES[k][2]=='night'})
            except (OSError,ValueError) as exc:
                status,details='failed',str(exc);self.error=details
                if isinstance(exc,OSError):self.engine.link.close()
            self.store.alarm_results[alarm['id']] = status
            self.store.log('Будильник: ' + status, details)

    def stop_wake(self):
        try:self.engine.link.sound()
        except OSError:
            self.engine.link.close();raise
        self.wake_until=0
        self.store.log('Будильник остановлен','Охрана и тревога не изменялись')

    def reset_observation(self):
        self.quiet_since=None;self.report_at=None;self.motion_events=set();self.motion_seen={};self.off_at={};self.kitchen_until=None

    def count_people(self):return sum(r['present'] for r in self.store.presence())

    def work(self):return [dict(r) for r in self.store.db.execute('SELECT * FROM qt_work ORDER BY person')]

    def save(self):
        with self.store.db:
            self.store.db.execute('UPDATE qt_auto SET enabled=?,mode=?,people=? WHERE id=1',(int(self.enabled),self.mode,self.people))

    def snapshot(self):
        return dict(enabled=self.enabled,mode=self.mode,name=self.NAMES[self.mode],
                    work=self.work(),error=self.error,waking=self.clock()<self.wake_until)


def due_now(rows, now, seen):
    for row in rows:
        key = (now.date(), row['id'])
        if (row['enabled'] and str(now.weekday()) in row['days']
                and row['clock'] == now.strftime('%H:%M') and key not in seen):
            seen.add(key)
            yield row


class Engine:
    # ПЕРЕМЕННЫЕ КЛАССА Engine
    # self — текущий объект этого класса; self.имя — его атрибут.
    # self.store      — объект базы данных: настройки, сценарии, присутствие и история.
    # self.link       — объект SerialLink для общения с Arduino через COM-порт.
    # self.auto       — объект Automation, который выполняет правила режимов.
    # self.clock      — функция измерения времени для интервалов и тайм-аутов.
    # self.wall_clock — функция получения местной даты и времени суток.
    # self.last_scan  — словарь отметок clock последних принятых сканирований UID.
    # self.triggered  — предыдущее состояние охранной тревоги для обнаружения её изменений.
    # self.hobby_runs — множество обработанных увлечений: (дата, ID), только до закрытия Qt.

    def __init__(self, store, factory=None, clock=time.monotonic, sleep=time.sleep, stop=None, wall_clock=None):
        self.store = store
        self.clock = clock
        self.wall_clock=wall_clock or (lambda:datetime.now().astimezone())
        self.last_scan = {}
        self.triggered = False
        self.hobby_runs = set()
        self.link = SerialLink(self.on_line, factory, clock, sleep, stop)
        self.auto = Automation(self)

    def manual_device(self,key,value):
        self.set_device(key,value)
        self.store.log('Команда подтверждена', DEVICES[key][0] + ': ' + str(value))
        if self.auto.enabled:
            if key=='alarm':self.auto.mode_change('away' if value else 'home',returning=False)
            elif self.auto.mode=='sleep' and key in LIGHTS:self.auto.mode_change('home',returning=False)

    def set_device(self, key, value):
        try:
            self.link.set_device(key, value)
        except OSError:
            self.link.close()
            raise

    def run_scene(self, ident):
        scene = next((s for s in self.store.scenes() if s['id'] == ident), None)
        if scene is None:
            raise ValueError('Сценарий не найден')
        return self.run_actions(scene['name'],scene['actions'])

    def run_actions(self,name,actions):
        actions = validate_actions(actions)
        if not self.link.fresh():
            raise ConnectionError('Нет свежих данных Arduino')
        if actions.get('alarm') == 1 and not self.link.state['ready']:
            raise ValueError('Сценарий включает охрану. Сначала дождись прогрева 60 секунд')
        if self.auto.enabled:self.auto.enable(False)
        ordered = ([('alarm', 0)] if actions.get('alarm') == 0 else [])
        ordered += [(k, actions[k]) for k in DEVICES if k in actions and k != 'alarm']
        if actions.get('alarm') == 1:
            ordered.append(('alarm', 1))
        completed = 0
        try:
            for key, value in ordered:
                unchanged = self.link.state['values'].get(key) == value
                if key == 'curtains':
                    unchanged = self.link.state['angle'] == (0 if value else 120)
                if not unchanged:
                    self.set_device(key, value)
                completed += 1
        except (ValueError, OSError) as exc:
            self.store.log('Сценарий прерван', f'{name}: {completed}/{len(ordered)}; {exc}')
            raise ValueError(f'Сценарий выполнен частично: {completed}/{len(ordered)}. {exc}') from exc
        self.store.log('Сценарий выполнен', name)

    def tick_schedules(self, now=None):
        now = now or datetime.now().astimezone()
        for hobby in due_now(self.store.schedules(), now, self.hobby_runs):
            status, details = 'completed', hobby['name']
            try:
                if not self.link.fresh():
                    status = 'missed'
                else:
                    actions = validate_actions(hobby['actions'])
                    if any(DEVICES[k][1] != SENSORS[hobby['room']][0] or k == 'alarm' for k in actions):
                        raise ValueError('Устройства не относятся к комнате увлечения')
                    self.run_actions(hobby['name'], actions)
            except (OSError, ValueError, sqlite3.Error) as exc:
                status, details = 'failed', str(exc)
            self.store.hobby_results[hobby['id']] = status
            self.store.log('Увлечение: ' + status, details)

    def on_line(self, line, state):
        if line == 'READY 1':
            self.triggered = False
            self.auto.reset_observation()
        if state is not None:
            self.auto.observe(state)
            if state['triggered'] != self.triggered:
                self.store.log('Охрана', 'Тревога' if state['triggered'] else 'Тревога снята')
            self.triggered = state['triggered']
        if line.startswith('RFID:'):
            uid = line[5:].strip().upper()
            if uid in RESIDENTS and self.clock() - self.last_scan.get(uid, float('-inf')) >= 2:
                self.last_scan[uid] = self.clock()
                self.store.scan(uid)
                self.auto.presence_events.append(sum(p['present'] for p in self.store.presence()))

    def snapshot(self):
        return dict(connected=self.link.connected(), fresh=self.link.fresh(),
                    state=self.link.state if self.link.fresh() else None,
                    connection=self.link.description, presence=self.store.presence(), scenes=self.store.scenes(), schedules=self.store.schedules(), automation=self.auto.snapshot(), alarms=self.store.alarms())



class SerialLink:
    # ПЕРЕМЕННЫЕ КЛАССА SerialLink
    # self — текущий объект этого класса; self.имя — его атрибут.
    # self.port        — объект COM-порта; None, если соединения нет.
    # self.decoder     — объект LineDecoder, собирающий полные строки из полученных байтов.
    # self.state       — последний разобранный STATE; None, если состояние неизвестно.
    # self.on_line     — сохранённый обработчик сообщений: метод Engine.on_line.
    # self.factory     — способ создания настоящего или тестового последовательного порта.
    # self.stop        — объект threading.Event с сигналом остановки рабочего кода.
    # self.clock       — функция времени для измерения интервалов и тайм-аутов.
    # self.sleep       — функция короткой паузы; не автоматический режим сна дома.
    # self.opened_at   — отметка clock открытия COM-порта.
    # self.received_at — отметка clock получения последнего допустимого STATE.
    # self.last_get    — отметка clock последней отправки запроса GET.
    # self.reports     — счётчик полученных допустимых сообщений STATE.
    # self.epoch       — счётчик смены сеанса при сбросе соединения или запуске Arduino.
    # self.description — текст состояния подключения для отображения в окне.

    def __init__(self, on_line, factory=None, clock=time.monotonic, sleep=time.sleep, stop=None):
        self.on_line = on_line
        self.factory = factory
        self.clock, self.sleep = clock, sleep
        self.stop = stop or threading.Event()
        self.port = None
        self.decoder = LineDecoder()
        self.state = None
        self.received_at = self.opened_at = self.last_get = 0
        self.reports = self.epoch = 0
        self.description = 'Не подключено'

    def open(self, name):
        self.close()
        if not str(name).strip():
            raise ValueError('Выбери COM-порт Arduino')
        factory = self.factory
        if factory is None:
            import serial
            factory = serial.Serial
        try:
            self.port = factory(str(name), 115200, timeout=0.05, write_timeout=0.5)
        except OSError as exc:
            raise ConnectionError(f'Не удалось открыть {name}. Проверь порт и USB; закрой сервер сайта, старый Qt и монитор порта. {exc}') from exc
        self.opened_at = self.clock()
        self.last_get = self.opened_at - 1
        self.description = f'{name}, 115200 — ожидаю STATE от Arduino'

    def connected(self):
        return self.port is not None and self.port.is_open

    def fresh(self):
        return bool(self.connected() and self.state is not None and self.clock() - self.received_at < 4)

    def close(self):
        if self.port is not None:
            try:
                self.port.close()
            except OSError:
                pass
        self.port = None
        self.state = None
        self.decoder = LineDecoder()
        self.epoch += 1
        self.description = 'Не подключено'

    def poll(self):
        if not self.connected():
            return
        self.read()
        if self.clock() - self.opened_at >= 2 and self.clock() - self.last_get >= 1:
            self.write('GET')
            self.last_get = self.clock()
            self.read()
        if self.clock() - (self.received_at if self.state is not None else self.opened_at) >= 5:
            raise ConnectionError('Arduino не присылает свежий STATE. Проверь порт и общую прошивку')

    def set_device(self, key, value):
        if key not in DEVICES or type(value) is not int or value not in (0, 1):
            raise ValueError('Неизвестное устройство или состояние')
        self.read()
        if not self.fresh():
            raise ConnectionError('Нет свежих показаний Arduino. Подключись и дождись STATE')
        if key == 'alarm' and value and not self.state['ready']:
            raise ValueError('Дождись прогрева датчиков: 60 секунд после запуска Arduino')
        command = DEVICES[key][3] + (('_OPEN' if value else '_CLOSE') if key == 'curtains' else ('_ON' if value else '_OFF'))
        epoch = self.epoch
        confirmed = False
        for attempt in range(2):
            self.write(command)
            deadline = self.clock() + 1.2
            while self.clock() < deadline and not self.stop.is_set():
                lines = self.read()
                if self.epoch != epoch:
                    raise ConnectionError('Arduino перезапустилась во время команды')
                if any(line.startswith('ERR') for line in lines):
                    detail = next(line for line in lines if line.startswith('ERR'))
                    raise ValueError('Arduino отклонила команду: ' + detail)
                if 'ACK ' + command in lines:
                    confirmed = True
                    break
                self.sleep(0.01)
            if confirmed or self.stop.is_set():
                break
        if not confirmed:
            raise ConnectionError('Нет ACK от Arduino. Выполнение не подтверждено')
        before = self.reports
        self.write('GET')
        self.last_get = self.clock()
        deadline = self.clock() + 1.2
        while self.clock() < deadline and not self.stop.is_set():
            self.read()
            if self.epoch != epoch:
                raise ConnectionError('Arduino перезапустилась после команды')
            if self.reports > before and self.state is not None:
                matches = self.state['values'].get(key) == value
                if key == 'curtains':
                    matches = self.state['angle'] == (0 if value else 120)
                if not matches:
                    raise ConnectionError('ACK получен, но STATE не подтвердил требуемое состояние')
                return
            self.sleep(0.01)
        raise ConnectionError('ACK получен, но свежий STATE не получен. Проверь связь')

    def sound(self,ident=None,seconds=15):
        if not self.fresh():raise ConnectionError('Нет свежих данных Arduino')
        if ident is not None and (not 1<=ident<=2147483647 or not 1<=seconds<=60):raise ValueError('Неверные параметры будильника')
        command=f'WAKE {ident} {seconds}' if ident is not None else 'WAKE_STOP'
        ack=f'ACK WAKE {ident}' if ident is not None else 'ACK WAKE_STOP'
        self.read();epoch=self.epoch
        if not self.fresh():raise ConnectionError('Нет свежих данных Arduino')
        for attempt in range(2):
            self.write(command);deadline=self.clock()+1.2
            while self.clock()<deadline and not self.stop.is_set():
                lines=self.read()
                if self.epoch!=epoch:raise ConnectionError('Arduino перезапустилась во время будильника')
                if any(line.startswith('ERR') for line in lines):raise ValueError('Arduino отклонила будильник')
                if ack in lines:return
                self.sleep(.01)
        raise ConnectionError('Будильник не подтверждён Arduino')

    def write(self, text):
        if not self.connected():
            raise ConnectionError('Arduino не подключена')
        data = (text + '\n').encode('ascii')
        if self.port.write(data) != len(data):
            raise ConnectionError('Команда записана в COM-порт не полностью')

    def read(self):
        if not self.connected():
            return []
        data = self.port.read(min(max(self.port.in_waiting, 1), 4096))
        lines = self.decoder.feed(data)
        for line in lines:
            state = parse_state(line)
            if state is not None:
                self.state = state
                self.received_at = self.clock()
                self.reports += 1
            elif line == 'READY 1':
                self.state = None
                self.epoch += 1
            self.on_line(line, state)
        return lines



class LineDecoder:
    # ПЕРЕМЕННЫЕ КЛАССА LineDecoder
    # self — текущий объект этого класса; self.имя — его атрибут.
    # self.pending — изменяемый буфер байтов незаконченной строки, тип bytearray.
    # self.discard — нужно ли пропускать остаток слишком длинной строки до newline.
    # pending здесь — буфер; в Automation.pending — логический флаг режима.

    def __init__(self):
        self.pending = bytearray()
        self.discard = False

    def feed(self, data):
        lines = []
        for byte in data:
            if byte == 10:
                if not self.discard:
                    lines.append(self.pending.decode('ascii', errors='replace').strip())
                self.pending.clear()
                self.discard = False
            elif not self.discard:
                if len(self.pending) < 512:
                    self.pending.append(byte)
                else:
                    self.pending.clear()
                    self.discard = True
        return lines


def parse_state(line):
    parts = line.split()
    if len(parts) != 14 or parts[0] != 'STATE':
        return None
    if any(not re.fullmatch(r'[0-9]{1,5}', p) for p in parts[1:]):
        return None
    a = list(map(int, parts[1:]))
    if a[0] > 65535 or a[1] > 7 or a[2] > 120 or any(v not in (0, 1) for v in a[3:]):
        return None
    values = dict(
        living=a[1] & 1,
        bedroom=(a[1] >> 1) & 1,
        kitchen=(a[1] >> 2) & 1,
        curtains=int(a[2] == 0),
        alarm=a[3],
        night=a[7],
        child_night=a[8],
        kitchen_night1=a[9],
        kitchen_night2=a[10]
    )
    motion = dict(
        kitchen=bool(a[4]),
        living=bool(a[11]),
        bedroom=bool(a[12])
    )
    return dict(seq=a[0], values=values, angle=a[2], ready=bool(a[6]),
                triggered=bool(a[5]), motion=motion, fields=14)
