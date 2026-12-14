# COMPILER

## Grammar

Notation (EBNF): `{ x }` = zero or more, `[ x ]` = optional, `|` = or, `"x"` = literal text.
Names in lowercase are grammar rules. Names in UPPERCASE are tokens.

### Syntax (parser)

```ebnf
program        = board_decl { declaration } EOF ;

board_decl     = "board" BOARD_NAME ";" ;

declaration    = config_block | device_decl | const_decl | rules_block ;

config_block   = "config" property_block ;
device_decl    = ( "sensor" | "actuator" ) ID property_block ;
const_decl     = "const" ID "=" quantity ";" ;
rules_block    = "rules" "{" { rule | toggle } "}" ;

property_block = "{" { property } "}" ;
property       = ID "=" value ";" ;
value          = PIN | "true" | "false" | STRING | quantity [ ".." quantity ] ;

quantity       = number [ UNIT ] ;
number         = HEX | FLOAT | DOUBLE | INT ;

rule           = "if" ID relop threshold "{" action { action } "}" ;
relop          = ">" | "<" | ">=" | "<=" ;
threshold      = quantity | ID ;

action         = switch_action | alert_action ;
switch_action  = ID ( "on" [ "for" quantity ] | "off" ) ";" ;
alert_action   = "alert" STRING ";" ;

toggle         = "toggle" ID "by" ID "{" on_clause off_clause [ boost ] "}" ;
on_clause      = "on" direction threshold ";" ;
off_clause     = "off" direction threshold ";" ;
boost          = "boost" [ direction threshold "for" ] quantity ";" ;
direction      = "above" | "below" ;
```

### Tokens (lexer)

```ebnf
BOARD_NAME     = "uno" | "esp32" ;
UNIT           = "ppm" | "cm" | "ms" | "s" | "min" | "%" ;
PIN            = ( "D" | "A" | "GPIO" ) digit { digit } ;
ID             = letter { letter | digit } ;

HEX            = "0" ( "x" | "X" ) hex_digit { hex_digit } ;
FLOAT          = digit { digit } "." digit { digit } ( "f" | "F" ) ;
DOUBLE         = digit { digit } "." digit { digit } ;
INT            = digit { digit } ;

STRING         = '"' { any character except '"' and newline } '"' ;

letter         = "A" ... "Z" | "a" ... "z" | "_" ;
digit          = "0" ... "9" ;
hex_digit      = digit | "A" ... "F" | "a" ... "f" ;
```

An `ID` cannot be a keyword, a board name, a unit or a pin.

Keywords: `board` `sensor` `actuator` `config` `rules` `const` `if` `toggle` `by` `above` `below` `on` `off` `boost` `for` `alert` `true` `false`

Spaces, newlines and comments (`// ...` and `/* ... */`) separate tokens and are otherwise ignored.
