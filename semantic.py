"""
SEMANTIC ANALYZER: AST --> decorated AST + symbol table

The parser checks that a program is written correctly. This file checks that it makes sense:
1. Pass 1 reads the declarations: checks each property and fills the symbol table and pin map.
2. Pass 2 reads the rules: checks names, units and thresholds against the symbol table.

While checking, it adds what it learned to the AST nodes (decorates them):
    quantity   value (the number), ms (if it is a duration)
    range      unit
    pin        arduino (name in the generated C++), role
    sensor     kind, unit       (actuator: kind)
    if/toggle  unit (the sensor's unit)
    threshold  compare_to (the number to compare with, in the sensor's unit)
"""

import copy
from collections import namedtuple

# One entry of the symbol table. Constants have a value; sensors and actuators have props.
Symbol = namedtuple("Symbol", "name category kind unit value props", defaults=(None, None))
PinRef = namedtuple("PinRef", "name arduino_expr role owner line")
Range = namedtuple("Range", "low high unit")
# The generated runtime reads one gas, one soap and one visitor sensor.
SensorSlots = namedtuple("SensorSlots", "gas soap visitors")
AnalyzedProgram = namedtuple("AnalyzedProgram", "board ast symbols pins config rules slots fan warnings")


TIME_TO_MS = {"ms": 1, "s": 1000, "min": 60000}

BOARD_SPECS = {
    "uno":   {"adc_max": 1023, "default_baud": 9600,   "i2c_pins": ("A4", "A5"),         "uart_pins": ("D0", "D1")},
    "esp32": {"adc_max": 4095, "default_baud": 115200, "i2c_pins": ("GPIO21", "GPIO22"), "uart_pins": ("GPIO1", "GPIO3")},
}
ESP32_FLASH      = {6, 7, 8, 9, 10, 11}
ESP32_INVALID    = {20, 24, 28, 29, 30, 31}
ESP32_INPUT_ONLY = {34, 35, 36, 39}
ESP32_ADC        = {0, 2, 4, 12, 13, 14, 15, 25, 26, 27, 32, 33, 34, 35, 36, 39}

REQUIRED = object() # marks a property that has no default


def prop(check, default=None, **options):
    # check = the SemanticAnalyzer method that validates the property
    return check, default, options

# PROPERTIES FOR CONFIGS
CONFIG_PROPS = {
    "sensor_period": prop("check_time", 500, positive=True),
    "lcd_period":    prop("check_time", 500, positive=True),
    "status_period": prop("check_time", 2000, positive=True),
    "baud_rate":     prop("check_int"),                         # default depends on the board
    "ir_pin":        prop("check_pin", role="input"),
    "clean_btn":     prop("check_pin", role="input"),
    "ir_next":       prop("check_int", 0x15, low=0, high=255),
    "ir_prev":       prop("check_int", 0x07, low=0, high=255),
}

# PROPERTIES FOR DEVICES
DEVICE_PROPS = {
    "ultrasonic": {
        "trig":        prop("check_pin", REQUIRED, role="output"),
        "echo":        prop("check_pin", REQUIRED, role="input"),
        "full":        prop("check_amount", unit="cm"),
        "empty":       prop("check_amount", unit="cm"),
        "warmup":      prop("check_time", 0),
    },
    "gas_mq135": {
        "pin":         prop("check_pin", REQUIRED, role="analog"),
        "clean_air":   prop("check_amount", 420.0, unit="ppm"),
        "max":         prop("check_amount", 9999.0, unit="ppm"),
        "smoothing":   prop("check_fraction", 0.3),
        "samples":     prop("check_int", 16, high=255),
        "warmup":      prop("check_time", 0),
    },
    "analog_mapped": {
        "pin":         prop("check_pin", REQUIRED, role="analog"),
        "range":       prop("check_range", REQUIRED),
        "warmup":      prop("check_time", 0),
    },
    "counter": {
        "pin":         prop("check_pin", REQUIRED, role="input"),
        "per_visitor": prop("check_int", 1, high=255),
        "active_low":  prop("check_bool", False),
        "cooldown":    prop("check_time", 100),
        "debounce":    prop("check_time", 50),
    },
    "generic_pin": {
        "pin":         prop("check_pin", REQUIRED, role="any"),
        "warmup":      prop("check_time", 0),
    },
    "lcd": {
        "address":     prop("check_i2c_address", REQUIRED),
        "cols":        prop("check_int", 16, high=255),
        "rows":        prop("check_int", 2, high=255),
    },
    "digital": {
        "led":         prop("check_pin", role="output"),
        "pin":         prop("check_pin", REQUIRED, role="output"),
        "active_low":  prop("check_bool", False),
    },
}

