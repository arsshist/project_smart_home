import asyncio
import serial
import time
class SerialLink:
    # self — текущий объект этого класса; self.имя — его атрибут
    # self.port        — объект COM-порта; None, если соединения нет
    # self.decoder     — объект LineDecoder, собирающий полные строки из полученных байтов
    # self.state       — показания датчиков и последние отправленные цели
    # self.on_line     — сохранённый обработчик сообщений: метод Engine.on_line
    # self.factory     — способ создания настоящего или тестового последовательного порта
    # self.clock       — функция времени для измерения интервалов и тайм-аутов
    # self.opened_at   — отметка clock открытия COM-порта
    # self.received_at — время последнего сообщения PIR
    # self.last_ping   — время последнего PING для поддержания связи
    # self.description — текст состояния подключения для отображения в окне

    def __init__(self, on_line, factory=None, clock=time.monotonic):
        # self — объект SerialLink, on_line — обработчик полученных строк
        # factory открывает порт, clock измеряет интервалы
        # targets хранит команды, alarm_triggered — сообщение о тревоге
        self.on_line = on_line
        self.factory = factory
        self.clock = clock
        self.port = None
        self.decoder = LineDecoder()
        self.state = None
        self.received_at = self.opened_at = self.last_ping = 0  # opened_at хранит начало ожидания, received_at — время PIR, last_ping — время отправки PING
        self.targets = dict.fromkeys(DEVICES, 0)  # fromkeys(DEVICES, 0) берёт все ключи DEVICES и даёт каждому 0
        self.alarm_triggered = False
        self.description = 'Не подключено'

    def open(self, name):
        # name — имя COM-порта. factory создает порт
        # opened_at — время открытия, last_ping — время сообщения PING
        self.close()
        if not str(name).strip():
            raise ValueError('Выбери COM-порт Arduino')
        factory = self.factory
        if factory is None:
            import serial
            factory = serial.Serial  # Если factory не передали, для открытия обычного порта используется serial.Serial
        try:
            # read() сразу возвращает доступные байты.
            self.port = factory(str(name), 115200, timeout=0, write_timeout=0.5)  # 115200 — скорость связи. timeout=0 отключает ожидание при чтении, write_timeout ограничивает запись
        except OSError as exc:
            raise ConnectionError(f'Не удалось открыть {name}. Проверь порт и USB; закрой сервер сайта, старый Qt и монитор порта. {exc}') from exc
        self.opened_at = self.clock()
        self.last_ping = self.opened_at - 1
        self.description = f'{name}, 115200 — ожидаю показания датчиков'

    def connected(self):
        return self.port is not None and self.port.is_open  #проверяет наличие порта и что он открыт

    def fresh(self):
        return bool(self.connected() and self.state is not None and self.clock() - self.received_at < 4)  # Свежий отчёт существует, порт открыт, с последнего PIR прошло меньше четырёх секунд

    def close(self):
        # Закрывает port и сбрасывает state и decoder
        if self.port is not None:
            try:
                self.port.close()
            except OSError:
                pass
        self.port = None
        self.state = None
        self.targets = dict.fromkeys(DEVICES, 0)  # При закрытии порта заново обнуляет запомненные цели всех устройств
        self.alarm_triggered = False
        self.decoder = LineDecoder()
        self.description = 'Не подключено'

    async def poll(self):
        # Читает сообщения платы и посылает PING без ожидания ответа
        if not self.connected():
            return
        self.read()
        if self.clock() - self.opened_at >= 2 and self.clock() - self.last_ping >= 1:  # Первый PING разрешён спустя две секунды от старта, следующие — с интервалом от секунды
            await self.write('PING')
            self.last_ping = self.clock()
        if self.clock() - (self.received_at if self.state is not None else self.opened_at) >= 5:  # Отсчитывает пять секунд от последнего PIR, а до первого отчёта — от opened_at
            raise ConnectionError('Arduino не присылает показания PIR. Проверь порт и версию прошивки')

    async def set_device(self, key, value):
        if key not in DEVICES or type(value) is not int or value not in (0, 1):  # Принимает известный ключ и целое число 0 или 1
            raise ValueError('Неизвестное устройство или состояние')
        self.read()
        if not self.fresh():
            raise ConnectionError('Нет свежих показаний Arduino. Проверь подключение')
        if key == 'alarm' and value and not self.state['ready']:  # Проверяет прогрев при включении охраны. При снятии охраны проверка ready пропускается
            raise ValueError('Дождись прогрева датчиков: 60 секунд после запуска Arduino')
        if key == 'curtains':
            suffix = '_OPEN' if value else '_CLOSE'
        else:
            suffix = '_ON' if value else '_OFF'
        command = DEVICES[key][3] + suffix  # Склеивает префикс из четвёртого поля DEVICES и суффикс, например KITCHEN_ON
        await self.write(command)
        self.targets[key] = value
        self.state = {**self.state, **self._output_targets()}  # Два ** распаковывают словари. Новые цели заменяют старые, показания PIR сохраняются

    def _output_targets(self):
        return dict(values=self.targets.copy(), angle=0 if self.targets['curtains'] else 120)  # copy() отделяет сохранённый отчёт от изменяемого словаря команд. Угол вычисляется по последнему состоянию штор

    async def write(self, text):
        # text — строка команды, data — её байты ASCII с переводом строки
        # written — число байтов, записанных в COM-порт вызовом в потоке пула
        if not self.connected():
            raise ConnectionError('Arduino не подключена')
        data = (text + '\n').encode('ascii')  # Добавляет перевод строки как границу команды и переводит текст в ASCII-байты
        written = await asyncio.to_thread(self.port.write, data)  # to_thread() записывает команду в отдельном потоке. await возвращает число записанных байтов
        if written != len(data):
            raise ConnectionError('Команда записана в COM-порт не полностью')
        # Даём UNO время прочитать команду, даже если в этот момент опрашивается RFID
        await asyncio.sleep(0.06)

    def read(self):
        # waiting — число доступных байтов за один проход, data — полученная порция
        # lines — собранные строки, readings — результат разбора датчиков PIR
        if not self.connected():
            return []
        waiting = min(self.port.in_waiting, 4096)  # in_waiting даёт объём очереди порта. min() ограничивает чтение до 4096 байтов
        if not waiting:
            return []
        data = self.port.read(waiting)
        lines = self.decoder.feed(data)  # feed() выдаёт полные строки и запоминает незаконченный хвост
        for line in lines:
            if line == 'READY 1':
                self.targets = dict.fromkeys(DEVICES, 0)  # После READY 1 сбрасывает цели устройств до нуля
                self.alarm_triggered = False
                self.state = None
                self.opened_at = self.clock()
                self.last_ping = self.opened_at - 1
            elif line == 'SAFE_OFF':
                curtains = self.targets['curtains']
                self.targets = dict.fromkeys(DEVICES, 0)  # После SAFE_OFF сначала обнуляет все цели
                self.targets['curtains'] = curtains
                self.alarm_triggered = False
                if self.state is not None:
                    self.state = {**self.state, **self._output_targets(), 'triggered': False}  # После SAFE_OFF обновляет цели и сбрасывает тревогу, сохраняя показания датчиков
            elif line in ('ALERT 0', 'ALERT 1'):
                self.alarm_triggered = line == 'ALERT 1'  

            readings = parse_pir(line)  # parse_pir() возвращает отчёт для корректного PIR и None для других строк
            if readings is not None:
                readings.update(self._output_targets(), triggered=self.alarm_triggered)  # update() дополняет отчёт последними целями устройств и признаком тревоги
                self.state = readings
                self.received_at = self.clock()
            self.on_line(line, readings)  # Вызывает сохранённый метод Engine.on_line со строкой и разобранным отчётом либо None
        return lines
