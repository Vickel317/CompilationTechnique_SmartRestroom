#include "devices.h"

Settings settings = {500, 500, 2000, 9600, NONE, NONE, 21, 7};


void run_rules() {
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
