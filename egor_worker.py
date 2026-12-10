# Класс Worker (рабочий поток), вложенный в run_gui.
# Вставляется в egor_gui.py внутрь run_gui, после SmartHomeWindow и перед строкой app = QApplication...

    # Рабочий поток: только он работает с Store, Engine и COM-портом.
    # Окно общается с ним через очередь заданий и сигналы.
    class Worker(QThread):
        # Сигналы в окно: снимок состояния, история, результат команды (текст, успех).
        snapshot_ready = Signal(dict)
        history_ready = Signal(list)
        result = Signal(str, bool)

        def __init__(self, path=DATABASE, factory=None):
            super().__init__()
            # Очередь заданий от окна; stop — флаг остановки потока.
            self.jobs = queue.Queue()
            self.stop = threading.Event()
            self.path, self.factory = path, factory

        # Вызывается из окна: кладёт задание в очередь.
        def submit(self, kind, **data):
            self.jobs.put((kind, data))

        # Поток запускает собственный цикл asyncio.
        def run(self):
            asyncio.run(self._run_async())

        # Цикл: задание из очереди -> опрос порта -> tick автоматики -> снимок окну, если он изменился.
        async def _run_async(self):
            store = None
            engine = None
            try:
                # Store и Engine создаются внутри потока: соединение SQLite не делится с окном.
                store = Store(self.path)
                engine = Engine(store, factory=self.factory)
                previous = None
                while not self.stop.is_set():
                    try:
                        kind, data = self.jobs.get_nowait()
                    except queue.Empty:
                        kind, data = None, {}
                    if kind:
                        try:
                            message = 'Готово'
                            # Виды заданий: connect, disconnect, device, run_scene, history, auto_mode.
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
                                if engine.auto.mode == 'away' and engine.link.fresh() and not engine.link.state['ready']:
                                    message = 'Свет и шторы настроены. Охрана включится после прогрева'
                            elif kind == 'history':
                                self.history_ready.emit(store.history())
                                message = 'История обновлена'
                            elif kind == 'auto_mode':
                                engine.auto.mode_change(data['mode'])
                                message = 'Режим выбран'
                            else:
                                raise ValueError('Неизвестная команда приложения')
                            self.result.emit(message, True)
                        # Ошибка задания: при ошибке порта связь закрывается, окно получает текст ошибки.
                        except (OSError, ValueError, sqlite3.Error) as exc:
                            if isinstance(exc, OSError) or isinstance(exc.__cause__, OSError):
                                engine.link.close()
                            message = str(exc)
                            store.log('Ошибка', message)
                            self.result.emit(message, False)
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
                    snapshot = engine.snapshot()
                    if snapshot != previous:
                        self.snapshot_ready.emit(snapshot)
                        previous = snapshot
                    # Короткая пауза, чтобы цикл не грузил процессор.
                    await asyncio.sleep(0.03)
            except Exception as exc:
                self.result.emit('Не удалось запустить Qt: ' + str(exc), False)
            # При остановке закрываем COM-порт и базу.
            finally:
                if engine:
                    engine.link.close()
                if store:
                    store.close()
