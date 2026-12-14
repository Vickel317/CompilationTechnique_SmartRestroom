"""
Automated test suite for the Smart Restroom DSL compiler
(Lexer -> Parser -> Semantic Analyzer -> Tinkercad/Arduino Code Generator).
"""

import contextlib
import io
import unittest

from compiler import compile_source, format_ast_tree, format_symbol_table, format_tokens, main
from lexer import SyntaxErr, tokenize
from parser import EXAMPLE, Parser
from semantic import SemanticError, analyze


SEMANTIC_ERROR_CASES = [
    ("undeclared_sensor",       "board uno; actuator fan { pin = D7; } rules { if ghost > 10 { fan on; } }",
                                "undeclared sensor 'ghost'"),
    ("undeclared_const",        "board uno; sensor gas { pin = A0; range = 0 .. 1000 ppm; } actuator fan { pin = D7; } rules { if gas > MISSING_CONST { fan on; } }",
                                "undeclared constant 'MISSING_CONST'"),
    ("undeclared_actuator",     "board uno; sensor gas { pin = A0; range = 0 .. 1000 ppm; } rules { toggle motor by gas { on above 400 ppm; off below 300 ppm; } }",
                                "undeclared actuator 'motor'"),
    ("lcd_cannot_switch",       "board uno; sensor gas { pin = A0; range = 0 .. 1000 ppm; } actuator lcd { address = 0x27; } rules { if gas > 400 ppm { lcd on; } }",
                                "cannot be switched on/off"),
    ("unit_mismatch",           "board uno; sensor gas { pin = A0; range = 0 .. 1000 ppm; } actuator fan { pin = D7; } rules { if gas > 50 % { fan on; } }",
                                "unit mismatch for sensor 'gas'"),
    ("pin_conflict",            "board uno; sensor visitors { pin = D7; per_visitor = 2; } actuator fan { pin = D7; }",
                                "pin conflict: D7"),
    ("fan_led_pin_conflict",    "board uno; actuator fan { pin = D7; led = D7; }",
                                "pin conflict: D7"),
    ("i2c_pin_conflict_uno",    "board uno; sensor gas { pin = A4; range = 0 .. 1000 ppm; } actuator lcd { address = 0x27; }",
                                "pin conflict: A4"),
    ("duplicate_i2c_address",   "board uno; actuator lcd1 { address = 0x27; } actuator lcd2 { address = 0x27; }",
                                "I2C address conflict: 0x27"),
    ("duplicate_ir_codes",      "board uno; config { ir_pin = D3; ir_next = 0x15; ir_prev = 0x15; }",
                                "cannot use the same IR code"),
    ("invalid_pin_for_board",   "board uno; actuator fan { pin = GPIO25; }",
                                "not valid for board 'uno'"),
    ("esp32_input_only_output", "board esp32; actuator fan { pin = GPIO34; }",
                                "input-only on esp32"),
    ("esp32_flash_pin",         "board esp32; actuator fan { pin = GPIO6; }",
                                "reserved for SPI flash"),
    ("uno_digital_for_analog",  "board uno; sensor gas { pin = D4; range = 0 .. 1000 ppm; }",
                                "digital-only on uno"),
    ("invalid_clean_air_unit",  "board uno; sensor gas { pin = A0; clean_air = 420 %; }",
                                "'clean_air' must be a positive quantity in 'ppm'"),
    ("hysteresis_same_dir",     "board uno; sensor gas { pin = A0; range = 0 .. 1000 ppm; } actuator fan { pin = D7; } rules { toggle fan by gas { on above 400 ppm; off above 300 ppm; } }",
                                "opposite directions"),
    ("hysteresis_overlap",      "board uno; sensor gas { pin = A0; range = 0 .. 1000 ppm; } actuator fan { pin = D7; } rules { toggle fan by gas { on above 300 ppm; off below 400 ppm; } }",
                                "invalid hysteresis"),
    ("duplicate_toggle",        "board uno; sensor gas { pin = A0; range = 0 .. 1000 ppm; } actuator fan { pin = D7; } rules { toggle fan by gas { on above 400 ppm; off below 300 ppm; } toggle fan by gas { on above 500 ppm; off below 350 ppm; } }",
                                "already has a 'toggle' rule"),
    ("invalid_boost_duration",  "board uno; sensor gas { pin = A0; clean_air = 420 ppm; } actuator fan { pin = D7; } rules { toggle fan by gas { on above 700 ppm; off below 600 ppm; boost 0 s; } }",
                                "must be greater than 0"),
    ("invalid_switch_duration", "board uno; sensor gas { pin = A0; clean_air = 420 ppm; } actuator fan { pin = D7; } rules { if gas > 700 ppm { fan on for 30 ppm; } }",
                                "requires a time unit"),
    ("duplicate_symbol",        "board uno; const gas = 400 ppm; sensor gas { pin = A0; range = 0 .. 1000 ppm; }",
                                "redeclaration of sensor 'gas'"),
    ("invalid_range_bounds",    "board uno; sensor gas { pin = A0; range = 1000 .. 100 ppm; }",
                                "lower bound"),
    ("invalid_full_empty",      "board uno; sensor soap { trig = D5; echo = D6; full = 20 cm; empty = 3 cm; }",
                                "must be less than 'empty'"),
    ("hex_with_unit",           "board uno; const BAD = 0x27 ppm;",
                                "hex literal 0x27 cannot have unit"),
    ("second_ultrasonic_in_rule", "board uno; sensor soap { trig = D9; echo = D10; } sensor soap2 { trig = D11; echo = D12; } rules { if soap2 < 5 cm { alert \"S2\"; } }",
                                "sensor 'soap2' cannot be used in rules"),
    ("digital_pin_sensor_in_rule", "board uno; sensor door { pin = D5; } rules { if door > 0 { alert \"D\"; } }",
                                "sensor 'door' cannot be used in rules"),
    ("timed_switch_on_non_fan", "board uno; sensor gas { pin = A0; range = 0 .. 100 ppm; } actuator fan { pin = D7; } actuator lamp { pin = D8; } rules { if gas > 5 ppm { lamp on for 5 s; } }",
                                "'lamp on for' is not supported"),
    ("boost_on_non_fan_toggle", "board uno; sensor gas { pin = A0; range = 0 .. 1000 ppm; } actuator fan { pin = D7; } actuator lamp { pin = D8; } rules { toggle fan by gas { on above 700 ppm; off below 600 ppm; } toggle lamp by gas { on above 800 ppm; off below 100 ppm; boost 10 s; } }",
                                "'boost' on the toggle rule for 'lamp' is not supported"),
    ("samples_overflow",        "board uno; sensor gas { pin = A0; clean_air = 400 ppm; samples = 300; }",
                                "'samples' must be an integer between 1 and 255"),
    ("ir_code_overflow",        "board uno; config { ir_pin = D3; ir_next = 0x1FF; }",
                                "'ir_next' must be an integer between 0 and 255"),
    ("leading_zero_pin_conflict", "board uno; actuator fan { pin = D7; } actuator lamp { pin = D07; }",
                                "pin conflict: D7"),
    ("const_error_has_line",    "board uno;\nconst BAD = 0x27 ppm;",
                                "line 2: hex literal"),
]


