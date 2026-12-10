# Store: база данных SQLite. Здесь же вспомогательные функции utcnow и validate_actions.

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
