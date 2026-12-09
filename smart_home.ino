// ПОРЯДОК ЧТЕНИЯ: настройки -> setup -> loop -> команды -> выходы
// -> отправка STATE -> чтение RFID -> проверка чисел.
// Входящие команды идут от Qt; STATE, RFID и ACK возвращаются в Qt.
// Arduino Uno R3. Никаких delay(), String и чтения до тайм-аута.
#include <Servo.h>
#include <SPI.h>
#include <MFRC522.h>
#include <stdlib.h>
#include <string.h>

// Order follows protocol bits: children's room, bedroom, kitchen.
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
bool nightOn = false, wakeActive = false;
unsigned long wakeStarted = 0, wakeDuration = 0, lastWakeId = 0;

// RC522 uses hardware SPI: D10 SS, D11 MOSI, D12 MISO, D13 SCK, A0 RST.
MFRC522 rfid(10, A0);
const byte residentUIDs[3][4] = {
  {0xCD, 0x4E, 0x0F, 0x06}, {0xD7, 0x61, 0xA2, 0x64}, {0xF7, 0xE3, 0x36, 0xB0}
};
unsigned long lastRFID[3] = {};
bool scannedRFID[3] = {};

// Объявления позволяют читать функции по схеме, а определять их ниже.
void setup();
void loop();
void processLine();
void outputs();
void report(unsigned int seq);
void pollRFID();
bool number(const char* text, unsigned long maxValue, unsigned long& value);

// ========================================================================
// 1. ЗАПУСК: подготовить пины, связь и считыватель
// ========================================================================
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
  curtains.write(actualAngle);
  curtains.attach(SERVO_PIN);
  Serial.begin(115200);
  SPI.begin();
  rfid.PCD_Init();
  bootAt = lastCommand = lastReport = lastStep = millis();
  Serial.println(F("READY 1"));
}

// ========================================================================
// 2. ОСНОВНОЙ ЦИКЛ: датчики, команды, шторы и отчёты
// ========================================================================
void loop() {//постоянно читает датчики и команды, обслуживает шторы, будильник и связь.
  unsigned long now = millis();
  if (wakeActive && (unsigned long)(now - wakeStarted) >= wakeDuration) wakeActive = false;
  ready = (unsigned long)(now - bootAt) >= WARMUP_MS;
  bool previousMotion = motion, previousAlarm = alarm;
  bool previousChildMotion = childMotion, previousBedroomMotion = bedroomMotion;
  motion = digitalRead(PIR_PIN) == HIGH;
  childMotion = digitalRead(CHILD_PIR_PIN) == HIGH;
  bedroomMotion = digitalRead(BEDROOM_PIR_PIN) == HIGH;
  if (ready && armed && (motion || childMotion || bedroomMotion)) alarm = true;
  // При потере ПК: свет/сирена выключены, охрана снята, шторы сохраняют цель.
  if ((unsigned long)(now - lastCommand) > WATCHDOG_MS) {
    lights = 0; nightOn = false; armed = false; alarm = false;
    kitchenNightOn[0] = kitchenNightOn[1] = false;
    childNightOn = false;
  }
  outputs();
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
      else { line[used] = '\0'; processLine(); }
      used = 0; overflow = false;
    } else if (!overflow) {
      if (used < sizeof(line) - 1) line[used++] = c;
      else overflow = true;
    }
  }
  if (motion != previousMotion || childMotion != previousChildMotion ||
      bedroomMotion != previousBedroomMotion || alarm != previousAlarm ||
      (unsigned long)(now - lastReport) >= 1000) {
    report(0);
    lastReport = now;
  }
  pollRFID();
}

