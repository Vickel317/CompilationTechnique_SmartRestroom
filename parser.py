import re
from collections import namedtuple


# ------------------------------------------------------------
# PART 1: LEXER (text -> tokens)
# ------------------------------------------------------------

# A token = its kind (type), its text (lexeme), and where it is.
Token = namedtuple("Token", "kind text line col")

KEYWORDS = {"board", "sensor", "actuator", "config", "rules", "const",
            "if", "toggle", "by", "above", "below",
            "on", "off", "boost", "for", "alert", "true", "false"}
BOARDS = {"uno", "esp32"}
UNITS = {"ppm", "cm", "ms", "s", "min"}          # "%" is handled as a symbol
PIN_RE = re.compile(r"D[0-9]+|A[0-9]+|GPIO[0-9]+")

# One regex per token class. Order matters: the first match wins.
TOKEN_SPEC = [
    ("SKIP",    r"[ \t\r\n]+"),                                    # spaces, newlines
    ("COMMENT", r"//[^\n]*|/\*[\s\S]*?\*/"),                       # // and /* */
    ("NUMBER",  r"0[xX][0-9A-Fa-f]+|[0-9]+\.[0-9]+|[0-9]+"),       # hex, float, int
    ("STRING",  r'"[^"\n]*"'),                                     # "HIGH ODOR"
    ("WORD",    r"[A-Za-z_][A-Za-z0-9_]*"),                        # classified later
    ("SYMBOL",  r">=|<=|\.\.|[><=;{}%]"),                          # longest first
    ("ERROR",   r"."),                                             # anything else
]
MASTER_RE = re.compile("|".join(f"(?P<{name}>{rx})" for name, rx in TOKEN_SPEC))


class SyntaxErr(Exception):
    pass


def classify_word(word):
    # A word is matched once, then sorted into a token kind in this order.
    if word in KEYWORDS:
        return word                 # keywords use their own text as kind: "if"
    if word in BOARDS:
        return "BOARD_NAME"
    if word in UNITS:
        return "UNIT"
    if PIN_RE.fullmatch(word):
        return "PIN"
    return "ID"


def tokenize(source):
    tokens = []
    line, line_start = 1, 0

    for m in MASTER_RE.finditer(source):
        group, text = m.lastgroup, m.group()
        col = m.start() - line_start + 1

        if group == "WORD":
            tokens.append(Token(classify_word(text), text, line, col))
        elif group in ("NUMBER", "STRING"):
            tokens.append(Token(group, text, line, col))
        elif group == "SYMBOL":
            kind = "UNIT" if text == "%" else text      # symbols use their own text: "{"
            tokens.append(Token(kind, text, line, col))
        elif group == "ERROR":
            raise SyntaxErr(f"line {line}:{col}: unexpected character {text!r}")
        # SKIP and COMMENT produce no token

        # keep line/col correct (comments and spaces can contain newlines)
        if "\n" in text:
            line += text.count("\n")
            line_start = m.start() + text.rfind("\n") + 1

    # EOF: no characters, just marks the end of the input
    tokens.append(Token("EOF", "", line, len(source) - line_start + 1))
    return tokens


# ------------------------------------------------------------
# PART 2: PARSER (tokens -> AST)
# ------------------------------------------------------------

