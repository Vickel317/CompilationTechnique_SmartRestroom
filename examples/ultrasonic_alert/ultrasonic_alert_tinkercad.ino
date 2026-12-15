// Tinkercad version: devices.h pasted in, because Tinkercad sketches are one file.
// Generated from examples/ultrasonic_alert.dsl. Paste all of this into Tinkercad's Code panel (Text mode).

// DEVICES: the library that every generated sketch includes.
// There is one class for each kind of device in semantic.py (DEVICE_PROPS). The constructor takes
// the name, the unit, and then the properties in the same order as DEVICE_PROPS.

#include <Arduino.h>
#ifdef USE_LCD
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#endif
#ifdef USE_REMOTE
#include <IRremote.h>
#endif

#ifdef ESP32
const float ADC_MAX = 4095;           // the highest number analogRead() can give
#else
const float ADC_MAX = 1023;
#endif

const int NONE = -1;                  // a property that the program did not set

// Same order as CONFIG_PROPS in semantic.py.
struct Settings {
  unsigned long sensor_period, lcd_period, status_period, baud_rate;
  int ir_pin, clean_btn, ir_next, ir_prev;
};
extern Settings settings;

// Every device adds itself to a list, so the functions at the bottom work for any number of devices.
template <class T> struct Listed {
  static T* first;
  T* next = nullptr;
  Listed() {
    T** end = &first;
    while (*end) end = &(*end)->next;
    *end = static_cast<T*>(this);
  }
};
template <class T> T* Listed<T>::first = nullptr;

// ---------- sensors ----------

struct Sensor : Listed<Sensor> {
  const char* name;
  const char* unit;
  unsigned long warmup;
  float value = NAN;                  // NAN = no reading. Comparing with NAN is always false.

  Sensor(const char* name, const char* unit, unsigned long warmup) : name(name), unit(unit), warmup(warmup) {}
  virtual void start() {}
  virtual float read() { return value; }
  virtual void poll() {}              // runs all the time, for sensors that must not miss anything
  virtual void reset() {}             // the clean button was pressed
};

// MQ-135 gas sensor. The first reading counts as clean air.
struct gas_mq135 : Sensor {
  int pin; float clean_air, max_ppm, smoothing; int samples;
  float clean = 0, smooth = 0;        // sensor resistance in clean air, and now

  gas_mq135(const char* name, const char* unit, int pin, float clean_air, float max_ppm, float smoothing, int samples, unsigned long warmup)
    : Sensor(name, unit, warmup), pin(pin), clean_air(clean_air), max_ppm(max_ppm), smoothing(smoothing), samples(samples) {}

  float read() override {
    float raw = 0;
    for (int i = 0; i < samples; i++) raw += analogRead(pin);
    raw = constrain(raw / samples, 1, ADC_MAX - 1);
    float resistance = (ADC_MAX - raw) / raw;
    if (clean == 0) clean = smooth = resistance;
    smooth += smoothing * (resistance - smooth);
    float ppm = clean_air * pow(clean / smooth, 2.769);         // the curve of the MQ-135
    return ppm < max_ppm ? ppm : max_ppm;
  }
};

// Distance in cm, or how full the container is in % if the program gives "full" and "empty".
struct ultrasonic : Sensor {
  int trig, echo; float full, empty;

  ultrasonic(const char* name, const char* unit, int trig, int echo, float full, float empty, unsigned long warmup)
    : Sensor(name, unit, warmup), trig(trig), echo(echo), full(full), empty(empty) {}

  void start() override {
    pinMode(trig, OUTPUT);
    pinMode(echo, INPUT);
  }
  float read() override {
    digitalWrite(trig, HIGH);
    delayMicroseconds(10);
    digitalWrite(trig, LOW);
    float cm = pulseIn(echo, HIGH, 25000) / 58.0;
    if (cm == 0) return NAN;          // no echo
    if (full == NONE) return cm;
    float percent = 100 * (empty - cm) / (empty - full);
    return constrain(percent, 0, 100);
  }
};

// Any analog sensor whose voltage goes evenly from "low" to "high".
struct analog_mapped : Sensor {
  int pin; float low, high;

  analog_mapped(const char* name, const char* unit, int pin, float low, float high, unsigned long warmup)
    : Sensor(name, unit, warmup), pin(pin), low(low), high(high) {}

  float read() override { return low + analogRead(pin) / ADC_MAX * (high - low); }
};