# A device's kind is not written in the program. The first of these properties it has decides.
KIND_CLUES = {
    "sensor": {"trig": "ultrasonic", "echo": "ultrasonic", "clean_air": "gas_mq135", 
                "range": "analog_mapped", "per_visitor": "counter", "pin": "generic_pin"},
    "actuator": {"address": "lcd", "pin": "digital"},
}


def parse_number(text, kind):
    if kind == "HEX":
        return int(text, 16)
    if kind == "INT":
        return int(text)
    return float(text.rstrip("fF"))             # DOUBLE, or FLOAT with its "f" suffix


def split_pin(pin):
    prefix = pin.rstrip("0123456789")           # "GPIO25" -> ("GPIO", 25)
    return prefix, int(pin[len(prefix):])


def pin_problem(board, pin, role):
    # Returns why the board cannot use this pin, or None if it can.
    prefix, number = split_pin(pin)
    if board == "uno":
        if prefix == "D" and number > 13:
            return f"invalid Arduino Uno digital pin {pin!r} (valid: D0..D13)"
        if prefix == "D" and role == "analog":
            return f"pin {pin!r} is digital-only on uno; analog sensor requires A0..A5"
        if prefix == "GPIO" or (prefix == "A" and number > 5):
            return f"pin {pin!r} is not valid for board 'uno' (use D0..D13 or A0..A5)"
        return None

    if prefix != "GPIO":
        return f"pin {pin!r} is not valid for board 'esp32' (use GPIO<n>)"
    if number > 39 or number in ESP32_INVALID:
        return f"invalid ESP32 pin {pin!r}"
    if number in ESP32_FLASH:
        return f"pin {pin!r} is reserved for SPI flash on esp32"
    if role == "output" and number in ESP32_INPUT_ONLY:
        return f"pin {pin!r} is input-only on esp32 and cannot be used for output"
    if role == "analog" and number not in ESP32_ADC:
        return f"pin {pin!r} does not support ADC analog input on esp32"
    return None


def can_read_analog(board, pin):
    prefix, number = split_pin(pin.name)
    return prefix == "A" if board == "uno" else number in ESP32_ADC


class SemanticError(Exception):
    def __init__(self, errors):
        self.errors = errors
        super().__init__(f"Semantic analysis failed with {len(errors)} error(s):\n"
                        + "\n".join(f"  - {e}" for e in errors))


class CheckFailed(Exception):
    """Raised by error() and caught by attempt(). Never leaves the analyzer."""


