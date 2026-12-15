// ULTRASONIC ALERT EXAMPLE: a parking-style distance warning for Tinkercad.
// An HC-SR04 measures the distance in cm (no full/empty, so the unit is cm, not %).
//   far     (> 110 cm)  green LED
//   near    (< 100 cm)  yellow LED, alert "OBJECT NEAR"
//   danger  (<  30 cm)  alert "TOO CLOSE"
// "alert_led" and "buzzer" are special names: the red LED lights while any alert is active,
// and the piezo beeps once each time a new alert starts. No LCD, so alerts go to the Serial Monitor.
// No LCD and no IR remote, so the sketch needs no extra library and runs in Tinkercad.

board uno;

config {
    sensor_period = 200 ms;
    status_period = 1 s;
}

const NEAR   = 100 cm;
const FAR    = 110 cm;
const DANGER = 30 cm;

sensor distance { trig = D9; echo = D10; }

actuator safe_led  { pin = D11; }       // green
actuator warn_led  { pin = D12; }       // yellow
actuator alert_led { pin = D13; }       // red
actuator buzzer    { pin = D8; }        // piezo

rules {
    // the 10 cm gap between NEAR and FAR stops the LEDs flickering at the edge
    toggle warn_led by distance { on below NEAR; off above FAR; }
    toggle safe_led by distance { on above FAR; off below NEAR; }

    if distance < NEAR   { alert "OBJECT NEAR"; }
    if distance < DANGER { alert "TOO CLOSE"; }
}
