// ============================================================================
//  Smart Restroom Monitoring System - Runtime Engine (Uno / Tinkercad / ESP32)
//  Driven by the pins, settings, and RULES[] table compiled above from the DSL.
// ============================================================================

#if HAS_IR
int readIrButton() {
  if (!IrReceiver.decode()) return -1;
  int code = IrReceiver.decodedIRData.command;
  IrReceiver.resume();
  Serial.print(F("IR code: 0x"));
  Serial.println(code, HEX);
  return code;
}
#endif

// ----------------------------------------------------------------------------
// Sensor & LCD Channel State
// ----------------------------------------------------------------------------
float sensorValue[S_COUNT] = {0, 0, 0};
bool  sensorValid[S_COUNT] = {false, false, true};

enum Channel { CH_VISITORS, CH_SOAP, CH_GAS, CH_COUNT };
const char* const CHANNEL_NAME[CH_COUNT] = { "VISITORS", "SOAP", "ODOR/FAN" };
uint8_t currentChannel = CH_VISITORS;

uint8_t channelOf(uint8_t s) {
  switch (s) {
    case S_VISITORS: return CH_VISITORS;
    case S_SOAP:     return CH_SOAP;
    default:         return CH_GAS;
  }
}

bool ruleActive[RULE_COUNT > 0 ? RULE_COUNT : 1];

#if HAS_LCD
LiquidCrystal_I2C* lcd = NULL;
char lcdShown[2][17] = {"", ""};
#endif

bool fanOn = false;
bool fanBoost = false;
unsigned long fanBoostStartMs = 0;
unsigned long activeBoostMs = FAN_BOOST_MS;

long motionCount = 0;
long visitorCount = 0;
float mqRs = -1;
float mqR0 = -1;
float soapDistCm = -1;

bool lastPir = false;
unsigned long lastMotionMs = 0;

bool btnStable = HIGH, btnLastRaw = HIGH;
unsigned long btnChangedMs = 0;

unsigned long lastSensorMs = 0, lastLcdMs = 0, lastStatusMs = 0;

// ----------------------------------------------------------------------------
// Prototypes (keeps Arduino IDE / Tinkercad / ESP32 compilers happy)
// ----------------------------------------------------------------------------
void readSensors(unsigned long now);
#if HAS_GAS && GAS_MODE_MQ135
float readMqRs();
#endif
#if HAS_SOAP
float readDistanceCm();
float readSoapValue();
#endif
#if HAS_VISITORS
void pollPir(unsigned long now);
#endif
void addMotion(const char* source);
#if HAS_CLEAN_BTN
void pollCleanButton(unsigned long now);
#endif
void pollSerial();
#if HAS_IR
void pollIr();
#endif
void setChannel(uint8_t ch, const char* source);
void evaluateRules(unsigned long now);
bool compareValue(float value, CompareOp op, float threshold);
void setActuator(uint8_t pin, bool on, bool activeLow);
void setFan(bool on);
void raiseAlert(const Rule& rule);
void clearAlert(const Rule& rule);
bool anyAlertActive();
bool channelAlertActive(uint8_t ch);
void beep(unsigned int freqHz, unsigned int ms);
void resetVisitors(const char* source);
#if HAS_LCD
uint8_t findLcdAddress();
void lcdLine(uint8_t row, const char* text);
void updateDisplay(unsigned long now);
#endif
void printStatus(unsigned long now);
void printHelp();

