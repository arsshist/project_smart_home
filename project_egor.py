"""Часть Егора проекта «Умный дом».

Здесь собрано:
1. Общие настройки: DEVICES, LIGHTS, RESIDENTS, SENSORS и device_matches.
   Они есть и в файле Арсения, потому что нужны обеим частям.
2. Вторая половина класса Automation: от _should_wake до snapshot.
   Первая половина (__init__, observe, tick, _update_presence) лежит в файле Арсения.
3. Store: база данных SQLite.
4. run_gui: окно SmartHomeWindow и рабочий поток Worker.
5. Точка запуска.

Этот файл отдельно не запускается: класс Automation здесь неполный,
а Engine, SerialLink, LineDecoder и parse_pir находятся в файле Арсения.
Рабочая программа — общий файл, где обе части соединены.
"""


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


# Общие настройки.
ROOT = Path(__file__).resolve().parent
DATABASE = ROOT / 'qt_smart_home.db'
# Кортеж устройства: название, комната, тип, начало команды Arduino, пин.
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
# Ключи всех светильников: основной свет и ночники, без штор и охраны.
LIGHTS = tuple(k for k, d in DEVICES.items() if d[2] in ('light', 'night'))
# RFID-брелоки жильцов: номер карты -> имя.
RESIDENTS = {
    'CD 4E 0F 06': 'Папа', 'D7 61 A2 64': 'Мама', 'F7 E3 36 B0': 'Сын',
}
# Датчики движения: комната -> (название, пин).
SENSORS = {'kitchen': ('Кухня', 'D6'), 'living': ('Детская', 'A4'), 'bedroom': ('Спальня', 'A5')}

# Проверяет, находится ли устройство уже в нужном состоянии. У штор сравнивается угол.
def device_matches(state, key, value):
    if key == 'curtains':
        target_angle = 0 if value else 120
        return state['angle'] == target_angle
    return state['values'].get(key) == value


class Automation:
    # Продолжение класса Automation. Начало класса находится в файле Арсения.
    # В общем файле обе половины объединены в один класс.

    # Пора ли закончить режим «Сон»: движение в первые 30 минут сна
    # или дневное время (в будни само, в выходные только при свежем движении).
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

    # Свет по движению: включает свет в комнате с движением и выключает его через 120 секунд.
    async def _update_lights(self, night):
        # Забираем комнаты с новым движением и очищаем список, чтобы не обработать их повторно.
        motions = set(self.motion_events)
        self.motion_events.clear()

        # Ночью (night=True) включаются ночники, днём основной свет.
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

        # Выключаем свет в комнатах, где истёк срок.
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

    # Меняет режим. pending=True означает, что режим ещё нужно применить к устройствам.
    def mode_change(self,mode,now=None,returning=True,disarm=True):
        now=now or datetime.now().astimezone()
        if mode not in self.NAMES:raise ValueError('Неизвестный режим')
        # Сон разрешён только с 23:00 до 07:00, когда кто-то дома и дом не в режиме «Не дома».
        if mode == 'sleep' and (
            7 <= now.hour < 23 or self.count_people() == 0 or self.mode == 'away'
        ):
            raise ValueError('Сон доступен с 23:00 до 07:00, когда кто-то дома')
        # Запоминаем начало сна и сохраняем его в базе, чтобы оно пережило перезапуск.
        if mode=='sleep' and self.mode!='sleep':
            self.sleep_since=now.timestamp()
            with self.store.db:
                self.store.db.execute("INSERT OR REPLACE INTO qt_settings VALUES('sleep_since',?)",(str(self.sleep_since),))
        self.mode=mode;self.pending=True;self.returning=returning;self.disarm=disarm
        self.manual_lights.clear()
        self.reset_observation();self.next_tick=0;self.save()
        self.store.log('Режим',self.NAMES[mode])

    # Выставляет устройства в соответствии с текущим режимом.
    async def apply_mode(self,now):
        # «Не дома»: весь свет выключен, охрана включена.
        if self.mode=='away':
            return await self.values(dict(**{k:0 for k in LIGHTS},alarm=1))
        # «Дома»: охрана снимается, если разрешено; при возвращении вечером свет кухни на 2 минуты.
        if self.mode=='home':
            actions={'alarm':0} if self.disarm else {}
            if self.returning and (now.hour>=16 or now.hour<7):
                actions['kitchen']=1;self.off_at['kitchen']=self.clock()+120
            return await self.values(actions)
        # «Сон»: основной свет выключен, ночники детской и спальни горят, ночники кухни по движению.
        if self.mode=='sleep':
            if self.engine.link.state['motion'].get('kitchen') or 'kitchen' in self.motion_events:
                self.kitchen_until=self.clock()+120
            kitchen_on=self.kitchen_until is not None and self.clock()<self.kitchen_until
            return await self.values(dict(living=0,bedroom=0,kitchen=0,child_night=1,night=1,
                                    kitchen_night1=int(kitchen_on),kitchen_night2=int(kitchen_on)))
        # «Утро»: весь свет и ночники выключены, шторы открыты.
        if self.mode=='morning':
           return await self.values(dict(**dict.fromkeys(LIGHTS, 0), curtains=1))

    # Отправляет команды из словаря. Пропускает свет, включённый вручную, и устройства, уже находящиеся в нужном состоянии.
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

    # Сколько жильцов сейчас дома.
    def count_people(self):
        return sum(r['present'] for r in self.store.presence())

    # Сохраняет режим и число людей в базе, чтобы они восстановились после перезапуска.
    def save(self):
        with self.store.db:
            self.store.db.execute(
                'UPDATE qt_auto SET enabled=1, mode=?, people=? WHERE id=1',
                (self.mode, self.people),
            )

    # Данные автоматики для окна.
    def snapshot(self):
        return dict(enabled=True, mode=self.mode, name=self.NAMES[self.mode], error=self.error)


