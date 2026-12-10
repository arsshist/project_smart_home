# utcnow, validate_actions и Store (SQLite).

# Время UTC строкой для записей журнала.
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
# utcnow, validate_actions и Store (SQLite).

# Время UTC строкой для записей журнала.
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

