// ERROR EXAMPLE: this program parses, but the semantic analyzer rejects it.
// The analyzer keeps going after each mistake, so it reports all of them at once.

board uno;

config {
    ir_next = 0x15;
    ir_prev = 0x15;                         // ir_next and ir_prev use the same IR code
}

const LIMIT = 30 cm;

sensor gas  { pin = D4; }                   // a digital pin cannot be read as a gas sensor...
sensor odor { pin = A0; clean_air = 420 ppm; samples = 300; }   // samples is too high (max 255)
sensor soap { trig = D9; echo = D9; full = 20 cm; empty = 5 cm; }  // pin conflict, and full >= empty

actuator fan   { pin = D14; }               // the Uno has no D14
actuator lcd   { address = 0x90; }          // outside the 7-bit I2C range
actuator light { pin = D8; colour = true; } // unknown property

rules {
    toggle fan by odor { on above 600 ppm; off below 700 ppm; }  // "off" is on the wrong side of "on"
    if odor > LIMIT    { light on; }        // a cm constant compared with a ppm sensor
    if soap < 10 %     { lcd on; }          // an LCD cannot be switched on/off
    if smoke > 5 ppm   { alert "SMOKE"; }   // smoke was never declared
    if odor > 900 ppm  { light on for 5 s; }// only the fan can be switched on for a duration
    if gas > 1         { light off; }       // ...so rules cannot use it
}