// ============================================================================
void setup() {
#if HAS_FAN
  // Write the OFF level before switching to OUTPUT so the relay never blips on.
  digitalWrite(PIN_RELAY, RELAY_ACTIVE_LOW ? HIGH : LOW);
  pinMode(PIN_RELAY, OUTPUT);
#endif
#if HAS_FAN_LED
  pinMode(PIN_FAN_LED, OUTPUT);
  digitalWrite(PIN_FAN_LED, LOW);
#endif
#if HAS_ALERT_LED
  pinMode(PIN_ALERT_LED, OUTPUT);
  digitalWrite(PIN_ALERT_LED, LOW);
#endif
#if HAS_BUZZER
  pinMode(PIN_BUZZER, OUTPUT);
  digitalWrite(PIN_BUZZER, LOW);
#endif
#if HAS_SOAP
  pinMode(PIN_US_TRIG, OUTPUT);
  digitalWrite(PIN_US_TRIG, LOW);
  pinMode(PIN_US_ECHO, INPUT);
#endif
#if HAS_VISITORS
  pinMode(PIN_PIR, PIR_ACTIVE_LOW ? INPUT_PULLUP : INPUT);
#endif
#if HAS_CLEAN_BTN
  pinMode(PIN_CLEAN_BTN, INPUT_PULLUP);
#endif
  initExtraActuators();

  for (uint8_t i = 0; i < RULE_COUNT; i++) ruleActive[i] = false;

  Serial.begin(SERIAL_BAUD);
  Serial.println(F("=== Smart Restroom Monitor (Compiled DSL) ==="));
#if HAS_GAS
  if (WARMUP_MS > 0) {
    Serial.print(F("Gas sensor warm-up: "));
    Serial.print(WARMUP_MS / 1000UL);
    Serial.println(F(" s - gas readings ignored until then"));
  }
#endif
  printHelp();

#if HAS_IR
  IrReceiver.begin(PIN_IR);
#endif

#if HAS_LCD
  Wire.begin();
  uint8_t lcdAddr = findLcdAddress();
  if (lcdAddr == 0) {
    Serial.println(F("[LCD] NO I2C device found! Check SDA/SCL/VCC/GND"));
  } else {
    Serial.print(F("[LCD] found at I2C address 0x"));
    Serial.print(lcdAddr, HEX);
    Serial.println(F(" (PCF8574)"));
    lcd = new LiquidCrystal_I2C(lcdAddr, LCD_COLS, LCD_ROWS);
    lcd->init();
    lcd->backlight();
    lcd->setCursor(0, 0);
    lcd->print("Smart Restroom");
    lcd->setCursor(0, 1);
    lcd->print("System starting");
  }
#endif
}

void loop() {
  unsigned long now = millis();

  // Fast polling: never miss motion, button press, IR command, or serial input.
#if HAS_VISITORS
  pollPir(now);
#endif
#if HAS_CLEAN_BTN
  pollCleanButton(now);
#endif
#if HAS_IR
  pollIr();
#endif
  pollSerial();

  if (now - lastSensorMs >= SENSOR_PERIOD_MS) {
    lastSensorMs = now;
    readSensors(now);
    evaluateRules(now);
#if HAS_ALERT_LED
    digitalWrite(PIN_ALERT_LED, anyAlertActive() ? HIGH : LOW);
#endif
  }

#if HAS_LCD
  if (now - lastLcdMs >= LCD_PERIOD_MS) {
    lastLcdMs = now;
    updateDisplay(now);
  }
#endif

  if (now - lastStatusMs >= STATUS_PERIOD_MS) {
    lastStatusMs = now;
    printStatus(now);
  }
}

// ============================================================================
// Sensors
// ============================================================================
void readSensors(unsigned long now) {
#if HAS_GAS
  #if GAS_MODE_MQ135
  float rs = readMqRs();
  mqRs = (mqRs < 0) ? rs : (GAS_SMOOTHING * rs + (1.0f - GAS_SMOOTHING) * mqRs);
  if (now < WARMUP_MS) {
    sensorValid[S_AMMONIA] = false;
  } else {
    if (mqR0 < 0) {
      mqR0 = mqRs * pow(MQ_CLEAN_AIR_PPM / MQ_PARA, 1.0f / MQ_PARB);
      Serial.print(F("[MQ-135] calibrated: Rs="));
      Serial.print(mqRs, 3);
      Serial.print(F(" kOhm  R0="));
      Serial.print(mqR0, 3);
      Serial.print(F(" kOhm  (clean air = "));
      Serial.print(MQ_CLEAN_AIR_PPM, 0);
      Serial.println(F(" ppm)"));
    }
    float ppm = MQ_PARA * pow(mqRs / mqR0, -MQ_PARB);
    sensorValue[S_AMMONIA] = (ppm > MQ_MAX_PPM) ? MQ_MAX_PPM : ppm;
    sensorValid[S_AMMONIA] = true;
  }
  #else
  if (now < WARMUP_MS) {
    sensorValid[S_AMMONIA] = false;
  } else {
    int raw = analogRead(PIN_GAS);
    sensorValue[S_AMMONIA] = GAS_RANGE_MIN + (raw / ADC_MAX) * (GAS_RANGE_MAX - GAS_RANGE_MIN);
    sensorValid[S_AMMONIA] = true;
  }
  #endif
#endif

#if HAS_SOAP
  float soap = readSoapValue();
  if (soap >= 0) {
    sensorValue[S_SOAP] = soap;
    sensorValid[S_SOAP] = true;
  } else {
    sensorValid[S_SOAP] = false;  // no echo: avoid false LOW SOAP alert
  }
#endif

  sensorValue[S_VISITORS] = (float)visitorCount;
}

