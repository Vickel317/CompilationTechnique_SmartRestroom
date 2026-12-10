"""
PART 3: SEMANTIC ANALYZER (AST -> Validated Program IR + Symbol Table)

Checks meaning and hardware rules the grammar alone cannot catch:
  1. Number & unit conversion (int, float, hex; ms/s/min -> ms)
  2. Symbol table & duplicate/undeclared name checks
  3. Board-specific pin validation (uno vs esp32) & pin/I2C conflicts
  4. Device property validation & structural kind inference
  5. Rule checks: references, unit matching, and hysteresis deadbands (toggle)
"""

from collections import namedtuple
from dataclasses import dataclass, field

# ------------------------------------------------------------
# SPECS & DATA STRUCTURES
# ------------------------------------------------------------

TIME_TO_MS = {"ms": 1, "s": 1000, "min": 60000}

BOARD_SPECS = {
    "uno":   {"adc_max": 1023, "default_baud": 9600,   "i2c_pins": ("A4", "A5"),         "uart_pins": ("D0", "D1")},
    "esp32": {"adc_max": 4095, "default_baud": 115200, "i2c_pins": ("GPIO21", "GPIO22"), "uart_pins": ("GPIO1", "GPIO3")},
}
ESP32_FLASH      = {6, 7, 8, 9, 10, 11}
ESP32_INVALID    = {20, 24, 28, 29, 30, 31}
ESP32_INPUT_ONLY = {34, 35, 36, 39}
ESP32_ADC        = {0, 2, 4, 12, 13, 14, 15, 25, 26, 27, 32, 33, 34, 35, 36, 39}

QuantityValue     = namedtuple("QuantityValue", "value unit")
RangeValue        = namedtuple("RangeValue", "low high unit")
PinRef            = namedtuple("PinRef", "name arduino_expr role owner line", defaults=(None,))
ConstSymbol       = namedtuple("ConstSymbol", "name quantity")
SensorSymbol      = namedtuple("SensorSymbol", "name sensor_kind unit props")
ActuatorSymbol    = namedtuple("ActuatorSymbol", "name actuator_kind props")
ResolvedThreshold = namedtuple("ResolvedThreshold", "value unit const_name", defaults=(None,))
BoostSpec         = namedtuple("BoostSpec", "dir threshold duration_ms")
SwitchAction      = namedtuple("SwitchAction", "target state duration_ms", defaults=(None,))
AlertAction       = namedtuple("AlertAction", "message")
IfRule            = namedtuple("IfRule", "sensor op threshold actions")
ToggleRule        = namedtuple("ToggleRule", "target sensor on_dir on_threshold off_dir off_threshold boost", defaults=(None,))
AnalyzedProgram   = namedtuple("AnalyzedProgram", "board config symbols rules warnings")


@dataclass
class ConfigInfo:
    sensor_period_ms: int = 500
    lcd_period_ms: int = 500
    status_period_ms: int = 2000
    ir_pin: PinRef | None = None
    ir_next: int = 0x15
    ir_prev: int = 0x07
    clean_btn: PinRef | None = None
    baud_rate: int = 9600


@dataclass
class SymbolTable:
    consts: dict[str, ConstSymbol] = field(default_factory=dict)
    sensors: dict[str, SensorSymbol] = field(default_factory=dict)
    actuators: dict[str, ActuatorSymbol] = field(default_factory=dict)
    pins: dict[str, PinRef] = field(default_factory=dict)

    def lookup_kind(self, name: str) -> str | None:
        for kind, tbl in (("const", self.consts), ("sensor", self.sensors), ("actuator", self.actuators)):
            if name in tbl:
                return kind
        return None


class SemanticError(Exception):
    def __init__(self, errors: list[str], warnings: list[str] | None = None):
        self.errors, self.warnings = errors, warnings or []
        super().__init__(f"Semantic analysis failed with {len(errors)} error(s):\n" + "\n".join(f"  - {e}" for e in errors))


# ------------------------------------------------------------
# SEMANTIC ANALYZER
# ------------------------------------------------------------

