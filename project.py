
import sys
from PySide6.QtCore import QTimer
import serial
import time
import sqlite3
from datetime import datetime
import asyncio
from contextlib import closing
from PySide6 import QtAsyncio



from PySide6.QtWidgets import (
    QApplication,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QLabel,
    QGroupBox,
    QDialog,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QMessageBox,
)


class Database:
    def __init__(self):
        self.connection = sqlite3.connect("smart_home.db")
        self.cursor = self.connection.cursor()

        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date_time TEXT,
                device TEXT,
                action TEXT
            )
        """)

        self.connection.commit()

    def add_event(self, device, action):
        date_time = datetime.now().strftime(
            "%Y-%m-%d %H:%M:%S"
        )

        self.cursor.execute("""
            INSERT INTO events (date_time, device, action)
            VALUES (?, ?, ?)
        """, (date_time, device, action))

        self.connection.commit()

    def get_events(self):
        with closing(sqlite3.connect("smart_home.db")) as connection:
            return connection.execute(
                "SELECT * FROM events ORDER BY id DESC"
            ).fetchall()


# Класс для хранения состояния умного дома
class SmartHome:
    def __init__(self):
        self.living_room_light = False
        self.bedroom_light = False
        self.kitchen_light = False

        self.night_light = False

        self.curtains_open = False
        self.alarm_enabled = False

    # Переключение освещения
    def toggle_light(self, room):
        if room == "living":
            self.living_room_light = not self.living_room_light

        elif room == "bedroom":
            self.bedroom_light = not self.bedroom_light

        elif room == "kitchen":
            self.kitchen_light = not self.kitchen_light

    # Переключение ночника
    def toggle_night_light(self):
        self.night_light = not self.night_light

    # Открытие и закрытие штор
    def toggle_curtains(self):
        self.curtains_open = not self.curtains_open

    # Включение и выключение сигнализации
    def toggle_alarm(self):
        self.alarm_enabled = not self.alarm_enabled

    # Сценарии умного дома
    def set_mode(self, mode):
        if mode == "home":
            # Дома
            self.living_room_light = True
            self.bedroom_light = True
            self.kitchen_light = True
            self.night_light = False
            self.curtains_open = True
            self.alarm_enabled = False

        elif mode == "night":
            # Ночь
            self.living_room_light = False
            self.bedroom_light = False
            self.kitchen_light = False
            self.night_light = True
            self.curtains_open = False
            self.alarm_enabled = True

        elif mode == "away":
            # Никого нет
            self.living_room_light = False
            self.bedroom_light = False
            self.kitchen_light = False
            self.night_light = False
            self.curtains_open = False
            self.alarm_enabled = True

        elif mode == "morning":
            # Утро
            self.living_room_light = False
            self.bedroom_light = False
            self.kitchen_light = True
            self.night_light = False
            self.curtains_open = True
            self.alarm_enabled = False


# Класс графического интерфейса
class SmartHomeWindow(QWidget):
    def __init__(self):
        super().__init__()
        try:
            self.arduino = serial.Serial("COM3", 9600, timeout=1)
            time.sleep(2)
            print("Arduino подключена!")
        except serial.SerialException as error:
            self.arduino = None
            print("Ошибка подключения Arduino:", error)

        # Создание объекта умного дома
        self.home = SmartHome()
        self.db = Database()
        self.serial_buffer = ""
        
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_arduino)
        self.timer.start(200)

        # Настройки окна
        self.setWindowTitle("Умный дом")
        self.resize(500, 550)

        # Создание и обновление интерфейса
        self.create_interface()
        self.update_interface()

    # Создание графического интерфейса
    def create_interface(self):
        layout = QVBoxLayout()

        # Заголовок
        title = QLabel("Управление умным домом")
        layout.addWidget(title)

        # Группа освещения
        lights_group = QGroupBox("Освещение")
        lights_layout = QVBoxLayout()

        # Создание кнопок освещения
        self.living_button = QPushButton()
        self.bedroom_button = QPushButton()
        self.kitchen_button = QPushButton()
        self.night_light_button = QPushButton()

        # Подключение кнопок к методам
        self.living_button.clicked.connect(
            lambda: self.change_light("living")
        )

        self.bedroom_button.clicked.connect(
            lambda: self.change_light("bedroom")
        )

        self.kitchen_button.clicked.connect(
            lambda: self.change_light("kitchen")
        )

        self.night_light_button.clicked.connect(
            self.change_night_light
        )

        # Добавление кнопок в группу
        lights_layout.addWidget(self.living_button)
        lights_layout.addWidget(self.bedroom_button)
        lights_layout.addWidget(self.kitchen_button)
        lights_layout.addWidget(self.night_light_button)

        lights_group.setLayout(lights_layout)
        layout.addWidget(lights_group)

        # Кнопка управления шторами
        self.curtains_button = QPushButton()

        self.curtains_button.clicked.connect(
            self.change_curtains
        )

        layout.addWidget(self.curtains_button)

        # Кнопка управления сигнализацией
        self.alarm_button = QPushButton()

        self.alarm_button.clicked.connect(
            self.change_alarm
        )

        layout.addWidget(self.alarm_button)

        # Группа сценариев
        modes_group = QGroupBox("Сценарии")
        modes_layout = QHBoxLayout()

        # Создание кнопок сценариев
        for name, mode in [
            ("Дома", "home"),
            ("Ночь", "night"),
            ("Никого нет", "away"),
            ("Утро", "morning"),
        ]:
            button = QPushButton(name)

            button.clicked.connect(
                lambda checked=False, m=mode: self.change_mode(m)
            )

            modes_layout.addWidget(button)

        modes_group.setLayout(modes_layout)
        layout.addWidget(modes_group)

        
        # Кнопка просмотра базы данных
        self.history_button = QPushButton(
            "История событий"
        )

        self.history_button.clicked.connect(self.start_history)

        layout.addWidget(self.history_button)

        # Установка основного расположения элементов
        self.setLayout(layout)

    # Обработка нажатия кнопок освещения
    
    def check_arduino(self):
        if self.arduino is None:
            return

        if self.arduino.in_waiting > 0:
            data = self.arduino.read(
                self.arduino.in_waiting
            ).decode("utf-8", errors="ignore")

            self.serial_buffer += data

            while "\n" in self.serial_buffer:
                message, self.serial_buffer = (
                    self.serial_buffer.split("\n", 1)
                )

                message = message.strip()

                if message == "MOTION_DETECTED":
                    self.db.add_event(
                        "Датчик движения",
                        "Обнаружено движение"
                    )

                    print("Сработала сигнализация!")


    def change_light(self, room):
        self.home.toggle_light(room)

        if room == "living":
            name = "Гостиная"
            state = self.home.living_room_light

            if self.arduino is not None:
                if state:
                    self.arduino.write(b"LIVING_ON\n")
                else:
                    self.arduino.write(b"LIVING_OFF\n")

        elif room == "bedroom":
            name = "Спальня"
            state = self.home.bedroom_light

            if self.arduino is not None:
                if state:
                    self.arduino.write(b"BEDROOM_ON\n")
                else:
                    self.arduino.write(b"BEDROOM_OFF\n")

        elif room == "kitchen":
            name = "Кухня"
            state = self.home.kitchen_light

            if self.arduino is not None:
                if state:
                    self.arduino.write(b"KITCHEN_ON\n")
                else:
                    self.arduino.write(b"KITCHEN_OFF\n")

        else:
            return

        if state:
            self.db.add_event(name, "Свет включён")
        else:
            self.db.add_event(name, "Свет выключен")

        self.update_interface()


    # Обработка нажатия кнопки ночника
    
    def change_night_light(self):
        self.home.toggle_night_light()

        if self.arduino is not None:
            if self.home.night_light:
                self.arduino.write(b"NIGHT_ON\n")
            else:
                self.arduino.write(b"NIGHT_OFF\n")

        if self.home.night_light:
            self.db.add_event(
                "Ночник", "Включён"
            )
        else:
            self.db.add_event(
                "Ночник", "Выключен"
            )

        self.update_interface()


    # Обработка нажатия кнопки штор
    
    def change_curtains(self):
        self.home.toggle_curtains()

        if self.arduino is not None:
            if self.home.curtains_open:
                self.arduino.write(b"CURTAINS_OPEN\n")
            else:
                self.arduino.write(b"CURTAINS_CLOSE\n")

        if self.home.curtains_open:
            self.db.add_event(
                "Шторы", "Открыты"
            )
        else:
            self.db.add_event(
                "Шторы", "Закрыты"
            )

        self.update_interface()


    # Обработка нажатия кнопки сигнализации
    
    def change_alarm(self):
        self.home.toggle_alarm()

        if self.arduino is not None:
            if self.home.alarm_enabled:
                self.arduino.write(b"ALARM_ON\n")
            else:
                self.arduino.write(b"ALARM_OFF\n")

        if self.home.alarm_enabled:
            self.db.add_event(
                "Сигнализация", "Включена"
            )
        else:
            self.db.add_event(
                "Сигнализация", "Выключена"
            )

        self.update_interface()

    
    def get_home_state(self):
        return {
            "Гостиная": self.home.living_room_light,
            "Спальня": self.home.bedroom_light,
            "Кухня": self.home.kitchen_light,
            "Ночник": self.home.night_light,
            "Шторы": self.home.curtains_open,
            "Сигнализация": self.home.alarm_enabled,
        }

    
    def save_state_changes(self, old_state):
        new_state = self.get_home_state()

        for device, new_value in new_state.items():
            old_value = old_state[device]

            if old_value == new_value:
                continue

            if device == "Шторы":
                action = (
                    "Открыты" if new_value
                    else "Закрыты"
                )

            elif device == "Сигнализация":
                action = (
                    "Включена" if new_value
                    else "Выключена"
                )

            elif device == "Ночник":
                action = (
                    "Включён" if new_value
                    else "Выключен"
                )

            else:
                action = (
                    "Свет включён" if new_value
                    else "Свет выключен"
                )

            self.db.add_event(device, action)

    # Обработка выбора сценария
    
    def change_mode(self, mode):
        # Запоминаем состояние до переключения
        old_state = self.get_home_state()

        # Устанавливаем сценарий
        self.home.set_mode(mode)

        # Названия сценариев
        mode_names = {
            "home": "Дома",
            "night": "Ночь",
            "away": "Никого нет",
            "morning": "Утро",
        }

        # Записываем выбранный сценарий
        self.db.add_event(
            "Сценарий",
            mode_names[mode]
        )

        # Записываем изменения всех устройств
        self.save_state_changes(old_state)

        # Отправляем команды Arduino
        if self.arduino is not None:

            if self.home.living_room_light:
                self.arduino.write(b"LIVING_ON\n")
            else:
                self.arduino.write(b"LIVING_OFF\n")

            if self.home.bedroom_light:
                self.arduino.write(b"BEDROOM_ON\n")
            else:
                self.arduino.write(b"BEDROOM_OFF\n")

            if self.home.kitchen_light:
                self.arduino.write(b"KITCHEN_ON\n")
            else:
                self.arduino.write(b"KITCHEN_OFF\n")

            if self.home.night_light:
                self.arduino.write(b"NIGHT_ON\n")
            else:
                self.arduino.write(b"NIGHT_OFF\n")

            if self.home.curtains_open:
                self.arduino.write(b"CURTAINS_OPEN\n")
            else:
                self.arduino.write(b"CURTAINS_CLOSE\n")

            if self.home.alarm_enabled:
                self.arduino.write(b"ALARM_ON\n")
            else:
                self.arduino.write(b"ALARM_OFF\n")

        self.update_interface()

    # Обновление текста на кнопках
    def update_interface(self):
        self.living_button.setText(
            "Гостиная: " +
            ("ВКЛ" if self.home.living_room_light else "ВЫКЛ")
        )

        self.bedroom_button.setText(
            "Спальня: " +
            ("ВКЛ" if self.home.bedroom_light else "ВЫКЛ")
        )

        self.kitchen_button.setText(
            "Кухня: " +
            ("ВКЛ" if self.home.kitchen_light else "ВЫКЛ")
        )

        self.night_light_button.setText(
            "Ночник: " +
            ("ВКЛ" if self.home.night_light else "ВЫКЛ")
        )

        self.curtains_button.setText(
            "Шторы: " +
            ("Открыты" if self.home.curtains_open else "Закрыты")
        )

        self.alarm_button.setText(
            "Сигнализация: " +
            ("Включена" if self.home.alarm_enabled else "Выключена")
        )
        
    def start_history(self, _checked=False):
        self.history_button.setEnabled(False)
        self._history_task = asyncio.create_task(self.show_history())
    async def show_history(self):
        try:
            events = await asyncio.to_thread(self.db.get_events)
        except sqlite3.Error as error:
            QMessageBox.warning(self, "Ошибка чтения истории", str(error))
            return
        finally:
            self.history_button.setEnabled(True)

        dialog = QDialog(self)
        dialog.setWindowTitle("История событий")
        dialog.resize(750, 450)

        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("Журнал событий умного дома"))

        table = QTableWidget()
        table.setColumnCount(4)
        table.setHorizontalHeaderLabels([
            "ID", "Дата и время", "Устройство", "Действие"
        ])
        table.setRowCount(len(events))

        for row, event in enumerate(events):
            for column, value in enumerate(event):
                table.setItem(row, column, QTableWidgetItem(str(value)))

        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        layout.addWidget(table)

        close_button = QPushButton("Закрыть")
        close_button.clicked.connect(dialog.accept)
        layout.addWidget(close_button)

        dialog.finished.connect(dialog.deleteLater)
        dialog.open()
    def closeEvent(self, event):
        self.timer.stop()

        if self.arduino is not None:
            if self.arduino.is_open:
                self.arduino.close()

        self.db.connection.close()

        event.accept()



# Точка входа в программу
if __name__ == "__main__":
    app = QApplication(sys.argv)

    window = SmartHomeWindow()
    window.show()

    QtAsyncio.run()