class TestValidCompilation(unittest.TestCase):
    def test_builtin_tinkercad_uno_example(self):
        tokens, ast, analyzed, ino = compile_source(EXAMPLE)

        self.assertEqual(analyzed.board, "uno")
        self.assertEqual(analyzed.config.sensor_period_ms, 500)
        self.assertEqual(analyzed.config.ir_pin.name, "D3")
        self.assertEqual((analyzed.config.ir_next, analyzed.config.ir_prev), (0x15, 0x07))
        self.assertEqual(analyzed.config.clean_btn.name, "D4")
        self.assertEqual(analyzed.symbols.consts["ODOR_LIMIT"].quantity.value, 700)
        self.assertEqual(analyzed.symbols.sensors["gas"].sensor_kind, "gas_mq135")
        self.assertEqual(analyzed.symbols.sensors["soap"].sensor_kind, "ultrasonic")
        self.assertEqual(analyzed.symbols.sensors["soap"].unit, "%")
        self.assertEqual(analyzed.symbols.sensors["visitors"].sensor_kind, "counter")
        self.assertEqual(analyzed.symbols.actuators["fan"].props["led"].name, "D8")
        self.assertEqual(analyzed.warnings, [])

        for snippet in (
            "#define DECODE_NEC",
            "#include <IRremote.h>",
            "#include <Wire.h>",
            "#include <LiquidCrystal_I2C.h>",
            "#define HAS_IR 1",
            "#define GAS_MODE_MQ135 1",
            "const int PIN_IR = 3;",
            "const uint8_t PIN_GAS = A0;",
            "const uint8_t PIN_CLEAN_BTN = 4;",
            "const uint8_t PIN_RELAY = 7;",
            "const uint8_t PIN_FAN_LED = 8;",
            "const uint8_t PIN_BUZZER = 6;",
            "const uint8_t PIN_ALERT_LED = 13;",
            "const float ADC_MAX = 1023.0f;",
            "const unsigned long WARMUP_MS        = 5000UL;",
            "const unsigned long FAN_BOOST_MS     = 30000UL;",
            "const float MQ_CLEAN_AIR_PPM = 420.0f;",
            "const float CONST_ODOR_LIMIT = 700.0f;",
            '{ S_AMMONIA, OP_GT, CONST_ODOR_LIMIT, ACT_FAN_BOOST, "", -1, false, 30000UL }',
            '{ S_AMMONIA, OP_GT, CONST_ODOR_LIMIT, ACT_FAN_ON, "", PIN_RELAY, RELAY_ACTIVE_LOW, 0UL }',
            '{ S_AMMONIA, OP_LT, 600.0f, ACT_FAN_OFF, "", PIN_RELAY, RELAY_ACTIVE_LOW, 0UL }',
            '{ S_AMMONIA, OP_GT, CONST_ODOR_LIMIT, ACT_ALERT, "HIGH ODOR", -1, false, 0UL }',
            '{ S_SOAP, OP_LT, 10.0f, ACT_ALERT, "LOW SOAP", -1, false, 0UL }',
            '{ S_VISITORS, OP_GT, 50.0f, ACT_ALERT, "CLEANING DUE", -1, false, 0UL }',
            "const uint8_t RULE_COUNT = 6;",
            "uint8_t findLcdAddress()",
            "void updateDisplay(unsigned long now)",
            "void pollIr()",
        ):
            self.assertIn(snippet, ino)

        # Boost row must precede fan OFF row inside RULES[] so boost lock wins
        rules_block = ino[ino.index("const Rule RULES[]"):ino.index("const uint8_t RULE_COUNT")]
        self.assertLess(rules_block.index("ACT_FAN_BOOST"), rules_block.index("ACT_FAN_OFF"))

        self.assertIn("boost: 30 s", format_ast_tree(ast))
        self.assertIn("Clean Button", format_symbol_table(analyzed))
        self.assertIn("BOARD_NAME", format_tokens(tokens))

    def test_esp32_linear_gas_and_custom_switch_rules(self):
        src = """
        board esp32;
        config { sensor_period = 1 s; }
        const MAX_GAS = 500 ppm;
        sensor odor { pin = GPIO34; range = 0 .. 1000 ppm; }
        sensor tank { trig = GPIO18; echo = GPIO19; }
        actuator exhaust { pin = GPIO25; active_low = false; }
        actuator lamp    { pin = GPIO26; }
        rules {
            toggle exhaust by odor { on above MAX_GAS; off below 300 ppm; boost above 800 ppm for 45 s; }
            if tank > 15 cm { lamp on; }
            if tank <= 5 cm { lamp off; }
        }
        """
        _, _, analyzed, ino = compile_source(src)
        self.assertEqual((analyzed.board, analyzed.config.sensor_period_ms, analyzed.config.baud_rate), ("esp32", 1000, 115200))
        self.assertEqual(analyzed.symbols.sensors["tank"].unit, "cm")
        self.assertNotIn("#include <LiquidCrystal_I2C.h>", ino)
        self.assertNotIn("#include <IRremote.h>", ino)
        for snippet in (
            "#define HAS_IR 0",
            "#define HAS_LCD 0",
            "#define GAS_MODE_MQ135 0",
            "#define SOAP_USE_PCT 0",
            "const float ADC_MAX = 4095.0f;",
            "const uint8_t PIN_GAS = 34;",
            "const uint8_t PIN_RELAY = 25;",
            "const uint8_t PIN_ACT_LAMP = 26;",
            '{ S_AMMONIA, OP_GT, 800.0f, ACT_FAN_BOOST, "", -1, false, 45000UL }',
            '{ S_SOAP, OP_GT, 15.0f, ACT_PIN_ON, "", PIN_ACT_LAMP, ACT_LAMP_ACTIVE_LOW, 0UL }',
            '{ S_SOAP, OP_LE, 5.0f, ACT_PIN_OFF, "", PIN_ACT_LAMP, ACT_LAMP_ACTIVE_LOW, 0UL }',
            "pinMode(PIN_ACT_LAMP, OUTPUT);",
        ):
            self.assertIn(snippet, ino)

    def test_if_timed_boost_and_warnings(self):
        src = """
        board uno;
        sensor gas { pin = A0; range = 0 .. 100 ppm; }
        actuator fan { pin = D0; }
        actuator lcd { address = 0x27; }
        rules {
            if gas > 150 ppm { fan on for 20 s; alert "THIS MESSAGE IS WAY TOO LONG FOR 16 COLS"; }
        }
        """
        _, _, analyzed, ino = compile_source(src)
        warnings = "\n".join(analyzed.warnings)
        self.assertIn('{ S_AMMONIA, OP_GT, 150.0f, ACT_FAN_BOOST, "", -1, false, 20000UL }', ino)
        for expected in ("UART Serial pin", "outside declared range", "exceeds LCD width"):
            self.assertIn(expected, warnings)


