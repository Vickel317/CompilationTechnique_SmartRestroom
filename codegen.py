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
    PinRef,
    ResolvedThreshold,
    SensorSymbol,
    SwitchAction,
    ToggleRule,
)

RUNTIME_PATH = Path(__file__).with_name("runtime_engine.ino")
RELOP_TO_ENUM = {">": "OP_GT", "<": "OP_LT", ">=": "OP_GE", "<=": "OP_LE"}
DIRECTION_TO_ENUM = {"above": "OP_GT", "below": "OP_LT"}
DEFAULT_FAN_BOOST_MS = 30000

RULE_TYPE_DECLARATIONS = (
    "// --- Compiled Rule Table ---",
    "enum SensorId   { S_AMMONIA, S_SOAP, S_VISITORS, S_COUNT };",
    "enum CompareOp  { OP_GT, OP_LT, OP_GE, OP_LE };",
    "enum ActionType { ACT_FAN_ON, ACT_FAN_OFF, ACT_FAN_BOOST, ACT_ALERT, ACT_PIN_ON, ACT_PIN_OFF };",
    "",
    "struct Rule {",
    "  SensorId      sensor;",
    "  CompareOp     op;",
    "  float         threshold;",
    "  ActionType    action;",
    "  const char*   message;",
    "  int8_t        targetPin;",
    "  bool          targetActiveLow;",
    "  unsigned long boostMs;",
    "};",
    "",
)


# ------------------------------------------------------------
# C++ FORMATTING HELPERS
# ------------------------------------------------------------

def _cpp_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\").replace('"', '\\"')
        .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    )


def _cpp_float_literal(val: int | float) -> str:
    fval = float(val)
    if fval.is_integer():
        return f"{int(fval)}.0f"
    return f"{fval}f"


def _cpp_bool(flag: bool) -> str:
    return "true" if flag else "false"


def _rule_row(
    sensor_id: str, op: str, threshold: str, action: str,
    message: str = "", target_pin: str = "-1", active_low: str = "false", boost_ms: int = 0,
) -> str:
    """One `Rule` initializer line of the RULES[] table. `message` must already be C++-escaped."""
    return f'  {{ {sensor_id}, {op}, {threshold}, {action}, "{message}", {target_pin}, {active_low}, {boost_ms}UL }},'


def _switch_action_enum(is_fan: bool, state: str) -> str:
    device = "FAN" if is_fan else "PIN"
    level = "ON" if state == "on" else "OFF"
    return f"ACT_{device}_{level}"


# ------------------------------------------------------------
# DEVICE SELECTION HELPERS
# ------------------------------------------------------------

def _first_sensor_of_kind(sensors: list[SensorSymbol], kinds: tuple[str, ...]) -> SensorSymbol | None:
    return next((s for s in sensors if s.sensor_kind in kinds), None)


def _first_named(
    actuators: list[ActuatorSymbol], name: str, excluding: ActuatorSymbol | None,
) -> ActuatorSymbol | None:
    return next((a for a in actuators if a.name == name and a is not excluding), None)


def _is_alert_rule_on(rule: IfRule | ToggleRule, sensor_name: str) -> bool:
    if not isinstance(rule, IfRule) or rule.sensor != sensor_name:
        return False
    return any(isinstance(a, AlertAction) for a in rule.actions)


# ------------------------------------------------------------
# CODE GENERATOR
# ------------------------------------------------------------