class SemanticAnalyzer:
    def __init__(self, ast):
        self.ast = copy.deepcopy(ast)           # decorate a copy, keep the parser's AST as it was
        self.board = ast["board"]
        self.symbols = {}                       # name -> Symbol
        self.pins = {}                          # pin name -> PinRef
        self.config = None
        self.slots = None                       # set between the two passes
        self.fan = None
        self.toggle_lines = {}                  # actuator name -> line of its toggle rule
        self.errors = []
        self.warnings = []
        self.line = None                        # line of the node being checked

    # ----- helper functions used by every check -----

    def error(self, message):
        # Stop checking the current node, like error() in the parser.
        raise CheckFailed(message)

    def report(self, message, line=None):
        # Write the error down and keep going.
        self.errors.append(f"line {line or self.line}: {message}")

    def warn(self, message):
        self.warnings.append(f"line {self.line}: {message}")

    def attempt(self, check, *args, line=None, default=None, **options):
        # Run one check. If it fails, report it and return the default,
        # so one mistake does not hide the mistakes after it.
        outer_line = self.line
        self.line = line or outer_line
        try:
            return check(*args, **options)
        except CheckFailed as problem:
            self.report(str(problem))
            return default
        finally:
            self.line = outer_line

    # ----- the two passes -----

    def analyze(self):
        # Pass 1: declarations
        rules = []
        for decl in self.ast["decls"]:
            if decl["type"] == "rules":
                rules.extend(decl["items"])
            else:
                self.attempt(self.check_declaration, decl, line=decl["line"])
        if self.config is None:                 # no config block: use the defaults
            self.config = self.check_props([], CONFIG_PROPS, "config")
        if self.config["baud_rate"] is None:
            self.config["baud_rate"] = BOARD_SPECS[self.board]["default_baud"]

        # Pass 2: rules
        self.slots = self.find_sensor_slots()
        self.fan = self.find_fan(rules)
        for rule in rules:
            check = self.check_if if rule["type"] == "if" else self.check_toggle
            self.attempt(check, rule, line=rule["line"])

        if self.errors:
            raise SemanticError(self.errors)
        return AnalyzedProgram(self.board, self.ast, self.symbols, self.pins, self.config, rules, self.slots, self.fan, self.warnings)

    # ----- symbol table -----

    def check_new_name(self, category, name):
        if name in self.symbols:
            self.error(f"redeclaration of {category} {name!r} (already declared as {self.symbols[name].category})")

    def lookup(self, category, name):
        if name not in self.symbols:
            self.error(f"undeclared {category} {name!r}")
        symbol = self.symbols[name]
        if symbol.category != category:
            self.error(f"{name!r} is a {symbol.category}, expected a {category}")
        return symbol

    def symbols_of(self, category):
        return [s for s in self.symbols.values() if s.category == category]

    # ----- pass 1: one function per declaration -----

    def check_declaration(self, decl):
        if decl["type"] == "config":
            self.check_config(decl)
        elif decl["type"] == "const":
            self.check_const(decl)
        else:
            self.check_device(decl)

    def check_config(self, decl):
        if self.config is not None:
            self.error("duplicate 'config' block")
        self.config = self.check_props(decl["props"], CONFIG_PROPS, "config")
        if self.config["ir_next"] == self.config["ir_prev"]:
            self.error(f"config 'ir_next' and 'ir_prev' cannot use the same IR code (0x{self.config['ir_next']:02X})")

    def check_const(self, decl):
        self.check_new_name("constant", decl["name"])
        value, unit = self.check_quantity(decl["value"])
        self.symbols[decl["name"]] = Symbol(decl["name"], "constant", decl["value"]["number_kind"], unit, value=value)

    def check_device(self, decl):
        category, name = decl["type"], decl["name"]
        owner = f"{category} {name!r}"          # how messages refer to this device
        self.check_new_name(category, name)
        kind = self.find_device_kind(decl, owner)
        props = self.check_props(decl["props"], DEVICE_PROPS[kind], owner)
        unit = self.find_unit(kind, props)
        self.symbols[name] = Symbol(name, category, kind, unit, props=props)
        decl["kind"] = kind
        if category == "sensor":
            decl["unit"] = unit

        # Checks that involve more than one property
        if kind == "ultrasonic":
            self.check_fill_levels(decl, props, owner)
        if kind == "lcd":
            self.claim_i2c_pins(owner)

    def find_device_kind(self, decl, owner):
        given = {p["name"] for p in decl["props"]}
        clues = KIND_CLUES[decl["type"]]
        for name, kind in clues.items():
            if name in given:
                return kind
        self.error(f"{owner} needs at least one of these properties: {', '.join(clues)}")

    def find_unit(self, kind, props):
        if kind == "ultrasonic":                # reports a fill level if it knows full and empty
            return "cm" if props["full"] is None else "%"
        if kind == "gas_mq135":
            return "ppm"
        if kind == "analog_mapped" and props["range"] is not None:
            return props["range"].unit
        return None

    def check_fill_levels(self, decl, props, owner):
        given = {p["name"] for p in decl["props"]}
        if ("full" in given) != ("empty" in given):
            self.error(f"ultrasonic {owner} must define both 'full' and 'empty' together")
        full, empty = props["full"], props["empty"]
        if full is not None and empty is not None and full >= empty:
            self.error(f"{owner} 'full' ({full} cm) must be less than 'empty' ({empty} cm)")

    # ----- properties -----

    def check_props(self, prop_nodes, spec, owner):
        # Checks every property against its table row. Returns {name: checked value or default}.
        given = {}
        for node in prop_nodes:
            name = node["name"]
            if name in given:
                self.report(f"duplicate property {name!r} in {owner}", node["line"])
            elif name not in spec:
                self.report(f"unexpected property {name!r} on {owner} (allowed: {', '.join(sorted(spec))})", node["line"])
            else:
                given[name] = node

        values = {}
        for name, (check, default, options) in spec.items():
            if default is REQUIRED:
                default = None
                if name not in given:
                    self.report(f"{owner} requires a {name!r} property")
            values[name] = default
            if name in given:
                values[name] = self.attempt(getattr(self, check), given[name]["value"], owner, name,
                                            line=given[name]["line"], default=default, **options)
        return values

    # ----- one function per type of value -----

    def check_quantity(self, node):
        if node["type"] != "quantity":
            self.error(f"expected numeric quantity, got {node['type']!r}")
        if node["number_kind"] == "HEX" and node["unit"] is not None:
            self.error(f"hex literal {node['number']} cannot have unit {node['unit']!r}")
        node["value"] = parse_number(node["number"], node["number_kind"])
        return node["value"], node["unit"]

    def check_int(self, node, owner, name, low=1, high=None):
        value, unit = self.check_quantity(node)
        if unit is not None or not isinstance(value, int) or value < low or (high is not None and value > high):
            allowed = f"an integer >= {low}" if high is None else f"an integer between {low} and {high}"
            self.error(f"{owner} {name!r} must be {allowed} without units")
        return value

    def check_fraction(self, node, owner, name):
        value, unit = self.check_quantity(node)
        if unit is not None or not 0 < value <= 1:
            self.error(f"{owner} {name!r} must be a unitless number in (0, 1]")
        return float(value)

    def check_amount(self, node, owner, name, unit):
        value, given_unit = self.check_quantity(node)
        if given_unit != unit or value <= 0:
            self.error(f"{owner} {name!r} must be a positive quantity in {unit!r}")
        return float(value)

    def check_time(self, node, owner, name, positive=False):
        value, unit = self.check_quantity(node)
        if unit not in TIME_TO_MS:
            self.error(f"{owner} {name!r} requires a time unit (ms, s, min), got {unit!r}")
        if positive and value <= 0:
            self.error(f"{owner} {name!r} must be greater than 0")
        node["ms"] = round(value * TIME_TO_MS[unit])
        return node["ms"]

    def check_bool(self, node, owner, name):
        if node["type"] != "bool":
            self.error(f"{owner} {name!r} must be true or false")
        return node["value"]

    def check_range(self, node, owner, name):
        if node["type"] != "range":
            self.error(f"{owner} {name!r} must be a range (e.g. 0 .. 1000 ppm), got {node['type']!r}")
        low, low_unit = self.check_quantity(node["low"])
        high, high_unit = self.check_quantity(node["high"])
        low_unit = low_unit or high_unit        # "0 .. 1000 ppm": one unit covers both
        high_unit = high_unit or low_unit
        if low_unit != high_unit:
            if low_unit not in TIME_TO_MS or high_unit not in TIME_TO_MS:
                self.error(f"range bounds have incompatible units ({low_unit!r} vs {high_unit!r})")
            low, high = low * TIME_TO_MS[low_unit], high * TIME_TO_MS[high_unit]
            high_unit = "ms"
        if low >= high:
            self.error(f"range lower bound ({low}) must be less than upper bound ({high})")
        node["unit"] = high_unit
        return Range(float(low), float(high), high_unit)

    def check_i2c_address(self, node, owner, name):
        address = self.check_int(node, owner, name, low=0)
        if not 0x08 <= address <= 0x77:
            self.error(f"{owner} I2C address 0x{address:02X} is out of valid 7-bit range (0x08..0x77)")
        if any(a.kind == "lcd" and a.props["address"] == address for a in self.symbols_of("actuator")):
            self.error(f"I2C address conflict: 0x{address:02X} on {owner} is already in use")
        return address

    def check_pin(self, node, owner, name, role):
        if node["type"] != "pin":
            self.error(f"{owner} {name!r} must be a pin")
        if role == "any":
            role = "analog" if node["pin"].startswith("A") else "input"
        pin = self.claim_pin(node["pin"], role, f"{owner} ({name})")
        node["arduino"], node["role"] = pin.arduino_expr, role
        return pin

    def claim_pin(self, pin, role, owner):
        # Each pin can have only one user.
        prefix, number = split_pin(pin)
        pin = f"{prefix}{number}"               # "A05" and "A5" are the same pin
        problem = pin_problem(self.board, pin, role)
        if problem is not None:
            self.error(problem)
        if pin in self.pins:
            other = self.pins[pin]
            self.error(f"pin conflict: {pin} used by {owner} is already assigned to {other.owner} (line {other.line})")
        if pin in BOARD_SPECS[self.board]["uart_pins"]:
            self.warn(f"pin {pin} used by {owner} is a UART Serial pin on {self.board}")
        arduino_expr = pin if prefix == "A" else str(number)        # A0 stays "A0", D7 becomes "7"
        self.pins[pin] = PinRef(pin, arduino_expr, role, owner, self.line)
        return self.pins[pin]

    def claim_i2c_pins(self, owner):
        # All I2C devices share the same two pins, so only the first one claims them.
        for label, pin in zip(("I2C SDA", "I2C SCL"), BOARD_SPECS[self.board]["i2c_pins"]):
            if pin not in self.pins or self.pins[pin].role != "i2c":
                self.claim_pin(pin, "i2c", f"{owner} ({label})")

    # ----- between the passes: which devices the runtime uses -----

    def find_sensor_slots(self):
        sensors = self.symbols_of("sensor")
        # A plain pin sensor can stand in for the gas sensor if its pin can be read as analog.
        plain = [s for s in sensors if s.kind == "generic_pin" and s.props["pin"] is not None
                and can_read_analog(self.board, s.props["pin"])]
        gas = [s for s in sensors if s.kind in ("gas_mq135", "analog_mapped")] + plain
        soap = [s for s in sensors if s.kind == "ultrasonic"]
        visitors = [s for s in sensors if s.kind == "counter"]
        return SensorSlots(*(found[0] if found else None for found in (gas, soap, visitors)))

    def find_fan(self, rules):
        # The fan is the target of the first toggle rule, else the actuator named "fan".
        targets = [rule["target"] for rule in rules if rule["type"] == "toggle"]
        symbol = self.symbols.get(targets[0] if targets else "fan")
        return symbol if symbol is not None and symbol.kind == "digital" else None

    # ----- pass 2: one function per rule -----

    def check_if(self, rule):
        self.attempt(self.check_if_condition, rule)
        for action in rule["actions"]:
            check = self.check_switch if action["type"] == "switch" else self.check_alert
            self.attempt(check, action)

    def check_if_condition(self, rule):
        sensor = self.lookup_rule_sensor(rule["sensor"])
        rule["unit"] = sensor.unit
        self.check_threshold(rule["threshold"], sensor)

    def check_switch(self, action):
        target = self.lookup_switchable(action["target"])
        if action["duration"] is not None:
            self.check_is_fan(target, f"'{target.name} on for' is not supported: only the fan can be switched on for a duration")
            self.check_time(action["duration"], f"actuator {target.name!r}", "on for", positive=True)

    def check_alert(self, action):
        message = action["message"]
        if not message:
            self.warn("empty alert message")
        widths = [a.props["cols"] for a in self.symbols_of("actuator") if a.kind == "lcd"]
        if not widths:
            self.warn(f"alert {message!r} has no LCD actuator declared; it will output to Serial only")
        elif len(message) > min(widths):
            self.warn(f"alert message {message!r} ({len(message)} chars) exceeds LCD width ({min(widths)} cols)")

    def check_toggle(self, rule):
        target = self.lookup_switchable(rule["target"])
        if target.name in self.toggle_lines:
            self.error(f"actuator {target.name!r} already has a 'toggle' rule (line {self.toggle_lines[target.name]})")
        self.toggle_lines[target.name] = self.line
        sensor = self.lookup_rule_sensor(rule["sensor"])
        rule["unit"] = sensor.unit

        on, off = rule["on"], rule["off"]
        if on["dir"] == off["dir"]:
            self.error(f"toggle rule for {target.name!r} must use opposite directions (both are {on['dir']!r})")
        on_value = self.check_threshold(on["value"], sensor)
        off_value = self.check_threshold(off["value"], sensor)
        # "off" must be on the far side of "on", or the actuator would keep flipping.
        if (off_value > on_value) if on["dir"] == "above" else (on_value > off_value):
            self.error(f"invalid hysteresis for {target.name!r}: on {on['dir']} {on_value} "
                    f"conflicts with off {off['dir']} {off_value}")
        if rule["boost"] is not None:
            self.check_boost(rule, target, sensor)

    def check_boost(self, rule, target, sensor):
        boost = rule["boost"]
        self.check_is_fan(target, f"'boost' on the toggle rule for {target.name!r} is not supported: boost only drives the fan")
        self.check_time(boost["duration"], f"actuator {target.name!r}", "boost", positive=True)
        if boost["value"] is None:              # "boost 30 s;" uses the same condition as "on"
            boost["dir"], boost["value"] = rule["on"]["dir"], rule["on"]["value"]
        else:
            self.check_threshold(boost["value"], sensor)

    # ----- parts of rules -----

    def lookup_rule_sensor(self, name):
        sensor = self.lookup("sensor", name)
        if sensor not in self.slots:
            in_use = ", ".join(repr(s.name) for s in self.slots if s is not None) or "none"
            self.error(f"sensor {name!r} cannot be used in rules: the runtime only reads one gas/analog-pin sensor, "
                    f"one ultrasonic sensor and one counter sensor (in use: {in_use})")
        return sensor

    def lookup_switchable(self, name):
        actuator = self.lookup("actuator", name)
        if actuator.kind != "digital":
            self.error(f"actuator {name!r} is of kind {actuator.kind!r} and cannot be switched on/off")
        return actuator

    def check_is_fan(self, target, message):
        if target != self.fan:
            fan = "none" if self.fan is None else repr(self.fan.name)
            self.error(f"{message} (the fan is the first toggle rule's target, else the actuator named 'fan'; here: {fan})")

    def check_threshold(self, node, sensor):
        # Returns the threshold in the sensor's unit, so the two can be compared.
        if node["type"] == "const_ref":
            const = self.lookup("constant", node["name"])
            value, unit = const.value, const.unit
        else:
            value, unit = self.check_quantity(node)
        if unit != sensor.unit:
            if unit not in TIME_TO_MS or sensor.unit not in TIME_TO_MS:
                self.error(f"unit mismatch for sensor {sensor.name!r}: expected {sensor.unit!r}, got {unit!r}")
            value = value * TIME_TO_MS[unit] / TIME_TO_MS[sensor.unit]
        node["compare_to"] = value

        limits = sensor.props.get("range")
        if sensor.unit == "%" and not 0 <= value <= 100:
            self.warn(f"threshold {value}% for sensor {sensor.name!r} is outside 0..100%")
        elif sensor.unit != "%" and limits is not None and not limits.low <= value <= limits.high:
            self.warn(f"threshold {value} for sensor {sensor.name!r} is outside declared range {limits.low}..{limits.high}")
        return value