#if HAS_GAS && GAS_MODE_MQ135
float readMqRs() {
  long sum = 0;
  for (uint8_t i = 0; i < MQ_SAMPLES; i++) sum += analogRead(PIN_GAS);
  float adc = (float)sum / MQ_SAMPLES;
  if (adc < 1.0f) adc = 1.0f;
  if (adc > ADC_MAX - 1.0f) adc = ADC_MAX - 1.0f;
  return MQ_RL_KOHM * (ADC_MAX - adc) / adc;
}
#endif

#if HAS_SOAP
float readDistanceCm() {
  digitalWrite(PIN_US_TRIG, LOW);
  delayMicroseconds(2);
  digitalWrite(PIN_US_TRIG, HIGH);
  delayMicroseconds(10);
  digitalWrite(PIN_US_TRIG, LOW);
  unsigned long us = pulseIn(PIN_US_ECHO, HIGH, 25000UL);
  if (us == 0) return -1.0f;
  return us / 58.0f;
}

// Median of 3 pings -> fill percentage (if full/empty set) or raw cm.
float readSoapValue() {
  float d[3];
  uint8_t ok = 0;
  for (uint8_t i = 0; i < 3; i++) {
    float v = readDistanceCm();
    if (v > 0) d[ok++] = v;
  }
  if (ok == 0) { soapDistCm = -1.0f; return -1.0f; }

  float dist;
  if (ok == 3) {
    float a = d[0], b = d[1], c = d[2];
    dist = (a > b) ? ((b > c) ? b : ((a > c) ? c : a))
                   : ((a > c) ? a : ((b > c) ? c : b));
  } else if (ok == 2) {
    dist = (d[0] + d[1]) / 2.0f;
  } else {
    dist = d[0];
  }
  soapDistCm = dist;

  #if SOAP_USE_PCT
  float clamped = constrain(dist, SOAP_FULL_CM, SOAP_EMPTY_CM);
  return (SOAP_EMPTY_CM - clamped) / (SOAP_EMPTY_CM - SOAP_FULL_CM) * 100.0f;
  #else
  return dist;
  #endif
}
#endif

#if HAS_VISITORS
void pollPir(unsigned long now) {
  bool active = PIR_ACTIVE_LOW ? (digitalRead(PIN_PIR) == LOW) : (digitalRead(PIN_PIR) == HIGH);
  bool cooledDown = (motionCount == 0) || (now - lastMotionMs >= PIR_COOLDOWN_MS);
  if (active && !lastPir && cooledDown) {
    lastMotionMs = now;
    addMotion("PIR");
  }
  if (!active && lastPir) Serial.println(F("[PIR] ready for next detection"));
  lastPir = active;
}
#endif

void addMotion(const char* source) {
  motionCount++;
  visitorCount = motionCount / DETECTIONS_PER_VISITOR;
  sensorValue[S_VISITORS] = (float)visitorCount;
  Serial.print(F("[MOTION] detection #"));
  Serial.print(motionCount);
  Serial.print(F(" via "));
  Serial.print(source);
  if (motionCount % DETECTIONS_PER_VISITOR == 0) {
    Serial.print(F("  -> visitor #"));
    Serial.print(visitorCount);
    Serial.println(F(" done (in + out)"));
  } else {
    Serial.println(F("  (someone went in)"));
  }
}

#if HAS_CLEAN_BTN
void pollCleanButton(unsigned long now) {
  bool raw = digitalRead(PIN_CLEAN_BTN);
  if (raw != btnLastRaw) {
    btnLastRaw = raw;
    btnChangedMs = now;
  }
  if (now - btnChangedMs >= DEBOUNCE_MS && raw != btnStable) {
    btnStable = raw;
    if (btnStable == LOW) resetVisitors("button");
  }
}
#endif

