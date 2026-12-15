#include "devices.h"

Settings settings = {500, 500, 10000, 57600, NONE, NONE, 21, 7};

analog_mapped sensor_humidity("humidity", "%", A2, 0.0, 100.0, 2000);
digital actuator_fan("fan", "", 10, 9, false);
digital actuator_lamp("lamp", "", NONE, 13, false);
Alert alert_1("HUMIDITY HIGH");

void run_rules() {
  // line 17
  if (sensor_humidity.value > 70.0) actuator_fan.on();
  if (sensor_humidity.value < 55.0) actuator_fan.off();
  if (sensor_humidity.value > 70.0) actuator_fan.on_for(90000);
  // line 18
  if (sensor_humidity.value > 90.0) {
    actuator_lamp.on();
    alert_1.raise();
  }
  // line 19
  if (sensor_humidity.value < 60.0) {
    actuator_lamp.off();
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
