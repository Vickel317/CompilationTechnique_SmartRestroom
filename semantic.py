"""
PART 3: SEMANTIC ANALYZER (AST -> Validated Program IR + Symbol Table)

Checks meaning and hardware rules the grammar alone cannot catch:
  1. Number & unit conversion (hex, float, double, int; ms/s/min -> ms)
  2. Symbol table & duplicate/undeclared name checks
  3. Board-specific pin validation (uno vs esp32) & pin/I2C conflicts
  4. Device property validation & structural kind inference
  5. Rule checks: references, unit matching, and hysteresis deadbands (toggle)
"""

import re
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

# Properties each declaration kind accepts.
CONFIG_PROPS = {"sensor_period", "lcd_period", "status_period", "ir_pin", "ir_next", "ir_prev", "clean_btn", "baud_rate"}
ULTRASONIC_PROPS = {"trig", "echo", "full", "empty", "warmup"}
GAS_PROPS = {"pin", "clean_air", "warmup", "smoothing", "samples", "max"}
ANALOG_PROPS = {"pin", "range", "warmup"}
COUNTER_PROPS = {"pin", "per_visitor", "active_low", "cooldown", "debounce"}
GENERIC_PIN_PROPS = {"pin", "warmup"}
LCD_PROPS = {"address", "cols", "rows"}
DIGITAL_ACTUATOR_PROPS = {"pin", "active_low", "led"}

DEFAULT_LCD_ADDRESS = 0x27
UINT8_MAX = 255
PIN_NAME_RE = re.compile(r"(D|A|GPIO)([0-9]+)")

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
SensorSlots       = namedtuple("SensorSlots", "gas soap visitors")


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

    def table_for(self, kind: str) -> dict:
        tables = {"const": self.consts, "sensor": self.sensors, "actuator": self.actuators}
        return tables[kind]

    def lookup_kind(self, name: str) -> str | None:
        for kind in ("const", "sensor", "actuator"):
            if name in self.table_for(kind):
                return kind
        return None


class SemanticError(Exception):
    def __init__(self, errors: list[str], warnings: list[str] | None = None):
        self.errors = errors
        self.warnings = warnings or []
        error_list = "\n".join(f"  - {e}" for e in errors)
        super().__init__(f"Semantic analysis failed with {len(errors)} error(s):\n" + error_list)


# ------------------------------------------------------------
# PURE HELPERS
# ------------------------------------------------------------

def with_line_prefix(msg: str, line: int | None) -> str:
    if line is None:
        return msg
    return f"line {line}: {msg}"


def line_suffix(line: int | None) -> str:
    if line is None:
        return ""
    return f" (line {line})"


def parse_number_text(text: str, kind: str) -> int | float:
    if kind == "HEX":
        return int(text, 16)
    if kind == "FLOAT":
        return float(text.rstrip("fF"))
    if kind == "DOUBLE":
        return float(text)
    return int(text)


def convert_time(quantity: QuantityValue, unit: str) -> QuantityValue:
    value = quantity.value * TIME_TO_MS[quantity.unit] / TIME_TO_MS[unit]
    if float(value).is_integer():
        value = int(value)
    return QuantityValue(value, unit)


def first_prop_line(decl: dict) -> int | None:
    if not decl["props"]:
        return None
    return decl["props"][0].get("line")


def canonical_pin_name(pin: str) -> str:
    # "A05" and "A5" are the same pin; one spelling keeps conflict checks and generated C++ correct.
    prefix, number = PIN_NAME_RE.fullmatch(pin).groups()
    return f"{prefix}{int(number)}"


def uno_pin_problem(pin: str, role: str) -> str | None:
    if pin.startswith("D"):
        number = int(pin[1:])
        if not (0 <= number <= 13):
            return f"invalid Arduino Uno digital pin {pin!r} (valid: D0..D13)"
        if role == "analog":
            return f"pin {pin!r} is digital-only on uno; analog sensor requires A0..A5"
        return None
    if pin.startswith("A") and 0 <= int(pin[1:]) <= 5:
        return None
    return f"pin {pin!r} is not valid for board 'uno' (use D0..D13 or A0..A5)"


def esp32_pin_problem(pin: str, role: str) -> str | None:
    if not pin.startswith("GPIO"):
        return f"pin {pin!r} is not valid for board 'esp32' (use GPIO<n>)"
    number = int(pin[4:])
    if not (0 <= number <= 39) or number in ESP32_INVALID:
        return f"invalid ESP32 pin {pin!r}"
    if number in ESP32_FLASH:
        return f"pin {pin!r} is reserved for SPI flash on esp32"
    if role == "output" and number in ESP32_INPUT_ONLY:
        return f"pin {pin!r} is input-only on esp32 and cannot be used for output"
    if role == "analog" and number not in ESP32_ADC:
        return f"pin {pin!r} does not support ADC analog input on esp32"
    return None


def arduino_pin_expr(pin: str) -> str:
    # Digital pins become bare numbers ("D7" -> "7", "GPIO25" -> "25"); analog pins keep their name ("A0").
    if pin.startswith("D"):
        return str(int(pin[1:]))
    if pin.startswith("GPIO"):
        return str(int(pin[4:]))
    return pin


