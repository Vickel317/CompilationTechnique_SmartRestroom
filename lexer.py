from collections import namedtuple

'''LEXER: input to tokens'''

# A token = its kind (type), its text (lexeme), and where it is.
Token = namedtuple("Token", "kind text line col")

KEYWORDS = {"board", "sensor", "actuator", "config", "rules", "const",
            "if", "toggle", "by", "above", "below",
            "on", "off", "boost", "for", "alert", "true", "false"}
BOARDS = {"uno", "esp32"}
UNITS = {"ppm", "cm", "ms", "s", "min"}          # "%" is handled as a symbol
PIN_PREFIXES = ("D", "A", "GPIO")                # followed by digits: D7, A0, GPIO25

# Character classes: the current character decides which token we are reading.
WHITESPACE = set(" \t\r\n")
DIGITS = set("0123456789")
HEX_DIGITS = set("0123456789abcdefABCDEF")
LETTERS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
WORD_CHARS = LETTERS | DIGITS
TWO_CHAR_SYMBOLS = {">=", "<=", ".."}
ONE_CHAR_SYMBOLS = set("><=;{}%")


class SyntaxErr(Exception):
    pass


def is_pin(word):
    for prefix in PIN_PREFIXES:
        if word.startswith(prefix) and word[len(prefix):].isdigit():
            return True
    return False


def classify_word(word):
    # A word is read once, then sorted into a token kind in this order.
    if word in KEYWORDS:
        return word                 # keywords use their own text as kind: "if"
    if word in BOARDS:
        return "BOARD_NAME"
    if word in UNITS:
        return "UNIT"
    if is_pin(word):
        return "PIN"
    return "ID"


def classify_symbol(symbol):
    # "%" is lexed as a symbol but used as a unit; other symbols use their own text as kind: "{"
    if symbol == "%":
        return "UNIT"
    return symbol


def strip_quotes(string_token_text):
    return string_token_text[1:-1]


class Lexer:
    def __init__(self, source):
        self.source = source
        self.pos = 0                # the pointer: index of the current character
        self.line = 1
        self.col = 1

    # ---------- small helpers that look at or move the pointer ----------

    def peek(self, offset=0):
        # Look at a character without moving the pointer. "" means end of input.
        index = self.pos + offset
        return self.source[index] if index < len(self.source) else ""

    def advance(self):
        # Move the pointer one character forward, keeping line/col up to date.
        if self.peek() == "\n":
            self.line += 1
            self.col = 1
        else:
            self.col += 1
        self.pos += 1

    def advance_while(self, allowed):
        while self.peek() in allowed:
            self.advance()

    # ---------- the main loop ----------

    def next_token(self):
        self.skip_spaces_and_comments()
        start, line, col = self.pos, self.line, self.col
        kind = self.read_token()                # moves the pointer past the token
        return Token(kind, self.source[start:self.pos], line, col)

    def tokenize(self):
        tokens = [self.next_token()]
        while tokens[-1].kind != "EOF":
            tokens.append(self.next_token())
        return tokens

    def read_token(self):
        # The first character tells us which kind of token starts here.
        char = self.peek()
        if char == "":
            return "EOF"
        if char in DIGITS:
            return self.read_number()
        if char in LETTERS:
            return self.read_word()
        if char == '"':
            return self.read_string()
        return self.read_symbol()

    # ---------- one function per token class ----------

    def skip_spaces_and_comments(self):
        while True:
            if self.peek() in WHITESPACE:
                self.advance()
            elif self.peek() == "/" and self.peek(1) == "/":
                self.skip_line_comment()
            elif self.peek() == "/" and self.peek(1) == "*":
                self.skip_block_comment()
            else:
                return

    def skip_line_comment(self):                # // ...
        while self.peek() not in ("\n", ""):
            self.advance()

    def skip_block_comment(self):               # /* ... */
        line, col = self.line, self.col
        self.advance()
        self.advance()
        while not (self.peek() == "*" and self.peek(1) == "/"):
            if self.peek() == "":               # never closed
                self.error("/", line, col)
            self.advance()
        self.advance()
        self.advance()

    def read_number(self):
        if self.peek() == "0" and self.peek(1) in ("x", "X") and self.peek(2) in HEX_DIGITS:
            self.advance()
            self.advance()
            self.advance_while(HEX_DIGITS)
            return "HEX"                        # 0x27
        self.advance_while(DIGITS)
        if not (self.peek() == "." and self.peek(1) in DIGITS):
            return "INT"                        # 25 (also the 0 in "0..10")
        self.advance()
        self.advance_while(DIGITS)
        if self.peek() in ("f", "F") and self.peek(1) not in WORD_CHARS:
            self.advance()
            return "FLOAT"                      # 2.5f (C-style suffix)
        return "DOUBLE"                         # 2.5

    def read_word(self):
        start = self.pos
        self.advance_while(WORD_CHARS)
        return classify_word(self.source[start:self.pos])

    def read_string(self):                      # "HIGH ODOR"
        line, col = self.line, self.col
        self.advance()
        while self.peek() != '"':
            if self.peek() in ("\n", ""):       # never closed on this line
                self.error('"', line, col)
            self.advance()
        self.advance()
        return "STRING"

    def read_symbol(self):
        char = self.peek()
        pair = char + self.peek(1)
        if pair in TWO_CHAR_SYMBOLS:            # longest first: ">=" before ">"
            self.advance()
            self.advance()
            return pair
        if char in ONE_CHAR_SYMBOLS:
            self.advance()
            return classify_symbol(char)
        self.error(char, self.line, self.col)

    def error(self, char, line, col):
        raise SyntaxErr(f"line {line}:{col}: unexpected character {char!r}")


def tokenize(source):
    return Lexer(source).tokenize()

LEXER_EXAMPLE = """\
board uno;   // a comment produces no token

const ODOR_LIMIT = 700 ppm;

sensor gas   { pin = A0; clean_air = 420.5 ppm; smoothing = 0.2f; }
sensor water { pin = A1; range = 0 .. 100 %; }
actuator fan { pin = D7; active_low = true; }
actuator lcd { address = 0x27; }

rules {
    if gas >= ODOR_LIMIT { fan on; alert "HIGH ODOR"; }
}
"""

if __name__ == "__main__":
    print(LEXER_EXAMPLE)
    print(f"{'POINTER':<12} {'LINE:COL':<10} {'KIND':<12} LEXEME")
    print("-" * 50)
    lexer = Lexer(LEXER_EXAMPLE)
    while True:
        token = lexer.next_token()
        start = lexer.pos - len(token.text)     # the pointer now sits just past the token
        print(f"{f'{start} -> {lexer.pos}':<12} {f'{token.line}:{token.col}':<10} {token.kind:<12} {token.text!r}")
        if token.kind == "EOF":
            break