void pollSerial() {
  while (Serial.available() > 0) {
    char c = Serial.read();
    switch (c) {
      case 'm': addMotion("serial"); break;
      case 'v':
        motionCount += DETECTIONS_PER_VISITOR;
        visitorCount = motionCount / DETECTIONS_PER_VISITOR;
        Serial.println(F("[TEST] +1 visitor"));
        break;
      case 'V':
        motionCount += 10 * DETECTIONS_PER_VISITOR;
        visitorCount = motionCount / DETECTIONS_PER_VISITOR;
        Serial.println(F("[TEST] +10 visitors"));
        break;
      case 'r': resetVisitors("serial"); break;
      case '1': setChannel(CH_VISITORS, "serial"); break;
      case '2': setChannel(CH_SOAP, "serial"); break;
      case '3': setChannel(CH_GAS, "serial"); break;
      case 'n': setChannel((currentChannel + 1) % CH_COUNT, "serial"); break;
      case 's': printStatus(millis()); break;
      case 'h': printHelp(); break;
      default: break;
    }
  }
}

#if HAS_IR
void pollIr() {
  int code = readIrButton();
  if (code < 0) return;
  if (code == IR_BTN_NEXT) setChannel((currentChannel + 1) % CH_COUNT, "IR");
  else if (code == IR_BTN_PREV) setChannel((currentChannel + CH_COUNT - 1) % CH_COUNT, "IR");
}
#endif

void setChannel(uint8_t ch, const char* source) {
  currentChannel = ch;
  Serial.print(F("[LCD] channel "));
  Serial.print(ch + 1);
  Serial.print(' ');
  Serial.print(CHANNEL_NAME[ch]);
  Serial.print(F(" via "));
  Serial.println(source);
#if HAS_LCD
  updateDisplay(millis());
  lastLcdMs = millis();
#endif
}

// ============================================================================
// Rule Engine
// ============================================================================
void evaluateRules(unsigned long now) {
  for (uint8_t i = 0; i < RULE_COUNT; i++) {
    const Rule& r = RULES[i];
    bool cond = sensorValid[r.sensor] && compareValue(sensorValue[r.sensor], r.op, r.threshold);
    bool wasActive = ruleActive[i];
    ruleActive[i] = cond;

    switch (r.action) {
      case ACT_FAN_ON:  if (cond) setFan(true); break;
      case ACT_FAN_OFF: if (cond && !fanBoost) setFan(false); break;

      case ACT_FAN_BOOST: {
        unsigned long durMs = r.boostMs > 0 ? r.boostMs : FAN_BOOST_MS;
        if (!fanBoost) {
          if (cond) {
            fanBoost = true;
            fanBoostStartMs = now;
            activeBoostMs = durMs;
            setFan(true);
            Serial.print(F("[FAN] BOOST locked ON for "));
            Serial.print(durMs / 1000UL);
            Serial.println(F(" s"));
          }
        } else if (now - fanBoostStartMs >= activeBoostMs) {
          if (cond) {
            fanBoostStartMs = now;
            activeBoostMs = durMs;
            Serial.println(F("[FAN] BOOST re-check: still high, extending"));
          } else {
            fanBoost = false;
            Serial.println(F("[FAN] BOOST over: back to normal rules"));
          }
        }
        break;
      }

      case ACT_ALERT:
        if (cond && !wasActive) raiseAlert(r);
        if (!cond && wasActive) clearAlert(r);
        break;

      case ACT_PIN_ON:
        if (cond && r.targetPin >= 0) setActuator((uint8_t)r.targetPin, true, r.targetActiveLow);
        break;

      case ACT_PIN_OFF:
        if (cond && r.targetPin >= 0) setActuator((uint8_t)r.targetPin, false, r.targetActiveLow);
        break;
    }
  }
}

bool compareValue(float value, CompareOp op, float threshold) {
  switch (op) {
    case OP_GT: return value >  threshold;
    case OP_LT: return value <  threshold;
    case OP_GE: return value >= threshold;
    case OP_LE: return value <= threshold;
  }
  return false;
}

void setActuator(uint8_t pin, bool on, bool activeLow) {
  bool level = activeLow ? !on : on;
  digitalWrite(pin, level ? HIGH : LOW);
}

