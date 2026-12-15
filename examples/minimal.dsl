// MINIMAL EXAMPLE: one gas sensor drives one fan.
// No config block, so every setting uses its default.

board uno;
board uno;

config {
    status_period = 10 s;
    baud_rate     = 57600;
}

sensor humidity { pin = A2; range = 0 .. 100 %; warmup = 2 s; }

actuator fan    { pin = D9; led = D10; }
actuator lamp   { pin = D13; }

rules {
    toggle fan by humidity { on above 70 %; off below 55 %; boost 90 s; }
    if humidity > 90 %     { lamp on; alert "HUMIDITY HIGH"; }
    if humidity < 60 %     { lamp off; }
}
