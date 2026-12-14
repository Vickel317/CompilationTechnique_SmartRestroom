"""
COMPILER: our language --> Arduino C++

source code --> lexer --> parser --> semantic analyzer --> backend --> C++

python compiler.py restroom.dsl        writes restroom/restroom.ino (open it in the Arduino IDE)
"""

import shutil
import sys
from pathlib import Path

from backend import generate
from lexer import SyntaxErr, tokenize
from parser import Parser
from semantic import SemanticError, analyze


def compile_source(source):
    # LEXER
    tokens = tokenize(source)
    # PARSER
    ast = Parser(tokens).parse_program()
    # SEMANTIC
    program = analyze(ast)                      
    # decorated AST + symbol table
    for warning in program.warnings:
        print("Warning:", warning)
    return generate(program)


if __name__ == "__main__":
    source_file = Path(sys.argv[1] if len(sys.argv) > 1 else "restroom.dsl")
    try:
        code = compile_source(source_file.read_text(encoding="utf-8"))
    except (OSError, SyntaxErr, SemanticError) as e:
        sys.exit(f"Error: {e}")

    # The Arduino IDE wants every sketch in a folder of the same name, next to the library it includes.
    folder = source_file.with_suffix("")
    folder.mkdir(exist_ok=True)
    output_file = folder / f"{folder.name}.ino"
    output_file.write_text(code, encoding="utf-8")
    shutil.copy(Path(__file__).with_name("devices.h"), folder)
    print("C++ saved to", output_file)