class Parser:
    def __init__(self, tokens):
        self.tokens = tokens
        self.pos = 0                # index of the current token

    # ---------- 5 small helpers, used by every rule ----------

    def peek(self):
        # look at the current token without moving
        return self.tokens[self.pos]

    def check(self, *kinds):
        # is the current token one of these kinds?
        return self.peek().kind in kinds

    def advance(self):
        # take the current token and move to the next one
        tok = self.peek()
        if tok.kind != "EOF":
            self.pos += 1
        return tok

    def expect(self, *kinds):
        # the current token MUST be one of these kinds, otherwise syntax error
        if not self.check(*kinds):
            self.error("expected " + " or ".join(kinds))
        return self.advance()

    def error(self, message):
        tok = self.peek()
        found = tok.text if tok.kind != "EOF" else "end of file"
        raise SyntaxErr(f"line {tok.line}:{tok.col}: {message}, found {found!r}")

    # ---------- one function per grammar rule ----------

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
        self.expect("{")
        props = []
        while self.check("ID"):                 # FIRST(property) = ID
            props.append(self.parse_property())
        self.expect("}")
        return {"type": "config", "props": props}

    # device_decl = ( "sensor" | "actuator" ) ID "{" { property } "}" ;
    def parse_device(self):
        keyword = self.expect("sensor", "actuator")
        name = self.expect("ID")
        self.expect("{")
        props = []
        while self.check("ID"):
            props.append(self.parse_property())
        self.expect("}")
        return {"type": keyword.kind, "name": name.text,
                "props": props, "line": keyword.line}

    # const_decl = "const" ID "=" quantity ";" ;
    def parse_const(self):
        self.expect("const")
        name = self.expect("ID")
        self.expect("=")
        value = self.parse_quantity()
        self.expect(";")
        return {"type": "const", "name": name.text, "value": value}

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
            return {"type": "string", "value": self.advance().text[1:-1]}
        if self.check("NUMBER"):
            low = self.parse_quantity()
            if self.check(".."):                # optional part: [ ".." quantity ]
                self.advance()
                high = self.parse_quantity()
                return {"type": "range", "low": low, "high": high}
            return low
        self.error("expected a pin, true, false, a string or a number")

    # quantity = NUMBER [ UNIT ] ;
    def parse_quantity(self):
        number = self.expect("NUMBER")
        unit = None
        if self.check("UNIT"):                  # optional unit
            unit = self.advance().text
        # number stays as text; semantic analysis converts it (int, float, hex)
        return {"type": "quantity", "number": number.text, "unit": unit}

    # rules_block = "rules" "{" { rule | toggle } "}" ;
    def parse_rules(self):
        self.expect("rules")
        self.expect("{")
        items = []
        while not self.check("}"):
            if self.check("if"):
                items.append(self.parse_rule())
            elif self.check("toggle"):
                items.append(self.parse_toggle())
            else:
                self.error("expected if, toggle or }")
        self.expect("}")
        return {"type": "rules", "items": items}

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

        self.expect("on")
        on_dir = self.expect("above", "below")
        on_value = self.parse_threshold()
        self.expect(";")

        self.expect("off")
        off_dir = self.expect("above", "below")
        off_value = self.parse_threshold()
        self.expect(";")

        boost = None
        if self.check("boost"):
            self.advance()
            b_dir, b_val = None, None
            if self.check("above", "below"):
                b_dir = self.advance().kind
                b_val = self.parse_threshold()
                self.expect("for")
            duration = self.parse_quantity()
            self.expect(";")
            boost = {"dir": b_dir, "value": b_val, "duration": duration}

        self.expect("}")
        return {"type": "toggle", "target": target.text, "sensor": sensor.text,
                "on": {"dir": on_dir.kind, "value": on_value},
                "off": {"dir": off_dir.kind, "value": off_value},
                "boost": boost, "line": start.line}

    # threshold = quantity | ID ;
    def parse_threshold(self):
        if self.check("NUMBER"):
            return self.parse_quantity()
        if self.check("ID"):                    # a constant name, e.g. ODOR_LIMIT
            return {"type": "const_ref", "name": self.advance().text}
        self.error("expected a number or a constant name")

    # action = ID ( "on" [ "for" quantity ] | "off" ) ";" | "alert" STRING ";" ;
    def parse_action(self):
        if self.check("ID"):
            target = self.advance()
            state = self.expect("on", "off")
            duration = None
            if state.kind == "on" and self.check("for"):
                self.advance()
                duration = self.parse_quantity()
            self.expect(";")
            return {"type": "switch", "target": target.text, "state": state.kind, "duration": duration}
        if self.check("alert"):
            self.advance()
            message = self.expect("STRING")
            self.expect(";")
            return {"type": "alert", "message": message.text[1:-1]}
        self.error("expected a device name or alert")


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

    source = open(sys.argv[1]).read() if len(sys.argv) > 1 else EXAMPLE
    try:
        tokens = tokenize(source)
        ast = Parser(tokens).parse_program()
        print(json.dumps(ast, indent=2))
    except SyntaxErr as e:
        print("Syntax error:", e)