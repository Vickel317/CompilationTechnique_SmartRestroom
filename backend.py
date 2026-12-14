"""
BACKEND: decorated AST --> Arduino C++

The parser has one function for each grammar rule. This file has one function for each AST node:
it takes the node, calls the functions of the nodes inside it, and returns their C++.

The C++ classes it uses (one for each kind of device) are in devices.h.
"""

import json

from semantic import PinRef, Range


class CodeGenerator:
    def __init__(self, program):
        self.ast = program.ast
        self.symbols = program.symbols
        self.config = program.config
        self.alerts = []

    # ----- values -----

    # A value of our language --> the same value in C++
    def gen_value(self, value):
        if value is None:
            return "NONE"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str):
            return json.dumps(value, ensure_ascii=False)        # adds the quotes
        if isinstance(value, PinRef):
            return value.arduino_expr
        if isinstance(value, Range):
            return f"{value.low}, {value.high}"
        return str(value)

    def gen_values(self, values):
        return ", ".join(self.gen_value(v) for v in values)

    # ----- function for each AST node -----

    # program = board { declaration }
    def gen_program(self):
        devices = []
        rules = []
        for decl in self.ast["decls"]:
            if decl["type"] in ("sensor", "actuator"):
                devices.append(self.gen_device(decl))
            elif decl["type"] == "rules":
                rules += [self.gen_rule(rule) for rule in decl["items"]]
        # A const needs no C++: the semantic analyzer already put its value in compare_to.

        return "\n".join([
            *self.gen_includes(),
            "",
            f"Settings settings = {{{self.gen_values(self.config.values())}}};",
            "",
            *devices,
            *self.alerts,
            "",
            "void run_rules() {",
            *rules,
            "}",
            "",
            "void setup() {",
            "  start_devices();",
            "}",
            "",
            "void loop() {",
            "  if (read_devices()) {    // true when the sensors have new values",
            "    run_rules();",
            "    write_devices();",
            "  }",
            "}",
            "",
        ])

    # The LCD and the remote need an extra Arduino library, so only ask for them if they are used.
    def gen_includes(self):
        lines = []
        if any(symbol.kind == "lcd" for symbol in self.symbols.values()):
            lines.append("#define USE_LCD")
        if self.config["ir_pin"]:
            lines.append("#define USE_REMOTE")
        return lines + ['#include "devices.h"']

    # sensor soap { trig = D9; echo = D10; }  -->  ultrasonic sensor_soap("soap", "cm", 9, 10, ...);
    def gen_device(self, node):
        symbol = self.symbols[node["name"]]     # has every property, with the defaults filled in
        values = [symbol.name, symbol.unit or "", *symbol.props.values()]
        return f"{symbol.kind} {self.gen_name(symbol.name)}({self.gen_values(values)});"

    # gas  -->  sensor_gas       (so a device called "int" or "delay" is still valid C++)
    def gen_name(self, name):
        return f"{self.symbols[name].category}_{name}"

    def gen_rule(self, node):
        code = self.gen_if(node) if node["type"] == "if" else self.gen_toggle(node)
        return f"  // line {node['line']}\n{code}"

    # if gas > 700 ppm { fan on; }  -->  if (sensor_gas.value > 700) { actuator_fan.on(); }
    def gen_if(self, node):
        condition = self.gen_condition(node["sensor"], node["op"], node["threshold"])
        actions = "".join(f"    {self.gen_action(action)}\n" for action in node["actions"])
        return f"  if ({condition}) {{\n{actions}  }}"

    # toggle fan by gas { on above 700 ppm; off below 600 ppm; boost 30 s; }  -->  one "if" for each part
    def gen_toggle(self, node):
        target = self.gen_name(node["target"])
        on = self.gen_clause(node["sensor"], node["on"])
        off = self.gen_clause(node["sensor"], node["off"])
        lines = [f"  if ({on}) {target}.on();",
                f"  if ({off}) {target}.off();"]
        if node["boost"]:
            boost = self.gen_clause(node["sensor"], node["boost"])
            lines.append(f"  if ({boost}) {target}.on_for({node['boost']['duration']['ms']});")
        return "\n".join(lines)

    # above 700 ppm  -->  sensor_gas.value > 700
    def gen_clause(self, sensor, node):
        op = ">" if node["dir"] == "above" else "<"
        return self.gen_condition(sensor, op, node["value"])

    # gas > 700 ppm  -->  sensor_gas.value > 700
    def gen_condition(self, sensor, op, threshold):
        return f"{self.gen_name(sensor)}.value {op} {float(threshold['compare_to'])}"

    def gen_action(self, node):
        return self.gen_switch(node) if node["type"] == "switch" else self.gen_alert(node)

    # fan on;  fan off;  fan on for 30 s;  -->  actuator_fan.on();  .off();  .on_for(30000);
    def gen_switch(self, node):
        target = self.gen_name(node["target"])
        if node["duration"]:
            return f"{target}.on_for({node['duration']['ms']});"
        return f"{target}.{node['state']}();"

    # alert "HIGH ODOR";  -->  alert_1.raise();   and before the rules:  Alert alert_1("HIGH ODOR");
    def gen_alert(self, node):
        name = f"alert_{len(self.alerts) + 1}"
        self.alerts.append(f"Alert {name}({self.gen_value(node['message'])});")
        return f"{name}.raise();"


def generate(program):
    return CodeGenerator(program).gen_program()


if __name__ == "__main__":
    from semantic import AST_EXAMPLE, analyze

    print(generate(analyze(json.loads(AST_EXAMPLE))))
