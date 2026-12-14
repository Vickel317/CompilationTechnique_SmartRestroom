"""
Smart Restroom DSL -> Arduino (.ino) Compiler Driver

Pipeline:
  1. Lexer             (lexer.py:    tokenize)
  2. Parser            (parser.py:   Parser -> AST)
  3. Semantic Analyzer (semantic.py: analyze -> AnalyzedProgram + SymbolTable)
  4. Code Generator    (codegen.py:  generate_arduino -> Arduino C++ .ino)
"""

import argparse
import json
import sys

from codegen import generate_arduino
from lexer import SyntaxErr, Token, tokenize
from parser import EXAMPLE, Parser
from semantic import ActuatorSymbol, AnalyzedProgram, ConfigInfo, ConstSymbol, PinRef, SemanticError, analyze


# ------------------------------------------------------------
# STAGE 1: TOKENS
# ------------------------------------------------------------

def format_tokens(tokens: list[Token]) -> str:
    rows = [f"{'LINE:COL':<10} {'KIND':<14} LEXEME", "-" * 42]
    rows.extend(f"{f'{t.line}:{t.col}':<10} {t.kind:<14} {t.text!r}" for t in tokens)
    return "\n".join(rows)


# ------------------------------------------------------------
# STAGE 2: AST TREE
# ------------------------------------------------------------

def _format_value(val: dict) -> str:
    kind = val["type"]
    if kind == "pin":
        return f"PIN({val['pin']})"
    if kind == "bool":
        return "true" if val["value"] else "false"
    if kind == "string":
        return f'"{val["value"]}"'
    if kind == "quantity" and val["unit"]:
        return f"{val['number']} {val['unit']}"
    if kind == "quantity":
        return val["number"]
    if kind == "range":
        return f"{_format_value(val['low'])} .. {_format_value(val['high'])}"
    if kind == "const_ref":
        return f"ConstRef({val['name']})"
    return str(val)


# The branch joins an item to its parent; the child prefix carries the parent's
# vertical line down past the item so the item's own children line up under it.
def _tree_branch(is_last: bool) -> str:
    return "`-- " if is_last else "|-- "


def _tree_child_prefix(is_last: bool) -> str:
    return "    " if is_last else "|   "


def format_ast_tree(ast: dict) -> str:
    """Render the parser's dict AST as a readable ASCII tree."""
    lines = [f"Program (board={ast['board']})"]
    decls = ast.get("decls", [])
    for i, decl in enumerate(decls):
        is_last = i == len(decls) - 1
        lines.extend(_format_decl(decl, _tree_branch(is_last), _tree_child_prefix(is_last)))
    return "\n".join(lines)


def _format_decl(decl: dict, branch: str, child_prefix: str) -> list[str]:
    kind = decl["type"]
    if kind == "const":
        return [f"{branch}Const {decl['name']} = {_format_value(decl['value'])}"]
    if kind == "config":
        return [f"{branch}Config", *_format_props(decl["props"], child_prefix)]
    if kind in ("sensor", "actuator"):
        return [f"{branch}{kind.capitalize()} {decl['name']}", *_format_props(decl["props"], child_prefix)]
    if kind == "rules":
        return [f"{branch}Rules", *_format_rule_items(decl["items"], child_prefix)]
    return []


def _format_props(props: list[dict], prefix: str) -> list[str]:
    return [
        f"{prefix}{_tree_branch(j == len(props) - 1)}{p['name']} = {_format_value(p['value'])}"
        for j, p in enumerate(props)
    ]


def _format_rule_items(items: list[dict], prefix: str) -> list[str]:
    lines = []
    for j, item in enumerate(items):
        is_last = j == len(items) - 1
        branch = prefix + _tree_branch(is_last)
        item_prefix = prefix + _tree_child_prefix(is_last)
        if item["type"] == "toggle":
            lines.extend(_format_toggle(item, branch, item_prefix))
        elif item["type"] == "if":
            lines.extend(_format_if(item, branch, item_prefix))
    return lines


def _format_toggle(item: dict, branch: str, prefix: str) -> list[str]:
    on = item["on"]
    off = item["off"]
    has_boost = item.get("boost") is not None
    lines = [
        f"{branch}Toggle {item['target']} by {item['sensor']}",
        f"{prefix}{_tree_branch(False)}on: {on['dir']} {_format_value(on['value'])}",
        f"{prefix}{_tree_branch(not has_boost)}off: {off['dir']} {_format_value(off['value'])}",
    ]
    if has_boost:
        lines.append(f"{prefix}{_tree_branch(True)}boost: {_format_boost(item['boost'])}")
    return lines


def _format_boost(boost: dict) -> str:
    condition = f"{boost['dir']} {_format_value(boost['value'])} for " if boost["value"] else ""
    return f"{condition}{_format_value(boost['duration'])}"


def _format_if(item: dict, branch: str, prefix: str) -> list[str]:
    actions = item["actions"]
    lines = [f"{branch}If ({item['sensor']} {item['op']} {_format_value(item['threshold'])})"]
    for k, action in enumerate(actions):
        lines.append(f"{prefix}{_tree_branch(k == len(actions) - 1)}{_format_action(action)}")
    return lines


def _format_action(action: dict) -> str:
    if action["type"] == "switch":
        duration = f" for {_format_value(action['duration'])}" if action.get("duration") else ""
        return f"Switch({action['target']} -> {action['state']}{duration})"
    return f'Alert("{action["message"]}")'


# ------------------------------------------------------------
# STAGE 3: SYMBOL TABLE
# ------------------------------------------------------------