def analyze(ast):
    return SemanticAnalyzer(ast).analyze()

# Taking the JSON from the parser result
AST_EXAMPLE = """
{
    "board": "uno",
    "decls": [
        {
        "type": "config",
        "props": [
            {
            "name": "sensor_period",
            "value": {
                "type": "quantity",
                "number": "500",
                "number_kind": "INT",
                "unit": "ms"
            },
            "line": 5
            },
            {
            "name": "ir_pin",
            "value": {
                "type": "pin",
                "pin": "D3"
            },
            "line": 6
            },
            {
            "name": "ir_next",
            "value": {
                "type": "quantity",
                "number": "0x15",
                "number_kind": "HEX",
                "unit": null
            },
            "line": 7
            },
            {
            "name": "ir_prev",
            "value": {
                "type": "quantity",
                "number": "0x07",
                "number_kind": "HEX",
                "unit": null
            },
            "line": 8
            },
            {
            "name": "clean_btn",
            "value": {
                "type": "pin",
                "pin": "D4"
            },
            "line": 9
            }
        ],
        "line": 4
        },
        {
        "type": "const",
        "name": "ODOR_LIMIT",
        "value": {
            "type": "quantity",
            "number": "700",
            "number_kind": "INT",
            "unit": "ppm"
        },
        "line": 12
        },
        {
        "type": "sensor",
        "name": "gas",
        "props": [
            {
            "name": "pin",
            "value": {
                "type": "pin",
                "pin": "A0"
            },
            "line": 14
            },
            {
            "name": "warmup",
            "value": {
                "type": "quantity",
                "number": "5",
                "number_kind": "INT",
                "unit": "s"
            },
            "line": 14
            },
            {
            "name": "clean_air",
            "value": {
                "type": "quantity",
                "number": "420",
                "number_kind": "INT",
                "unit": "ppm"
            },
            "line": 14
            }
        ],
        "line": 14
        },
        {
        "type": "sensor",
        "name": "soap",
        "props": [
            {
            "name": "trig",
            "value": {
                "type": "pin",
                "pin": "D9"
            },
            "line": 15
            },
            {
            "name": "echo",
            "value": {
                "type": "pin",
                "pin": "D10"
            },
            "line": 15
            },
            {
            "name": "full",
            "value": {
                "type": "quantity",
                "number": "2",
                "number_kind": "INT",
                "unit": "cm"
            },
            "line": 15
            },
            {
            "name": "empty",
            "value": {
                "type": "quantity",
                "number": "20",
                "number_kind": "INT",
                "unit": "cm"
            },
            "line": 15
            }
        ],
        "line": 15
        },
        {
        "type": "sensor",
        "name": "visitors",
        "props": [
            {
            "name": "pin",
            "value": {
                "type": "pin",
                "pin": "D2"
            },
            "line": 16
            },
            {
            "name": "per_visitor",
            "value": {
                "type": "quantity",
                "number": "2",
                "number_kind": "INT",
                "unit": null
            },
            "line": 16
            }
        ],
        "line": 16
        },
        {
        "type": "actuator",
        "name": "fan",
        "props": [
            {
            "name": "pin",
            "value": {
                "type": "pin",
                "pin": "D7"
            },
            "line": 18
            },
            {
            "name": "active_low",
            "value": {
                "type": "bool",
                "value": true
            },
            "line": 18
            },
            {
            "name": "led",
            "value": {
                "type": "pin",
                "pin": "D8"
            },
            "line": 18
            }
        ],
        "line": 18
        },
        {
        "type": "actuator",
        "name": "buzzer",
        "props": [
            {
            "name": "pin",
            "value": {
                "type": "pin",
                "pin": "D6"
            },
            "line": 19
            }
        ],
        "line": 19
        },
        {
        "type": "actuator",
        "name": "alert_led",
        "props": [
            {
            "name": "pin",
            "value": {
                "type": "pin",
                "pin": "D13"
            },
            "line": 20
            }
        ],
        "line": 20
        },
        {
        "type": "actuator",
        "name": "lcd",
        "props": [
            {
            "name": "address",
            "value": {
                "type": "quantity",
                "number": "0x27",
                "number_kind": "HEX",
                "unit": null
            },
            "line": 21
            }
        ],
        "line": 21
        },
        {
        "type": "rules",
        "items": [
            {
            "type": "toggle",
            "target": "fan",
            "sensor": "gas",
            "on": {
                "dir": "above",
                "value": {
                "type": "const_ref",
                "name": "ODOR_LIMIT"
                }
            },
            "off": {
                "dir": "below",
                "value": {
                "type": "quantity",
                "number": "600",
                "number_kind": "INT",
                "unit": "ppm"
                }
            },
            "boost": {
                "dir": null,
                "value": null,
                "duration": {
                "type": "quantity",
                "number": "30",
                "number_kind": "INT",
                "unit": "s"
                }
            },
            "line": 24
            },
            {
            "type": "if",
            "sensor": "gas",
            "op": ">",
            "threshold": {
                "type": "const_ref",
                "name": "ODOR_LIMIT"
            },
            "actions": [
                {
                "type": "alert",
                "message": "HIGH ODOR"
                }
            ],
            "line": 25
            },
            {
            "type": "if",
            "sensor": "soap",
            "op": "<",
            "threshold": {
                "type": "quantity",
                "number": "10",
                "number_kind": "INT",
                "unit": "%"
            },
            "actions": [
                {
                "type": "alert",
                "message": "LOW SOAP"
                }
            ],
            "line": 26
            },
            {
            "type": "if",
            "sensor": "visitors",
            "op": ">",
            "threshold": {
                "type": "quantity",
                "number": "50",
                "number_kind": "INT",
                "unit": null
            },
            "actions": [
                {
                "type": "alert",
                "message": "CLEANING DUE"
                }
            ],
            "line": 27
            }
        ]
        }
    ]
}
"""

if __name__ == "__main__":
    import json

    try:
        program = analyze(json.loads(AST_EXAMPLE))
        print("DECORATED AST")
        print(json.dumps(program.ast, indent=2))
        print("\nSYMBOL TABLE")
        for s in program.symbols.values():
            print(f"{s.name:<12} {s.category:<10} {s.kind:<12} {s.unit}")
        print("\nPIN MAP")
        for pin in program.pins.values():
            print(f"{pin.name:<12} {pin.role:<10} {pin.owner}")
    except SemanticError as e:
        print(e)
