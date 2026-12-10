from datetime import datetime, timezone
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
