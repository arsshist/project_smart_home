
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from html import escape

import serial
from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse

PORT = "COM3"
BAUD_RATE = 9600

# Команды из твоей программы Arduino
COMMANDS = {
    "LIVING_ON": "Гостиная: включить",
    "LIVING_OFF": "Гостиная: выключить",
    "BEDROOM_ON": "Спальня: включить",
    "BEDROOM_OFF": "Спальня: выключить",
    "KITCHEN_ON": "Кухня: включить",
    "KITCHEN_OFF": "Кухня: выключить",
    "NIGHT_ON": "Ночник: включить",
    "NIGHT_OFF": "Ночник: выключить",
    "CURTAINS_OPEN": "Открыть шторы",
    "CURTAINS_CLOSE": "Закрыть шторы",
    "ALARM_ON": "Включить сигнализацию",
    "ALARM_OFF": "Выключить сигнализацию",
}

arduino = None
serial_lock = threading.Lock()


def save_event(command):
    with sqlite3.connect("smart_home.db") as db:
        db.execute("""
            INSERT INTO online_commands (command)
            VALUES (?)
        """, (command,))


def init_database():
    with sqlite3.connect("smart_home.db") as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS online_commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                command TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)


@asynccontextmanager
async def lifespan(app):
    global arduino

    init_database()

    try:
        arduino = serial.Serial(
            PORT, BAUD_RATE, timeout=0.2
        )
        time.sleep(2)
        print("Arduino подключена!")
    except serial.SerialException as error:
        print("Ошибка Arduino:", error)

    yield

    if arduino is not None:
        arduino.close()


app = FastAPI(lifespan=lifespan)


def page(message=""):
    buttons = ""

    for command, label in COMMANDS.items():
        buttons += f"""
        <form method="post" action="/command">
            <input type="hidden"
                   name="command" value="{command}">
            <button type="submit">{escape(label)}</button>
        </form>
        """

    return f"""
    <!DOCTYPE html>
    <html lang="ru">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport"
              content="width=device-width, initial-scale=1">
        <title>Умный дом</title>
        <style>
            body {{
                font-family: Arial;
                max-width: 500px;
                margin: 30px auto;
                padding: 15px;
                background: #f5f5f5;
            }}
            h1 {{ text-align: center; }}
            button {{
                width: 100%;
                padding: 14px;
                margin: 5px 0;
                border: 0;
                border-radius: 8px;
                background: #356bd8;
                color: white;
                font-size: 16px;
            }}
            .status {{
                background: white;
                padding: 12px;
                border-radius: 8px;
            }}
        </style>
    </head>
    <body>
        <h1>Умный дом</h1>
        <p class="status">{escape(message)}</p>
        {buttons}
    </body>
    </html>
    """


@app.get("/", response_class=HTMLResponse)
def home():
    return page("Выбери действие")


@app.post("/command", response_class=HTMLResponse)
def send_command(command: str = Form(...)):
    if command not in COMMANDS:
        return page("Неизвестная команда")

    if arduino is None or not arduino.is_open:
        return page("Arduino не подключена")

    try:
        with serial_lock:
            arduino.write((command + "\n").encode())
            arduino.flush()

        save_event(command)
        return page("Команда отправлена: " + COMMANDS[command])

    except (serial.SerialException, OSError) as error:
        print("Ошибка:", error)
        return page("Не удалось отправить команду")
