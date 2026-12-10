#include <Servo.h>
#include <SPI.h>
#include <MFRC522.h>
#include <string.h>

// Порядок основных ламп: детская, спальня, кухня.
// Kitchen main light uses D4; D9 is the dedicated security indicator.
const byte LED_PINS[] = {2, 3, 4};
const byte SECURITY_LED_PIN = 9, CHILD_NIGHT_PIN = A3;
const byte SERVO_PIN = 5, PIR_PIN = 6, BUZZER_PIN = 7;
const byte CHILD_PIR_PIN = A4, BEDROOM_PIR_PIN = A5;
const unsigned long WARMUP_MS = 60000UL, WATCHDOG_MS = 5000UL;
const int CLOSED_ANGLE = 120, OPEN_ANGLE = 0;
Servo curtains;
byte lights = 0;
int targetAngle = CLOSED_ANGLE, actualAngle = CLOSED_ANGLE;
bool armed = false, motion = false, alarm = false, ready = false;
bool childMotion = false, bedroomMotion = false;
unsigned long bootAt, lastCommand, lastReport, lastStep;
char line[64];
byte used = 0;
bool overflow = false;
const byte NIGHT_PIN = 8;
bool childNightOn = false;
const byte KITCHEN_NIGHT_PINS[] = {A1, A2};
bool kitchenNightOn[2] = {};
bool nightOn = false;

// RC522 uses hardware SPI: D10 SS, D11 MOSI, D12 MISO, D13 SCK, A0 RST.
MFRC522 rfid(10, A0);
const byte residentUIDs[3][4] = {
  {0xCD, 0x4E, 0x0F, 0x06}, {0xD7, 0x61, 0xA2, 0x64}, {0xF7, 0xE3, 0x36, 0xB0}
};
unsigned long lastRFID[3] = {};
bool scannedRFID[3] = {};

void setup();
void loop();
void processLine();
void outputs();
void reportSensors();
void pollRFID();

void setup() {//один раз настраивает пины, сервопривод, последовательный порт и RC522.
  for (byte i = 0; i < 3; ++i) pinMode(LED_PINS[i], OUTPUT);
  pinMode(SECURITY_LED_PIN, OUTPUT);
  pinMode(CHILD_NIGHT_PIN, OUTPUT);
  pinMode(PIR_PIN, INPUT);
  pinMode(CHILD_PIR_PIN, INPUT);
  pinMode(BEDROOM_PIR_PIN, INPUT);
  pinMode(NIGHT_PIN, OUTPUT);
  for (byte i = 0; i < 2; ++i) pinMode(KITCHEN_NIGHT_PINS[i], OUTPUT);
  pinMode(BUZZER_PIN, OUTPUT);
  outputs();
  // Задаём начальный угол до attach(), чтобы при подключении серво сразу получило нужную позицию.
  curtains.write(actualAngle);
  curtains.attach(SERVO_PIN);
  Serial.begin(115200);
  SPI.begin();
  rfid.PCD_Init();
  bootAt = lastCommand = lastReport = lastStep = millis();
  // READY сообщает о запуске платы. Готовность PIR передаётся отдельно в последнем поле PIR.
  Serial.println(F("READY 1"));
  reportSensors();
}

void loop() {//постоянно читает датчики и команды, управляет шторами и связью.
  unsigned long now = millis();
  bool previousReady = ready;
  ready = (unsigned long)(now - bootAt) >= WARMUP_MS;
  bool previousMotion = motion, previousAlarm = alarm;
  bool previousChildMotion = childMotion, previousBedroomMotion = bedroomMotion;
  motion = digitalRead(PIR_PIN) == HIGH;
  childMotion = digitalRead(CHILD_PIR_PIN) == HIGH;
  bedroomMotion = digitalRead(BEDROOM_PIR_PIN) == HIGH;
  if (ready && armed && (motion || childMotion || bedroomMotion)) alarm = true;
  // При потере ПК: свет/сирена выключены, охрана снята, шторы сохраняют цель.
  if ((unsigned long)(now - lastCommand) > WATCHDOG_MS) {
    if (lights || nightOn || armed || alarm || childNightOn || kitchenNightOn[0] || kitchenNightOn[1]) {
      Serial.println(F("SAFE_OFF"));
    }
    lights = 0; nightOn = false; armed = false; alarm = false;
    kitchenNightOn[0] = kitchenNightOn[1] = false;
    childNightOn = false;
  }
  outputs();
  // Меняем угол на градус за шаг через millis(). Пока шторы едут, loop() продолжает читать датчики и команды.
  if (actualAngle != targetAngle && (unsigned long)(now - lastStep) >= 15) {
    actualAngle += targetAngle > actualAngle ? 1 : -1;
    curtains.write(actualAngle);
    lastStep = now;
  }
  // Ограничиваем работу с serial, чтобы датчик и сервопривод не голодали.
  byte budget = 32;
  while (budget-- && Serial.available()) {
    char c = Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      if (overflow) Serial.println(F("ERR LENGTH"));
      // strcmp() ожидает строку с нулевым байтом в конце. Последнюю ячейку буфера оставляем под него.
      else { line[used] = '\0'; processLine(); }
      used = 0; overflow = false;
    } else if (!overflow) {
      if (used < sizeof(line) - 1) line[used++] = c;
      else overflow = true;
    }
  }
  if (motion != previousMotion || childMotion != previousChildMotion ||
      bedroomMotion != previousBedroomMotion || alarm != previousAlarm ||
      ready != previousReady || (unsigned long)(now - lastReport) >= 1000) {
    reportSensors();
    lastReport = now;
  }
  pollRFID();
}