void setFan(bool on) {
#if HAS_FAN
  if (on == fanOn) return;
  fanOn = on;
  setActuator(PIN_RELAY, on, RELAY_ACTIVE_LOW);
  #if HAS_FAN_LED
  digitalWrite(PIN_FAN_LED, on ? HIGH : LOW);
  #endif
  Serial.print(F("[FAN] "));
  Serial.print(on ? F("ON") : F("OFF"));
  Serial.print(F("  (gas="));
  Serial.print(sensorValue[S_AMMONIA], 0);
  Serial.println(F(" ppm)"));
#else
  (void)on;
#endif
}

void raiseAlert(const Rule& rule) {
  Serial.print(F("[ALERT] "));
  Serial.print(rule.message);
  Serial.print(F("  ("));
  Serial.print(rule.sensor == S_AMMONIA ? F("gas=") :
               rule.sensor == S_SOAP    ? F("soap=") : F("visitors="));
  Serial.print(sensorValue[rule.sensor], 0);
  Serial.print(rule.sensor == S_AMMONIA ? F(" ppm)") :
               rule.sensor == S_SOAP    ? F(" %)")   : F(")"));
  Serial.print(F("  -> see LCD channel "));
  Serial.println(channelOf(rule.sensor) + 1);
  beep(2000, 200);
}

void clearAlert(const Rule& rule) {
  Serial.print(F("[CLEAR] "));
  Serial.println(rule.message);
}

bool anyAlertActive() {
  for (uint8_t i = 0; i < RULE_COUNT; i++)
    if (RULES[i].action == ACT_ALERT && ruleActive[i]) return true;
  return false;
}

bool channelAlertActive(uint8_t ch) {
  for (uint8_t i = 0; i < RULE_COUNT; i++)
    if (RULES[i].action == ACT_ALERT && ruleActive[i] && channelOf(RULES[i].sensor) == ch)
      return true;
  return false;
}

// Timer-safe square wave so Timer2 stays free for IRremote.
void beep(unsigned int freqHz, unsigned int ms) {
#if HAS_BUZZER
  unsigned int halfUs = 500000UL / freqHz;
  unsigned long cycles = (unsigned long)freqHz * ms / 1000UL;
  for (unsigned long i = 0; i < cycles; i++) {
    digitalWrite(PIN_BUZZER, HIGH);
    delayMicroseconds(halfUs);
    digitalWrite(PIN_BUZZER, LOW);
    delayMicroseconds(halfUs);
  }
#else
  (void)freqHz; (void)ms;
#endif
}

void resetVisitors(const char* source) {
  motionCount = 0;
  visitorCount = 0;
  sensorValue[S_VISITORS] = 0;
  Serial.print(F("[CLEANED] visitor counter reset via "));
  Serial.println(source);
}

// ============================================================================
// Output: 3-Channel LCD Kiosk + Serial Log
// ============================================================================
#if HAS_LCD
uint8_t findLcdAddress() {
  // Try DSL-configured address first, then scan 0x08..0x77 (covers Tinkercad 0x20).
  Wire.beginTransmission(LCD_ADDR);
  if (Wire.endTransmission() == 0) return LCD_ADDR;
  for (uint8_t addr = 0x08; addr < 0x78; addr++) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) return addr;
  }
  return 0;
}

void lcdLine(uint8_t row, const char* text) {
  if (lcd == NULL) return;
  char buf[17];
  snprintf(buf, sizeof(buf), "%-16s", text);
  if (strcmp(buf, lcdShown[row]) == 0) return;
  strcpy(lcdShown[row], buf);
  lcd->setCursor(0, row);
  lcd->print(buf);
}

