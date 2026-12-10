"""
Smart Restroom DSL -> Arduino (.ino) Compiler Driver

Pipeline:
  1. Lexer             (parser.py:   tokenize)
  2. Parser            (parser.py:   Parser -> AST)
  3. Semantic Analyzer (semantic.py: analyze -> AnalyzedProgram + SymbolTable)
  4. Code Generator    (codegen.py:  generate_arduino -> Arduino C++ .ino)
"""

import argparse
import json
import sys

from codegen import generate_arduino
from parser import EXAMPLE, Parser, SyntaxErr, Token, tokenize
from semantic import AnalyzedProgram, SemanticError, analyze


# ------------------------------------------------------------
# STAGE FORMATTERS
# ------------------------------------------------------------

def format_tokens(tokens: list[Token]) -> str:
    rows = [f"{'LINE:COL':<10} {'KIND':<14} LEXEME", "-" * 42]
    rows.extend(f"{f'{t.line}:{t.col}':<10} {t.kind:<14} {t.text!r}" for t in tokens)
    return "\n".join(rows)


def _fmt_value(val: dict) -> str:
    t = val["type"]
    if t == "pin":       return f"PIN({val['pin']})"
    if t == "bool":      return "true" if val["value"] else "false"
    if t == "string":    return f'"{val["value"]}"'
    if t == "quantity":  return f"{val['number']} {val['unit']}" if val["unit"] else val["number"]
    if t == "range":     return f"{_fmt_value(val['low'])} .. {_fmt_value(val['high'])}"
    if t == "const_ref": return f"ConstRef({val['name']})"
    return str(val)


def format_ast_tree(ast: dict) -> str:
    """Render the parser's dict AST as a readable ASCII tree."""
    lines = [f"Program (board={ast['board']})"]
    decls = ast.get("decls", [])

    def emit_props(props: list[dict], prefix: str) -> None:
        for j, p in enumerate(props):
            br = "`-- " if j == len(props) - 1 else "|-- "
            lines.append(f"{prefix}{br}{p['name']} = {_fmt_value(p['value'])}")

    for i, decl in enumerate(decls):
        last = i == len(decls) - 1
        branch, child = ("`-- ", "    ") if last else ("|-- ", "|   ")
        kind = decl["type"]

        if kind == "const":
            lines.append(f"{branch}Const {decl['name']} = {_fmt_value(decl['value'])}")
        elif kind in ("config", "sensor", "actuator"):
            title = "Config" if kind == "config" else f"{kind.capitalize()} {decl['name']}"
            lines.append(f"{branch}{title}")
            emit_props(decl["props"], child)
        elif kind == "rules":
            lines.append(f"{branch}Rules")
            items = decl["items"]
            for j, item in enumerate(items):
                last_item = j == len(items) - 1
                ibr = "`-- " if last_item else "|-- "
                ipref = child + ("    " if last_item else "|   ")
                if item["type"] == "toggle":
                    lines.append(f"{child}{ibr}Toggle {item['target']} by {item['sensor']}")
                    has_boost = item.get("boost") is not None
                    lines.append(f"{ipref}|-- on: {item['on']['dir']} {_fmt_value(item['on']['value'])}")
                    lines.append(f"{ipref}{'|' if has_boost else '`'}-- off: {item['off']['dir']} {_fmt_value(item['off']['value'])}")
                    if has_boost:
                        b = item["boost"]
                        b_cond = f"{b['dir']} {_fmt_value(b['value'])} for " if b["value"] else ""
                        lines.append(f"{ipref}`-- boost: {b_cond}{_fmt_value(b['duration'])}")
                elif item["type"] == "if":
                    lines.append(f"{child}{ibr}If ({item['sensor']} {item['op']} {_fmt_value(item['threshold'])})")
                    for k, act in enumerate(item["actions"]):
                        abr = "`-- " if k == len(item["actions"]) - 1 else "|-- "
                        if act["type"] == "switch":
                            dur = f" for {_fmt_value(act['duration'])}" if act.get("duration") else ""
                            text = f"Switch({act['target']} -> {act['state']}{dur})"
                        else:
                            text = f'Alert("{act["message"]}")'
                        lines.append(f"{ipref}{abr}{text}")

    return "\n".join(lines)