void processLine() {//разбирает законченную команду компьютера, проверяет и выполняет её.
  // strcmp() возвращает 0 при совпадении. PING обновляет таймер связи без изменения выходов.
  if (!strcmp(line, "PING")) {
    lastCommand = millis();
    return;
  }

  const char* names[] = {"LIVING_ON", "LIVING_OFF", "BEDROOM_ON", "BEDROOM_OFF",
    "KITCHEN_ON", "KITCHEN_OFF", "NIGHT_ON", "NIGHT_OFF",
    "CURTAINS_OPEN", "CURTAINS_CLOSE", "ALARM_ON", "ALARM_OFF",
    "KITCHEN_NIGHT1_ON", "KITCHEN_NIGHT1_OFF", "KITCHEN_NIGHT2_ON", "KITCHEN_NIGHT2_OFF",
    "CHILD_NIGHT_ON", "CHILD_NIGHT_OFF"};
  for (byte i = 0; i < 18; ++i) {
    if (strcmp(line, names[i])) continue;
    // Команды идут парами: чётный индекс включает, следующий нечётный выключает то же устройство.
    bool on = (i % 2 == 0);
    if (i < 6) {
      // i / 2 объединяет пары индексов 0/1, 2/3 и 4/5. Сдвиг выставляет бит нужной комнаты.
      byte mask = 1 << (i / 2);
      if (on) lights |= mask; else lights &= ~mask;
    } else if (i < 8) nightOn = on;
    else if (i < 10) targetAngle = on ? OPEN_ANGLE : CLOSED_ANGLE;
    else if (i < 12) {
      if (on && !ready) { Serial.println(F("ERR WARMUP")); return; }
      armed = on; alarm = armed && (alarm || motion || childMotion || bedroomMotion);
    }
    else if (i < 16) kitchenNightOn[(i - 12) / 2] = on;
    else childNightOn = on;
    lastCommand = millis(); outputs();
    return;
  }

  Serial.println(F("ERR COMMAND"));
}

void outputs() {//выставляет состояния выходов; при тревоге включает мигание света и зуммера.
  if (alarm) {
    // Каждые 250 мс фаза меняется. Мигание временно управляет выходами, сохраняя запрошенный свет.
    bool phase = ((millis() / 250UL) % 2UL) == 0;
    for (byte i = 0; i < 3; ++i) digitalWrite(LED_PINS[i], phase);
    digitalWrite(SECURITY_LED_PIN, phase);
    digitalWrite(CHILD_NIGHT_PIN, phase);
    digitalWrite(NIGHT_PIN, phase);
    for (byte i = 0; i < 2; ++i) digitalWrite(KITCHEN_NIGHT_PINS[i], phase);
    digitalWrite(BUZZER_PIN, phase);
    return;
  }
  // Сдвигаем бит комнаты вправо, а & 1 оставляет только его для digitalWrite().
  for (byte i = 0; i < 3; ++i) digitalWrite(LED_PINS[i], (lights >> i) & 1);
  digitalWrite(SECURITY_LED_PIN, armed ? HIGH : LOW);
  digitalWrite(CHILD_NIGHT_PIN, childNightOn ? HIGH : LOW);
  digitalWrite(NIGHT_PIN, nightOn ? HIGH : LOW);
  for (byte i = 0; i < 2; ++i)
    digitalWrite(KITCHEN_NIGHT_PINS[i], kitchenNightOn[i] ? HIGH : LOW);
  digitalWrite(BUZZER_PIN, LOW);
}

void reportSensors() {
  Serial.print(F("ALERT ")); Serial.println(alarm ? 1 : 0);
  Serial.print(F("PIR ")); Serial.print(motion ? 1 : 0);
  Serial.print(' '); Serial.print(childMotion ? 1 : 0);
  Serial.print(' '); Serial.print(bedroomMotion ? 1 : 0);
  Serial.print(' '); Serial.println(ready ? 1 : 0);
}

void pollRFID() {//читает известные брелоки и отправляет UID компьютеру для учёта присутствия.
  if (!rfid.PICC_IsNewCardPresent() || !rfid.PICC_ReadCardSerial()) return;
  if (rfid.uid.size == 4) {
    for (byte i = 0; i < 3; ++i) {
      if (memcmp(rfid.uid.uidByte, residentUIDs[i], 4)) continue;
      unsigned long now = millis();
      // Повтор того же брелока в первые 2 секунды пропускаем, чтобы статус не переключился дважды.
      if (!scannedRFID[i] || (unsigned long)(now - lastRFID[i]) >= 2000UL) {
        scannedRFID[i] = true; lastRFID[i] = now;
        // Python toggles the persisted state; resetting Uno cannot reset presence.
        const char hex[] = "0123456789ABCDEF";
        Serial.print(F("RFID:"));
        for (byte j = 0; j < 4; ++j) {
          if (j) Serial.print(' ');
          byte b = residentUIDs[i][j];
          Serial.print(hex[b >> 4]); Serial.print(hex[b & 15]);
        }
        Serial.println("");
      }
      break;
    }
  }
  rfid.PICC_HaltA();
  rfid.PCD_StopCrypto1();
}