# ------------------------------------------------------------
# RUNTIME DEVICE SLOTS
# The generated runtime has fixed slots: one gas, one soap and one visitor sensor, and one fan.
# These functions pick which declared device fills each slot; the analyzer and codegen share them.
# ------------------------------------------------------------

def pin_supports_adc(board: str, pin: PinRef | None) -> bool:
    if pin is None:
        return False
    if board == "uno":
        return pin.name.startswith("A")
    return int(pin.name[4:]) in ESP32_ADC


def first_sensor_of_kind(sensors: list[SensorSymbol], kinds: tuple[str, ...]) -> SensorSymbol | None:
    return next((s for s in sensors if s.sensor_kind in kinds), None)


def bind_sensor_slots(board: str, sensors: list[SensorSymbol]) -> SensorSlots:
    gas = first_sensor_of_kind(sensors, ("gas_mq135", "analog_mapped"))
    if gas is None:
        # A plain pin sensor fills the gas slot only if the runtime can analogRead its pin.
        gas = next(
            (s for s in sensors if s.sensor_kind == "generic_pin" and pin_supports_adc(board, s.props["pin"])),
            None,
        )
    soap = first_sensor_of_kind(sensors, ("ultrasonic",))
    visitors = first_sensor_of_kind(sensors, ("counter",))
    return SensorSlots(gas, soap, visitors)


def select_fan(rules: list, actuators: dict[str, ActuatorSymbol]) -> ActuatorSymbol | None:
    """The fan is the target of the first toggle rule, else the digital actuator named "fan"."""
    for rule in rules:
        if isinstance(rule, ToggleRule):
            return actuators[rule.target]
    return next((a for a in actuators.values() if a.actuator_kind == "digital" and a.name == "fan"), None)


# ------------------------------------------------------------
# SEMANTIC ANALYZER
# ------------------------------------------------------------