def format_symbol_table(program: AnalyzedProgram) -> str:
    lines = [
        f"Board         : {program.board}",
        f"Sensor Period : {program.config.sensor_period_ms} ms",
        f"Serial Baud   : {program.config.baud_rate}",
    ]
    if program.config.ir_pin is not None:
        lines.append(
            f"Config IR Pin : {program.config.ir_pin.name} (Arduino pin {program.config.ir_pin.arduino_expr}, "
            f"next=0x{program.config.ir_next:02X}, prev=0x{program.config.ir_prev:02X})"
        )
    if program.config.clean_btn is not None:
        lines.append(
            f"Clean Button  : {program.config.clean_btn.name} (Arduino pin {program.config.clean_btn.arduino_expr})"
        )

    def add_section(title: str, rows: list[str]) -> None:
        lines.extend(["", f"[{title}]", *(rows or ["  (none)"])])

    add_section("Constants", [
        f"  {c.name:<16} = {c.quantity.value}{' ' + c.quantity.unit if c.quantity.unit else ''}"
        for c in program.symbols.consts.values()
    ])
    add_section("Sensors", [
        f"  {s.name:<16} kind={s.sensor_kind:<14} unit={s.unit or 'unitless'}"
        for s in program.symbols.sensors.values()
    ])
    add_section("Actuators", [
        f"  {a.name:<16} kind={a.actuator_kind:<10} " + (
            f"address=0x{a.props['address']:02X} ({a.props['cols']}x{a.props['rows']})"
            if a.actuator_kind == "lcd"
            else f"pin={a.props['pin'].name} active_low={a.props['active_low']}" + (
                f" led={a.props['led'].name}" if a.props.get("led") else ""
            )
        )
        for a in program.symbols.actuators.values()
    ])
    pin_rows = [f"  {'PIN':<8} {'C++':<6} {'ROLE':<8} OWNER"] + [
        f"  {r.name:<8} {r.arduino_expr:<6} {r.role:<8} {r.owner}"
        for r in program.symbols.pins.values()
    ] if program.symbols.pins else []
    add_section("Pin Map", pin_rows)

    if program.warnings:
        add_section("Warnings", [f"  - {w}" for w in program.warnings])

    return "\n".join(lines)


# ------------------------------------------------------------
# FULL PIPELINE & CLI
# ------------------------------------------------------------

def compile_source(source: str) -> tuple[list[Token], dict, AnalyzedProgram, str]:
    tokens = tokenize(source)
    ast = Parser(tokens).parse_program()
    analyzed = analyze(ast)
    return tokens, ast, analyzed, generate_arduino(analyzed)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Compile Smart Restroom DSL to Arduino (.ino)")
    ap.add_argument("input", nargs="?", help="DSL source file (defaults to built-in example)")
    ap.add_argument("-o", "--output", help="Write generated Arduino .ino code to this file")
    ap.add_argument("--tokens", action="store_true", help="Print Stage 1 tokens")
    ap.add_argument("--ast", action="store_true", help="Print Stage 2 AST as an ASCII tree")
    ap.add_argument("--ast-json", action="store_true", help="Print Stage 2 AST as JSON")
    ap.add_argument("--symbols", action="store_true", help="Print Stage 3 symbol table & pin map")
    ap.add_argument("--ino", action="store_true", help="Print Stage 4 generated Arduino .ino code")
    ap.add_argument("--all", action="store_true", help="Print all 4 compiler stages")
    args = ap.parse_args(argv)

    source = open(args.input, encoding="utf-8").read() if args.input else EXAMPLE
    try:
        tokens, ast, analyzed, ino_code = compile_source(source)
    except (SyntaxErr, SemanticError) as e:
        prefix = "Syntax error: " if isinstance(e, SyntaxErr) else ""
        print(f"{prefix}{e}", file=sys.stderr)
        return 1

    stages = [
        (args.all or args.tokens,   "STAGE 1: TOKENS",                                 lambda: format_tokens(tokens)),
        (args.all or args.ast,      "STAGE 2: AST (TREE)",                             lambda: format_ast_tree(ast)),
        (args.ast_json,             "STAGE 2: AST (JSON)",                             lambda: json.dumps(ast, indent=2)),
        (args.all or args.symbols,  "STAGE 3: SEMANTIC ANALYSIS (SYMBOL TABLE & PIN MAP)", lambda: format_symbol_table(analyzed)),
    ]
    show_any = any(flag for flag, _, _ in stages) or args.ino
    for enabled, heading, render in stages:
        if enabled:
            print(f"=== {heading} ===\n{render()}\n")

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(ino_code)
        print(f"Generated Arduino sketch written to {args.output}")

    if args.all or args.ino or (not show_any and not args.output):
        if args.all or show_any:
            print("=== STAGE 4: GENERATED ARDUINO CODE (.ino) ===")
        print(ino_code, end="")

    if analyzed.warnings and not (args.all or args.symbols):
        for w in analyzed.warnings:
            print(f"Warning: {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
