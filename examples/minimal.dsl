// MINIMAL EXAMPLE: one gas sensor drives one fan.
// No config block, so every setting uses its default.

board uno;

sensor gas { pin = A0; clean_air = 400 ppm; }

actuator fan { pin = D7; }

rules {
    toggle fan by gas { on above 800 ppm; off below 650 ppm; }
}
