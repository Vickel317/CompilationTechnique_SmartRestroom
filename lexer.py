import re
from collections import namedtuple

'''LEXER: input to tokens'''

# A token = its kind (type), its text (lexeme), and where it is.
Token = namedtuple("Token", "kind text line col")

# REGEX
TOKEN_SPEC = [
    ("SPACE",      r"[ \t\r\n]+"),
    ("COMMENT",    r"//[^\n]*|/\*[\s\S]*?\*/"),                # // and /* */
    ("HEX",        r"0[xX][0-9A-Fa-f]+"),                       # 0x27
    ("FLOAT",      r"[0-9]+\.[0-9]+[fF]\b"),                    # 2.5f
    ("DOUBLE",     r"[0-9]+\.[0-9]+"),                          # 2.5
    ("INT",        r"[0-9]+"),                                  # 25
    ("STRING",     r'"[^"\n]*"'),                               # "HIGH ODOR"
    ("KEYWORD",    r"(board|sensor|actuator|config|rules|const|if|toggle|by|above|below|on|off|boost|for|alert|true|false)\b"),
    ("BOARD_NAME", r"(uno|esp32)\b"),
    ("UNIT",       r"(ppm|cm|ms|s|min)\b|%"),
    ("PIN",        r"(D|A|GPIO)[0-9]+\b"),                      # D7, A0, GPIO25
    ("ID",         r"[A-Za-z_][A-Za-z0-9_]*"),                  # any other word
    ("SYMBOL",     r">=|<=|\.\.|[><=;{}]"),                     # longest first
]


class SyntaxErr(Exception):
    pass


def strip_quotes(string_token_text):
    return string_token_text[1:-1]


class Lexer:
    def __init__(self, source):
        self.source = source
        self.pos = 0                # the pointer: index of the current character
        self.line = 1
        self.col = 1

    def match(self):
        # Try each regex at the pointer.
        for kind, regex in TOKEN_SPEC:
            found = re.compile(regex).match(self.source, self.pos)
            if found:
                return kind, found.group()
        raise SyntaxErr(f"line {self.line}:{self.col}: unexpected character {self.source[self.pos]!r}")

    def advance(self, text):
        # Move the pointer past the text, keeping line/col up to date.
        self.pos += len(text)
        if "\n" in text:
            self.line += text.count("\n")
            self.col = len(text) - text.rfind("\n")
        else:
            self.col += len(text)

    def next_token(self):
        while self.pos < len(self.source):
            line, col = self.line, self.col
            kind, text = self.match()
            self.advance(text)
            if kind in ("SPACE", "COMMENT"):
                continue                        # these produce no token
            if kind in ("KEYWORD", "SYMBOL"):
                kind = text                     # the parser looks for "if" or "{", not KEYWORD
            return Token(kind, text, line, col)
        return Token("EOF", "", self.line, self.col)

    def tokenize(self):
        tokens = [self.next_token()]
        while tokens[-1].kind != "EOF":
            tokens.append(self.next_token())
        return tokens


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
