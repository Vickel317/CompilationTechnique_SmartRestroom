"""
PART 4: CODE GENERATOR (AnalyzedProgram -> Tinkercad / Arduino .ino sketch)

Compiles the validated Smart Restroom DSL program into:
  1. Board-specific pin constants & sensor/actuator settings
  2. User constants & the data-driven `const Rule RULES[]` table
  3. The hardware runtime engine loaded from `runtime_engine.ino`
"""

from pathlib import Path

from semantic import (
    BOARD_SPECS,
    ActuatorSymbol,
    AlertAction,
    AnalyzedProgram,
    IfRule,
    ResolvedThreshold,
    SensorSymbol,
    SwitchAction,
    ToggleRule,
)

RUNTIME_PATH = Path(__file__).with_name("runtime_engine.ino")
OP_MAP = {">": "OP_GT", "<": "OP_LT", ">=": "OP_GE", "<=": "OP_LE"}
DIR_OP = {"above": "OP_GT", "below": "OP_LT"}


def _cpp_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\").replace('"', '\\"')
        .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    )


def _fmt_float(val: int | float) -> str:
    fval = float(val)
    return f"{int(fval)}.0f" if fval.is_integer() else f"{fval}f"


class ArduinoCodeGenerator:
    def __init__(self, program: AnalyzedProgram):
        self.p = program
        self.lines: list[str] = []
        self.adc_max = BOARD_SPECS[program.board]["adc_max"]
        self._bind_devices()

    def _bind_devices(self) -> None:
        """Map declared DSL sensors/actuators onto runtime slots & enums."""
        sensors = list(self.p.symbols.sensors.values())
        actuators = list(self.p.symbols.actuators.values())

        self.gas_sensor = next((s for s in sensors if s.sensor_kind in ("gas_mq135", "analog_mapped")), None)
        self.soap_sensor = next((s for s in sensors if s.sensor_kind == "ultrasonic"), None)
        self.visitor_sensor = next((s for s in sensors if s.sensor_kind == "counter"), None)
        if self.gas_sensor is None:
            self.gas_sensor = next((s for s in sensors if s.sensor_kind == "generic_pin"), None)

        self.sensor_enum: dict[str, str] = {}
        if self.gas_sensor:     self.sensor_enum[self.gas_sensor.name] = "S_AMMONIA"
        if self.soap_sensor:    self.sensor_enum[self.soap_sensor.name] = "S_SOAP"
        if self.visitor_sensor: self.sensor_enum[self.visitor_sensor.name] = "S_VISITORS"

        # Identify primary fan (target of a toggle rule, or digital actuator named "fan")
        toggle_targets = [r.target for r in self.p.rules if isinstance(r, ToggleRule)]
        digital = [a for a in actuators if a.actuator_kind == "digital"]
        self.fan_act: ActuatorSymbol | None = (
            self.p.symbols.actuators[toggle_targets[0]] if toggle_targets
            else next((a for a in digital if a.name == "fan"), None)
        )
        self.buzzer_act = next((a for a in digital if a.name == "buzzer" and a is not self.fan_act), None)
        self.alert_led_act = next((a for a in digital if a.name == "alert_led" and a is not self.fan_act), None)
        self.lcd_act = next((a for a in actuators if a.actuator_kind == "lcd"), None)

        builtin = {a.name for a in (self.fan_act, self.buzzer_act, self.alert_led_act) if a}
        self.extra_actuators = [a for a in digital if a.name not in builtin]

    def _pin_macro(self, act_name: str) -> tuple[str, str]:
        if self.fan_act and act_name == self.fan_act.name:
            return "PIN_RELAY", "RELAY_ACTIVE_LOW"
        if self.buzzer_act and act_name == self.buzzer_act.name:
            return "PIN_BUZZER", "true" if self.buzzer_act.props["active_low"] else "false"
        if self.alert_led_act and act_name == self.alert_led_act.name:
            return "PIN_ALERT_LED", "true" if self.alert_led_act.props["active_low"] else "false"
        u = act_name.upper()
        return f"PIN_ACT_{u}", f"ACT_{u}_ACTIVE_LOW"

    def _th_expr(self, th: ResolvedThreshold) -> str:
        if th.const_name and self.p.symbols.consts[th.const_name].quantity.value == th.value:
            return f"CONST_{th.const_name.upper()}"
        return _fmt_float(th.value)

    def _alert_limit(self, sensor: SensorSymbol | None, default: float) -> float:
        if sensor is None:
            return default
        for r in self.p.rules:
            if isinstance(r, IfRule) and r.sensor == sensor.name and any(isinstance(a, AlertAction) for a in r.actions):
                return float(r.threshold.value)
        return default

    def emit(self, line: str = "") -> None:
        self.lines.append(line)

    def generate(self) -> str:
        self.lines = []
        self._emit_flags_and_includes()
        self._emit_pins()
        self._emit_settings_and_consts()
        self._emit_rules_table()
        self.emit()
        self.emit(RUNTIME_PATH.read_text(encoding="utf-8").rstrip())
        return "\n".join(self.lines).rstrip() + "\n"

    # ---------- Compiled Header Sections ----------

    def _emit_flags_and_includes(self) -> None:
        cfg = self.p.config
        has_ir = cfg.ir_pin is not None
        has_lcd = self.lcd_act is not None
        has_gas = self.gas_sensor is not None
        gas_mq = has_gas and self.gas_sensor.sensor_kind == "gas_mq135"
        has_soap = self.soap_sensor is not None
        soap_pct = has_soap and self.soap_sensor.props["full_cm"] is not None
        has_fan = self.fan_act is not None
        has_fan_led = has_fan and self.fan_act.props.get("led") is not None

        self.emit("// ============================================================")
        self.emit("// Auto-generated by Smart Restroom DSL Compiler")
        self.emit(f"// Target board : {self.p.board}  (ADC max: {self.adc_max})")
        self.emit("// ============================================================")
        self.emit()
        if has_ir:
            self.emit("#define DECODE_NEC")
            self.emit("#include <IRremote.h>")
        if has_lcd:
            self.emit("#include <Wire.h>")
            self.emit("#include <LiquidCrystal_I2C.h>")
        if has_ir or has_lcd:
            self.emit()

        flags = [
            ("HAS_IR", has_ir), ("HAS_LCD", has_lcd), ("HAS_GAS", has_gas), ("GAS_MODE_MQ135", gas_mq),
            ("HAS_SOAP", has_soap), ("SOAP_USE_PCT", soap_pct), ("HAS_VISITORS", self.visitor_sensor is not None),
            ("HAS_FAN", has_fan), ("HAS_FAN_LED", has_fan_led), ("HAS_BUZZER", self.buzzer_act is not None),
            ("HAS_ALERT_LED", self.alert_led_act is not None), ("HAS_CLEAN_BTN", cfg.clean_btn is not None),
        ]
        for name, val in flags:
            self.emit(f"#define {name} {1 if val else 0}")
        self.emit()

    def _emit_pins(self) -> None:
        cfg = self.p.config
        self.emit("// --- Compiled Pins ---")
        if cfg.ir_pin:        self.emit(f"const int PIN_IR = {cfg.ir_pin.arduino_expr}; // {cfg.ir_pin.name}")
        if self.gas_sensor:   self.emit(f"const uint8_t PIN_GAS = {self.gas_sensor.props['pin'].arduino_expr}; // {self.gas_sensor.props['pin'].name}")
        if self.soap_sensor:
            self.emit(f"const uint8_t PIN_US_TRIG = {self.soap_sensor.props['trig'].arduino_expr}; // {self.soap_sensor.props['trig'].name}")
            self.emit(f"const uint8_t PIN_US_ECHO = {self.soap_sensor.props['echo'].arduino_expr}; // {self.soap_sensor.props['echo'].name}")
        if self.visitor_sensor:
            self.emit(f"const uint8_t PIN_PIR = {self.visitor_sensor.props['pin'].arduino_expr}; // {self.visitor_sensor.props['pin'].name}")
        if cfg.clean_btn:     self.emit(f"const uint8_t PIN_CLEAN_BTN = {cfg.clean_btn.arduino_expr}; // {cfg.clean_btn.name}")
        if self.fan_act:
            self.emit(f"const uint8_t PIN_RELAY = {self.fan_act.props['pin'].arduino_expr}; // {self.fan_act.props['pin'].name}")
            if self.fan_act.props.get("led"):
                led = self.fan_act.props["led"]
                self.emit(f"const uint8_t PIN_FAN_LED = {led.arduino_expr}; // {led.name}")
        if self.buzzer_act:    self.emit(f"const uint8_t PIN_BUZZER = {self.buzzer_act.props['pin'].arduino_expr}; // {self.buzzer_act.props['pin'].name}")
        if self.alert_led_act: self.emit(f"const uint8_t PIN_ALERT_LED = {self.alert_led_act.props['pin'].arduino_expr}; // {self.alert_led_act.props['pin'].name}")
        for a in self.extra_actuators:
            u = a.name.upper()
            self.emit(f"const uint8_t PIN_ACT_{u} = {a.props['pin'].arduino_expr}; // {a.props['pin'].name}")
            self.emit(f"const bool ACT_{u}_ACTIVE_LOW = {'true' if a.props['active_low'] else 'false'};")
        self.emit()

    def _emit_settings_and_consts(self) -> None:
        cfg = self.p.config
        warmup_ms = self.gas_sensor.props.get("warmup_ms", 0) if self.gas_sensor else 0
        boost_ms = next((r.boost.duration_ms for r in self.p.rules if isinstance(r, ToggleRule) and r.boost), 30000)

        self.emit("// --- Compiled Settings ---")
        self.emit(f"const float ADC_MAX = {self.adc_max}.0f;")
        self.emit(f"const unsigned long SERIAL_BAUD      = {cfg.baud_rate}UL;")
        self.emit(f"const unsigned long SENSOR_PERIOD_MS = {cfg.sensor_period_ms}UL;")
        self.emit(f"const unsigned long LCD_PERIOD_MS    = {cfg.lcd_period_ms}UL;")
        self.emit(f"const unsigned long STATUS_PERIOD_MS = {cfg.status_period_ms}UL;")
        self.emit(f"const unsigned long DEBOUNCE_MS      = 50UL;")
        self.emit(f"const unsigned long WARMUP_MS        = {warmup_ms}UL;")
        self.emit(f"const unsigned long FAN_BOOST_MS     = {boost_ms}UL;")

        if self.gas_sensor:
            gp = self.gas_sensor.props
            if self.gas_sensor.sensor_kind == "gas_mq135":
                self.emit("const float MQ_RL_KOHM       = 1.0f;")
                self.emit("const float MQ_PARA          = 116.6020682f;")
                self.emit("const float MQ_PARB          = 2.769034857f;")
                self.emit(f"const float MQ_CLEAN_AIR_PPM = {_fmt_float(gp['clean_air_ppm'])};")
                self.emit(f"const float MQ_MAX_PPM       = {_fmt_float(gp['max_ppm'])};")
                self.emit(f"const uint8_t MQ_SAMPLES     = {gp['samples']};")
                self.emit(f"const float GAS_SMOOTHING    = {_fmt_float(gp['smoothing'])};")
            elif self.gas_sensor.sensor_kind == "analog_mapped":
                self.emit(f"const float GAS_RANGE_MIN    = {_fmt_float(gp['range'].low)};")
                self.emit(f"const float GAS_RANGE_MAX    = {_fmt_float(gp['range'].high)};")
            else:
                self.emit("const float GAS_RANGE_MIN    = 0.0f;")
                self.emit(f"const float GAS_RANGE_MAX    = {self.adc_max}.0f;")

        if self.soap_sensor and self.soap_sensor.props["full_cm"] is not None:
            self.emit(f"const float SOAP_FULL_CM     = {_fmt_float(self.soap_sensor.props['full_cm'])};")
            self.emit(f"const float SOAP_EMPTY_CM    = {_fmt_float(self.soap_sensor.props['empty_cm'])};")

        vp = self.visitor_sensor.props if self.visitor_sensor else {}
        self.emit(f"const uint8_t DETECTIONS_PER_VISITOR = {vp.get('per_visitor', 2)};")
        self.emit(f"const unsigned long PIR_COOLDOWN_MS  = {vp.get('cooldown_ms', 100)}UL;")
        self.emit(f"const bool PIR_ACTIVE_LOW            = {'true' if vp.get('active_low', False) else 'false'};")
        self.emit(f"const bool RELAY_ACTIVE_LOW          = {'true' if (self.fan_act and self.fan_act.props['active_low']) else 'false'};")

        if cfg.ir_pin:
            self.emit(f"const uint8_t IR_BTN_NEXT = 0x{cfg.ir_next:02X};")
            self.emit(f"const uint8_t IR_BTN_PREV = 0x{cfg.ir_prev:02X};")
        if self.lcd_act:
            lp = self.lcd_act.props
            self.emit(f"const uint8_t LCD_ADDR = 0x{lp['address']:02X};")
            self.emit(f"const uint8_t LCD_COLS = {lp['cols']};")
            self.emit(f"const uint8_t LCD_ROWS = {lp['rows']};")

        # LCD channel alert display thresholds derived from compiled rules
        self.emit(f"const float GAS_ALERT_PPM  = {_fmt_float(self._alert_limit(self.gas_sensor, 700.0))};")
        self.emit(f"const float SOAP_ALERT_PCT = {_fmt_float(self._alert_limit(self.soap_sensor, 10.0))};")
        self.emit(f"const float VISITOR_ALERT  = {_fmt_float(self._alert_limit(self.visitor_sensor, 50.0))};")

        if self.p.symbols.consts:
            self.emit()
            self.emit("// --- User Constants ---")
            for c in self.p.symbols.consts.values():
                note = f" // {c.quantity.unit}" if c.quantity.unit else ""
                self.emit(f"const float CONST_{c.name.upper()} = {_fmt_float(c.quantity.value)};{note}")
        self.emit()

    def _emit_rules_table(self) -> None:
        rows: list[str] = []
        for rule in self.p.rules:
            sid = self.sensor_enum.get(rule.sensor, "S_AMMONIA")
            if isinstance(rule, ToggleRule):
                is_fan = self.fan_act and rule.target == self.fan_act.name
                pin_expr, al_expr = self._pin_macro(rule.target)
                # Emit BOOST row BEFORE OFF row so boost lock takes priority
                if rule.boost and is_fan:
                    rows.append(
                        f'  {{ {sid}, {DIR_OP[rule.boost.dir]}, {self._th_expr(rule.boost.threshold)}, '
                        f'ACT_FAN_BOOST, "", -1, false, {rule.boost.duration_ms}UL }},'
                    )
                on_act = "ACT_FAN_ON" if is_fan else "ACT_PIN_ON"
                off_act = "ACT_FAN_OFF" if is_fan else "ACT_PIN_OFF"
                rows.append(f'  {{ {sid}, {DIR_OP[rule.on_dir]}, {self._th_expr(rule.on_threshold)}, {on_act}, "", {pin_expr}, {al_expr}, 0UL }},')
                rows.append(f'  {{ {sid}, {DIR_OP[rule.off_dir]}, {self._th_expr(rule.off_threshold)}, {off_act}, "", {pin_expr}, {al_expr}, 0UL }},')
            elif isinstance(rule, IfRule):
                op = OP_MAP[rule.op]
                th = self._th_expr(rule.threshold)
                for act in rule.actions:
                    if isinstance(act, AlertAction):
                        rows.append(f'  {{ {sid}, {op}, {th}, ACT_ALERT, "{_cpp_escape(act.message)}", -1, false, 0UL }},')
                    elif isinstance(act, SwitchAction):
                        is_fan = self.fan_act and act.target == self.fan_act.name
                        pin_expr, al_expr = self._pin_macro(act.target)
                        if is_fan and act.duration_ms:
                            rows.append(f'  {{ {sid}, {op}, {th}, ACT_FAN_BOOST, "", -1, false, {act.duration_ms}UL }},')
                        else:
                            act_enum = ("ACT_FAN_ON" if act.state == "on" else "ACT_FAN_OFF") if is_fan else ("ACT_PIN_ON" if act.state == "on" else "ACT_PIN_OFF")
                            rows.append(f'  {{ {sid}, {op}, {th}, {act_enum}, "", {pin_expr}, {al_expr}, 0UL }},')

        self.emit("// --- Compiled Rule Table ---")
        self.emit("enum SensorId   { S_AMMONIA, S_SOAP, S_VISITORS, S_COUNT };")
        self.emit("enum CompareOp  { OP_GT, OP_LT, OP_GE, OP_LE };")
        self.emit("enum ActionType { ACT_FAN_ON, ACT_FAN_OFF, ACT_FAN_BOOST, ACT_ALERT, ACT_PIN_ON, ACT_PIN_OFF };")
        self.emit()
        self.emit("struct Rule {")
        self.emit("  SensorId      sensor;")
        self.emit("  CompareOp     op;")
        self.emit("  float         threshold;")
        self.emit("  ActionType    action;")
        self.emit("  const char*   message;")
        self.emit("  int8_t        targetPin;")
        self.emit("  bool          targetActiveLow;")
        self.emit("  unsigned long boostMs;")
        self.emit("};")
        self.emit()
        self.emit("const Rule RULES[] = {")
        if rows:
            for r in rows:
                self.emit(r)
        else:
            self.emit('  { S_AMMONIA, OP_GT, 0.0f, ACT_ALERT, "", -1, false, 0UL },')
        self.emit("};")
        self.emit(f"const uint8_t RULE_COUNT = {len(rows)};")
        self.emit()
        self.emit("void initExtraActuators() {")
        for a in self.extra_actuators:
            u = a.name.upper()
            self.emit(f"  digitalWrite(PIN_ACT_{u}, ACT_{u}_ACTIVE_LOW ? HIGH : LOW);")
            self.emit(f"  pinMode(PIN_ACT_{u}, OUTPUT);")
        self.emit("}")


def generate_arduino(program: AnalyzedProgram) -> str:
    return ArduinoCodeGenerator(program).generate()