// Counts people. "per_visitor = 2" means one visitor passes the sensor twice: in and out.
struct counter : Sensor {
  int pin, per_visitor; bool active_low; unsigned long cooldown, debounce;
  long count = 0;
  bool last_raw = false, active = false;
  unsigned long changed_at = 0, counted_at = 0;

  counter(const char* name, const char* unit, int pin, int per_visitor, bool active_low, unsigned long cooldown, unsigned long debounce)
    : Sensor(name, unit, 0), pin(pin), per_visitor(per_visitor), active_low(active_low), cooldown(cooldown), debounce(debounce) {}

  void start() override { pinMode(pin, active_low ? INPUT_PULLUP : INPUT); }
  void poll() override {
    bool raw = digitalRead(pin) == (active_low ? LOW : HIGH);
    if (raw != last_raw) changed_at = millis();
    last_raw = raw;
    if (raw == active || millis() - changed_at < debounce) return;
    active = raw;
    if (!active || (count > 0 && millis() - counted_at < cooldown)) return;
    count++;
    counted_at = millis();
  }
  float read() override { return count / per_visitor; }
  void reset() override { count = 0; }
};

// A pin with no other information: the raw analog number, or 0 and 1 if the pin is digital only.
struct generic_pin : Sensor {
  int pin;

  generic_pin(const char* name, const char* unit, int pin, unsigned long warmup) : Sensor(name, unit, warmup), pin(pin) {}

  bool is_analog() {
#ifdef ESP32
    return digitalPinToAnalogChannel(pin) >= 0;
#else
    return pin >= A0;
#endif
  }
  void start() override { pinMode(pin, INPUT); }
  float read() override { return is_analog() ? analogRead(pin) : digitalRead(pin); }
};

// ---------- alerts ----------

const char* alert_text = "";          // the alert to show on the LCD
bool alert_active = false;

struct Alert : Listed<Alert> {
  const char* message;
  bool raised = false, was_raised = false;

  Alert(const char* message) : message(message) {}
  void raise() { raised = true; }
};

// ---------- actuators ----------

// Anything that a pin switches on and off.
// "buzzer" and "alert_led" are special names: they also react to alerts.
struct digital : Listed<digital> {
  const char* name;
  int led, pin; bool active_low;
  bool wanted = false;                // what the rules asked for
  unsigned long hold_start = 0, hold_time = 0;                  // "on for 30 s"

  digital(const char* name, const char*, int led, int pin, bool active_low)
    : name(name), led(led), pin(pin), active_low(active_low) {}

  void on() { wanted = true; }
  void off() { wanted = false; }
  void on_for(unsigned long ms) {
    if (is_holding()) return;         // let the current time finish first
    hold_start = millis();
    hold_time = ms;
  }
  bool is_holding() {
    if (millis() - hold_start >= hold_time) hold_time = 0;
    return hold_time > 0;
  }
  bool is_named(const char* other) { return strcmp(name, other) == 0; }
  bool is_on() { return wanted || is_holding() || (alert_active && is_named("alert_led")); }

  void start() {
    write();                          // set "off" first, so a relay does not click on
    pinMode(pin, OUTPUT);
    if (led != NONE) pinMode(led, OUTPUT);
    write();
  }
  void write() {
    digitalWrite(pin, is_on() != active_low);
    if (led != NONE) digitalWrite(led, is_on());
  }
  void beep() {                       // 2000 Hz for 0.2 s
    for (int i = 0; i < 400; i++) {
      digitalWrite(pin, i % 2);
      delayMicroseconds(250);
    }
    write();
  }
};

#ifdef USE_LCD
struct lcd : Listed<lcd> {
  LiquidCrystal_I2C screen; unsigned int cols; int rows;

  lcd(const char*, const char*, int address, int cols, int rows) : screen(address, cols, rows), cols(cols), rows(rows) {}

  void start() {
    screen.init();
    screen.backlight();
  }
  void write(int row, String text) {
    if (row >= rows) return;
    while (text.length() < cols) text += " ";                   // spaces erase the old text
    screen.setCursor(0, row);
    screen.print(text.substring(0, cols));
  }
};
#endif

// ---------- the functions that the generated sketch calls ----------

int page = 0;                         // which sensor the LCD shows

// "gas: 712 ppm"
String describe(Sensor* s) {
  return String(s->name) + ": " + (isnan(s->value) ? String("--") : String(s->value, 0)) + " " + s->unit;
}

void print_status() {
  for (Sensor* s = Sensor::first; s; s = s->next) Serial.println(describe(s));
  for (digital* a = digital::first; a; a = a->next) Serial.println(String(a->name) + (a->is_on() ? ": on" : ": off"));
}