class SemanticAnalyzer:
    """Collects every error and warning in one run instead of stopping at the first one.

    Methods that find a problem record it with error()/warn() and return None (or a default),
    so the caller can keep going.
    """

    def __init__(self, ast: dict):
        self.ast = ast
        self.board = ast.get("board", "")
        self.symbols = SymbolTable()
        self.config = ConfigInfo()
        self.rules: list[IfRule | ToggleRule] = []
        self.sensor_slots = SensorSlots(None, None, None)
        # Fan-only features, checked once all rules are known: (actuator name, line).
        self.timed_switches: list[tuple[str, int | None]] = []
        self.boosted_toggles: list[tuple[str, int | None]] = []
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg: str, line: int | None = None) -> None:
        self.errors.append(with_line_prefix(msg, line))

    def warn(self, msg: str, line: int | None = None) -> None:
        self.warnings.append(with_line_prefix(msg, line))

    def analyze(self) -> AnalyzedProgram:
        if self.board not in BOARD_SPECS:
            self.error(f"unsupported board {self.board!r} (expected one of {sorted(BOARD_SPECS)})")
            raise SemanticError(self.errors, self.warnings)

        self.config.baud_rate = BOARD_SPECS[self.board]["default_baud"]
        rule_blocks = self._analyze_declarations()
        self.sensor_slots = bind_sensor_slots(self.board, list(self.symbols.sensors.values()))
        self._analyze_rule_blocks(rule_blocks)
        self._check_fan_only_features()

        if self.errors:
            raise SemanticError(self.errors, self.warnings)
        return AnalyzedProgram(self.board, self.config, self.symbols, self.rules, self.warnings)

    # ---------- The two passes ----------

    def _analyze_declarations(self) -> list[dict]:
        """Pass 1: fill the symbol table and pin map. Returns the rules blocks, kept for pass 2."""
        config_seen = False
        rule_blocks = []
        for decl in self.ast.get("decls", []):
            kind = decl["type"]
            if kind == "config" and config_seen:
                self.error("duplicate 'config' block", first_prop_line(decl))
            elif kind == "config":
                config_seen = True
                self._analyze_config(decl)
            elif kind == "rules":
                rule_blocks.append(decl)
            elif kind == "const":
                self._analyze_const(decl)
            elif kind == "sensor":
                self._analyze_sensor(decl)
            elif kind == "actuator":
                self._analyze_actuator(decl)
        return rule_blocks

    def _analyze_rule_blocks(self, rule_blocks: list[dict]) -> None:
        """Pass 2: check rules against the completed symbol table and keep the valid ones."""
        toggle_lines: dict[str, int | None] = {}
        for block in rule_blocks:
            for item in block["items"]:
                rule = self._analyze_rule_item(item, toggle_lines)
                if rule is not None:
                    self.rules.append(rule)

    def _analyze_rule_item(self, item: dict, toggle_lines: dict[str, int | None]) -> IfRule | ToggleRule | None:
        if item["type"] == "if":
            return self._analyze_if(item)
        return self._analyze_toggle(item, toggle_lines)

    def _check_fan_only_features(self) -> None:
        fan = select_fan(self.rules, self.symbols.actuators)
        fan_name = fan.name if fan is not None else None
        fan_label = repr(fan_name) if fan_name is not None else "none"
        fan_note = f"the fan is the first toggle rule's target, else the actuator named 'fan'; here: {fan_label}"
        for name, line in self.timed_switches:
            if name != fan_name:
                self.error(f"'{name} on for' is not supported: only the fan can be switched on for a duration ({fan_note})", line)
        for name, line in self.boosted_toggles:
            if name != fan_name:
                self.error(f"'boost' on the toggle rule for {name!r} is not supported: boost only drives the fan ({fan_note})", line)

    # ---------- Values ----------

    def _parse_quantity(self, node: dict, line: int | None) -> QuantityValue | None:
        if node.get("type") != "quantity":
            self.error(f"expected numeric quantity, got {node.get('type')!r}", line)
            return None
        text = node["number"]
        kind = node["number_kind"]
        unit = node["unit"]
        if kind == "HEX" and unit is not None:
            self.error(f"hex literal {text} cannot have unit {unit!r}", line)
            return None
        return QuantityValue(parse_number_text(text, kind), unit)

    def _parse_range(self, node: dict, line: int | None) -> RangeValue | None:
        if node.get("type") != "range":
            self.error(f"expected range (e.g. 0 .. 1000 ppm), got {node.get('type')!r}", line)
            return None
        low_q = self._parse_quantity(node["low"], line)
        high_q = self._parse_quantity(node["high"], line)
        if low_q is None or high_q is None:
            return None
        bounds = self._range_bounds_in_common_unit(low_q, high_q, line)
        if bounds is None:
            return None
        low, high, unit = bounds
        if low >= high:
            self.error(f"range lower bound ({low}) must be less than upper bound ({high})", line)
            return None
        return RangeValue(low, high, unit)

    def _range_bounds_in_common_unit(
        self, low_q: QuantityValue, high_q: QuantityValue, line: int | None
    ) -> tuple[float, float, str | None] | None:
        # A bound without a unit takes the other bound's unit: "0 .. 1000 ppm".
        low_unit = low_q.unit or high_q.unit
        high_unit = high_q.unit or low_q.unit
        if low_unit == high_unit:
            return float(low_q.value), float(high_q.value), high_unit
        if low_unit in TIME_TO_MS and high_unit in TIME_TO_MS:
            low_ms = float(low_q.value * TIME_TO_MS[low_unit])
            high_ms = float(high_q.value * TIME_TO_MS[high_unit])
            return low_ms, high_ms, "ms"
        self.error(f"range bounds have incompatible units ({low_unit!r} vs {high_unit!r})", line)
        return None

    def _parse_duration_ms(self, node: dict, label: str, line: int | None, positive: bool = False) -> int | None:
        q = self._parse_quantity(node, line)
        if q is None:
            return None
        if q.unit not in TIME_TO_MS:
            self.error(f"{label} requires a time unit (ms, s, min), got {q.unit!r}", line)
            return None
        if positive:
            too_small = q.value <= 0
            requirement = "greater than 0"
        else:
            too_small = q.value < 0
            requirement = "non-negative"
        if too_small:
            self.error(f"{label} must be {requirement}", line)
            return None
        return int(round(q.value * TIME_TO_MS[q.unit]))

    # ---------- Pins ----------

    def _board_pin_expr(self, pin: str, role: str, line: int | None) -> str | None:
        """Return the Arduino C++ expression for `pin`, or record why the board cannot use it."""
        if self.board == "uno":
            problem = uno_pin_problem(pin, role)
        else:
            problem = esp32_pin_problem(pin, role)
        if problem is not None:
            self.error(problem, line)
            return None
        return arduino_pin_expr(pin)

    def _claim_pin(self, pin: str, role: str, owner: str, line: int | None) -> PinRef | None:
        """Validate `pin` for the board and record `owner` as its only user in the pin map."""
        pin = canonical_pin_name(pin)
        expr = self._board_pin_expr(pin, role, line)
        if expr is None:
            return None
        if pin in self.symbols.pins:
            previous = self.symbols.pins[pin]
            self.error(
                f"pin conflict: {pin} used by {owner} is already assigned to {previous.owner}{line_suffix(previous.line)}",
                line,
            )
            return None
        if pin in BOARD_SPECS[self.board]["uart_pins"]:
            self.warn(f"pin {pin} used by {owner} is a UART Serial pin on {self.board}", line)
        ref = PinRef(pin, expr, role, owner, line)
        self.symbols.pins[pin] = ref
        return ref

    # ---------- Properties ----------

    def _collect_props(self, props_list: list[dict], owner: str, allowed: set[str] | None = None) -> dict[str, dict]:
        props: dict[str, dict] = {}
        for prop in props_list:
            if prop["name"] in props:
                self.error(f"duplicate property {prop['name']!r} in {owner}", prop.get("line"))
            else:
                props[prop["name"]] = prop
        if allowed is not None:
            self._report_unexpected_props(props, allowed, owner)
        return props

    def _report_unexpected_props(self, props: dict[str, dict], allowed: set[str], owner: str) -> None:
        for name, prop in props.items():
            if name not in allowed:
                self.error(f"unexpected property {name!r} on {owner} (allowed: {', '.join(sorted(allowed))})", prop.get("line"))

    def _prop_pin(self, props: dict[str, dict], key: str, role: str, owner: str) -> PinRef | None:
        prop = props[key]
        if prop["value"].get("type") != "pin":
            self.error(f"{owner} {key!r} must be a pin", prop.get("line"))
            return None
        return self._claim_pin(prop["value"]["pin"], role, f"{owner} ({key})", prop.get("line"))

    def _prop_int(
        self, props: dict[str, dict], key: str, owner: str,
        default: int | None = 1, min_val: int = 1, max_val: int | None = None,
    ) -> int | None:
        if key not in props:
            return default
        prop = props[key]
        q = self._parse_quantity(prop["value"], prop.get("line"))
        is_valid = (
            q is not None and q.unit is None and isinstance(q.value, int)
            and q.value >= min_val and (max_val is None or q.value <= max_val)
        )
        if not is_valid:
            if max_val is None:
                requirement = f"an integer >= {min_val}"
            else:
                requirement = f"an integer between {min_val} and {max_val}"
            self.error(f"{owner} {key!r} must be {requirement} without units", prop.get("line"))
            return default
        return q.value

    def _prop_time_ms(self, props: dict[str, dict], key: str, owner: str, default: int = 0, positive: bool = False) -> int:
        if key not in props:
            return default
        prop = props[key]
        ms = self._parse_duration_ms(prop["value"], f"{owner} {key!r}", prop.get("line"), positive=positive)
        if ms is None:
            return default
        return ms

    def _prop_bool(self, props: dict[str, dict], key: str, owner: str, default: bool = False) -> bool:
        if key not in props:
            return default
        prop = props[key]
        if prop["value"].get("type") != "bool":
            self.error(f"{owner} {key!r} must be true or false", prop.get("line"))
            return default
        return prop["value"]["value"]

    # ---------- Symbols ----------

    def _check_unique(self, name: str, kind: str, line: int | None) -> bool:
        existing = self.symbols.lookup_kind(name)
        if existing is not None:
            self.error(f"redeclaration of {kind} {name!r} (already declared as {existing})", line)
            return False
        return True

    def _lookup(self, name: str, kind: str, line: int | None):
        table = self.symbols.table_for(kind)
        if name in table:
            return table[name]
        other_kind = self.symbols.lookup_kind(name)
        label = "constant" if kind == "const" else kind
        if other_kind:
            self.error(f"{name!r} is a {other_kind}, expected a {label}", line)
        else:
            self.error(f"undeclared {label} {name!r}", line)
        return None

    # ---------- Pass 1: config & const ----------

    def _analyze_config(self, decl: dict) -> None:
        props = self._collect_props(decl["props"], "config", allowed=CONFIG_PROPS)
        cfg = self.config
        cfg.sensor_period_ms = self._prop_time_ms(props, "sensor_period", "config", default=cfg.sensor_period_ms, positive=True)
        cfg.lcd_period_ms = self._prop_time_ms(props, "lcd_period", "config", default=cfg.lcd_period_ms, positive=True)
        cfg.status_period_ms = self._prop_time_ms(props, "status_period", "config", default=cfg.status_period_ms, positive=True)
        cfg.baud_rate = self._prop_int(props, "baud_rate", "config", default=cfg.baud_rate)
        if "ir_pin" in props:
            cfg.ir_pin = self._prop_pin(props, "ir_pin", "input", "config")
        if "clean_btn" in props:
            cfg.clean_btn = self._prop_pin(props, "clean_btn", "input", "config")
        cfg.ir_next = self._prop_int(props, "ir_next", "config", default=cfg.ir_next, min_val=0, max_val=UINT8_MAX)
        cfg.ir_prev = self._prop_int(props, "ir_prev", "config", default=cfg.ir_prev, min_val=0, max_val=UINT8_MAX)
        self._check_ir_codes_differ(props)

    def _check_ir_codes_differ(self, props: dict[str, dict]) -> None:
        if self.config.ir_next != self.config.ir_prev:
            return
        if "ir_next" not in props and "ir_prev" not in props:
            return
        reported_prop = props.get("ir_prev", props.get("ir_next"))
        self.error(f"config 'ir_next' and 'ir_prev' cannot use the same IR code (0x{self.config.ir_next:02X})",
                   reported_prop.get("line"))

    def _analyze_const(self, decl: dict) -> None:
        name = decl["name"]
        line = decl.get("line")
        if not self._check_unique(name, "const", line):
            return
        quantity = self._parse_quantity(decl["value"], line)
        if quantity is not None:
            self.symbols.consts[name] = ConstSymbol(name, quantity)

    # ---------- Pass 1: sensors ----------

    def _analyze_sensor(self, decl: dict) -> None:
        name = decl["name"]
        line = decl.get("line")
        owner = f"sensor {name!r}"
        if not self._check_unique(name, "sensor", line):
            return
        props = self._collect_props(decl["props"], owner)
        if not props:
            self.error(f"{owner} has no properties", line)
            return
        symbol = self._build_sensor(name, owner, props, line)
        if symbol is not None:
            self.symbols.sensors[name] = symbol

    def _build_sensor(self, name: str, owner: str, props: dict[str, dict], line: int | None) -> SensorSymbol | None:
        # The sensor kind is inferred from its properties, checked in this order.
        if "trig" in props or "echo" in props:
            return self._build_ultrasonic_sensor(name, owner, props, line)
        if "clean_air" in props:
            return self._build_gas_sensor(name, owner, props, line)
        if "range" in props:
            return self._build_analog_sensor(name, owner, props, line)
        if "per_visitor" in props:
            return self._build_counter_sensor(name, owner, props, line)
        if "pin" in props:
            return self._build_generic_pin_sensor(name, owner, props)
        self.error(f"{owner} must specify either 'pin' or ultrasonic 'trig'/'echo' pins", line)
        return None

    def _build_ultrasonic_sensor(self, name: str, owner: str, props: dict[str, dict], line: int | None) -> SensorSymbol | None:
        self._report_unexpected_props(props, ULTRASONIC_PROPS, f"ultrasonic {owner}")
        if "trig" not in props or "echo" not in props:
            self.error(f"ultrasonic {owner} requires both 'trig' and 'echo' pins", line)
            return None
        trig = self._prop_pin(props, "trig", "output", owner)
        echo = self._prop_pin(props, "echo", "input", owner)
        full_cm, empty_cm = self._ultrasonic_fill_levels(owner, props, line)
        unit = "%" if full_cm is not None else "cm"
        warmup_ms = self._prop_time_ms(props, "warmup", owner)
        return SensorSymbol(
            name, "ultrasonic", unit,
            {"trig": trig, "echo": echo, "full_cm": full_cm, "empty_cm": empty_cm, "warmup_ms": warmup_ms},
        )

    def _ultrasonic_fill_levels(self, owner: str, props: dict[str, dict], line: int | None) -> tuple[float | None, float | None]:
        """Valid 'full'/'empty' distances make the sensor report a fill %; otherwise (None, None) and it reports cm."""
        has_full = "full" in props
        has_empty = "empty" in props
        if has_full != has_empty:
            self.error(f"ultrasonic {owner} must define both 'full' and 'empty' together", line)
            return None, None
        if not has_full:
            return None, None
        full_q = self._parse_quantity(props["full"]["value"], props["full"].get("line"))
        empty_q = self._parse_quantity(props["empty"]["value"], props["empty"].get("line"))
        if full_q is None or empty_q is None:
            return None, None
        if not self._fill_levels_valid(owner, full_q, empty_q, line):
            return None, None
        return float(full_q.value), float(empty_q.value)

    def _fill_levels_valid(self, owner: str, full_q: QuantityValue, empty_q: QuantityValue, line: int | None) -> bool:
        if full_q.unit != "cm" or empty_q.unit != "cm":
            self.error(f"{owner} 'full' and 'empty' must use unit 'cm'", line)
            return False
        if full_q.value <= 0 or empty_q.value <= 0:
            self.error(f"{owner} 'full' and 'empty' distances must be positive", line)
            return False
        if full_q.value >= empty_q.value:
            self.error(f"{owner} 'full' ({full_q.value} cm) must be less than 'empty' ({empty_q.value} cm)", line)
            return False
        return True

    def _build_gas_sensor(self, name: str, owner: str, props: dict[str, dict], line: int | None) -> SensorSymbol | None:
        self._report_unexpected_props(props, GAS_PROPS, f"MQ gas {owner}")
        if "pin" not in props:
            self.error(f"gas {owner} requires a 'pin' property", line)
            return None
        pin = self._prop_pin(props, "pin", "analog", owner)
        clean_air_ppm = self._gas_clean_air_ppm(owner, props["clean_air"])
        smoothing = self._gas_smoothing(owner, props)
        max_ppm = self._gas_max_ppm(owner, props)
        samples = self._prop_int(props, "samples", owner, default=16, max_val=UINT8_MAX)
        warmup_ms = self._prop_time_ms(props, "warmup", owner)
        return SensorSymbol(
            name, "gas_mq135", "ppm",
            {
                "pin": pin,
                "clean_air_ppm": clean_air_ppm,
                "smoothing": smoothing,
                "samples": samples,
                "max_ppm": max_ppm,
                "warmup_ms": warmup_ms,
            },
        )

    def _gas_clean_air_ppm(self, owner: str, prop: dict) -> float:
        default = 420.0
        q = self._parse_quantity(prop["value"], prop.get("line"))
        if q is None:
            return default
        if q.unit != "ppm" or q.value <= 0:
            self.error(f"{owner} 'clean_air' must be a positive quantity in 'ppm'", prop.get("line"))
            return default
        return float(q.value)

    def _gas_smoothing(self, owner: str, props: dict[str, dict]) -> float:
        default = 0.3
        if "smoothing" not in props:
            return default
        prop = props["smoothing"]
        q = self._parse_quantity(prop["value"], prop.get("line"))
        is_valid = q is not None and q.unit is None and 0 < q.value <= 1
        if not is_valid:
            self.error(f"{owner} 'smoothing' must be a unitless number in (0, 1]", prop.get("line"))
            return default
        return float(q.value)

    def _gas_max_ppm(self, owner: str, props: dict[str, dict]) -> float:
        default = 9999.0
        if "max" not in props:
            return default
        prop = props["max"]
        q = self._parse_quantity(prop["value"], prop.get("line"))
        is_valid = q is not None and q.unit == "ppm" and q.value > 0
        if not is_valid:
            self.error(f"{owner} 'max' must be a positive quantity in 'ppm'", prop.get("line"))
            return default
        return float(q.value)

    def _build_analog_sensor(self, name: str, owner: str, props: dict[str, dict], line: int | None) -> SensorSymbol | None:
        self._report_unexpected_props(props, ANALOG_PROPS, f"analog {owner}")
        if "pin" not in props:
            self.error(f"analog {owner} requires a 'pin' property", line)
            return None
        pin = self._prop_pin(props, "pin", "analog", owner)
        value_range = self._parse_range(props["range"]["value"], props["range"].get("line"))
        unit = value_range.unit if value_range is not None else None
        warmup_ms = self._prop_time_ms(props, "warmup", owner)
        return SensorSymbol(name, "analog_mapped", unit, {"pin": pin, "range": value_range, "warmup_ms": warmup_ms})

    def _build_counter_sensor(self, name: str, owner: str, props: dict[str, dict], line: int | None) -> SensorSymbol | None:
        self._report_unexpected_props(props, COUNTER_PROPS, f"counter {owner}")
        if "pin" not in props:
            self.error(f"counter {owner} requires a 'pin' property", line)
            return None
        return SensorSymbol(
            name, "counter", None,
            {
                "pin": self._prop_pin(props, "pin", "input", owner),
                "per_visitor": self._prop_int(props, "per_visitor", owner, max_val=UINT8_MAX),
                "active_low": self._prop_bool(props, "active_low", owner, default=False),
                "cooldown_ms": self._prop_time_ms(props, "cooldown", owner, default=100),
                "debounce_ms": self._prop_time_ms(props, "debounce", owner, default=50),
                "warmup_ms": 0,
            },
        )

    def _build_generic_pin_sensor(self, name: str, owner: str, props: dict[str, dict]) -> SensorSymbol:
        self._report_unexpected_props(props, GENERIC_PIN_PROPS, owner)
        pin_value = props["pin"]["value"]
        is_analog = pin_value.get("type") == "pin" and pin_value["pin"].startswith("A")
        role = "analog" if is_analog else "input"
        pin = self._prop_pin(props, "pin", role, owner)
        warmup_ms = self._prop_time_ms(props, "warmup", owner)
        return SensorSymbol(name, "generic_pin", None, {"pin": pin, "is_analog": is_analog, "warmup_ms": warmup_ms})

    # ---------- Pass 1: actuators ----------

    def _analyze_actuator(self, decl: dict) -> None:
        name = decl["name"]
        line = decl.get("line")
        owner = f"actuator {name!r}"
        if not self._check_unique(name, "actuator", line):
            return
        props = self._collect_props(decl["props"], owner)
        if not props:
            self.error(f"{owner} has no properties", line)
            return
        if "address" in props and "pin" in props:
            self.error(f"{owner} cannot specify both 'pin' and I2C 'address'", line)
            return
        symbol = self._build_actuator(name, owner, props, line)
        if symbol is not None:
            self.symbols.actuators[name] = symbol

    def _build_actuator(self, name: str, owner: str, props: dict[str, dict], line: int | None) -> ActuatorSymbol | None:
        if "address" in props:
            return self._build_lcd_actuator(name, owner, props, line)
        if "pin" in props:
            return self._build_digital_actuator(name, owner, props)
        self.error(f"{owner} must specify either 'pin' or I2C 'address'", line)
        return None

    def _build_lcd_actuator(self, name: str, owner: str, props: dict[str, dict], line: int | None) -> ActuatorSymbol:
        self._report_unexpected_props(props, LCD_PROPS, f"I2C LCD {owner}")
        address = self._prop_int(props, "address", owner, default=None, min_val=0)
        if address is not None:
            self._check_lcd_address(address, owner, props["address"].get("line"))
        self._claim_i2c_pins(owner, line)
        cols = self._prop_int(props, "cols", owner, 16, max_val=UINT8_MAX)
        rows = self._prop_int(props, "rows", owner, 2, max_val=UINT8_MAX)
        return ActuatorSymbol(name, "lcd", {"address": address or DEFAULT_LCD_ADDRESS, "cols": cols, "rows": rows})

    def _check_lcd_address(self, address: int, owner: str, line: int | None) -> None:
        if not (0x08 <= address <= 0x77):
            self.error(f"{owner} I2C address 0x{address:02X} is out of valid 7-bit range (0x08..0x77)", line)
            return
        if self._lcd_address_in_use(address):
            self.error(f"I2C address conflict: 0x{address:02X} on {owner} is already in use", line)

    def _lcd_address_in_use(self, address: int) -> bool:
        return any(
            a.actuator_kind == "lcd" and a.props["address"] == address
            for a in self.symbols.actuators.values()
        )

    def _claim_i2c_pins(self, owner: str, line: int | None) -> None:
        # All I2C devices share the board's SDA/SCL pins, so only the first device claims them.
        sda_scl_pins = BOARD_SPECS[self.board]["i2c_pins"]
        for label, i2c_pin in zip(("I2C SDA", "I2C SCL"), sda_scl_pins):
            already_i2c = i2c_pin in self.symbols.pins and self.symbols.pins[i2c_pin].role == "i2c"
            if not already_i2c:
                self._claim_pin(i2c_pin, "i2c", f"{owner} ({label})", line)

    def _build_digital_actuator(self, name: str, owner: str, props: dict[str, dict]) -> ActuatorSymbol:
        self._report_unexpected_props(props, DIGITAL_ACTUATOR_PROPS, f"digital {owner}")
        led = None
        if "led" in props:
            led = self._prop_pin(props, "led", "output", owner)
        pin = self._prop_pin(props, "pin", "output", owner)
        active_low = self._prop_bool(props, "active_low", owner)
        return ActuatorSymbol(name, "digital", {"pin": pin, "active_low": active_low, "led": led})

    # ---------- Pass 2: thresholds ----------

    def _lookup_rule_sensor(self, name: str, line: int | None) -> SensorSymbol | None:
        """Look up a sensor used in a rule; it must be one the runtime actually reads."""
        sensor = self._lookup(name, "sensor", line)
        if sensor is not None and sensor not in self.sensor_slots:
            in_use = ", ".join(repr(s.name) for s in self.sensor_slots if s is not None) or "none"
            self.error(
                f"sensor {name!r} cannot be used in rules: the runtime only reads one gas/analog-pin sensor, "
                f"one ultrasonic sensor and one counter sensor (in use: {in_use})",
                line,
            )
        return sensor

    def _lookup_switchable_actuator(self, name: str, line: int | None) -> ActuatorSymbol | None:
        actuator = self._lookup(name, "actuator", line)
        if actuator is None:
            return None
        if actuator.actuator_kind != "digital":
            self.error(f"actuator {name!r} is of kind {actuator.actuator_kind!r} and cannot be switched on/off", line)
            return None
        return actuator

    def _resolve_threshold(self, node: dict, sensor: SensorSymbol, line: int | None) -> ResolvedThreshold | None:
        source = self._threshold_quantity(node, line)
        if source is None:
            return None
        quantity, const_name = source
        aligned = self._align_threshold_unit(quantity, sensor, line)
        if aligned is None:
            return None
        self._warn_if_threshold_out_of_range(aligned.value, sensor, line)
        return ResolvedThreshold(aligned.value, aligned.unit, const_name)

    def _threshold_quantity(self, node: dict, line: int | None) -> tuple[QuantityValue, str | None] | None:
        """A threshold is a literal quantity or a constant name. Returns (quantity, const name or None)."""
        if node["type"] == "const_ref":
            const = self._lookup(node["name"], "const", line)
            if const is None:
                return None
            return const.quantity, const.name
        quantity = self._parse_quantity(node, line)
        if quantity is None:
            return None
        return quantity, None

    def _align_threshold_unit(self, quantity: QuantityValue, sensor: SensorSymbol, line: int | None) -> QuantityValue | None:
        if quantity.unit == sensor.unit:
            return quantity
        if sensor.unit in TIME_TO_MS and quantity.unit in TIME_TO_MS:
            return convert_time(quantity, sensor.unit)
        self.error(f"unit mismatch for sensor {sensor.name!r}: expected {sensor.unit!r}, got {quantity.unit!r}", line)
        return None

    def _warn_if_threshold_out_of_range(self, value: int | float, sensor: SensorSymbol, line: int | None) -> None:
        if sensor.unit == "%" and not (0 <= value <= 100):
            self.warn(f"threshold {value}% for sensor {sensor.name!r} is outside 0..100%", line)
            return
        if sensor.sensor_kind != "analog_mapped":
            return
        value_range = sensor.props.get("range")
        if value_range is not None and not (value_range.low <= value <= value_range.high):
            self.warn(
                f"threshold {value} for sensor {sensor.name!r} is outside declared range {value_range.low}..{value_range.high}",
                line,
            )

    # ---------- Pass 2: if rules ----------

    def _analyze_if(self, item: dict) -> IfRule | None:
        line = item.get("line")
        sensor = self._lookup_rule_sensor(item["sensor"], line)
        threshold = None
        if sensor is not None:
            threshold = self._resolve_threshold(item["threshold"], sensor, line)
        actions = self._analyze_actions(item["actions"], line)
        if sensor is None or threshold is None:
            return None
        return IfRule(sensor.name, item["op"], threshold, actions)

    def _analyze_actions(self, action_nodes: list[dict], line: int | None) -> list[SwitchAction | AlertAction]:
        actions: list[SwitchAction | AlertAction] = []
        for node in action_nodes:
            if node["type"] == "switch":
                action = self._analyze_switch_action(node, line)
            elif node["type"] == "alert":
                action = self._analyze_alert_action(node["message"], line)
            else:
                action = None
            if action is not None:
                actions.append(action)
        return actions

    def _analyze_switch_action(self, node: dict, line: int | None) -> SwitchAction | None:
        actuator = self._lookup_switchable_actuator(node["target"], line)
        if actuator is None:
            return None
        duration_ms = None
        if node.get("duration") is not None:
            self.timed_switches.append((actuator.name, line))
            label = f"switch duration on {actuator.name!r}"
            duration_ms = self._parse_duration_ms(node["duration"], label, line, positive=True)
        return SwitchAction(actuator.name, node["state"], duration_ms)

    def _analyze_alert_action(self, message: str, line: int | None) -> AlertAction:
        if not message:
            self.warn("empty alert message", line)
        lcds = [a for a in self.symbols.actuators.values() if a.actuator_kind == "lcd"]
        if not lcds:
            self.warn(f"alert {message!r} has no LCD actuator declared; it will output to Serial only", line)
            return AlertAction(message)
        max_cols = min(a.props["cols"] for a in lcds)
        if len(message) > max_cols:
            self.warn(f"alert message {message!r} ({len(message)} chars) exceeds LCD width ({max_cols} cols)", line)
        return AlertAction(message)

    # ---------- Pass 2: toggle rules ----------

    def _analyze_toggle(self, item: dict, toggle_lines: dict[str, int | None]) -> ToggleRule | None:
        line = item.get("line")
        target = self._lookup_switchable_actuator(item["target"], line)
        sensor = self._lookup_rule_sensor(item["sensor"], line)
        if target is not None:
            self._register_toggle_target(target.name, toggle_lines, line)
        if target is not None and item.get("boost") is not None:
            self.boosted_toggles.append((target.name, line))

        on_dir = item["on"]["dir"]
        off_dir = item["off"]["dir"]
        directions_opposite = on_dir != off_dir
        if not directions_opposite:
            self.error(f"toggle rule for {item['target']!r} must use opposite directions (both are {on_dir!r})", line)

        on_threshold = None
        off_threshold = None
        if sensor is not None:
            on_threshold = self._resolve_threshold(item["on"]["value"], sensor, line)
            off_threshold = self._resolve_threshold(item["off"]["value"], sensor, line)
        thresholds_known = on_threshold is not None and off_threshold is not None
        if thresholds_known and directions_opposite:
            self._check_hysteresis(item["target"], on_dir, on_threshold, off_dir, off_threshold, line)

        boost = None
        if item.get("boost") is not None:
            boost = self._analyze_boost(item, sensor, on_threshold, line)

        if target is None or sensor is None or not thresholds_known or not directions_opposite:
            return None
        return ToggleRule(target.name, sensor.name, on_dir, on_threshold, off_dir, off_threshold, boost)

    def _register_toggle_target(self, name: str, toggle_lines: dict[str, int | None], line: int | None) -> None:
        if name in toggle_lines:
            self.error(f"actuator {name!r} already has a 'toggle' rule{line_suffix(toggle_lines[name])}", line)
            return
        toggle_lines[name] = line

    def _check_hysteresis(
        self, target_name: str, on_dir: str, on_threshold: ResolvedThreshold,
        off_dir: str, off_threshold: ResolvedThreshold, line: int | None,
    ) -> None:
        # The "off" threshold must sit on the far side of the "on" threshold, or the actuator would flap.
        if on_dir == "above":
            overlaps = off_threshold.value > on_threshold.value
        else:
            overlaps = on_threshold.value > off_threshold.value
        if overlaps:
            self.error(
                f"invalid hysteresis for {target_name!r}: on {on_dir} {on_threshold.value} "
                f"conflicts with off {off_dir} {off_threshold.value}",
                line,
            )

    def _analyze_boost(
        self, item: dict, sensor: SensorSymbol | None, on_threshold: ResolvedThreshold | None, line: int | None,
    ) -> BoostSpec | None:
        boost_node = item["boost"]
        label = f"boost duration on {item['target']!r}"
        duration_ms = self._parse_duration_ms(boost_node["duration"], label, line, positive=True)
        # A bare "boost <duration>;" reuses the toggle's "on" condition.
        direction = boost_node["dir"] or item["on"]["dir"]
        threshold = on_threshold
        if boost_node["value"] and sensor is not None:
            threshold = self._resolve_threshold(boost_node["value"], sensor, line)
        if duration_ms is None or threshold is None:
            return None
        return BoostSpec(direction, threshold, duration_ms)


def analyze(ast: dict) -> AnalyzedProgram:
    return SemanticAnalyzer(ast).analyze()
