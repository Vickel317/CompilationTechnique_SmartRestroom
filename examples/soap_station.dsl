// SOAP STATION EXAMPLE: no gas sensor.
// The ultrasonic sensor has no full/empty, so it reports the distance in cm instead of a fill level in %.
// The fan has no toggle rule, so "fan" is found by its name.

board uno;

config {
    sensor_period = 250 ms;
    clean_btn     = D2;
}

sensor dispenser { trig = D11; echo = D12; warmup = 200 ms; }
sensor door      { pin = D3; per_visitor = 2; debounce = 20 ms; }

actuator fan     { pin = D5; active_low = true; }
actuator refill  { pin = D6; }
actuator lcd     { address = 0x27; }

rules {
    // a longer distance to the soap means less soap is left
    if dispenser > 18 cm  { refill on; alert "REFILL SOAP"; }
    if dispenser < 6 cm   { refill off; }
    if door >= 30         { fan on for 45 s; }
    if door > 100         { alert "CLEAN NOW"; }
}
