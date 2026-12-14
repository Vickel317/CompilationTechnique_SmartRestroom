// WRITE EXAMPLE PROGRAM

board uno;

config {
    sensor_period = 500 ms;
    ir_pin = D3;
    ir_next = 0x15;
    ir_prev = 0x07;
    clean_btn = D4;
}

const ODOR_LIMIT = 700 ppm;

sensor gas      { pin = A0; warmup = 5 s; clean_air = 420 ppm; }
sensor soap     { trig = D9; echo = D10; full = 2 cm; empty = 20 cm; }
sensor visitors { pin = D2; per_visitor = 2; }

actuator fan       { pin = D7; active_low = true; led = D8; }
actuator buzzer    { pin = D6; }
actuator alert_led { pin = D13; }
actuator lcd       { address = 0x27; }

rules {
    toggle fan by gas { on above ODOR_LIMIT; off below 600 ppm; boost 30 s; }
    if gas > ODOR_LIMIT { alert "HIGH ODOR"; }
    if soap < 10 %      { alert "LOW SOAP"; }
    if visitors > 50    { alert "CLEANING DUE"; }
}