#ifdef USE_LCD
void show_lcd() {
  Sensor* shown = Sensor::first;
  for (int i = 0; i < page && shown; i++) shown = shown->next;
  for (lcd* a = lcd::first; a; a = a->next) {
    a->write(0, shown ? describe(shown) : String(""));
    a->write(1, alert_text);
  }
}
#endif

#ifdef USE_REMOTE
void read_remote() {
  if (!IrReceiver.decode()) return;
  int code = IrReceiver.decodedIRData.command;
  IrReceiver.resume();
  Serial.print("remote button 0x");
  Serial.println(code, HEX);

  int pages = 0;
  for (Sensor* s = Sensor::first; s; s = s->next) pages++;
  if (pages == 0) return;
  if (code == settings.ir_next) page = (page + 1) % pages;
  if (code == settings.ir_prev) page = (page + pages - 1) % pages;
}
#endif

// True once every "period" milliseconds.
bool is_time(unsigned long& last, unsigned long period) {
  if (millis() - last < period) return false;
  last = millis();
  return true;
}

void start_devices() {
  Serial.begin(settings.baud_rate);
  for (digital* a = digital::first; a; a = a->next) a->start();
  for (Sensor* s = Sensor::first; s; s = s->next) s->start();
#ifdef USE_LCD
  for (lcd* a = lcd::first; a; a = a->next) a->start();
#endif
#ifdef USE_REMOTE
  IrReceiver.begin(settings.ir_pin);
#endif
  if (settings.clean_btn != NONE) pinMode(settings.clean_btn, INPUT_PULLUP);
}

bool read_devices() {
  static unsigned long last_sensors = 0, last_status = 0;

  // Check these every time, so no visitor or button press is missed.
  for (Sensor* s = Sensor::first; s; s = s->next) s->poll();
  if (settings.clean_btn != NONE && digitalRead(settings.clean_btn) == LOW)
    for (Sensor* s = Sensor::first; s; s = s->next) s->reset();
#ifdef USE_REMOTE
  read_remote();
#endif
#ifdef USE_LCD
  static unsigned long last_lcd = 0;
  if (is_time(last_lcd, settings.lcd_period)) show_lcd();
#endif
  if (is_time(last_status, settings.status_period)) print_status();

  if (!is_time(last_sensors, settings.sensor_period)) return false;
  for (Sensor* s = Sensor::first; s; s = s->next)
    if (millis() >= s->warmup) s->value = s->read();
  return true;
}

void write_devices() {
  bool new_alert = false;
  alert_text = "";
  alert_active = false;
  for (Alert* a = Alert::first; a; a = a->next) {
    if (a->raised) {
      alert_text = a->message;
      alert_active = true;
      if (!a->was_raised) {
        new_alert = true;
        Serial.print("ALERT: ");
        Serial.println(a->message);
      }
    }
    a->was_raised = a->raised;
    a->raised = false;                // the next run of the rules raises it again if needed
  }
  for (digital* a = digital::first; a; a = a->next) {
    a->write();
    if (new_alert && a->is_named("buzzer")) a->beep();
  }
}

// ---------- generated from ultrasonic_alert.dsl ----------


Settings settings = {200, 500, 1000, 9600, NONE, NONE, 21, 7};

ultrasonic sensor_distance("distance", "cm", 9, 10, NONE, NONE, 0);
digital actuator_safe_led("safe_led", "", NONE, 11, false);
digital actuator_warn_led("warn_led", "", NONE, 12, false);
digital actuator_alert_led("alert_led", "", NONE, 13, false);
digital actuator_buzzer("buzzer", "", NONE, 8, false);
Alert alert_1("OBJECT NEAR");
Alert alert_2("TOO CLOSE");

void run_rules() {
  // line 30
  if (sensor_distance.value < 100.0) actuator_warn_led.on();
  if (sensor_distance.value > 110.0) actuator_warn_led.off();
  // line 31
  if (sensor_distance.value > 110.0) actuator_safe_led.on();
  if (sensor_distance.value < 100.0) actuator_safe_led.off();
  // line 33
  if (sensor_distance.value < 100.0) {
    alert_1.raise();
  }
  // line 34
  if (sensor_distance.value < 30.0) {
    alert_2.raise();
  }
}

void setup() {
  start_devices();
}

void loop() {
  if (read_devices()) {    // true when the sensors have new values
    run_rules();
    write_devices();
  }
}
