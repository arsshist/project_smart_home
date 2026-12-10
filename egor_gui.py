# run_gui и окно SmartHomeWindow, точка запуска.
# Класс Worker лежит в egor_worker.py и вставляется внутрь run_gui перед строкой app = QApplication...

# Создаёт окно и запускает Qt. Импорты Qt внутри функции, чтобы тесты шли без Qt.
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