# Хранилище: база данных SQLite.
# Текущее время UTC строкой для записей в базе.
def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

# Проверяет действия сценария: словарь не пустой, устройства известны, значения только 0 или 1.
def validate_actions(actions):
    if not isinstance(actions, dict) or not actions:
        raise ValueError('Выбери хотя бы одно действие сценария')
    if any(k not in DEVICES or type(v) is not int or v not in (0, 1) for k, v in actions.items()):
        raise ValueError('Сценарий содержит неизвестное устройство или состояние')
    return dict(actions)

class Store:
    """Used only from the serial worker; no shared SQLite connection with the GUI."""
    def __init__(self, path=DATABASE):
        self.path = Path(path).resolve()
        self.db = sqlite3.connect(self.path, timeout=5)
        # Чтобы обращаться к полям строки по имени: row['name'].
        self.db.row_factory = sqlite3.Row
        # Создаём таблицы, если их ещё нет, и одну строку настроек автоматики.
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
        with self.db:
            for uid, name in RESIDENTS.items():
                self.db.execute('INSERT OR IGNORE INTO qt_presence(uid,name) VALUES(?,?)', (uid, name))
            # seeded — отметка, что стандартные сценарии уже добавлены. Добавляем их только один раз.
            if not self.db.execute("SELECT 1 FROM qt_settings WHERE key='seeded'").fetchone():
                defaults = [
                    ('Дома', dict(**{k: int(DEVICES[k][2] == 'light') for k in LIGHTS}, curtains=1, alarm=0)),
                    ('Ночь', dict(**{k: int(DEVICES[k][2] == 'night') for k in LIGHTS}, curtains=0, alarm=0)),
                    ('Не дома', dict(**{k: 0 for k in LIGHTS}, alarm=1)),
                    ('Утро', dict(living=0, bedroom=0, kitchen=0, child_night=1, night=1,
                                  kitchen_night1=1, kitchen_night2=0, curtains=1, alarm=0)),
                ]
                for name, actions in defaults:
                    self.db.execute('INSERT OR IGNORE INTO qt_scenes(name,actions) VALUES(?,?)', (name, json.dumps(actions)))
                self.db.execute("INSERT INTO qt_settings VALUES('seeded','1')")

    def close(self):
        self.db.close()

    # Записывает событие в журнал и хранит не больше 10000 последних записей.
    def log(self, action, details=''):
        with self.db:
            self.db.execute('INSERT INTO qt_events(at,action,details) VALUES(?,?,?)', (utcnow(), action, str(details)))
            self.db.execute('DELETE FROM qt_events WHERE id <= (SELECT MAX(id)-10000 FROM qt_events)')

    def history(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM qt_events ORDER BY id DESC LIMIT 500')]

    # Действия сценария хранятся в базе как JSON-строка, json.loads превращает её обратно в словарь.
    def scenes(self):
        return [dict(id=r['id'], name=r['name'], actions=json.loads(r['actions']))
                for r in self.db.execute('SELECT * FROM qt_scenes ORDER BY id')]

    def presence(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM qt_presence ORDER BY rowid')]

    # RFID: переключает жильца «дома»/«не дома» и пишет это в журнал. with self.db — одна транзакция.
    def scan(self, uid):
        if uid not in RESIDENTS:
            return
        with self.db:
            # 1-present переворачивает значение: 1 -> 0, 0 -> 1.
            self.db.execute('UPDATE qt_presence SET present=1-present,updated_at=? WHERE uid=?', (utcnow(), uid))
            row = self.db.execute('SELECT * FROM qt_presence WHERE uid=?', (uid,)).fetchone()
            self.db.execute('INSERT INTO qt_events(at,action,details) VALUES(?,?,?)',
                            (utcnow(), 'RFID', row['name'] + ': ' + ('дома' if row['present'] else 'не дома')))
            self.db.execute('DELETE FROM qt_events WHERE id <= (SELECT MAX(id)-10000 FROM qt_events)')


# Интерфейс и рабочий поток.
def run_gui(testing=False):
    from PySide6.QtCore import QThread, Signal, Qt, QTimer
    from PySide6.QtGui import QFont, QFontDatabase
    from PySide6.QtWidgets import (
        QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
        QComboBox, QTabWidget, QGroupBox, QScrollArea, QTableWidget,
        QTableWidgetItem, QHeaderView,
    )
    from serial.tools import list_ports

    class SmartHomeWindow(QWidget):
        def __init__(self, path=DATABASE, factory=None):
            super().__init__()
            self.setWindowTitle('Умный дом — самостоятельный Qt');self.resize(850,850)
            # busy — выполняется задание, кнопки на это время заблокированы.
            self.busy = False
            self.closing = False
            self.data = dict(connected=False, fresh=False, state=None, scenes=[], presence=[], connection='Не подключено')
            self.buttons = {}
            self.value_labels = {}
            self.scene_rows = []
            self.scene_signature = None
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
                        # k=key, v=value запоминают устройство и значение именно этой кнопки.
                        button.clicked.connect(lambda checked=False, k=key, v=value: self.submit('device', key=k, value=v))
                        row.addWidget(button);self.buttons[key].append((button, value))
                    group_layout.addLayout(row)
                layout.addWidget(group)
            layout.addStretch();scroll.setWidget(control);self.tabs.addTab(scroll, 'Управление')
            scenes_page = QWidget();scenes_layout = QVBoxLayout(scenes_page)
            self.scene_table = QTableWidget(0,2);self.scene_table.setHorizontalHeaderLabels(['Название', 'Действия'])
            self.scene_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            self.scene_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
            self.scene_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            self.scene_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
            self.scene_table.setColumnWidth(0, 180)
            self.scene_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
            scenes_layout.addWidget(self.scene_table)
            self.run_scene_button = QPushButton('Выполнить')
            self.run_scene_button.clicked.connect(self.run_selected)
            scenes_layout.addWidget(self.run_scene_button)
            self.tabs.addTab(scenes_page, 'Сценарии')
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
                '<b>Не дома</b> — свет выключается, охрана включается после прогрева датчиков.<br><br>'
                '<b>Сон</b> — с 23:00 до 07:00 включается после 10 минут без движения, если кто-то дома. '
                'Основной свет выключен, ночники детской и спальни горят. Ночники кухни включаются по движению.<br><br>'
                '<b>Утро</b> — включается кнопкой или при выходе из сна. Открывает шторы, выключает основной свет '
                'и выключает ночники детской, спальни и ночники кухни.<br>'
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
            self.scenario_help = QLabel('Чтобы добавить другой сценарий, свяжитесь с администратором.')
            self.scenario_help.setWordWrap(True)
            auto_layout.addWidget(self.scenario_help)
            self.tabs.addTab(auto_page, 'Автоматизация')

            self.connection_label = QLabel('Не подключено')
            self.connection_label.setWordWrap(True)
            root.addWidget(self.connection_label)
            self.message = QLabel()
            self.message.setWordWrap(True)
            self.message.setTextFormat(Qt.TextFormat.PlainText)
            root.addWidget(self.message)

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

        # Окно отправляет задание рабочему потоку, если сейчас ничего не выполняется.
        def submit(self, kind, **data):
            if self.busy or self.closing or not self.worker.isRunning():
                return
            self.busy = True;self.message.setText('Выполняется…');self.refresh_enabled()
            self.worker.submit(kind, **data)

        def finished_job(self, message, ok):
            self.busy = False;self.message.setText(message)
            self.message.setStyleSheet('color:#246340' if ok else 'color:#a53636')
            self.refresh_enabled()

        # Обновляет окно по снимку состояния, присланному рабочим потоком.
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
            signature = json.dumps(data['scenes'], ensure_ascii=False, sort_keys=True)
            if signature != self.scene_signature:
                selected = self.selected_scene()
                selected_id = selected['id'] if selected else None
                self.scene_rows = data['scenes'];self.scene_signature = signature
                self.scene_table.setRowCount(len(self.scene_rows))
                for row, scene in enumerate(self.scene_rows):
                    description = '; '.join(DEVICES[k][0] + ': ' + (('открыть' if scene['actions'][k] else 'закрыть') if k == 'curtains' else ('вкл' if scene['actions'][k] else 'выкл')) for k in DEVICES if k in scene['actions'])
                    self.scene_table.setItem(row,0,QTableWidgetItem(scene['name']))
                    self.scene_table.setItem(row,1,QTableWidgetItem(description))
                    if scene['id'] == selected_id:
                        self.scene_table.selectRow(row)
                if self.scene_table.currentRow() < 0 and self.scene_rows:
                    self.scene_table.selectRow(0)
                self.scene_table.resizeRowsToContents()
            error = data.get('automation', {}).get('error', '')
            self.auto_error.setText(error)
            self.auto_error.setVisible(bool(error))
            self.refresh_enabled();self.refresh_alarm()

        # Включает и выключает кнопки в зависимости от связи, свежести данных и занятости.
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
            self.run_scene_button.setEnabled(fresh and bool(self.scene_rows))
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

        def selected_scene(self):
            row = self.scene_table.currentRow()
            return self.scene_rows[row] if 0 <= row < len(self.scene_rows) else None

        def run_selected(self):
            scene = self.selected_scene()
            if scene:
                self.submit('run_scene', id=scene['id'])

        def render_history(self, rows):
            self.history_table.setRowCount(len(rows))
            for row, record in enumerate(rows):
                stamp = datetime.fromisoformat(record['at']).astimezone().strftime('%d.%m.%Y %H:%M:%S')
                for column, value in enumerate((record['id'], stamp, record['action'], record['details'])):
                    self.history_table.setItem(row,column,QTableWidgetItem(str(value)))

        def worker_finished(self):
            # busy — выполняется задание, кнопки на это время заблокированы.
            self.busy = False
            data = dict(self.data, connected=False, fresh=False, state=None,
                        connection='Обмен с Arduino остановлен')
            self.render(data)
            if self.closing:
                self.close()

        # При закрытии окна просим поток остановиться и ждём, пока он закончит.
        def closeEvent(self, event):
            if self.worker.isRunning():
                self.closing = True;self.flash.stop();self.worker.stop.set();self.refresh_enabled()
                self.message.setText('Закрываю COM-порт…');event.ignore()
            else:
                event.accept()

    class Worker(QThread):
        # Сигналы передают данные из рабочего потока в окно. Напрямую поток окно не трогает.
        snapshot_ready = Signal(dict)
        history_ready = Signal(list)
        result = Signal(str, bool)

        def __init__(self, path=DATABASE, factory=None):
            super().__init__()
            # Очередь заданий от окна.
            self.jobs = queue.Queue()
            # Флажок остановки: поднимается при закрытии окна.
            self.stop = threading.Event()
            self.path, self.factory = path, factory

        # Кладёт задание (вид, данные) в очередь.
        def submit(self, kind, **data):
            self.jobs.put((kind, data))

        # Qt вызывает run при старте потока. asyncio.run запускает асинхронный цикл.
        def run(self):
            asyncio.run(self._run_async())

        async def _run_async(self):
            store = None
            engine = None
            try:
                store = Store(self.path)
                engine = Engine(store, factory=self.factory)
                previous = None
                # Цикл работает, пока окно не попросит остановиться.
                while not self.stop.is_set():
                    try:
                        # Берём задание без ожидания. Если очередь пуста, будет queue.Empty.
                        kind, data = self.jobs.get_nowait()
                    except queue.Empty:
                        kind, data = None, {}
                    if kind:
                        try:
                            message = 'Готово'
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
                            elif kind == 'history':
                                self.history_ready.emit(store.history())
                                message = 'История обновлена'
                            elif kind == 'auto_mode':
                                engine.auto.mode_change(data['mode'])
                                message = 'Режим выбран'
                            else:
                                raise ValueError('Неизвестная команда приложения')
                            self.result.emit(message, True)
                        except (OSError, ValueError, sqlite3.Error) as exc:
                            if isinstance(exc, OSError) or isinstance(exc.__cause__, OSError):
                                engine.link.close()
                            message = str(exc)
                            store.log('Ошибка', message)
                            self.result.emit(message, False)
                    # Если окно закрывают, выходим сразу.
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
                    # Отправляем окну новые данные, только если они изменились.
                    snapshot = engine.snapshot()
                    if snapshot != previous:
                        self.snapshot_ready.emit(snapshot)
                        previous = snapshot
                    # Короткая пауза, чтобы цикл не нагружал процессор.
                    await asyncio.sleep(0.03)
            except Exception as exc:
                self.result.emit('Не удалось запустить Qt: ' + str(exc), False)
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

    if testing:
        return app, SmartHomeWindow
    window = SmartHomeWindow();window.show()
    return app.exec()


# Точка запуска.
# Выполняется только при запуске этого файла, а не при импорте.
if __name__ == '__main__':
    try:
        sys.exit(run_gui())
    except ImportError as exc:
        print('Установи зависимости: python -m pip install -r requirements.txt\n', exc)
        sys.exit(1)