def format_symbol_table(program: AnalyzedProgram) -> str:
    symbols = program.symbols
    lines = _format_config_summary(program.board, program.config)
    lines += _format_section("Constants", [_format_const_row(c) for c in symbols.consts.values()])
    lines += _format_section("Sensors", [
        f"  {s.name:<16} kind={s.sensor_kind:<14} unit={s.unit or 'unitless'}"
        for s in symbols.sensors.values()
    ])
    lines += _format_section("Actuators", [_format_actuator_row(a) for a in symbols.actuators.values()])
    lines += _format_section("Pin Map", _format_pin_map_rows(symbols.pins))
    if program.warnings:
        lines += _format_section("Warnings", [f"  - {w}" for w in program.warnings])
    return "\n".join(lines)


def _format_section(title: str, rows: list[str]) -> list[str]:
    return ["", f"[{title}]", *(rows or ["  (none)"])]


def _format_config_summary(board: str, config: ConfigInfo) -> list[str]:
    lines = [
        f"Board         : {board}",
        f"Sensor Period : {config.sensor_period_ms} ms",
        f"Serial Baud   : {config.baud_rate}",
    ]
    if config.ir_pin is not None:
        lines.append(
            f"Config IR Pin : {config.ir_pin.name} (Arduino pin {config.ir_pin.arduino_expr}, "
            f"next=0x{config.ir_next:02X}, prev=0x{config.ir_prev:02X})"
        )
    if config.clean_btn is not None:
        lines.append(f"Clean Button  : {config.clean_btn.name} (Arduino pin {config.clean_btn.arduino_expr})")
    return lines


def _format_const_row(const: ConstSymbol) -> str:
    unit = f" {const.quantity.unit}" if const.quantity.unit else ""
    return f"  {const.name:<16} = {const.quantity.value}{unit}"


def _format_actuator_row(actuator: ActuatorSymbol) -> str:
    props = actuator.props
    head = f"  {actuator.name:<16} kind={actuator.actuator_kind:<10} "
    if actuator.actuator_kind == "lcd":
        return head + f"address=0x{props['address']:02X} ({props['cols']}x{props['rows']})"
    led = f" led={props['led'].name}" if props.get("led") else ""
    return head + f"pin={props['pin'].name} active_low={props['active_low']}{led}"


def _format_pin_map_rows(pins: dict[str, PinRef]) -> list[str]:
    if not pins:
        return []
    header = f"  {'PIN':<8} {'C++':<6} {'ROLE':<8} OWNER"
    return [header] + [f"  {r.name:<8} {r.arduino_expr:<6} {r.role:<8} {r.owner}" for r in pins.values()]


# ------------------------------------------------------------
# FULL PIPELINE & CLI
# ------------------------------------------------------------

def compile_source(source: str) -> tuple[list[Token], dict, AnalyzedProgram, str]:
    tokens = tokenize(source)
    ast = Parser(tokens).parse_program()
    analyzed = analyze(ast)
    return tokens, ast, analyzed, generate_arduino(analyzed)


def _build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Compile Smart Restroom DSL to Arduino (.ino)")
    ap.add_argument("input", nargs="?", help="DSL source file (defaults to built-in example)")
    ap.add_argument("-o", "--output", help="Write generated Arduino .ino code to this file")
    ap.add_argument("--tokens", action="store_true", help="Print Stage 1 tokens")
    ap.add_argument("--ast", action="store_true", help="Print Stage 2 AST as an ASCII tree")
    ap.add_argument("--ast-json", action="store_true", help="Print Stage 2 AST as JSON")
    ap.add_argument("--symbols", action="store_true", help="Print Stage 3 symbol table & pin map")
    ap.add_argument("--ino", action="store_true", help="Print Stage 4 generated Arduino .ino code")
    ap.add_argument("--all", action="store_true", help="Print all 4 compiler stages")
    return ap


def _read_source(path: str | None) -> str:
    if not path:
        return EXAMPLE
    with open(path, encoding="utf-8") as source_file:
        return source_file.read()


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        source = _read_source(args.input)
    except OSError as e:
        print(f"Error: cannot read input file {args.input!r}: {e.strerror}", file=sys.stderr)
        return 1
    try:
        tokens, ast, analyzed, ino_code = compile_source(source)
    except SyntaxErr as e:
        print(f"Syntax error: {e}", file=sys.stderr)
        return 1
    except SemanticError as e:
        print(e, file=sys.stderr)
        return 1

    stages = [
        (args.all or args.tokens,   "STAGE 1: TOKENS",                                 lambda: format_tokens(tokens)),
        (args.all or args.ast,      "STAGE 2: AST (TREE)",                             lambda: format_ast_tree(ast)),
        (args.ast_json,             "STAGE 2: AST (JSON)",                             lambda: json.dumps(ast, indent=2)),
        (args.all or args.symbols,  "STAGE 3: SEMANTIC ANALYSIS (SYMBOL TABLE & PIN MAP)", lambda: format_symbol_table(analyzed)),
    ]
    any_stage_requested = any(enabled for enabled, _, _ in stages) or args.ino
    for enabled, heading, render in stages:
        if enabled:
            print(f"=== {heading} ===\n{render()}\n")

    if args.output:
        with open(args.output, "w", encoding="utf-8") as output_file:
            output_file.write(ino_code)
        print(f"Generated Arduino sketch written to {args.output}")

    # With no stage flags and no output file, printing the generated code is the default.
    if args.all or args.ino or (not any_stage_requested and not args.output):
        if any_stage_requested:
            print("=== STAGE 4: GENERATED ARDUINO CODE (.ino) ===")
        print(ino_code, end="")

    # The symbol table stage already lists warnings, so they are only repeated on stderr without it.
    if analyzed.warnings and not (args.all or args.symbols):
        for w in analyzed.warnings:
            print(f"Warning: {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
