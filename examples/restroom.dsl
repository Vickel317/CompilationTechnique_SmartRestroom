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

rules {
    toggle warn_led by distance { on below NEAR; off above FAR; }
    toggle safe_led by distance { on above FAR; off below NEAR; }

    if distance < NEAR   { alert "OBJECT NEAR"; }
    if distance < DANGER { alert "TOO CLOSE"; }
}