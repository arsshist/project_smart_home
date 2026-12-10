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