class TestNumberTokens(unittest.TestCase):
    def test_each_number_form_has_its_own_kind(self):
        cases = [
            ("0x27", ["HEX"]), ("0X1f", ["HEX"]), ("2.5f", ["FLOAT"]), ("2.5F", ["FLOAT"]),
            ("2.5", ["DOUBLE"]), ("25", ["INT"]), ("2.5 cm", ["DOUBLE", "UNIT"]),
            ("2.5fcm", ["DOUBLE", "ID"]), ("0..10", ["INT", "..", "INT"]),
            ("0.5f..1.5", ["FLOAT", "..", "DOUBLE"]),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual([t.kind for t in tokenize(text)], [*expected, "EOF"])

    def test_number_kinds_convert_to_values(self):
        src = "board uno; const H = 0x1F; const F = 2.5f cm; const D = 2.5 cm; const I = 25;"
        _, _, analyzed, ino = compile_source(src)
        values = {name: const.quantity.value for name, const in analyzed.symbols.consts.items()}
        self.assertEqual(values, {"H": 31, "F": 2.5, "D": 2.5, "I": 25})
        self.assertIn("const float CONST_F = 2.5f;", ino)

    def test_missing_number_is_a_syntax_error(self):
        with self.assertRaises(SyntaxErr) as ctx:
            Parser(tokenize("board uno; const X = ;")).parse_program()
        self.assertIn("expected HEX or FLOAT or DOUBLE or INT, found ';'", str(ctx.exception))


class TestBugFixes(unittest.TestCase):
    def test_time_threshold_is_converted_to_sensor_unit(self):
        src = 'board uno; sensor t { pin = A1; range = 0 .. 10 s; } rules { if t > 500 ms { alert "T"; } }'
        _, _, analyzed, ino = compile_source(src)
        self.assertEqual((analyzed.rules[0].threshold.value, analyzed.rules[0].threshold.unit), (0.5, "s"))
        self.assertIn('{ S_AMMONIA, OP_GT, 0.5f, ACT_ALERT, "T", -1, false, 0UL }', ino)

    def test_digital_pin_sensor_does_not_become_gas_sensor(self):
        _, _, _, ino = compile_source("board uno; sensor door { pin = D5; }")
        self.assertIn("#define HAS_GAS 0", ino)
        self.assertNotIn("PIN_GAS", ino.split("// --- Compiled Settings ---")[0])

    def test_esp32_adc_pin_sensor_still_fills_gas_slot(self):
        _, _, _, ino = compile_source('board esp32; sensor knob { pin = GPIO32; } rules { if knob > 100 { alert "K"; } }')
        self.assertIn("#define HAS_GAS 1", ino)
        self.assertIn('{ S_AMMONIA, OP_GT, 100.0f, ACT_ALERT, "K", -1, false, 0UL }', ino)

    def test_timed_switch_on_fan_is_still_a_boost(self):
        src = "board uno; sensor gas { pin = A0; range = 0 .. 100 ppm; } actuator fan { pin = D7; } rules { if gas > 5 ppm { fan on for 5 s; } }"
        _, _, _, ino = compile_source(src)
        self.assertIn('{ S_AMMONIA, OP_GT, 5.0f, ACT_FAN_BOOST, "", -1, false, 5000UL }', ino)

    def test_leading_zero_pin_is_normalized(self):
        _, _, analyzed, ino = compile_source("board uno; sensor gas { pin = A05; range = 0 .. 9; }")
        self.assertIn("const uint8_t PIN_GAS = A5; // A5", ino)
        self.assertIn("A5", analyzed.symbols.pins)

    def test_cli_reports_missing_input_file(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(["/nonexistent/restroom.dsl"])
        self.assertEqual(code, 1)
        self.assertIn("cannot read input file '/nonexistent/restroom.dsl'", stderr.getvalue())


class TestSemanticErrors(unittest.TestCase):
    def test_all_semantic_error_cases(self):
        for name, src, expected in SEMANTIC_ERROR_CASES:
            with self.subTest(case=name):
                ast = Parser(tokenize(src)).parse_program()
                with self.assertRaises(SemanticError) as ctx:
                    analyze(ast)
                self.assertIn(expected, str(ctx.exception))

    def test_collects_multiple_errors_at_once(self):
        src = """
        board uno;
        sensor gas { pin = D4; range = 100 .. 10 ppm; }
        actuator fan { pin = D4; }
        rules {
            if unknown_sensor > 50 % { unknown_act on; }
        }
        """
        with self.assertRaises(SemanticError) as ctx:
            analyze(Parser(tokenize(src)).parse_program())
        self.assertGreaterEqual(len(ctx.exception.errors), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
