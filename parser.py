from lexer import SyntaxErr, strip_quotes, tokenize

'''PARSER: tokens --> AST'''

class Parser:
    def __init__(self, tokens):
        self.tokens = tokens
        self.pos = 0                # index of the current token

    # ----- 5 helper functions -----

    def peek(self):
        return self.tokens[self.pos]

    def check(self, *kinds):
        return self.peek().kind in kinds

    def advance(self):
        # Never moves past EOF, so peek() stays valid after the input ends.
        tok = self.peek()
        if tok.kind != "EOF":
            self.pos += 1
        return tok

    def expect(self, *kinds):
        if not self.check(*kinds):
            self.error("expected " + " or ".join(kinds))
        return self.advance()

    def error(self, message):
        tok = self.peek()
        found = tok.text if tok.kind != "EOF" else "end of file"
        raise SyntaxErr(f"line {tok.line}:{tok.col}: {message}, found {found!r}")

    # ----- function for each grammar rule -----

    # program = board_decl { declaration } EOF ;
    def parse_program(self):
        board = self.parse_board()
        decls = []
        while not self.check("EOF"):            # FOLLOW of the loop is EOF
            decls.append(self.parse_declaration())
        self.expect("EOF")                      # the whole file must be used
        return {"board": board, "decls": decls}

    # board_decl = "board" BOARD_NAME ";" ;
    def parse_board(self):
        self.expect("board")
        name = self.expect("BOARD_NAME")
        self.expect(";")
        return name.text

    # declaration = config_block | device_decl | const_decl | rules_block ;
    def parse_declaration(self):
        # LL(1): the first token tells us which rule to use
        if self.check("config"):
            return self.parse_config()
        if self.check("sensor", "actuator"):
            return self.parse_device()
        if self.check("const"):
            return self.parse_const()
        if self.check("rules"):
            return self.parse_rules()
        self.error("expected config, sensor, actuator, const or rules")

    # config_block = "config" "{" { property } "}" ;
    def parse_config(self):
        self.expect("config")
        props = self.parse_property_block()
        return {"type": "config", "props": props}

    # device_decl = ( "sensor" | "actuator" ) ID "{" { property } "}" ;
    def parse_device(self):
        keyword = self.expect("sensor", "actuator")
        name = self.expect("ID")
        props = self.parse_property_block()
        return {"type": keyword.kind, "name": name.text,
                "props": props, "line": keyword.line}

    # property_block = "{" { property } "}" ;
    def parse_property_block(self):
        self.expect("{")
        props = []
        while self.check("ID"):                 # FIRST(property) = ID
            props.append(self.parse_property())
        self.expect("}")
        return props

    # const_decl = "const" ID "=" quantity ";" ;
    def parse_const(self):
        keyword = self.expect("const")
        name = self.expect("ID")
        self.expect("=")
        value = self.parse_quantity()
        self.expect(";")
        return {"type": "const", "name": name.text, "value": value, "line": keyword.line}

    # property = ID "=" value ";" ;
    def parse_property(self):
        name = self.expect("ID")
        self.expect("=")
        value = self.parse_value()
        self.expect(";")
        return {"name": name.text, "value": value, "line": name.line}

    # value = PIN | "true" | "false" | STRING | quantity [ ".." quantity ] ;
    def parse_value(self):
        if self.check("PIN"):
            return {"type": "pin", "pin": self.advance().text}
        if self.check("true", "false"):
            return {"type": "bool", "value": self.advance().kind == "true"}
        if self.check("STRING"):
            string = self.advance()
            return {"type": "string", "value": strip_quotes(string.text)}
        if self.check("HEX", "FLOAT", "DOUBLE", "INT"):
            return self.parse_quantity_or_range()
        self.error("expected a pin, true, false, a string or a number")

    # quantity_or_range = quantity [ ".." quantity ] ;
    def parse_quantity_or_range(self):
        low = self.parse_quantity()
        if not self.check(".."):
            return low
        self.advance()
        high = self.parse_quantity()
        return {"type": "range", "low": low, "high": high}

    # quantity = number [ UNIT ] ;
    # number = HEX | FLOAT | DOUBLE | INT ;
    def parse_quantity(self):
        number = self.expect("HEX", "FLOAT", "DOUBLE", "INT")
        unit = None
        if self.check("UNIT"):
            unit = self.advance().text
        # The number stays as text; semantic analysis converts it using its kind.
        return {"type": "quantity", "number": number.text,
                "number_kind": number.kind, "unit": unit}

    # rules_block = "rules" "{" { rule | toggle } "}" ;
    def parse_rules(self):
        self.expect("rules")
        self.expect("{")
        items = []
        while not self.check("}"):
            items.append(self.parse_rule_item())
        self.expect("}")
        return {"type": "rules", "items": items}

    def parse_rule_item(self):
        if self.check("if"):
            return self.parse_rule()
        if self.check("toggle"):
            return self.parse_toggle()
        self.error("expected if, toggle or }")

    # rule = "if" ID relop threshold "{" action { action } "}" ;
    # relop = ">" | "<" | ">=" | "<=" ;
    def parse_rule(self):
        start = self.expect("if")
        sensor = self.expect("ID")
        op = self.expect(">", "<", ">=", "<=")
        threshold = self.parse_threshold()
        self.expect("{")
        actions = [self.parse_action()]         # at least one action
        while self.check("ID", "alert"):        # FIRST(action) = ID, alert
            actions.append(self.parse_action())
        self.expect("}")
        return {"type": "if", "sensor": sensor.text, "op": op.kind,
                "threshold": threshold, "actions": actions, "line": start.line}

    # toggle = "toggle" ID "by" ID "{"
    #              "on"  direction threshold ";"
    #              "off" direction threshold ";"
    #              [ "boost" [ direction threshold "for" ] quantity ";" ]
    #          "}" ;
    # direction = "above" | "below" ;
    def parse_toggle(self):
        start = self.expect("toggle")
        target = self.expect("ID")
        self.expect("by")
        sensor = self.expect("ID")
        self.expect("{")
        on_clause = self.parse_toggle_clause("on")
        off_clause = self.parse_toggle_clause("off")
        boost = None
        if self.check("boost"):
            boost = self.parse_boost()
        self.expect("}")
        return {"type": "toggle", "target": target.text, "sensor": sensor.text,
                "on": on_clause, "off": off_clause,
                "boost": boost, "line": start.line}

    # toggle_clause = ( "on" | "off" ) direction threshold ";" ;
    def parse_toggle_clause(self, keyword):
        self.expect(keyword)
        direction = self.expect("above", "below")
        value = self.parse_threshold()
        self.expect(";")
        return {"dir": direction.kind, "value": value}

    # boost = "boost" [ direction threshold "for" ] quantity ";" ;
    def parse_boost(self):
        self.expect("boost")
        direction = None
        value = None
        if self.check("above", "below"):
            direction = self.advance().kind
            value = self.parse_threshold()
            self.expect("for")
        duration = self.parse_quantity()
        self.expect(";")
        return {"dir": direction, "value": value, "duration": duration}

    # threshold = quantity | ID ;
    def parse_threshold(self):
        if self.check("HEX", "FLOAT", "DOUBLE", "INT"):
            return self.parse_quantity()
        if self.check("ID"):                    # a constant name, e.g. ODOR_LIMIT
            return {"type": "const_ref", "name": self.advance().text}
        self.error("expected a number or a constant name")

    # action = ID ( "on" [ "for" quantity ] | "off" ) ";" | "alert" STRING ";" ;
    def parse_action(self):
        if self.check("ID"):
            return self.parse_switch_action()
        if self.check("alert"):
            return self.parse_alert_action()
        self.error("expected a device name or alert")

    # switch_action = ID ( "on" [ "for" quantity ] | "off" ) ";" ;
    def parse_switch_action(self):
        target = self.expect("ID")
        state = self.expect("on", "off")
        duration = None
        if state.kind == "on" and self.check("for"):
            self.advance()
            duration = self.parse_quantity()
        self.expect(";")
        return {"type": "switch", "target": target.text, "state": state.kind, "duration": duration}

    # alert_action = "alert" STRING ";" ;
    def parse_alert_action(self):
        self.expect("alert")
        message = self.expect("STRING")
        self.expect(";")
        return {"type": "alert", "message": strip_quotes(message.text)}


# ------------------------------------------------------------
# PART 3: RUN IT
# ------------------------------------------------------------

EXAMPLE = """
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
"""

if __name__ == "__main__":
    import sys
    import json

    if len(sys.argv) > 1:
        with open(sys.argv[1]) as source_file:
            source = source_file.read()
    else:
        source = EXAMPLE
    try:
        tokens = tokenize(source)
        ast = Parser(tokens).parse_program()
        print(json.dumps(ast, indent=2))
    except SyntaxErr as e:
        print("Syntax error:", e)