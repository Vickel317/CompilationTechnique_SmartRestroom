#define USE_LCD
#define USE_REMOTE
#include "devices.h"

Settings settings = {500, 500, 2000, 9600, 3, 4, 21, 7};

gas_mq135 sensor_gas("gas", "ppm", A0, 420.0, 9999.0, 0.3, 16, 5000);
ultrasonic sensor_soap("soap", "%", 9, 10, 2.0, 20.0, 0);
counter sensor_visitors("visitors", "", 2, 2, false, 100, 50);
digital actuator_fan("fan", "", 8, 7, true);
digital actuator_buzzer("buzzer", "", NONE, 6, false);
digital actuator_alert_led("alert_led", "", NONE, 13, false);
lcd actuator_lcd("lcd", "", 39, 16, 2);
Alert alert_1("HIGH ODOR");
Alert alert_2("LOW SOAP");
Alert alert_3("CLEANING DUE");

void run_rules() {
  // line 25
  if (sensor_gas.value > 4673269.0) actuator_fan.on();
  if (sensor_gas.value < 600.0) actuator_fan.off();
  if (sensor_gas.value > 4673269.0) actuator_fan.on_for(30000);
  // line 26
  if (sensor_gas.value > 4673269.0) {
    alert_1.raise();
  }
  // line 27
  if (sensor_soap.value < 10.0) {
    alert_2.raise();
  }
  // line 28
  if (sensor_visitors.value > 50.0) {
    alert_3.raise();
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