// ========================================================================
// 3. ВХОДЯЩАЯ КОМАНДА: разобрать текст и изменить состояния
// ========================================================================
void processLine() {//разбирает законченную команду компьютера, проверяет и выполняет её.
  if (!strcmp(line, "WAKE_STOP")) {
    wakeActive = false; lastCommand = millis(); outputs();
    Serial.println(F("ACK WAKE_STOP")); return;
  }
  if (!strncmp(line, "WAKE ", 5)) {
    strtok(line, " ");
    unsigned long id, seconds;
    if (!number(strtok(NULL, " "), 2147483647UL, id) || !id ||
        !number(strtok(NULL, " "), 60UL, seconds) || !seconds || strtok(NULL, " ")) {
      Serial.println(F("ERR WAKE")); return;
    }
    if (id != lastWakeId) {
      lastWakeId = id; wakeStarted = millis();
      wakeDuration = seconds * 1000UL; wakeActive = true; outputs();
    }
    lastCommand = millis();
    Serial.print(F("ACK WAKE ")); Serial.println(id);
    return;
  }
  // Backward-compatible website command names, plus explicit acknowledgements.
  const char* names[] = {"LIVING_ON", "LIVING_OFF", "BEDROOM_ON", "BEDROOM_OFF",
    "KITCHEN_ON", "KITCHEN_OFF", "NIGHT_ON", "NIGHT_OFF",
    "CURTAINS_OPEN", "CURTAINS_CLOSE", "ALARM_ON", "ALARM_OFF",
    "KITCHEN_NIGHT1_ON", "KITCHEN_NIGHT1_OFF", "KITCHEN_NIGHT2_ON", "KITCHEN_NIGHT2_OFF",
    "CHILD_NIGHT_ON", "CHILD_NIGHT_OFF"};
  for (byte i = 0; i < 18; ++i) {
    if (strcmp(line, names[i])) continue;
    bool on = (i % 2 == 0);
    if (i < 6) {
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
    Serial.print(F("ACK ")); Serial.println(names[i]);
    return;
  }

  if (!strcmp(line, "GET")) {
    lastCommand = millis();
    report(0);
    return;
  }
  char* token = strtok(line, " ");
  if (!token || strcmp(token, "SET")) { Serial.println(F("ERR COMMAND")); return; }
  unsigned long values[4];
  const unsigned long limits[] = {65535UL, 7UL, 120UL, 1UL};
  for (byte i = 0; i < 4; ++i) {
    if (!number(strtok(NULL, " "), limits[i], values[i])) {
      Serial.println(F("ERR VALUE")); return;
    }
  }
  if (strtok(NULL, " ") || !values[0]) {
    Serial.println(F("ERR VALUE")); return;
  }
  if (values[3] && !ready) { Serial.println(F("ERR WARMUP")); return; }
  // Все поля валидны: только теперь атомарно применяем сцену.
  lights = values[1]; targetAngle = values[2]; armed = values[3];
  alarm = armed && (alarm || motion || childMotion || bedroomMotion);
  lastCommand = millis();
  outputs();
  report(values[0]);
}

// ========================================================================
// 4. УСТРОЙСТВА: применить состояния к выходам
// ========================================================================
void outputs() {//выставляет состояния выходов; при тревоге включает мигание света и зуммера.
  if (alarm) {
    // Alarm overrides the output pins, preserving requested light states.
    // Both the LEDs and active buzzer pulse without blocking loop().
    bool phase = ((millis() / 250UL) % 2UL) == 0;
    for (byte i = 0; i < 3; ++i) digitalWrite(LED_PINS[i], phase);
    digitalWrite(SECURITY_LED_PIN, phase);
    digitalWrite(CHILD_NIGHT_PIN, phase);
    digitalWrite(NIGHT_PIN, phase);
    for (byte i = 0; i < 2; ++i) digitalWrite(KITCHEN_NIGHT_PINS[i], phase);
    digitalWrite(BUZZER_PIN, phase);
    return;
  }
  for (byte i = 0; i < 3; ++i) digitalWrite(LED_PINS[i], (lights >> i) & 1);
  digitalWrite(SECURITY_LED_PIN, armed ? HIGH : LOW);
  digitalWrite(CHILD_NIGHT_PIN, childNightOn ? HIGH : LOW);
  // Активный buzzer включается постоянным HIGH через NPN-транзистор.
  digitalWrite(NIGHT_PIN, nightOn ? HIGH : LOW);
  for (byte i = 0; i < 2; ++i)
    digitalWrite(KITCHEN_NIGHT_PINS[i], kitchenNightOn[i] ? HIGH : LOW);
  digitalWrite(BUZZER_PIN, (alarm || wakeActive) ? HIGH : LOW);
}

// ========================================================================
// 5. ОТВЕТ КОМПЬЮТЕРУ: отправить STATE
// ========================================================================
void report(unsigned int seq) {//отправляет компьютеру STATE с состояниями устройств и показаниями датчиков.
  Serial.print(F("STATE ")); Serial.print(seq);
  Serial.print(' '); Serial.print(lights);
  Serial.print(' '); Serial.print(targetAngle);
  Serial.print(' '); Serial.print(armed ? 1 : 0);
  Serial.print(' '); Serial.print(motion ? 1 : 0);
  Serial.print(' '); Serial.print(alarm ? 1 : 0);
  Serial.print(' '); Serial.print(ready ? 1 : 0);
  Serial.print(' '); Serial.print(nightOn ? 1 : 0);
  Serial.print(' '); Serial.print(childNightOn ? 1 : 0);
  Serial.print(' '); Serial.print(kitchenNightOn[0] ? 1 : 0);
  Serial.print(' '); Serial.print(kitchenNightOn[1] ? 1 : 0);
  Serial.print(' '); Serial.print(childMotion ? 1 : 0);
  Serial.print(' '); Serial.println(bedroomMotion ? 1 : 0);
}

// ========================================================================
// 6. БРЕЛОКИ: прочитать UID и сообщить компьютеру
// ========================================================================
void pollRFID() {//читает известные брелоки и отправляет UID компьютеру для учёта присутствия.
  if (!rfid.PICC_IsNewCardPresent() || !rfid.PICC_ReadCardSerial()) return;
  if (rfid.uid.size == 4) {
    for (byte i = 0; i < 3; ++i) {
      if (memcmp(rfid.uid.uidByte, residentUIDs[i], 4)) continue;
      unsigned long now = millis();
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

// ========================================================================
// 7. ПРОВЕРКА АРГУМЕНТОВ: текст -> допустимое число
// ========================================================================
bool number(const char* text, unsigned long maxValue, unsigned long& value) {//преобразует текст в число с проверкой цифр, предела и переполнения.
  if (!text || !*text) return false;
  value = 0;
  for (const char* p = text; *p; ++p) {
    if (*p < '0' || *p > '9') return false;
    // Проверка до умножения исключает переполнение даже длинных полей.
    unsigned int digit = *p - '0';
    if (value > maxValue / 10 || (value == maxValue / 10 && digit > maxValue % 10)) return false;
    value = value * 10 + digit;
  }
  return true;
}
