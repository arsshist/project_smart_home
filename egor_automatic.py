# Продолжение класса Automation: от _should_wake до snapshot.
# Строку class Automation не повторяем: методы дописываются в конец класса из arseniy_automatic.py.

    # Пора ли выйти из «Сна»: движение в первые 30 минут сна
    # или день с 07:00 до 23:00 (в будни сам, в выходные только по движению).
    def _should_wake(self, now):
        elapsed = now.timestamp() - self.sleep_since
        early_motion = 0 <= elapsed < 1800 and bool(self.motion_events)
        weekday = now.weekday()
        daytime_motion = any(
            seen.date() == now.date()
            and 7 <= seen.hour < 23
            and seen <= now
            and 0 <= self.clock() - stamp < 4
            for stamp, seen in self.motion_seen.values()
        )
        return early_motion or (
            7 <= now.hour < 23 and (weekday < 5 or daytime_motion)
        )

    # Свет по движению: включает свет комнаты на 120 секунд, потом выключает. Ночью — ночники.
    async def _update_lights(self, night):
        motions = set(self.motion_events)
        self.motion_events.clear()

        light_type = 'night' if night else 'light'
        for room in motions:
            self.off_at[room] = self.clock() + 120
            room_name = SENSORS[room][0]
            actions = {
                key: 1 for key, device in DEVICES.items()
                if device[1] == room_name and device[2] == light_type
            }
            if night:
                actions.update(kitchen_night1=1, kitchen_night2=1)
                self.kitchen_until = self.clock() + 120
            await self.values(actions)

        for room, until in list(self.off_at.items()):
            if self.clock() < until:
                continue
            room_name = SENSORS[room][0]
            actions = {
                key: 0 for key, device in DEVICES.items()
                if device[1] == room_name and device[2] in ('light', 'night')
            }
            if room == 'kitchen' and self.kitchen_until and self.clock() < self.kitchen_until:
                actions.pop('kitchen_night1', None)
                actions.pop('kitchen_night2', None)
            await self.values(actions)
            self.off_at.pop(room, None)

        if self.kitchen_until and self.clock() >= self.kitchen_until:
            await self.values({'kitchen_night1': 0, 'kitchen_night2': 0})
            self.kitchen_until = None

    # Меняет режим после проверок. pending=True — режим ещё нужно применить к устройствам.
    def mode_change(self,mode,now=None,returning=True,disarm=True):
        now=now or datetime.now().astimezone()
        if mode not in self.NAMES:raise ValueError('Неизвестный режим')
        if mode == 'morning' and self.count_people() == 0:
            raise ValueError(MORNING_EMPTY_MESSAGE)
        # «Сон» только с 23:00 до 07:00, когда кто-то дома и режим не «Не дома».
        if mode == 'sleep' and (
            7 <= now.hour < 23 or self.count_people() == 0 or self.mode == 'away'
        ):
            raise ValueError('Сон доступен с 23:00 до 07:00, когда кто-то дома')
        # Начало сна сохраняется в базе, чтобы пережить перезапуск.
        if mode=='sleep' and self.mode!='sleep':
            self.sleep_since=now.timestamp()
            with self.store.db:
                self.store.db.execute("INSERT OR REPLACE INTO qt_settings VALUES('sleep_since',?)",(str(self.sleep_since),))
        self.mode=mode;self.pending=True;self.returning=returning;self.disarm=disarm
        self.manual_lights.clear()
        self.reset_observation();self.next_tick=0;self.save()
        self.store.log('Режим',self.NAMES[mode])

    # Приводит устройства к текущему режиму. False — применить не удалось (например, охрана ждёт прогрева).
    async def apply_mode(self,now):
        # «Не дома»: свет выключен, шторы закрыты, охрана включена.
        if self.mode=='away':
            return await self.values(AWAY_ACTIONS)
        # «Дома»: охрана снимается; при возвращении с 16:00 до 07:00 свет кухни на 2 минуты.
        if self.mode=='home':
            actions={'alarm':0} if self.disarm else {}
            if self.returning and (now.hour>=16 or now.hour<7):
                actions['kitchen']=1;self.off_at['kitchen']=self.clock()+120
            return await self.values(actions)
        # «Сон»: основной свет выключен, ночники детской и спальни горят; ночники кухни на 2 минуты после движения на кухне.
        if self.mode=='sleep':
            if self.engine.link.state['motion'].get('kitchen') or 'kitchen' in self.motion_events:
                self.kitchen_until=self.clock()+120
            kitchen_on=self.kitchen_until is not None and self.clock()<self.kitchen_until
            return await self.values(dict(living=0,bedroom=0,kitchen=0,child_night=1,night=1,
                                    kitchen_night1=int(kitchen_on),kitchen_night2=int(kitchen_on)))
        # «Утро»: основной свет включён, ночники выключены, шторы открыты, охрана снята.
        if self.mode=='morning':
            return await self.values(MORNING_ACTIONS)

    # Отправляет команды Arduino. Пропускает свет, включённый вручную, и уже выставленные устройства; охрана не включается до прогрева.
    async def values(self,values):
        for key,value in values.items():
            if key in self.manual_lights:
                continue
            if not self.engine.link.fresh():raise ConnectionError('Нет свежих данных Arduino')
            state=self.engine.link.state
            if key=='alarm' and value and not state['ready']:
                self.error='Охрана ожидает окончания прогрева датчиков';return False
            if not device_matches(state, key, value):
                await self.engine.set_device(key,value)
        return True

    # Сбрасывает отсчёт тишины, события движения и таймеры света.
    def reset_observation(self):
        self.quiet_since=None;self.report_at=None;self.motion_events=set();self.motion_seen={};self.off_at={};self.kitchen_until=None
        self.active_rooms = set()

    # Сколько жильцов сейчас дома по данным RFID в базе.
    def count_people(self):
        return sum(r['present'] for r in self.store.presence())

    # Сохраняет режим и число людей в базе, чтобы они пережили перезапуск.
    def save(self):
        # with — транзакция: запись применяется целиком.
        with self.store.db:
            self.store.db.execute(
                'UPDATE qt_auto SET enabled=1, mode=?, people=? WHERE id=1',
                (self.mode, self.people),
            )

# Данные автоматики для окна.
    def snapshot(self):
        return dict(enabled=True, mode=self.mode, name=self.NAMES[self.mode], error=self.error)