void updateDisplay(unsigned long now) {
  char l1[17], l2[17];

  // Row 1: channel title on the left, off-channel alerts (!123) on the right
  char flags[CH_COUNT + 2];
  uint8_t f = 0;
  for (uint8_t ch = 0; ch < CH_COUNT; ch++) {
    if (ch != currentChannel && channelAlertActive(ch)) {
      if (f == 0) flags[f++] = '!';
      flags[f++] = '1' + ch;
    }
  }
  flags[f] = '\0';

  switch (currentChannel) {
    case CH_VISITORS: snprintf(l1, sizeof(l1), "1:VISITORS"); break;
    case CH_SOAP:     snprintf(l1, sizeof(l1), "2:SOAP min%d%%", (int)SOAP_ALERT_PCT); break;
    case CH_GAS:      snprintf(l1, sizeof(l1), "3:ODOR >%d", (int)GAS_ALERT_PPM); break;
  }
  uint8_t len = strlen(l1);
  if (len > 16 - f) len = 16 - f;
  while (len < 16 - f) l1[len++] = ' ';
  strcpy(l1 + (16 - f), flags);

  // Row 2: live reading + status
  bool alert = channelAlertActive(currentChannel);
  switch (currentChannel) {
    case CH_VISITORS: {
      long shown = visitorCount > 999 ? 999 : visitorCount;
      snprintf(l2, sizeof(l2), alert ? "%ld/%d CLEAN NOW" : "%ld/%d visitors", shown, (int)VISITOR_ALERT);
      break;
    }
    case CH_SOAP: {
      if (!sensorValid[S_SOAP]) {
        snprintf(l2, sizeof(l2), "Sensor: no echo");
      } else if (alert) {
        snprintf(l2, sizeof(l2), "%d%% REFILL NOW!", (int)sensorValue[S_SOAP]);
      } else {
        int pct = (int)sensorValue[S_SOAP];
        int cm  = (int)(soapDistCm + 0.5f);
        char bar[7];
        uint8_t blocks = (pct * 6 + 50) / 100;
        for (uint8_t i = 0; i < 6; i++) bar[i] = i < blocks ? '#' : ' ';
        bar[6] = '\0';
        snprintf(l2, sizeof(l2), "%3d%% %s%3dcm", pct, bar, cm);
      }
      break;
    }
    case CH_GAS: {
      if (!sensorValid[S_AMMONIA]) {
        unsigned long left = now < WARMUP_MS ? (WARMUP_MS - now) / 1000UL + 1 : 0;
        snprintf(l2, sizeof(l2), "Warm-up %lus", left);
      } else if (fanBoost) {
        unsigned long el = now - fanBoostStartMs;
        unsigned long left = el < activeBoostMs ? (activeBoostMs - el) / 1000UL + 1 : 0;
        snprintf(l2, sizeof(l2), "%dppm BOOST%3lus", (int)sensorValue[S_AMMONIA], left);
      } else {
        snprintf(l2, sizeof(l2), "%dppm Fan:%s%s", (int)sensorValue[S_AMMONIA], fanOn ? "ON" : "OFF", alert ? " !" : "");
      }
      break;
    }
  }

  lcdLine(0, l1);
  lcdLine(1, l2);
}
#endif

void printStatus(unsigned long now) {
  Serial.print(F("t="));
  Serial.print(now / 1000.0f, 1);
  Serial.print(F("s  ch="));
  Serial.print(currentChannel + 1);
  Serial.print(F("  gas="));
  if (sensorValid[S_AMMONIA]) { Serial.print(sensorValue[S_AMMONIA], 0); Serial.print(F("ppm")); }
  else Serial.print(F("warming"));
  Serial.print(F("  soap="));
  if (sensorValid[S_SOAP]) { Serial.print(sensorValue[S_SOAP], 0); Serial.print(SOAP_USE_PCT ? '%' : ' '); }
  else Serial.print(F("--"));
  Serial.print(F("  motion="));
  Serial.print(motionCount);
  Serial.print(F("  visitors="));
  Serial.print(visitorCount);
  Serial.print(F("  fan="));
  Serial.print(fanOn ? F("ON") : F("OFF"));
  if (fanBoost) Serial.print(F("(BOOST)"));
  Serial.print(F("  alerts="));
  bool any = false;
  for (uint8_t i = 0; i < RULE_COUNT; i++) {
    if (RULES[i].action == ACT_ALERT && ruleActive[i]) {
      if (any) Serial.print(',');
      Serial.print(RULES[i].message);
      any = true;
    }
  }
  if (!any) Serial.print(F("none"));
  Serial.println();
}

void printHelp() {
  Serial.println(F("Commands: m=+1 motion  v=+1 visitor  V=+10  r=reset  s=status  h=help"));
  Serial.println(F("LCD:      1/2/3 = channel  n = next channel"));
}