class SemanticAnalyzer:
    def __init__(self, ast: dict):
        self.ast = ast
        self.board = ast.get("board", "")
        self.symbols = SymbolTable()
        self.config = ConfigInfo()
        self.rules: list[IfRule | ToggleRule] = []
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg: str, line: int | None = None) -> None:
        self.errors.append(f"line {line}: {msg}" if line is not None else msg)

    def warn(self, msg: str, line: int | None = None) -> None:
        self.warnings.append(f"line {line}: {msg}" if line is not None else msg)

    def analyze(self) -> AnalyzedProgram:
        if self.board not in BOARD_SPECS:
            self.error(f"unsupported board {self.board!r} (expected one of {sorted(BOARD_SPECS)})")
            raise SemanticError(self.errors, self.warnings)

        self.config.baud_rate = BOARD_SPECS[self.board]["default_baud"]
        config_seen, rule_blocks = False, []
        handlers = {"const": self._analyze_const, "sensor": self._analyze_sensor, "actuator": self._analyze_actuator}

        # Pass 1: declarations (populate symbol table & pin map)
        for decl in self.ast.get("decls", []):
            kind = decl["type"]
            if kind == "config":
                if config_seen:
                    self.error("duplicate 'config' block", decl["props"][0].get("line") if decl["props"] else None)
                else:
                    config_seen = True
                    self._analyze_config(decl)
            elif kind == "rules":
                rule_blocks.append(decl)
            elif kind in handlers:
                handlers[kind](decl)

        # Pass 2: rules (validate against completed symbol table)
        toggled: dict[str, int | None] = {}
        for block in rule_blocks:
            for item in block["items"]:
                rule = self._analyze_if(item) if item["type"] == "if" else self._analyze_toggle(item, toggled)
                if rule:
                    self.rules.append(rule)

        if self.errors:
            raise SemanticError(self.errors, self.warnings)
        return AnalyzedProgram(self.board, self.config, self.symbols, self.rules, self.warnings)

    # ---------- Value, pin & property helpers ----------

    def _parse_quantity(self, node: dict, line: int | None) -> QuantityValue | None:
        if node.get("type") != "quantity":
            return self.error(f"expected numeric quantity, got {node.get('type')!r}", line)
        text, unit = node["number"], node["unit"]
        is_hex = text.startswith(("0x", "0X"))
        value = int(text, 16) if is_hex else (float(text) if "." in text else int(text))
        if is_hex and unit is not None:
            return self.error(f"hex literal {text} cannot have unit {unit!r}", line)
        return QuantityValue(value, unit)

    def _parse_range(self, node: dict, line: int | None) -> RangeValue | None:
        if node.get("type") != "range":
            return self.error(f"expected range (e.g. 0 .. 1000 ppm), got {node.get('type')!r}", line)
        low_q, high_q = self._parse_quantity(node["low"], line), self._parse_quantity(node["high"], line)
        if not low_q or not high_q:
            return None
        lu, hu = low_q.unit or high_q.unit, high_q.unit or low_q.unit
        if lu != hu:
            if lu in TIME_TO_MS and hu in TIME_TO_MS:
                low_v, high_v, unit = float(low_q.value * TIME_TO_MS[lu]), float(high_q.value * TIME_TO_MS[hu]), "ms"
            else:
                return self.error(f"range bounds have incompatible units ({lu!r} vs {hu!r})", line)
        else:
            low_v, high_v, unit = float(low_q.value), float(high_q.value), hu
        if low_v >= high_v:
            return self.error(f"range lower bound ({low_v}) must be less than upper bound ({high_v})", line)
        return RangeValue(low_v, high_v, unit)

    def _check_board_pin(self, pin: str, role: str, line: int | None) -> str | None:
        if self.board == "uno":
            if pin.startswith("D"):
                num = int(pin[1:])
                if not (0 <= num <= 13):
                    return self.error(f"invalid Arduino Uno digital pin {pin!r} (valid: D0..D13)", line)
                if role == "analog":
                    return self.error(f"pin {pin!r} is digital-only on uno; analog sensor requires A0..A5", line)
                return str(num)
            if pin.startswith("A") and 0 <= int(pin[1:]) <= 5:
                return pin
            return self.error(f"pin {pin!r} is not valid for board 'uno' (use D0..D13 or A0..A5)", line)

        if not pin.startswith("GPIO"):
            return self.error(f"pin {pin!r} is not valid for board 'esp32' (use GPIO<n>)", line)
        num = int(pin[4:])
        if not (0 <= num <= 39) or num in ESP32_INVALID:
            return self.error(f"invalid ESP32 pin {pin!r}", line)
        if num in ESP32_FLASH:
            return self.error(f"pin {pin!r} is reserved for SPI flash on esp32", line)
        if role == "output" and num in ESP32_INPUT_ONLY:
            return self.error(f"pin {pin!r} is input-only on esp32 and cannot be used for output", line)
        if role == "analog" and num not in ESP32_ADC:
            return self.error(f"pin {pin!r} does not support ADC analog input on esp32", line)
        return str(num)

    def _claim_pin(self, pin: str, role: str, owner: str, line: int | None) -> PinRef | None:
        expr = self._check_board_pin(pin, role, line)
        if expr is None:
            return None
        if pin in self.symbols.pins:
            prev = self.symbols.pins[pin]
            loc = f" (line {prev.line})" if prev.line is not None else ""
            return self.error(f"pin conflict: {pin} used by {owner} is already assigned to {prev.owner}{loc}", line)
        if pin in BOARD_SPECS[self.board]["uart_pins"]:
            self.warn(f"pin {pin} used by {owner} is a UART Serial pin on {self.board}", line)
        ref = PinRef(pin, expr, role, owner, line)
        self.symbols.pins[pin] = ref
        return ref

    def _collect_props(self, props_list: list[dict], owner: str, allowed: set[str] | None = None) -> dict[str, dict]:
        props: dict[str, dict] = {}
        for p in props_list:
            if p["name"] in props:
                self.error(f"duplicate property {p['name']!r} in {owner}", p.get("line"))
            else:
                props[p["name"]] = p
        if allowed is not None:
            self._check_allowed(props, allowed, owner)
        return props

    def _check_allowed(self, props: dict[str, dict], allowed: set[str], owner: str) -> None:
        for k, p in props.items():
            if k not in allowed:
                self.error(f"unexpected property {k!r} on {owner} (allowed: {', '.join(sorted(allowed))})", p.get("line"))

    def _prop_pin(self, props: dict[str, dict], key: str, role: str, owner: str) -> PinRef | None:
        p = props[key]
        if p["value"].get("type") != "pin":
            return self.error(f"{owner} {key!r} must be a pin", p.get("line"))
        return self._claim_pin(p["value"]["pin"], role, f"{owner} ({key})", p.get("line"))

    def _prop_int(self, props: dict[str, dict], key: str, owner: str, default: int | None = 1, min_val: int = 1) -> int | None:
        if key not in props:
            return default
        p = props[key]
        q = self._parse_quantity(p["value"], p.get("line"))
        if q is None or q.unit is not None or not isinstance(q.value, int) or q.value < min_val:
            self.error(f"{owner} {key!r} must be an integer >= {min_val} without units", p.get("line"))
            return default
        return q.value

    def _parse_time_node(self, node: dict, label: str, line: int | None, positive: bool = False) -> int | None:
        q = self._parse_quantity(node, line)
        if q is None:
            return None
        if q.unit not in TIME_TO_MS:
            return self.error(f"{label} requires a time unit (ms, s, min), got {q.unit!r}", line)
        if (positive and q.value <= 0) or (not positive and q.value < 0):
            return self.error(f"{label} must be {'greater than 0' if positive else 'non-negative'}", line)
        return int(round(q.value * TIME_TO_MS[q.unit]))

    def _prop_time_ms(self, props: dict[str, dict], key: str, owner: str, default: int = 0, positive: bool = False) -> int:
        if key not in props:
            return default
        p = props[key]
        ms = self._parse_time_node(p["value"], f"{owner} {key!r}", p.get("line"), positive=positive)
        return default if ms is None else ms

    def _prop_bool(self, props: dict[str, dict], key: str, owner: str, default: bool = False) -> bool:
        if key not in props:
            return default
        p = props[key]
        if p["value"].get("type") != "bool":
            self.error(f"{owner} {key!r} must be true or false", p.get("line"))
            return default
        return p["value"]["value"]

    def _check_unique(self, name: str, kind: str, line: int | None) -> bool:
        existing = self.symbols.lookup_kind(name)
        if existing is not None:
            self.error(f"redeclaration of {kind} {name!r} (already declared as {existing})", line)
            return False
        return True

    def _lookup(self, name: str, kind: str, line: int | None):
        table = {"const": self.symbols.consts, "sensor": self.symbols.sensors, "actuator": self.symbols.actuators}[kind]
        if name in table:
            return table[name]
        other = self.symbols.lookup_kind(name)
        label = "constant" if kind == "const" else kind
        return self.error(f"{name!r} is a {other}, expected a {label}" if other else f"undeclared {label} {name!r}", line)

    # ---------- Pass 1: Declarations ----------

    def _analyze_config(self, decl: dict) -> None:
        allowed = {"sensor_period", "lcd_period", "status_period", "ir_pin", "ir_next", "ir_prev", "clean_btn", "baud_rate"}
        props = self._collect_props(decl["props"], "config", allowed=allowed)
        self.config.sensor_period_ms = self._prop_time_ms(props, "sensor_period", "config", default=500, positive=True)
        self.config.lcd_period_ms = self._prop_time_ms(props, "lcd_period", "config", default=500, positive=True)
        self.config.status_period_ms = self._prop_time_ms(props, "status_period", "config", default=2000, positive=True)
        self.config.baud_rate = self._prop_int(props, "baud_rate", "config", default=self.config.baud_rate)
        if "ir_pin" in props:
            self.config.ir_pin = self._prop_pin(props, "ir_pin", "input", "config")
        if "clean_btn" in props:
            self.config.clean_btn = self._prop_pin(props, "clean_btn", "input", "config")
        self.config.ir_next = self._prop_int(props, "ir_next", "config", default=0x15, min_val=0)
        self.config.ir_prev = self._prop_int(props, "ir_prev", "config", default=0x07, min_val=0)
        if self.config.ir_next == self.config.ir_prev and ("ir_next" in props or "ir_prev" in props):
            self.error(f"config 'ir_next' and 'ir_prev' cannot use the same IR code (0x{self.config.ir_next:02X})",
                       props.get("ir_prev", props.get("ir_next")).get("line"))

    def _analyze_const(self, decl: dict) -> None:
        name, line = decl["name"], decl.get("line")
        if self._check_unique(name, "const", line):
            if (q := self._parse_quantity(decl["value"], line)) is not None:
                self.symbols.consts[name] = ConstSymbol(name, q)

    def _analyze_sensor(self, decl: dict) -> None:
        name, line = decl["name"], decl.get("line")
        owner = f"sensor {name!r}"
        if not self._check_unique(name, "sensor", line):
            return
        props = self._collect_props(decl["props"], owner)
        if not props:
            return self.error(f"{owner} has no properties", line)

        if "trig" in props or "echo" in props:
            self._check_allowed(props, {"trig", "echo", "full", "empty", "warmup"}, f"ultrasonic {owner}")
            if "trig" not in props or "echo" not in props:
                return self.error(f"ultrasonic {owner} requires both 'trig' and 'echo' pins", line)
            trig, echo = self._prop_pin(props, "trig", "output", owner), self._prop_pin(props, "echo", "input", owner)
            full_cm, empty_cm, unit = None, None, "cm"
            if ("full" in props) != ("empty" in props):
                self.error(f"ultrasonic {owner} must define both 'full' and 'empty' together", line)
            elif "full" in props:
                fq = self._parse_quantity(props["full"]["value"], props["full"].get("line"))
                eq = self._parse_quantity(props["empty"]["value"], props["empty"].get("line"))
                if fq and eq:
                    if fq.unit != "cm" or eq.unit != "cm":
                        self.error(f"{owner} 'full' and 'empty' must use unit 'cm'", line)
                    elif fq.value <= 0 or eq.value <= 0:
                        self.error(f"{owner} 'full' and 'empty' distances must be positive", line)
                    elif fq.value >= eq.value:
                        self.error(f"{owner} 'full' ({fq.value} cm) must be less than 'empty' ({eq.value} cm)", line)
                    else:
                        full_cm, empty_cm, unit = float(fq.value), float(eq.value), "%"
            self.symbols.sensors[name] = SensorSymbol(
                name, "ultrasonic", unit,
                {"trig": trig, "echo": echo, "full_cm": full_cm, "empty_cm": empty_cm, "warmup_ms": self._prop_time_ms(props, "warmup", owner)},
            )
        elif "clean_air" in props:
            self._check_allowed(props, {"pin", "clean_air", "warmup", "smoothing", "samples", "max"}, f"MQ gas {owner}")
            if "pin" not in props:
                return self.error(f"gas {owner} requires a 'pin' property", line)
            pin = self._prop_pin(props, "pin", "analog", owner)
            ca_p = props["clean_air"]
            ca_q = self._parse_quantity(ca_p["value"], ca_p.get("line"))
            clean_air = 420.0
            if ca_q is not None:
                if ca_q.unit != "ppm" or ca_q.value <= 0:
                    self.error(f"{owner} 'clean_air' must be a positive quantity in 'ppm'", ca_p.get("line"))
                else:
                    clean_air = float(ca_q.value)
            smoothing = 0.3
            if "smoothing" in props:
                sm_q = self._parse_quantity(props["smoothing"]["value"], props["smoothing"].get("line"))
                if sm_q is None or sm_q.unit is not None or not (0 < sm_q.value <= 1):
                    self.error(f"{owner} 'smoothing' must be a unitless number in (0, 1]", props["smoothing"].get("line"))
                else:
                    smoothing = float(sm_q.value)
            max_ppm = 9999.0
            if "max" in props:
                mx_q = self._parse_quantity(props["max"]["value"], props["max"].get("line"))
                if mx_q is None or mx_q.unit != "ppm" or mx_q.value <= 0:
                    self.error(f"{owner} 'max' must be a positive quantity in 'ppm'", props["max"].get("line"))
                else:
                    max_ppm = float(mx_q.value)
            self.symbols.sensors[name] = SensorSymbol(
                name, "gas_mq135", "ppm",
                {
                    "pin": pin,
                    "clean_air_ppm": clean_air,
                    "smoothing": smoothing,
                    "samples": self._prop_int(props, "samples", owner, default=16),
                    "max_ppm": max_ppm,
                    "warmup_ms": self._prop_time_ms(props, "warmup", owner),
                },
            )
        elif "range" in props:
            self._check_allowed(props, {"pin", "range", "warmup"}, f"analog {owner}")
            if "pin" not in props:
                return self.error(f"analog {owner} requires a 'pin' property", line)
            pin = self._prop_pin(props, "pin", "analog", owner)
            rng = self._parse_range(props["range"]["value"], props["range"].get("line"))
            self.symbols.sensors[name] = SensorSymbol(
                name, "analog_mapped", rng.unit if rng else None,
                {"pin": pin, "range": rng, "warmup_ms": self._prop_time_ms(props, "warmup", owner)},
            )
        elif "per_visitor" in props:
            self._check_allowed(props, {"pin", "per_visitor", "active_low", "cooldown", "debounce"}, f"counter {owner}")
            if "pin" not in props:
                return self.error(f"counter {owner} requires a 'pin' property", line)
            self.symbols.sensors[name] = SensorSymbol(
                name, "counter", None,
                {
                    "pin": self._prop_pin(props, "pin", "input", owner),
                    "per_visitor": self._prop_int(props, "per_visitor", owner),
                    "active_low": self._prop_bool(props, "active_low", owner, default=False),
                    "cooldown_ms": self._prop_time_ms(props, "cooldown", owner, default=100),
                    "debounce_ms": self._prop_time_ms(props, "debounce", owner, default=50),
                    "warmup_ms": 0,
                },
            )
        elif "pin" in props:
            self._check_allowed(props, {"pin", "warmup"}, owner)
            is_analog = props["pin"]["value"].get("type") == "pin" and props["pin"]["value"]["pin"].startswith("A")
            pin = self._prop_pin(props, "pin", "analog" if is_analog else "input", owner)
            self.symbols.sensors[name] = SensorSymbol(
                name, "generic_pin", None, {"pin": pin, "is_analog": is_analog, "warmup_ms": self._prop_time_ms(props, "warmup", owner)}
            )
        else:
            self.error(f"{owner} must specify either 'pin' or ultrasonic 'trig'/'echo' pins", line)

    def _analyze_actuator(self, decl: dict) -> None:
        name, line = decl["name"], decl.get("line")
        owner = f"actuator {name!r}"
        if not self._check_unique(name, "actuator", line):
            return
        props = self._collect_props(decl["props"], owner)
        if not props:
            return self.error(f"{owner} has no properties", line)
        if "address" in props and "pin" in props:
            return self.error(f"{owner} cannot specify both 'pin' and I2C 'address'", line)

        if "address" in props:
            self._check_allowed(props, {"address", "cols", "rows"}, f"I2C LCD {owner}")
            addr = self._prop_int(props, "address", owner, default=None, min_val=0)
            addr_line = props["address"].get("line")
            if addr is not None:
                if not (0x08 <= addr <= 0x77):
                    self.error(f"{owner} I2C address 0x{addr:02X} is out of valid 7-bit range (0x08..0x77)", addr_line)
                elif any(a.actuator_kind == "lcd" and a.props["address"] == addr for a in self.symbols.actuators.values()):
                    self.error(f"I2C address conflict: 0x{addr:02X} on {owner} is already in use", addr_line)
            for label, i2c_pin in zip(("I2C SDA", "I2C SCL"), BOARD_SPECS[self.board]["i2c_pins"]):
                if not (i2c_pin in self.symbols.pins and self.symbols.pins[i2c_pin].role == "i2c"):
                    self._claim_pin(i2c_pin, "i2c", f"{owner} ({label})", line)
            self.symbols.actuators[name] = ActuatorSymbol(
                name, "lcd", {"address": addr or 0x27, "cols": self._prop_int(props, "cols", owner, 16), "rows": self._prop_int(props, "rows", owner, 2)}
            )
        elif "pin" in props:
            self._check_allowed(props, {"pin", "active_low", "led"}, f"digital {owner}")
            led_ref = self._prop_pin(props, "led", "output", owner) if "led" in props else None
            self.symbols.actuators[name] = ActuatorSymbol(
                name, "digital",
                {"pin": self._prop_pin(props, "pin", "output", owner), "active_low": self._prop_bool(props, "active_low", owner), "led": led_ref},
            )
        else:
            self.error(f"{owner} must specify either 'pin' or I2C 'address'", line)

    # ---------- Pass 2: Rules ----------

    def _require_digital(self, name: str, line: int | None) -> ActuatorSymbol | None:
        act = self._lookup(name, "actuator", line)
        if act is not None and act.actuator_kind != "digital":
            return self.error(f"actuator {name!r} is of kind {act.actuator_kind!r} and cannot be switched on/off", line)
        return act

    def _resolve_threshold(self, node: dict, sensor: SensorSymbol, line: int | None) -> ResolvedThreshold | None:
        const_name = None
        if node["type"] == "const_ref":
            if (sym := self._lookup(node["name"], "const", line)) is None:
                return None
            q, const_name = sym.quantity, sym.name
        elif (q := self._parse_quantity(node, line)) is None:
            return None

        val, unit = q.value, q.unit
        if sensor.unit != unit:
            if sensor.unit in TIME_TO_MS and unit in TIME_TO_MS:
                val, unit = int(round(val * TIME_TO_MS[unit])), "ms"
            else:
                return self.error(f"unit mismatch for sensor {sensor.name!r}: expected {sensor.unit!r}, got {unit!r}", line)

        if sensor.unit == "%" and not (0 <= val <= 100):
            self.warn(f"threshold {val}% for sensor {sensor.name!r} is outside 0..100%", line)
        elif sensor.sensor_kind == "analog_mapped" and (rng := sensor.props.get("range")) and not (rng.low <= val <= rng.high):
            self.warn(f"threshold {val} for sensor {sensor.name!r} is outside declared range {rng.low}..{rng.high}", line)
        return ResolvedThreshold(val, unit, const_name)

    def _analyze_if(self, item: dict) -> IfRule | None:
        line = item.get("line")
        sensor = self._lookup(item["sensor"], "sensor", line)
        threshold = self._resolve_threshold(item["threshold"], sensor, line) if sensor else None
        lcds = [a for a in self.symbols.actuators.values() if a.actuator_kind == "lcd"]
        actions: list[SwitchAction | AlertAction] = []

        for act_node in item["actions"]:
            if act_node["type"] == "switch":
                if (act := self._require_digital(act_node["target"], line)) is not None:
                    dur_ms = None
                    if act_node.get("duration") is not None:
                        dur_ms = self._parse_time_node(act_node["duration"], f"switch duration on {act.name!r}", line, positive=True)
                    actions.append(SwitchAction(act.name, act_node["state"], dur_ms))
            elif act_node["type"] == "alert":
                msg = act_node["message"]
                if not msg:
                    self.warn("empty alert message", line)
                if lcds:
                    max_cols = min(a.props["cols"] for a in lcds)
                    if len(msg) > max_cols:
                        self.warn(f"alert message {msg!r} ({len(msg)} chars) exceeds LCD width ({max_cols} cols)", line)
                else:
                    self.warn(f"alert {msg!r} has no LCD actuator declared; it will output to Serial only", line)
                actions.append(AlertAction(msg))

        return IfRule(sensor.name, item["op"], threshold, actions) if sensor and threshold else None

    def _analyze_toggle(self, item: dict, toggled: dict[str, int | None]) -> ToggleRule | None:
        line = item.get("line")
        target, sensor = self._require_digital(item["target"], line), self._lookup(item["sensor"], "sensor", line)
        if target is not None:
            if target.name in toggled:
                loc = f" (line {toggled[target.name]})" if toggled[target.name] is not None else ""
                self.error(f"actuator {target.name!r} already has a 'toggle' rule{loc}", line)
            else:
                toggled[target.name] = line

        on_dir, off_dir = item["on"]["dir"], item["off"]["dir"]
        if on_dir == off_dir:
            self.error(f"toggle rule for {item['target']!r} must use opposite directions (both are {on_dir!r})", line)
        on_th = self._resolve_threshold(item["on"]["value"], sensor, line) if sensor else None
        off_th = self._resolve_threshold(item["off"]["value"], sensor, line) if sensor else None

        if on_th and off_th and on_dir != off_dir:
            if (on_dir == "above" and off_th.value > on_th.value) or (on_dir == "below" and on_th.value > off_th.value):
                self.error(f"invalid hysteresis for {item['target']!r}: on {on_dir} {on_th.value} conflicts with off {off_dir} {off_th.value}", line)

        boost_spec = None
        if item.get("boost") is not None:
            b = item["boost"]
            dur_ms = self._parse_time_node(b["duration"], f"boost duration on {item['target']!r}", line, positive=True)
            b_dir = b["dir"] or on_dir
            b_th = self._resolve_threshold(b["value"], sensor, line) if (b["value"] and sensor) else on_th
            if dur_ms is not None and b_th is not None:
                boost_spec = BoostSpec(b_dir, b_th, dur_ms)

        if target and sensor and on_th and off_th and on_dir != off_dir:
            return ToggleRule(target.name, sensor.name, on_dir, on_th, off_dir, off_th, boost_spec)
        return None


def analyze(ast: dict) -> AnalyzedProgram:
    return SemanticAnalyzer(ast).analyze()
