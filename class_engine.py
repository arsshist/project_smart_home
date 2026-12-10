import time
from datetime import datetime, timezone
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
        await self.set_device(key,value)  # Ждёт записи команды в порт, прежде чем продолжить обработку ручного действия
        self.store.log('Команда отправлена', DEVICES[key][0] + ': ' + str(value))
        if key == 'alarm':
            self.auto.mode_change('away' if value else 'home', returning=False)  # Выбирает away при включении охраны и home при выключении. returning=False отключает приветственный свет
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
        await self.run_actions(scene['name'], actions)  # Передаёт название для журнала и команды для отправки. await ждёт завершения

        if actions.get('alarm') == 1 and self.auto.mode != 'away':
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
        ordered += [(k, actions[k]) for k in DEVICES if k in actions and k != 'alarm']  # Добавляет остальные команды в порядке DEVICES, пропуская охрану
        if actions.get('alarm') == 1:
            ordered.append(('alarm', 1))
        sent = 0
        try:
            for key, value in ordered:
                await self.set_device(key, value)
                sent += 1
        except (ValueError, OSError) as exc:
            self.store.log('Сценарий прерван', f'{name}: {sent}/{len(ordered)}; {exc}')
            raise ValueError(f'Отправлено команд сценария: {sent}/{len(ordered)}. {exc}') from exc  # raise прерывает выполнение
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
                self.store.log('Охрана', 'Тревога' if state['triggered'] else 'Тревога снята')
            self.triggered = state['triggered']
        if line.startswith('RFID:'):
            uid = line[5:].strip().upper()  #делает напимер CD FF GH KR
            if uid in RESIDENTS and self.clock() - self.last_scan.get(uid, float('-inf')) >= 2:  # Пропускает повтор известного UID раньше двух секунд
                self.last_scan[uid] = self.clock()
                self.store.scan(uid)
                self.auto.presence_events.append(sum(p['present'] for p in self.store.presence()))  # Складывает признаки присутствия 0 и 1 и добавляет число людей в очередь

    def snapshot(self):
        # Собирает для окна статус порта, свежий отчёт Arduino, присутствие и данные автоматики
        return dict(connected=self.link.connected(), fresh=self.link.fresh(),
                    state=self.link.state if self.link.fresh() else None,
                    connection=self.link.description, presence=self.store.presence(), scenes=self.store.scenes(), automation=self.auto.snapshot())