class ArduinoCodeGenerator:
    def __init__(self, program: AnalyzedProgram):
        self.program = program
        self.lines: list[str] = []
        self.adc_max = BOARD_SPECS[program.board]["adc_max"]
        self._bind_sensors()
        self._bind_actuators()

    # ---------- Device binding ----------
    # The runtime has fixed slots (one gas, one soap, one visitor sensor; a fan, buzzer, alert LED
    # and LCD). These methods pick which declared DSL device fills each slot.

    def _bind_sensors(self) -> None:
        sensors = list(self.program.symbols.sensors.values())
        self.gas_sensor = _first_sensor_of_kind(sensors, ("gas_mq135", "analog_mapped"))
        if self.gas_sensor is None:
            self.gas_sensor = _first_sensor_of_kind(sensors, ("generic_pin",))
        self.soap_sensor = _first_sensor_of_kind(sensors, ("ultrasonic",))
        self.visitor_sensor = _first_sensor_of_kind(sensors, ("counter",))

        self.sensor_enum: dict[str, str] = {}
        slots = ((self.gas_sensor, "S_AMMONIA"), (self.soap_sensor, "S_SOAP"), (self.visitor_sensor, "S_VISITORS"))
        for sensor, enum_name in slots:
            if sensor is not None:
                self.sensor_enum[sensor.name] = enum_name

    def _bind_actuators(self) -> None:
        actuators = list(self.program.symbols.actuators.values())
        digital = [a for a in actuators if a.actuator_kind == "digital"]
        self.fan_act = self._select_fan(digital)
        self.buzzer_act = _first_named(digital, "buzzer", excluding=self.fan_act)
        self.alert_led_act = _first_named(digital, "alert_led", excluding=self.fan_act)
        self.lcd_act = next((a for a in actuators if a.actuator_kind == "lcd"), None)

        slotted = (self.fan_act, self.buzzer_act, self.alert_led_act)
        slotted_names = {a.name for a in slotted if a is not None}
        self.extra_actuators = [a for a in digital if a.name not in slotted_names]

    def _select_fan(self, digital: list[ActuatorSymbol]) -> ActuatorSymbol | None:
        """The fan is the target of the first toggle rule, else the digital actuator named "fan"."""
        toggle_targets = [r.target for r in self.program.rules if isinstance(r, ToggleRule)]
        if toggle_targets:
            return self.program.symbols.actuators[toggle_targets[0]]
        return next((a for a in digital if a.name == "fan"), None)

    def _is_fan(self, actuator_name: str) -> bool:
        return self.fan_act is not None and actuator_name == self.fan_act.name

    def _soap_reports_percent(self) -> bool:
        return self.soap_sensor is not None and self.soap_sensor.props["full_cm"] is not None

    # ---------- Expression lookups ----------

    def _sensor_id(self, sensor_name: str) -> str:
        # A sensor that fills no runtime slot is read through the gas slot.
        return self.sensor_enum.get(sensor_name, "S_AMMONIA")

    def _switch_target_macros(self, actuator_name: str) -> tuple[str, str]:
        """Return the (pin, active-low) C++ expressions a rule row uses to drive `actuator_name`."""
        if self._is_fan(actuator_name):
            return "PIN_RELAY", "RELAY_ACTIVE_LOW"
        if self.buzzer_act is not None and actuator_name == self.buzzer_act.name:
            return "PIN_BUZZER", _cpp_bool(self.buzzer_act.props["active_low"])
        if self.alert_led_act is not None and actuator_name == self.alert_led_act.name:
            return "PIN_ALERT_LED", _cpp_bool(self.alert_led_act.props["active_low"])
        upper = actuator_name.upper()
        return f"PIN_ACT_{upper}", f"ACT_{upper}_ACTIVE_LOW"

    def _threshold_expr(self, threshold: ResolvedThreshold) -> str:
        # A constant converted to another unit no longer equals its CONST_ value, so it is emitted as a literal.
        if threshold.const_name:
            const_value = self.program.symbols.consts[threshold.const_name].quantity.value
            if const_value == threshold.value:
                return f"CONST_{threshold.const_name.upper()}"
        return _cpp_float_literal(threshold.value)

    def _first_alert_threshold(self, sensor: SensorSymbol | None, default: float) -> float:
        if sensor is None:
            return default
        for rule in self.program.rules:
            if _is_alert_rule_on(rule, sensor.name):
                return float(rule.threshold.value)
        return default

    def _first_toggle_boost_ms(self) -> int:
        for rule in self.program.rules:
            if isinstance(rule, ToggleRule) and rule.boost is not None:
                return rule.boost.duration_ms
        return DEFAULT_FAN_BOOST_MS

    # ---------- Output ----------

    def emit(self, line: str = "") -> None:
        self.lines.append(line)

    def generate(self) -> str:
        self.lines = []
        self._emit_banner()
        self._emit_includes()
        self._emit_feature_flags()
        self._emit_pins()
        self._emit_settings()
        self._emit_user_constants()
        self._emit_rules_table()
        self.emit()
        self.emit(RUNTIME_PATH.read_text(encoding="utf-8").rstrip())
        return "\n".join(self.lines).rstrip() + "\n"

    # ---------- Header: banner, includes, feature flags ----------

    def _emit_banner(self) -> None:
        self.emit("// ============================================================")
        self.emit("// Auto-generated by Smart Restroom DSL Compiler")
        self.emit(f"// Target board : {self.program.board}  (ADC max: {self.adc_max})")
        self.emit("// ============================================================")
        self.emit()

    def _emit_includes(self) -> None:
        has_ir = self.program.config.ir_pin is not None
        has_lcd = self.lcd_act is not None
        if has_ir:
            self.emit("#define DECODE_NEC")
            self.emit("#include <IRremote.h>")
        if has_lcd:
            self.emit("#include <Wire.h>")
            self.emit("#include <LiquidCrystal_I2C.h>")
        if has_ir or has_lcd:
            self.emit()

    def _emit_feature_flags(self) -> None:
        for name, enabled in self._feature_flags():
            self.emit(f"#define {name} {1 if enabled else 0}")
        self.emit()

    def _feature_flags(self) -> list[tuple[str, bool]]:
        cfg = self.program.config
        gas = self.gas_sensor
        fan = self.fan_act
        return [
            ("HAS_IR", cfg.ir_pin is not None),
            ("HAS_LCD", self.lcd_act is not None),
            ("HAS_GAS", gas is not None),
            ("GAS_MODE_MQ135", gas is not None and gas.sensor_kind == "gas_mq135"),
            ("HAS_SOAP", self.soap_sensor is not None),
            ("SOAP_USE_PCT", self._soap_reports_percent()),
            ("HAS_VISITORS", self.visitor_sensor is not None),
            ("HAS_FAN", fan is not None),
            ("HAS_FAN_LED", fan is not None and fan.props.get("led") is not None),
            ("HAS_BUZZER", self.buzzer_act is not None),
            ("HAS_ALERT_LED", self.alert_led_act is not None),
            ("HAS_CLEAN_BTN", cfg.clean_btn is not None),
        ]

    # ---------- Pins ----------

    def _emit_pin_const(self, const_name: str, pin: PinRef, c_type: str = "uint8_t") -> None:
        self.emit(f"const {c_type} {const_name} = {pin.arduino_expr}; // {pin.name}")

    def _emit_pins(self) -> None:
        cfg = self.program.config
        self.emit("// --- Compiled Pins ---")
        if cfg.ir_pin is not None:
            self._emit_pin_const("PIN_IR", cfg.ir_pin, c_type="int")
        if self.gas_sensor is not None:
            self._emit_pin_const("PIN_GAS", self.gas_sensor.props["pin"])
        if self.soap_sensor is not None:
            self._emit_pin_const("PIN_US_TRIG", self.soap_sensor.props["trig"])
            self._emit_pin_const("PIN_US_ECHO", self.soap_sensor.props["echo"])
        if self.visitor_sensor is not None:
            self._emit_pin_const("PIN_PIR", self.visitor_sensor.props["pin"])
        if cfg.clean_btn is not None:
            self._emit_pin_const("PIN_CLEAN_BTN", cfg.clean_btn)
        if self.fan_act is not None:
            self._emit_fan_pins()
        if self.buzzer_act is not None:
            self._emit_pin_const("PIN_BUZZER", self.buzzer_act.props["pin"])
        if self.alert_led_act is not None:
            self._emit_pin_const("PIN_ALERT_LED", self.alert_led_act.props["pin"])
        for actuator in self.extra_actuators:
            self._emit_extra_actuator_pin(actuator)
        self.emit()

    def _emit_fan_pins(self) -> None:
        self._emit_pin_const("PIN_RELAY", self.fan_act.props["pin"])
        led = self.fan_act.props.get("led")
        if led:
            self._emit_pin_const("PIN_FAN_LED", led)

    def _emit_extra_actuator_pin(self, actuator: ActuatorSymbol) -> None:
        upper = actuator.name.upper()
        self._emit_pin_const(f"PIN_ACT_{upper}", actuator.props["pin"])
        self.emit(f"const bool ACT_{upper}_ACTIVE_LOW = {_cpp_bool(actuator.props['active_low'])};")

    # ---------- Settings ----------

    def _emit_settings(self) -> None:
        self.emit("// --- Compiled Settings ---")
        self._emit_timing_settings()
        self._emit_gas_settings()
        self._emit_soap_settings()
        self._emit_visitor_settings()
        self._emit_relay_setting()
        self._emit_ir_settings()
        self._emit_lcd_settings()
        self._emit_alert_display_thresholds()

    def _emit_timing_settings(self) -> None:
        cfg = self.program.config
        warmup_ms = 0
        if self.gas_sensor is not None:
            warmup_ms = self.gas_sensor.props.get("warmup_ms", 0)
        self.emit(f"const float ADC_MAX = {self.adc_max}.0f;")
        self.emit(f"const unsigned long SERIAL_BAUD      = {cfg.baud_rate}UL;")
        self.emit(f"const unsigned long SENSOR_PERIOD_MS = {cfg.sensor_period_ms}UL;")
        self.emit(f"const unsigned long LCD_PERIOD_MS    = {cfg.lcd_period_ms}UL;")
        self.emit(f"const unsigned long STATUS_PERIOD_MS = {cfg.status_period_ms}UL;")
        self.emit("const unsigned long DEBOUNCE_MS      = 50UL;")
        self.emit(f"const unsigned long WARMUP_MS        = {warmup_ms}UL;")
        self.emit(f"const unsigned long FAN_BOOST_MS     = {self._first_toggle_boost_ms()}UL;")

    def _emit_gas_settings(self) -> None:
        if self.gas_sensor is None:
            return
        props = self.gas_sensor.props
        if self.gas_sensor.sensor_kind == "gas_mq135":
            self._emit_mq135_settings(props)
        elif self.gas_sensor.sensor_kind == "analog_mapped":
            self._emit_gas_range(props["range"].low, props["range"].high)
        else:
            self._emit_gas_range(0, self.adc_max)

    def _emit_mq135_settings(self, props: dict) -> None:
        self.emit("const float MQ_RL_KOHM       = 1.0f;")
        self.emit("const float MQ_PARA          = 116.6020682f;")
        self.emit("const float MQ_PARB          = 2.769034857f;")
        self.emit(f"const float MQ_CLEAN_AIR_PPM = {_cpp_float_literal(props['clean_air_ppm'])};")
        self.emit(f"const float MQ_MAX_PPM       = {_cpp_float_literal(props['max_ppm'])};")
        self.emit(f"const uint8_t MQ_SAMPLES     = {props['samples']};")
        self.emit(f"const float GAS_SMOOTHING    = {_cpp_float_literal(props['smoothing'])};")

    def _emit_gas_range(self, low: int | float, high: int | float) -> None:
        self.emit(f"const float GAS_RANGE_MIN    = {_cpp_float_literal(low)};")
        self.emit(f"const float GAS_RANGE_MAX    = {_cpp_float_literal(high)};")

    def _emit_soap_settings(self) -> None:
        if not self._soap_reports_percent():
            return
        props = self.soap_sensor.props
        self.emit(f"const float SOAP_FULL_CM     = {_cpp_float_literal(props['full_cm'])};")
        self.emit(f"const float SOAP_EMPTY_CM    = {_cpp_float_literal(props['empty_cm'])};")

    def _emit_visitor_settings(self) -> None:
        # Without a visitor sensor the runtime still needs these, so defaults are emitted.
        props = self.visitor_sensor.props if self.visitor_sensor is not None else {}
        self.emit(f"const uint8_t DETECTIONS_PER_VISITOR = {props.get('per_visitor', 2)};")
        self.emit(f"const unsigned long PIR_COOLDOWN_MS  = {props.get('cooldown_ms', 100)}UL;")
        self.emit(f"const bool PIR_ACTIVE_LOW            = {_cpp_bool(props.get('active_low', False))};")

    def _emit_relay_setting(self) -> None:
        relay_active_low = self.fan_act is not None and self.fan_act.props["active_low"]
        self.emit(f"const bool RELAY_ACTIVE_LOW          = {_cpp_bool(relay_active_low)};")

    def _emit_ir_settings(self) -> None:
        cfg = self.program.config
        if cfg.ir_pin is None:
            return
        self.emit(f"const uint8_t IR_BTN_NEXT = 0x{cfg.ir_next:02X};")
        self.emit(f"const uint8_t IR_BTN_PREV = 0x{cfg.ir_prev:02X};")

    def _emit_lcd_settings(self) -> None:
        if self.lcd_act is None:
            return
        props = self.lcd_act.props
        self.emit(f"const uint8_t LCD_ADDR = 0x{props['address']:02X};")
        self.emit(f"const uint8_t LCD_COLS = {props['cols']};")
        self.emit(f"const uint8_t LCD_ROWS = {props['rows']};")

    def _emit_alert_display_thresholds(self) -> None:
        # The LCD channels show the first alert threshold declared for each sensor.
        gas_alert = self._first_alert_threshold(self.gas_sensor, 700.0)
        soap_alert = self._first_alert_threshold(self.soap_sensor, 10.0)
        visitor_alert = self._first_alert_threshold(self.visitor_sensor, 50.0)
        self.emit(f"const float GAS_ALERT_PPM  = {_cpp_float_literal(gas_alert)};")
        self.emit(f"const float SOAP_ALERT_PCT = {_cpp_float_literal(soap_alert)};")
        self.emit(f"const float VISITOR_ALERT  = {_cpp_float_literal(visitor_alert)};")

    def _emit_user_constants(self) -> None:
        consts = self.program.symbols.consts
        if consts:
            self.emit()
            self.emit("// --- User Constants ---")
            for const in consts.values():
                unit_note = f" // {const.quantity.unit}" if const.quantity.unit else ""
                self.emit(f"const float CONST_{const.name.upper()} = {_cpp_float_literal(const.quantity.value)};{unit_note}")
        self.emit()

    # ---------- Rule table ----------

    def _emit_rules_table(self) -> None:
        rows = self._rule_rows()
        for line in RULE_TYPE_DECLARATIONS:
            self.emit(line)
        self._emit_rule_array(rows)
        self._emit_init_extra_actuators()

    def _rule_rows(self) -> list[str]:
        rows: list[str] = []
        for rule in self.program.rules:
            if isinstance(rule, ToggleRule):
                rows.extend(self._toggle_rule_rows(rule))
            elif isinstance(rule, IfRule):
                rows.extend(self._if_rule_rows(rule))
        return rows

    def _toggle_rule_rows(self, rule: ToggleRule) -> list[str]:
        sensor_id = self._sensor_id(rule.sensor)
        is_fan = self._is_fan(rule.target)
        pin_expr, active_low_expr = self._switch_target_macros(rule.target)
        rows = []
        # The BOOST row comes before the OFF row so the boost lock takes priority at runtime.
        if rule.boost is not None and is_fan:
            rows.append(_rule_row(
                sensor_id, DIRECTION_TO_ENUM[rule.boost.dir], self._threshold_expr(rule.boost.threshold),
                "ACT_FAN_BOOST", boost_ms=rule.boost.duration_ms,
            ))
        rows.append(_rule_row(
            sensor_id, DIRECTION_TO_ENUM[rule.on_dir], self._threshold_expr(rule.on_threshold),
            _switch_action_enum(is_fan, "on"), target_pin=pin_expr, active_low=active_low_expr,
        ))
        rows.append(_rule_row(
            sensor_id, DIRECTION_TO_ENUM[rule.off_dir], self._threshold_expr(rule.off_threshold),
            _switch_action_enum(is_fan, "off"), target_pin=pin_expr, active_low=active_low_expr,
        ))
        return rows

    def _if_rule_rows(self, rule: IfRule) -> list[str]:
        sensor_id = self._sensor_id(rule.sensor)
        op = RELOP_TO_ENUM[rule.op]
        threshold = self._threshold_expr(rule.threshold)
        rows = []
        for action in rule.actions:
            if isinstance(action, AlertAction):
                rows.append(_rule_row(sensor_id, op, threshold, "ACT_ALERT", message=_cpp_escape(action.message)))
            elif isinstance(action, SwitchAction):
                rows.append(self._switch_action_row(sensor_id, op, threshold, action))
        return rows

    def _switch_action_row(self, sensor_id: str, op: str, threshold: str, action: SwitchAction) -> str:
        is_fan = self._is_fan(action.target)
        if is_fan and action.duration_ms:
            return _rule_row(sensor_id, op, threshold, "ACT_FAN_BOOST", boost_ms=action.duration_ms)
        pin_expr, active_low_expr = self._switch_target_macros(action.target)
        action_enum = _switch_action_enum(is_fan, action.state)
        return _rule_row(sensor_id, op, threshold, action_enum, target_pin=pin_expr, active_low=active_low_expr)

    def _emit_rule_array(self, rows: list[str]) -> None:
        self.emit("const Rule RULES[] = {")
        if rows:
            for row in rows:
                self.emit(row)
        else:
            # A zero-length array is not standard C++, so RULES[] gets one inert row while RULE_COUNT stays 0.
            self.emit(_rule_row("S_AMMONIA", "OP_GT", "0.0f", "ACT_ALERT"))
        self.emit("};")
        self.emit(f"const uint8_t RULE_COUNT = {len(rows)};")
        self.emit()

    def _emit_init_extra_actuators(self) -> None:
        self.emit("void initExtraActuators() {")
        for actuator in self.extra_actuators:
            upper = actuator.name.upper()
            # Write the OFF level before switching to OUTPUT so the actuator never blips on.
            self.emit(f"  digitalWrite(PIN_ACT_{upper}, ACT_{upper}_ACTIVE_LOW ? HIGH : LOW);")
            self.emit(f"  pinMode(PIN_ACT_{upper}, OUTPUT);")
        self.emit("}")


def generate_arduino(program: AnalyzedProgram) -> str:
    return ArduinoCodeGenerator(program).generate()
