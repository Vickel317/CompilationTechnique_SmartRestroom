#include "devices.h"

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
