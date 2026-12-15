// ESP32 EXAMPLE: the same restroom idea on an ESP32 board.
// ESP32 pins are written GPIO<n>. GPIO6..11 are flash pins and GPIO21/22 are taken by the LCD (I2C).

board esp32;

config {
    sensor_period = 1 s;
    lcd_period    = 750 ms;
    status_period = 5 s;
    baud_rate     = 115200;
    ir_pin        = GPIO15;
    ir_next       = 0x40;
    ir_prev       = 0x44;
    clean_btn     = GPIO4;
}

const ODOR_ON  = 650.5 ppm;
const ODOR_OFF = 500 ppm;
const BUSY     = 80;

sensor air      { pin = GPIO34; clean_air = 410 ppm; max = 5000 ppm; smoothing = 0.2; samples = 32; warmup = 1 min; }
sensor soap     { trig = GPIO5; echo = GPIO18; full = 3 cm; empty = 25.5 cm; }
sensor visitors { pin = GPIO19; per_visitor = 1; active_low = true; cooldown = 250 ms; debounce = 30 ms; }

actuator exhaust { pin = GPIO25; led = GPIO26; }
actuator buzzer  { pin = GPIO27; }
actuator lcd     { address = 0x3F; cols = 20; rows = 4; }

rules {
    // boost has its own, higher threshold here
    toggle exhaust by air { on above ODOR_ON; off below ODOR_OFF; boost above 1200 ppm for 1 min; }

    if air >= 1500 ppm   { buzzer on; alert "VERY HIGH ODOR"; }
    if air < ODOR_OFF    { buzzer off; }
    if soap <= 15 %      { alert "SOAP RUNNING LOW"; }
    if soap < 5 %        { buzzer on; alert "SOAP EMPTY"; }
    if visitors > BUSY   { exhaust on for 2 min; alert "CLEANING DUE"; }
}
