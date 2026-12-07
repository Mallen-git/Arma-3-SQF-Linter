"""Comprehensive tests for the Arma 3 SQF HEMTT Linter."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.analyzer import AnalyzerOptions, SQFAnalyzer
from server.config_loader import ConfigRegistry
from server.lsp_server import SQFLanguageServer
from server.wiki_db import WikiDatabase


class WikiDbTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = WikiDatabase()

    def test_loaded_counts_and_urls(self) -> None:
        self.assertGreater(len(self.db.commands), 2000)
        self.assertGreater(len(self.db.functions), 5000)

        cv = self.db.lookup("createVehicle")
        self.assertIsNotNone(cv)
        assert cv is not None
        self.assertEqual(cv.wiki_url, "https://wiki.hemtt.dev/#/commands/createVehicle")
        md = cv.format_hover_markdown()
        self.assertIn("https://wiki.hemtt.dev/#/commands/createVehicle", md)
        self.assertIn("Creates an empty object", md)

        bis = self.db.lookup("BIS_fnc_spawnGroup")
        self.assertIsNotNone(bis)
        assert bis is not None
        self.assertEqual(
            bis.wiki_url, "https://wiki.hemtt.dev/#/functions/arma3/BIS_fnc_spawnGroup"
        )

        diag_log = self.db.lookup("diag log")
        self.assertIsNotNone(diag_log)
        assert diag_log is not None
        self.assertTrue(diag_log.is_unary)

        tfar = self.db.lookup("TFAR_antennas_fnc_initRadioTower")
        self.assertIsNotNone(tfar)
        assert tfar is not None
        self.assertEqual(tfar.package, "tfar")
        self.assertIn("tfar", self.db.available_packages)
        self.assertIn("tfar", self.db.enabled_packages)


class AnalyzerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = WikiDatabase()

    def _analyze(self, code: str, tmp_dir: Path | None = None, opts: AnalyzerOptions | None = None):
        roots = [tmp_dir] if tmp_dir else []
        reg = ConfigRegistry(roots)
        analyzer = SQFAnalyzer(self.db, reg, roots)
        return analyzer.analyze(code, file_path=(tmp_dir / "test.sqf") if tmp_dir else None, options=opts)

    def test_valid_sqf_no_errors(self) -> None:
        code = '''
params [
    ["_unit", objNull, [objNull]],
    ["_pos", [0, 0, 0], [[]], 3],
    ["_count", 3, [0]]
];

if (isNull _unit) exitWith { false };

private _results = [];
for "_i" from 0 to (_count - 1) step 1 do {
    private _veh = createVehicle ["B_MRAP_01_F", _pos, [], 0, "NONE"];
    _results pushBack _veh;
};

for [{private _j = 0}, {_j < count _results}, {_j = _j + 1}] do {
    private _item = _results select _j;
    _item setDamage 0;
};

{
    if (alive _x) then {
        diag log format ["Unit %1 at %2", _forEachIndex, getPosATL _x];
    } else {
        hint "Dead ""unit""";
    };
} forEach _results;

switch (_count) do {
    case 1: { hint "one"; };
    case 2;
    case 3: { hint "two or three"; };
    default { hint "other"; };
};

try {
    if (_count < 0) then { throw "neg"; };
} catch {
    diag_log _exception;
};

true
'''
        res = self._analyze(code)
        errors = [d for d in res.diagnostics if d.severity == "error"]
        self.assertEqual(errors, [], f"Unexpected errors: {errors}")

    def test_undefined_local_variable(self) -> None:
        code = '''
private _defined = 10;
private _sum = _defined + _missingVar;
'''
        res = self._analyze(code)
        msgs = [d.message for d in res.diagnostics]
        self.assertTrue(any("_missingVar" in m for m in msgs), msgs)

    def test_block_scope_leak_caught(self) -> None:
        code = '''
if (alive player) then {
    private _scoped = 42;
};
hint str _scoped;
'''
        res = self._analyze(code)
        self.assertTrue(
            any("Undefined local variable '_scoped'" in d.message for d in res.diagnostics),
            res.diagnostics,
        )

    def test_local_var_without_private_allowed_by_default(self) -> None:
        code = '''
_implicit = 5;
hint str _implicit;
'''
        # By default in SQF, _ prefix creates a local variable without requiring `private`
        res_default = self._analyze(code)
        self.assertEqual(res_default.diagnostics, [], res_default.diagnostics)

        # Opt-in warning when explicitly enabled
        res_strict = self._analyze(code, opts=AnalyzerOptions(check_missing_private=True))
        warnings = [d for d in res_strict.diagnostics if d.code == "LNT002"]
        self.assertEqual(len(warnings), 1)

    def test_ace_interact_menu_magic_locals(self) -> None:
        code = '''
_cond = { alive _target && { isNull objectParent _player } };
_action = ["act", "Act", "", { _target setDamage 1; }, _cond] call ace_interact_menu_fnc_createAction;
[player, 1, ["ACE_SelfActions"], _action] call ace_interact_menu_fnc_addActionToObject;
'''
        res = self._analyze(code)
        self.assertEqual(res.diagnostics, [], res.diagnostics)

    def test_cba_add_setting_and_addon_cfg_functions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "addons" / "my_mod"
            (root / "coreFunctions").mkdir(parents=True)
            (root / "config.cpp").write_text('#include "functions.hpp"\n', encoding="utf-8")
            (root / "functions.hpp").write_text(
                '''
class CfgFunctions {
    class my_mod {
        class core {
            file = "my_mod\\coreFunctions";
            class initMod {};
        };
    };
};
''',
                encoding="utf-8",
            )
            fn_file = root / "coreFunctions" / "fn_initMod.sqf"
            fn_file.write_text("/*\n\tDescription:\n\t\tInitializes mod.\n*/\ntrue\n", encoding="utf-8")
            (root / "XEH_preInit.sqf").write_text(
                '[\n\t"my_mod_enableFeature",\n\t"CHECKBOX",\n\t["Enable", "Very long description ' + ("x" * 700) + '"],\n\t"My Mod",\n\ttrue\n] call CBA_fnc_addSetting;\n',
                encoding="utf-8",
            )

            reg = ConfigRegistry([root])
            fn = reg.get_function("my_mod_fnc_initMod")
            self.assertIsNotNone(fn)
            assert fn is not None
            self.assertIsNotNone(fn.file_path)
            assert fn.file_path is not None
            self.assertTrue(fn.file_path.exists())
            self.assertIn("Initializes mod", fn.description)

            analyzer = SQFAnalyzer(self.db, reg, [root])
            res = analyzer.analyze("if (my_mod_enableFeature) then { call my_mod_fnc_initMod; };")
            self.assertEqual(res.diagnostics, [], res.diagnostics)

    def test_syntax_errors_detected(self) -> None:
        bad_cases = [
            'private _a = [1, 2, ];',            # trailing comma
            'if (_a = 1) then { hint "x"; };',    # assignment inside expression
            'private _x;',                       # invalid private without '='
            'hint "unterminated',                # unterminated string
            'private _arr = [1, 2;',             # unclosed bracket
            'if (true) then { hint "a";',        # unclosed brace
            'private _a = 1 private _b = 2;',    # missing semicolon
            'select 0;',                         # binary command missing left operand
        ]
        for bad in bad_cases:
            res = self._analyze(bad)
            errors = [d for d in res.diagnostics if d.severity == "error"]
            self.assertGreater(len(errors), 0, f"Expected syntax error for: {bad}")

    def test_preprocessor_include_and_macros(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "macros.hpp").write_text(
                '#define MY_ADD(a, b) ((a) + (b))\n#define GREETING "hello"\n',
                encoding="utf-8",
            )
            code = '''
#include "macros.hpp"
#define USE_GREET 1
private _val = MY_ADD(2, 3);
#ifdef USE_GREET
hint GREETING;
#endif
'''
            res = self._analyze(code, tmp_dir=root)
            self.assertEqual(res.diagnostics, [], res.diagnostics)

    def test_spawn_isolated_scope_warning(self) -> None:
        code = '''
private _outer = 123;
[] spawn {
    hint str _outer;
};
'''
        res = self._analyze(code)
        self.assertTrue(any(d.code == "LNT006" for d in res.diagnostics), res.diagnostics)


class ConfigLoaderTests(unittest.TestCase):
    def test_cfg_functions_and_prep_and_hemtt_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "cfg").mkdir()
            (root / "functions" / "combat").mkdir(parents=True)
            (root / "addons" / "patrol" / "functions").mkdir(parents=True)
            (root / ".hemtt" / "commands").mkdir(parents=True)

            (root / "description.ext").write_text(
                '#include "cfg\\CfgFunctions.hpp"\n', encoding="utf-8"
            )
            (root / "cfg" / "CfgFunctions.hpp").write_text(
                '''
class CfgFunctions {
    class MyMission {
        tag = "MYTAG";
        class Combat {
            file = "functions\\combat";
            class suppressArea {
                preInit = 1;
            };
        };
    };
};
''',
                encoding="utf-8",
            )
            (root / "functions" / "combat" / "fn_suppressArea.sqf").write_text(
                '''/*
 * Author: TestAuthor
 * Description: Suppresses a target area with smoke and fire.
 * Arguments:
 *   0: Target position <ARRAY>
 * Return Value:
 *   Success <BOOLEAN>
 */
params ["_pos"];
true
''',
                encoding="utf-8",
            )

            # CBA/ACE PREP style
            (root / "addons" / "patrol" / "script_component.hpp").write_text(
                "#define PREFIX mymod\n#define COMPONENT patrol\n",
                encoding="utf-8",
            )
            (root / "addons" / "patrol" / "XEH_PREP.hpp").write_text(
                "PREP(startPatrol);\n", encoding="utf-8"
            )
            (root / "addons" / "patrol" / "functions" / "fnc_startPatrol.sqf").write_text(
                "// Description: Starts AI patrol loop.\nparams ['_grp'];\n",
                encoding="utf-8",
            )

            # .hemtt custom command
            (root / ".hemtt" / "commands" / "bananize.yml").write_text(
                "name: bananize\ndescription: Bananizes target unit.\nsyntax:\n  - <sqf>bananize player</sqf>\n",
                encoding="utf-8",
            )

            reg = ConfigRegistry([root])
            fn1 = reg.get_function("MYTAG_fnc_suppressArea")
            self.assertIsNotNone(fn1)
            assert fn1 is not None
            self.assertTrue(fn1.pre_init)
            self.assertIn("Suppresses a target area", fn1.description)
            self.assertIn("TestAuthor", fn1.author)

            fn2 = reg.get_function("mymod_patrol_fnc_startPatrol")
            self.assertIsNotNone(fn2)
            assert fn2 is not None
            self.assertIn("Starts AI patrol loop", fn2.description)

            cmd = reg.get_custom_command("bananize")
            self.assertIsNotNone(cmd)

            # Verify analyzer recognizes custom functions & commands with zero unknown warnings
            db = WikiDatabase()
            analyzer = SQFAnalyzer(db, reg, [root])
            res = analyzer.analyze(
                '[[0,0,0]] call MYTAG_fnc_suppressArea;\n[group player] call mymod_patrol_fnc_startPatrol;\nbananize player;',
                file_path=root / "init.sqf",
            )
            self.assertEqual(res.diagnostics, [], res.diagnostics)


class LspEndToEndTests(unittest.TestCase):
    @staticmethod
    def _send(proc: subprocess.Popen[bytes], payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        assert proc.stdin is not None
        proc.stdin.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
        proc.stdin.flush()

    @staticmethod
    def _recv(proc: subprocess.Popen[bytes]) -> dict:
        assert proc.stdout is not None
        headers: dict[str, str] = {}
        while True:
            line = proc.stdout.readline().decode("ascii")
            if not line or line in ("\r\n", "\n"):
                break
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        length = int(headers["content-length"])
        body = proc.stdout.read(length).decode("utf-8")
        return json.loads(body)

    def test_stdio_lsp_lifecycle_hover_definition_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "functions" / "utils").mkdir(parents=True)
            (root / "description.ext").write_text(
                '''
class CfgFunctions {
    class DEMO {
        class Utils {
            file = "functions\\utils";
            class greet {};
        };
    };
};
''',
                encoding="utf-8",
            )
            greet_sqf = root / "functions" / "utils" / "fn_greet.sqf"
            greet_sqf.write_text(
                "// Description: Greets the player.\nparams ['_name'];\nhint _name;\n",
                encoding="utf-8",
            )

            proc = subprocess.Popen(
                [sys.executable, "-u", "-m", "server.lsp_server"],
                cwd=str(ROOT),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                self._send(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"rootUri": root.as_uri()},
                    },
                )
                init_resp = self._recv(proc)
                self.assertIn("capabilities", init_resp["result"])
                self._send(proc, {"jsonrpc": "2.0", "method": "initialized", "params": {}})
                # Workspace scan publishes diagnostics for existing .sqf files (fn_greet.sqf)
                ws_diag = self._recv(proc)
                self.assertEqual(ws_diag["method"], "textDocument/publishDiagnostics")
                self.assertEqual(ws_diag["params"]["uri"], greet_sqf.resolve().as_uri())
                self.assertEqual(ws_diag["params"]["diagnostics"], [])

                doc_uri = (root / "test.sqf").as_uri()
                text = 'private _who = "World";\n[_who] call DEMO_fnc_greet;\ncreateVehicle ["B_Quadbike_01_F", getPosATL player, [], 0, "NONE"];\nhint _undefined;\n'
                self._send(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didOpen",
                        "params": {
                            "textDocument": {
                                "uri": doc_uri,
                                "languageId": "sqf",
                                "version": 1,
                                "text": text,
                            }
                        },
                    },
                )
                diag_msg = self._recv(proc)
                self.assertEqual(diag_msg["method"], "textDocument/publishDiagnostics")
                diags = diag_msg["params"]["diagnostics"]
                self.assertEqual(len(diags), 1)
                self.assertIn("_undefined", diags[0]["message"])

                # Hover over createVehicle (line 2, char 3)
                self._send(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "textDocument/hover",
                        "params": {
                            "textDocument": {"uri": doc_uri},
                            "position": {"line": 2, "character": 3},
                        },
                    },
                )
                hover_cmd = self._recv(proc)
                self.assertIn(
                    "https://wiki.hemtt.dev/#/commands/createVehicle",
                    hover_cmd["result"]["contents"]["value"],
                )

                # Hover over custom function DEMO_fnc_greet (line 1, char 15)
                self._send(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "textDocument/hover",
                        "params": {
                            "textDocument": {"uri": doc_uri},
                            "position": {"line": 1, "character": 15},
                        },
                    },
                )
                hover_fn = self._recv(proc)
                self.assertIn(
                    "Greets the player",
                    hover_fn["result"]["contents"]["value"],
                )

                # Go to definition on DEMO_fnc_greet
                self._send(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "textDocument/definition",
                        "params": {
                            "textDocument": {"uri": doc_uri},
                            "position": {"line": 1, "character": 15},
                        },
                    },
                )
                defn = self._recv(proc)
                self.assertEqual(defn["result"]["uri"], greet_sqf.resolve().as_uri())

                # Semantic tokens distinguish commands, functions, keywords, and variables
                self._send(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "textDocument/semanticTokens/full",
                        "params": {"textDocument": {"uri": doc_uri}},
                    },
                )
                sem = self._recv(proc)
                self.assertGreater(len(sem["result"]["data"]), 0)

                # Completion returns createVehicle even on 1-char prefix 'c' with isIncomplete=True
                self._send(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didChange",
                        "params": {
                            "textDocument": {"uri": doc_uri, "version": 2},
                            "contentChanges": [{"text": text + "c"}],
                        },
                    },
                )
                _ = self._recv(proc)  # publishDiagnostics
                self._send(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "textDocument/completion",
                        "params": {
                            "textDocument": {"uri": doc_uri},
                            "position": {"line": 4, "character": 1},
                        },
                    },
                )
                comp = self._recv(proc)
                self.assertTrue(comp["result"]["isIncomplete"])
                labels = [it["label"] for it in comp["result"]["items"]]
                self.assertIn("createVehicle", labels)

                self._send(proc, {"jsonrpc": "2.0", "id": 7, "method": "shutdown", "params": {}})
                _ = self._recv(proc)
                self._send(proc, {"jsonrpc": "2.0", "method": "exit", "params": {}})
                proc.wait(timeout=5)
            finally:
                if proc.stdin:
                    proc.stdin.close()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                if proc.poll() is None:
                    proc.kill()
                proc.wait()


class TypeCheckingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = WikiDatabase()

    def _analyze(self, code: str):
        reg = ConfigRegistry([])
        analyzer = SQFAnalyzer(self.db, reg, [])
        return analyzer.analyze(code)

    def test_valid_typed_sqf_passes(self) -> None:
        code = '''
params [["_pos", [0, 0, 0], [[]]], ["_cnt", 3, [0]]];
private _grp = [_pos, west, _cnt] call BIS_fnc_spawnGroup;
private _leader = leader _grp;
if (alive _leader) then {
    hint format ["Group size: %1", count units _grp];
};
'''
        res = self._analyze(code)
        self.assertEqual(res.diagnostics, [], res.diagnostics)

    def test_type_mismatches_detected(self) -> None:
        bad_cases = [
            'private _x = "hello" + 5;',
            'if ("notABool") then { hint "x"; };',
            'private _c = count 123;',
            'private _v = createVehicle [123, player];',
            'private _s = [1, 2] select "bad";',
            'params [["_n", 0, [0]]];\nhint _n;',
            'private _g = ["notAPos", west, 5] call BIS_fnc_spawnGroup;',
        ]
        for code in bad_cases:
            res = self._analyze(code)
            type_diags = [d for d in res.diagnostics if d.code == "LNT008"]
            self.assertGreater(len(type_diags), 0, f"Expected type mismatch for: {code}")


class RegressionAndFeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = WikiDatabase()

    def test_issue1_local_variables_consistent_semantic_tokens(self) -> None:
        srv = SQFLanguageServer()
        uri = "file:///tmp/sem_test.sqf"
        code = (
            'params ["_fromParams", ["_other", 0, [0]]];\n'
            'private _fromPrivate = 1;\n'
            '_fromAssign = "hi";\n'
            'private _target = player;\n'
            'private _player = player;\n'
            'hint str [_fromParams, _other, _fromPrivate, _fromAssign, _target, _player];\n'
        )
        srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": code}},
        })
        res = srv._semantic_tokens(uri)
        data = res["data"]
        # Decode semantic tokens
        decoded: list[tuple[int, int, int, int]] = []
        line = 0
        col = 0
        for i in range(0, len(data), 5):
            dl, ds, length, ttype, _ = data[i : i + 5]
            line += dl
            col = ds if dl > 0 else col + ds
            decoded.append((line, col, length, ttype))

        lines = code.splitlines()
        local_types: dict[str, set[int]] = {}
        for l, c, length, ttype in decoded:
            tok_text = lines[l][c : c + length]
            if tok_text.startswith("_"):
                local_types.setdefault(tok_text, set()).add(ttype)

        for name in ("_fromParams", "_other", "_fromPrivate", "_fromAssign", "_target", "_player"):
            self.assertEqual(
                local_types.get(name),
                {4},  # 4 == 'variable'
                f"Expected '{name}' to have consistent 'variable' token type (4), got {local_types.get(name)}",
            )

    def test_issue2_no_command_hover_inside_strings_or_comments(self) -> None:
        srv = SQFLanguageServer()
        uri = "file:///tmp/hover_str.sqf"
        code = (
            'private _a = "createVehicle";\n'
            'private _b = "fuel";\n'
            "private _c = 'markerAlpha player';\n"
            'private _d = "escaped ""createVehicle"" here";\n'
            '// createVehicle in line comment\n'
            '/* markerAlpha\n'
            '   createVehicle in block comment */\n'
            'player addEventHandler ["Killed", {}];\n'
            'createVehicle ["B_Quadbike_01_F", [0,0,0], [], 0, "NONE"];\n'
        )
        srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": code}},
        })
        # Inside double-quoted string on "createVehicle"
        self.assertIsNone(srv._hover(uri, 0, 18))
        # Inside double-quoted string on "fuel" (which is both a command and an EH name, not in EH call)
        self.assertIsNone(srv._hover(uri, 1, 16))
        # Inside single-quoted string on 'markerAlpha' and 'player'
        self.assertIsNone(srv._hover(uri, 2, 18))
        self.assertIsNone(srv._hover(uri, 2, 28))
        # Inside escaped-quote string on createVehicle
        self.assertIsNone(srv._hover(uri, 3, 28))
        # Inside line comment
        self.assertIsNone(srv._hover(uri, 4, 8))
        # Inside multiline block comment
        self.assertIsNone(srv._hover(uri, 6, 8))
        # Event handler string in addEventHandler STILL works
        eh_hover = srv._hover(uri, 7, 27)
        self.assertIsNotNone(eh_hover)
        assert eh_hover is not None
        self.assertIn("Event Handler", eh_hover["contents"]["value"])
        # Real command outside string STILL works
        cmd_hover = srv._hover(uri, 8, 4)
        self.assertIsNotNone(cmd_hover)
        assert cmd_hover is not None
        self.assertIn("createVehicle", cmd_hover["contents"]["value"])

    def test_issue3_workspace_diagnostics_and_persist_on_close(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_file = root / "good.sqf"
            bad_file = root / "bad.sqf"
            good_file.write_text('private _ok = 1;\nhint str _ok;\n', encoding="utf-8")
            bad_file.write_text('hint _neverDefined;\n', encoding="utf-8")

            srv = SQFLanguageServer()
            srv.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"rootUri": root.as_uri()},
            })
            init_msgs = srv.handle_message({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            by_uri = {m["params"]["uri"]: m["params"]["diagnostics"] for m in init_msgs}
            self.assertIn(good_file.resolve().as_uri(), by_uri)
            self.assertIn(bad_file.resolve().as_uri(), by_uri)
            self.assertEqual(by_uri[good_file.resolve().as_uri()], [])
            self.assertEqual(len(by_uri[bad_file.resolve().as_uri()]), 1)

            # Open bad.sqf, make unsaved edit fixing it, then close WITHOUT saving -> should restore on-disk error
            bad_uri = bad_file.resolve().as_uri()
            srv.handle_message({
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": bad_uri, "languageId": "sqf", "version": 1, "text": 'hint _neverDefined;\n'}},
            })
            change_msgs = srv.handle_message({
                "jsonrpc": "2.0",
                "method": "textDocument/didChange",
                "params": {"textDocument": {"uri": bad_uri, "version": 2}, "contentChanges": [{"text": 'hint "clean";\n'}]},
            })
            self.assertEqual(change_msgs[0]["params"]["diagnostics"], [])

            close_msgs = srv.handle_message({
                "jsonrpc": "2.0",
                "method": "textDocument/didClose",
                "params": {"textDocument": {"uri": bad_uri}},
            })
            self.assertEqual(len(close_msgs), 1)
            self.assertEqual(len(close_msgs[0]["params"]["diagnostics"]), 1)
            self.assertIn("_neverDefined", close_msgs[0]["params"]["diagnostics"][0]["message"])

            # Deleting bad.sqf via watched files clears its diagnostics
            bad_file.unlink()
            del_msgs = srv.handle_message({
                "jsonrpc": "2.0",
                "method": "workspace/didChangeWatchedFiles",
                "params": {"changes": [{"uri": bad_uri, "type": 3}]},
            })
            del_by_uri = {m["params"]["uri"]: m["params"]["diagnostics"] for m in del_msgs}
            self.assertEqual(del_by_uri.get(bad_uri), [])

    def test_issue4_code_block_locality_error_and_scoped_hover(self) -> None:
        srv = SQFLanguageServer()
        uri = "file:///tmp/locality.sqf"
        # User's exact example: outer variable referenced inside assigned code block -> error
        code_bad = (
            '_testVariable = "Marker 1";\n'
            '_codeBlock = {\n'
            '\tmarkerAlpha _testVariable;\n'
            '};\n'
        )
        msgs = srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": code_bad}},
        })
        diags = msgs[0]["params"]["diagnostics"]
        self.assertEqual(len(diags), 1, diags)
        self.assertEqual(diags[0]["severity"], 1)  # Error
        self.assertEqual(diags[0]["code"], "LNT006")
        self.assertIn("_testVariable", diags[0]["message"])

        # Hover on _testVariable inside _codeBlock indicates out-of-scope
        hover_oos = srv._hover(uri, 2, 16)
        self.assertIsNotNone(hover_oos)
        assert hover_oos is not None
        self.assertIn("out of scope", hover_oos["contents"]["value"].lower())

        # Now assign _testVariable inside _codeBlock -> no error, hover points to line 3 (inside scope)
        code_good = (
            '_testVariable = "Marker 1";\n'
            '_codeBlock = {\n'
            '\t_testVariable = "Marker 2";\n'
            '\tmarkerAlpha _testVariable;\n'
            '};\n'
        )
        msgs2 = srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": code_good}]},
        })
        self.assertEqual(msgs2[0]["params"]["diagnostics"], [])
        hover_inner = srv._hover(uri, 3, 16)
        self.assertIsNotNone(hover_inner)
        assert hover_inner is not None
        self.assertIn("line 3", hover_inner["contents"]["value"])
        self.assertIn("String", hover_inner["contents"]["value"])

        # Go-to-definition inside _codeBlock jumps to line 2 (0-based), NOT line 0
        defn_inner = srv._definition(uri, 3, 16)
        self.assertIsNotNone(defn_inner)
        assert defn_inner is not None
        self.assertEqual(defn_inner["range"]["start"]["line"], 2)

        # Inline control flow (if/then, if/then [a,b], forEach, select, &&, inline call) still inherits outer locals
        code_inline = (
            'private _m = "Marker 1";\n'
            'if (true) then { markerAlpha _m; };\n'
            'if (true) then [{ markerAlpha _m; }, { hint _m; }];\n'
            'private _ok = true && { markerAlpha _m > 0 };\n'
            'private _arr = [1, 2] select { _x > 0 && { _m == "Marker 1" } };\n'
            'call { hint _m; };\n'
        )
        msgs3 = srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {"textDocument": {"uri": uri, "version": 3}, "contentChanges": [{"text": code_inline}]},
        })
        self.assertEqual(msgs3[0]["params"]["diagnostics"], [], msgs3[0]["params"]["diagnostics"])

    def test_issue5_getvariable_and_all_wiki_hover_no_oversized_headings(self) -> None:
        import re

        gv = self.db.lookup("getVariable")
        self.assertIsNotNone(gv)
        assert gv is not None
        md = gv.format_hover_markdown()
        self.assertNotIn("wikitable", md)
        self.assertNotIn("colspan", md)
        # No standalone '-' or '=' lines that trigger Setext H1/H2 headings
        self.assertIsNone(re.search(r"(?m)^\s*[-=]+\s*$", md), md)
        self.assertIn("Returns the value of variable", md)

        # Verify across EVERY command and function in the index
        for entry in list(self.db.commands.values()) + list(self.db.functions.values()):
            body_lines = entry.format_hover_markdown().splitlines()[1:]  # skip intentional ### header
            body = "\n".join(body_lines)
            self.assertNotIn("wikitable", body, f"Raw wikitable in {entry.name}")
            self.assertIsNone(re.search(r"(?m)^\s*[-=]+\s*$", body), f"Setext heading in {entry.name}")
            self.assertIsNone(re.search(r"(?m)^#\s", body), f"H1 heading in {entry.name}")

    def test_issue6_variable_hover_shows_current_type_at_position(self) -> None:
        srv = SQFLanguageServer()
        uri = "file:///tmp/var_types.sqf"
        code = (
            'private _val = "hello";\n'
            'hint _val;\n'
            '_val = 42;\n'
            'private _sum = _val + 1;\n'
            'if (alive player) then {\n'
            '    _val = [1, 2];\n'
            '    private _cnt = count _val;\n'
            '};\n'
            'private _after = _val;\n'
            'private _blk = { true };\n'
        )
        srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": code}},
        })
        # Line 1: _val is String
        h1 = srv._hover(uri, 1, 7)
        self.assertIsNotNone(h1)
        assert h1 is not None
        self.assertIn("`String`", h1["contents"]["value"])

        # Line 3: after _val = 42, _val is Number
        h3 = srv._hover(uri, 3, 17)
        self.assertIsNotNone(h3)
        assert h3 is not None
        self.assertIn("`Number`", h3["contents"]["value"])

        # Line 6: inside then block after _val = [1, 2], _val is Array
        h6 = srv._hover(uri, 6, 27)
        self.assertIsNotNone(h6)
        assert h6 is not None
        self.assertIn("`Array`", h6["contents"]["value"])

        # Line 8: after if block, _val is widened to Array | Number
        h8 = srv._hover(uri, 8, 19)
        self.assertIsNotNone(h8)
        assert h8 is not None
        self.assertIn("`Array | Number`", h8["contents"]["value"])

        # Line 9: _blk is Code
        h9 = srv._hover(uri, 9, 10)
        self.assertIsNotNone(h9)
        assert h9 is not None
        self.assertIn("`Code`", h9["contents"]["value"])

    def test_completion_excludes_magic_variables(self) -> None:
        srv = SQFLanguageServer()
        uri = "file:///tmp/comp_magic.sqf"
        code = (
            'private _targetPos = [0, 0, 0];\n'
            'private _thing = 1;\n'
            '_th\n'
        )
        srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": code}},
        })
        comp_th = srv._completion(uri, 2, 3)
        labels_th = [it["label"] for it in comp_th["items"]]
        self.assertIn("_thing", labels_th)
        self.assertNotIn("_this", labels_th)
        self.assertNotIn("_thisEvent", labels_th)

        comp_empty = srv._completion(uri, 2, 1)  # prefix '_'
        labels_empty = [it["label"].lower() for it in comp_empty["items"]]
        self.assertIn("_targetpos", labels_empty)
        self.assertIn("_thing", labels_empty)
        for mv in ("_this", "_x", "_y", "_foreachindex", "_exception"):
            self.assertNotIn(mv, labels_empty)


class AuditBugFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = WikiDatabase()

    def _analyze(self, code: str, tmp_dir: Path | None = None, opts: AnalyzerOptions | None = None):
        roots = [tmp_dir] if tmp_dir else []
        reg = ConfigRegistry(roots)
        analyzer = SQFAnalyzer(self.db, reg, roots)
        return analyzer.analyze(code, file_path=(tmp_dir / "test.sqf") if tmp_dir else None, options=opts)

    def test_preprocessor_conditionals_and_not_equal(self) -> None:
        code = '''
#define FOO 1
#ifdef FOO
private _taken = 1;
#else
private _notTaken = _mustNotError;
#endif

#if FOO == 1
private _branch = 1;
#elif FOO == 2
private _branch2 = _mustNotError2;
#else
private _branch3 = _mustNotError3;
#endif

#if FOO != 2
private _neqOk = _taken + _branch;
#endif

#if defined(FOO) && !defined(BAR) && (FOO + 2 == 3)
private _exprOk = _neqOk;
#endif

#if 9**9**9
private _unsafePow = _mustNotError4;
#endif
hint str _exprOk;
'''
        res = self._analyze(code)
        self.assertEqual(res.diagnostics, [], res.diagnostics)

    def test_preprocessor_inline_block_comment_and_macros(self) -> None:
        code = '''
#define MY_VAL 42
#define ADD(a,b)(a + b)
#define LOGF(fmt, ...) format [fmt, __VA_ARGS__]
#define SAY(msg) diag_log format ["msg: %1", msg]
#define SELF_REF SELF_REF
/* inline comment */ private _a = MY_VAL;
private _b = ADD(_a, 1);
private _c = LOGF("%1 %2", _a, _b);
SAY("hello");
hint _c;
'''
        res = self._analyze(code)
        self.assertEqual(res.diagnostics, [], res.diagnostics)

    def test_preprocessor_column_mapping_and_hpp_class_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "defs.hpp").write_text(
                '#define SHORT 12345678901234567890\nclass SomeConfig {\n    val = 1;\n};\n',
                encoding="utf-8",
            )
            code = '#include "defs.hpp"\nprivate _a = SHORT; hint _undef;\n'
            res = self._analyze(code, tmp_dir=root)
            self.assertEqual(len(res.diagnostics), 1, res.diagnostics)
            d = res.diagnostics[0]
            self.assertEqual(d.code, "LNT001")
            expected_col = len("private _a = SHORT; hint ")
            self.assertEqual(d.col, expected_col)

    def test_parser_precedence_and_nular_custom_command(self) -> None:
        from server.config_loader import CustomCommand

        reg = ConfigRegistry([])
        reg.custom_commands["mynularcmd"] = CustomCommand(name="myNularCmd", description="nular")
        analyzer = SQFAnalyzer(self.db, reg, [])

        code = '''
private _cfg = configFile >> "Cfg" + "Vehicles";
private _m = 1 + 10 mod 3;
private _mx = 1 + 2 max 5;
myNularCmd;
private _n = myNularCmd == 1;
hint str [_cfg, _m, _mx, _n];
'''
        res = analyzer.analyze(code)
        self.assertEqual(res.diagnostics, [], res.diagnostics)

    def test_analyzer_inline_blocks_params_for_private_isnil(self) -> None:
        code = '''
params [["_n", -1, [-1, ""]], ["_any", nil, [nil]]];
private _sum = _n + 1;
private _anySum = _any + 1;
private _outer = true;
[1] try {
    hint str [_outer, _sum, _anySum];
} catch {
    hint str _exception;
};
waitUntil [{ _outer }, 1];
collect3DENHistory { hint str _outer; };
ignore3DENHistory { hint str _outer; };
if (isNil { OPTIONAL_MOD_GLOBAL }) then { hint "missing"; };
if (isNil { _maybeLocal }) then { hint "missing"; };
'''
        res = self._analyze(code)
        self.assertEqual(res.diagnostics, [], res.diagnostics)

        # C-style for reusing outer var marks outer var used
        code_for = 'private _i = 0;\nfor [{_i = 0}, {_i < 5}, {_i = _i + 1}] do { hint str _i; };\n'
        res_for = self._analyze(code_for, opts=AnalyzerOptions(check_unused_locals=True))
        self.assertEqual(res_for.diagnostics, [], res_for.diagnostics)

        # Unary private validates non-literal operands
        res_priv_undef = self._analyze('private [_undef];')
        self.assertTrue(any(d.code == "LNT001" for d in res_priv_undef.diagnostics), res_priv_undef.diagnostics)
        res_priv_num = self._analyze('private 123;')
        self.assertTrue(any(d.code == "LNT008" for d in res_priv_num.diagnostics), res_priv_num.diagnostics)

    def test_config_loader_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "functions" / "catA").mkdir(parents=True)
            (root / "functions" / "CategoryB").mkdir(parents=True)
            (root / "functions" / "catA" / "fn_funcA.sqf").write_text("true;", encoding="utf-8")
            (root / "functions" / "CategoryB" / "fn_funcB.sqf").write_text("true;", encoding="utf-8")
            (root / "description.ext").write_text(
                '''
/*
#include "nonexistent_commented.hpp"
*/
class CfgFunctions {
    class MYTAG {
        class CategoryA {
            file = "functions\\catA";
            class funcA {};
            class missingFn {};
        };
        class CategoryB {
            class funcB {};
        };
    };
};
''',
                encoding="utf-8",
            )
            (root / "script_component.hpp").write_text(
                "#define PREFIX mymod // trailing comment\n#define COMPONENT core\n",
                encoding="utf-8",
            )
            (root / "XEH_PREP.hpp").write_text(
                "PREP(init);\n// PREP(disabled);\n",
                encoding="utf-8",
            )
            (root / "test.sqf").write_text(
                '''
if (
    typoGlobal == 1
) then {};
// missionNamespace setVariable ["commentedGlobal", 1];
[
    "my_bracket_setting",
    "CHECKBOX",
    ["Enable [BETA", "desc"],
    "Cat",
    true
] call CBA_fnc_addSetting;
''',
                encoding="utf-8",
            )

            reg = ConfigRegistry([root])
            # == not treated as global assignment; commented setVariable ignored
            self.assertNotIn("typoglobal", reg.workspace_globals)
            self.assertNotIn("commentedglobal", reg.workspace_globals)
            # CBA_fnc_addSetting with '[' inside string discovered
            self.assertIn("my_bracket_setting", reg.workspace_globals)
            # Nested file= did not leak from CategoryA to CategoryB
            fn_b = reg.get_function("MYTAG_fnc_funcB")
            self.assertIsNotNone(fn_b)
            assert fn_b is not None
            self.assertIsNotNone(fn_b.file_path)
            assert fn_b.file_path is not None
            self.assertTrue(fn_b.file_path.exists())
            # Missing function file resolves to None and hover falls back to config_path
            fn_miss = reg.get_function("MYTAG_fnc_missingFn")
            self.assertIsNotNone(fn_miss)
            assert fn_miss is not None
            self.assertIsNone(fn_miss.file_path)
            self.assertIn("Declared in [description.ext]", fn_miss.format_hover_markdown())
            # PREP defines strip trailing comments and ignore commented PREP
            self.assertIsNotNone(reg.get_function("mymod_core_fnc_init"))
            self.assertIsNone(reg.get_function("mymod_core_fnc_disabled"))

    def test_lsp_global_refresh_non_sqf_save_hemttout_and_uri_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            a_sqf = root / "a.sqf"
            b_sqf = root / "b.sqf"
            a_sqf.write_text("true;\n", encoding="utf-8")
            b_sqf.write_text("hint str MY_SHARED_VAR;\n", encoding="utf-8")
            (root / ".hemttout" / "dev").mkdir(parents=True)
            hemtt_sqf = root / ".hemttout" / "dev" / "gen.sqf"
            hemtt_sqf.write_text("hint _brokenInHemttout;\n", encoding="utf-8")

            srv = SQFLanguageServer()
            srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"rootUri": root.as_uri()},
            })
            init_msgs = srv.handle_message({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            by_uri = {m["params"]["uri"]: m["params"]["diagnostics"] for m in init_msgs}
            b_uri = b_sqf.resolve().as_uri()
            a_uri = a_sqf.resolve().as_uri()
            self.assertEqual(len(by_uri[b_uri]), 1)  # MY_SHARED_VAR unknown

            # Edit a.sqf to define MY_SHARED_VAR, then save -> b.sqf should be re-analyzed clean
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": a_uri, "languageId": "sqf", "version": 1, "text": "true;\n"}},
            })
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didChange",
                "params": {"textDocument": {"uri": a_uri, "version": 2}, "contentChanges": [{"text": "MY_SHARED_VAR = 1;\n"}]},
            })
            a_sqf.write_text("MY_SHARED_VAR = 1;\n", encoding="utf-8")
            save_msgs = srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didSave",
                "params": {"textDocument": {"uri": a_uri}, "text": "MY_SHARED_VAR = 1;\n"},
            })
            save_by_uri = {m["params"]["uri"]: m["params"]["diagnostics"] for m in save_msgs}
            self.assertEqual(save_by_uri.get(b_uri), [])

            # Remove MY_SHARED_VAR and save -> b.sqf gets warning back
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didChange",
                "params": {"textDocument": {"uri": a_uri, "version": 3}, "contentChanges": [{"text": "true;\n"}]},
            })
            a_sqf.write_text("true;\n", encoding="utf-8")
            save_msgs2 = srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didSave",
                "params": {"textDocument": {"uri": a_uri}, "text": "true;\n"},
            })
            save_by_uri2 = {m["params"]["uri"]: m["params"]["diagnostics"] for m in save_msgs2}
            self.assertEqual(len(save_by_uri2.get(b_uri, [])), 1)

            # Saving description.ext must NOT leak into srv.documents, and immediate watcher event is deduped
            desc_ext = root / "description.ext"
            desc_ext.write_text("class CfgFunctions {};\n", encoding="utf-8")
            desc_uri = desc_ext.resolve().as_uri()
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didSave",
                "params": {"textDocument": {"uri": desc_uri}, "text": "class CfgFunctions {};\n"},
            })
            self.assertNotIn(desc_uri, srv.documents)
            dup_watch = srv.handle_message({
                "jsonrpc": "2.0", "method": "workspace/didChangeWatchedFiles",
                "params": {"changes": [{"uri": desc_uri, "type": 2}]},
            })
            self.assertEqual(dup_watch, [])

            # Watcher changes inside .hemttout are ignored
            hemtt_msgs = srv.handle_message({
                "jsonrpc": "2.0", "method": "workspace/didChangeWatchedFiles",
                "params": {"changes": [{"uri": hemtt_sqf.resolve().as_uri(), "type": 2}]},
            })
            self.assertEqual(hemtt_msgs, [])

            # Opening file under alternate URI form clears old published URI
            alt_b_uri = b_uri.replace("b.sqf", "b%2Esqf")
            open_alt = srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": alt_b_uri, "languageId": "sqf", "version": 1, "text": "true;\n"}},
            })
            cleared_uris = [m["params"]["uri"] for m in open_alt if m["params"]["diagnostics"] == []]
            self.assertIn(b_uri, cleared_uris)

    def test_lsp_hover_macro_priority_directives_and_semantic_tokens(self) -> None:
        srv = SQFLanguageServer()
        uri = "file:///tmp/hover_sem.sqf"
        code = (
            '#define LOG(m) \\\n'
            '    diag_log m\n'
            '#if 1\n'
            'LOG("hi");\n'
            '#else\n'
            'hint "no";\n'
            '#endif\n'
            '/*\n'
            '# end comment */\n'
            'if (true) then { hint str player; };\n'
        )
        srv.handle_message({
            "jsonrpc": "2.0", "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": code}},
        })
        # Hover on LOG macro shows Macro, not SQF `log` command
        h_log = srv._hover(uri, 3, 1)
        self.assertIsNotNone(h_log)
        assert h_log is not None
        self.assertIn("Macro `LOG(m)`", h_log["contents"]["value"])
        # Hover on #if / #else directive keywords returns None
        self.assertIsNone(srv._hover(uri, 2, 2))
        self.assertIsNone(srv._hover(uri, 4, 2))

        # Decode semantic tokens
        data = srv._semantic_tokens(uri)["data"]
        lines = code.splitlines()
        tokens_by_text: list[tuple[int, str, int]] = []
        line = 0
        col = 0
        for i in range(0, len(data), 5):
            dl, ds, length, ttype, _ = data[i : i + 5]
            line += dl
            col = ds if dl > 0 else col + ds
            tokens_by_text.append((line, lines[line][col : col + length], ttype))

        # Multiline #define continuation line (line 1) was masked out
        self.assertFalse(any(l == 1 for l, _, _ in tokens_by_text), tokens_by_text)
        # Line 9 after `# end comment */` is still highlighted
        line9 = {txt: tt for l, txt, tt in tokens_by_text if l == 9}
        self.assertEqual(line9.get("if"), 0)    # keyword
        self.assertEqual(line9.get("then"), 0)  # keyword
        # Constants (`true`, `player`) are left to TextMate constant.language.sqf (not colored as keyword 0)
        self.assertNotIn("true", line9)
        self.assertNotIn("player", line9)

    def test_arma3_engine_verified_scoping_matrix(self) -> None:
        # Verified against Arma 3 engine: new vars inside any block do NOT leak out (even without `private`)
        must_be_undef = [
            ("1A_if_noprivate", "if (true) then { _a = 1; }; hint str _a;"),
            ("1B_if_private", "if (true) then { private _a = 1; }; hint str _a;"),
            ("1E_if_else_noprivate", "if (false) then { _a = 1; } else { _a = 2; }; hint str _a;"),
            ("1F_if_then_arr", "if (true) then [{ _a = 1; }, { _a = 2; }]; hint str _a;"),
            ("1G_while", "private _run = true; while { _run } do { _w = 5; _run = false; }; hint str _w;"),
            ("1H_switch", "switch (1) do { case 1: { _sw = 7; }; }; hint str _sw;"),
            ("1I_foreach", "{ _fe = _x; } forEach [9]; hint str _fe;"),
            ("1J_try", 'try { _tr = 1; throw "err"; } catch { _ct = 2; }; hint str _tr;'),
            ("1J_catch", 'try { _tr = 1; throw "err"; } catch { _ct = 2; }; hint str _ct;'),
            ("1K_with", "with missionNamespace do { _wi = 3; }; hint str _wi;"),
            ("1L_call", "call { _cl = 4; }; hint str _cl;"),
            ("2A_params_in_if", 'if (true) then { [42] params ["_p"]; }; hint str _p;'),
            ("3A_for_from_i", 'for "_i" from 0 to 1 do { _body = _i; }; hint str _i;'),
            ("3A_for_from_body", 'for "_i" from 0 to 1 do { _body = _i; }; hint str _body;'),
            ("3C_for_cstyle_i", "for [{ _i = 0 }, { _i < 2 }, { _i = _i + 1 }] do { _body = _i; }; hint str _i;"),
            ("3C_for_cstyle_body", "for [{ _i = 0 }, { _i < 2 }, { _i = _i + 1 }] do { _body = _i; }; hint str _body;"),
            ("3D_for_cstyle_priv_after", "for [{ private _i = 0 }, { _i < 2 }, { _i = _i + 1 }] do {}; hint str _i;"),
            ("4E_select", "private _s = [1] select { _leakedS = 1; true }; hint str _leakedS;"),
            ("4F_lazy_and", "private _ok = true && { _lz1 = 1; true }; hint str _lz1;"),
            ("4G_isnil", "private _r = isNil { _isn = 1; _isn }; hint str _isn;"),
            ("4H_getOrDefaultCall", 'private _hm = createHashMap; private _v = _hm getOrDefaultCall ["k", { _hmv = 1; 5 }]; hint str _hmv;'),
            ("4I_waitUntil", "waitUntil { _wu1 = 1; true }; hint str _wu1;"),
            ("4I_waitUntil_arr", "waitUntil [{ _wu2 = 2; true }, 0.01]; hint str _wu2;"),
            ("4J_exitWith", "if (true) exitWith { _ew = 9; 77 }; hint str _ew;"),
            ("5A_nested_if", "if (true) then { if (true) then { _deep = 1; }; hint str _deep; };"),
        ]
        for label, code in must_be_undef:
            res = self._analyze(code)
            self.assertTrue(
                any(d.code == "LNT001" for d in res.diagnostics),
                f"[{label}] expected LNT001, got {res.diagnostics}",
            )

        # Verified against Arma 3 engine: outer mutations, private/params/for shadowing, and inline reads are valid
        must_be_clean = [
            ("1C_if_mutate_outer", "private _a = 10; if (true) then { _a = 20; }; hint str _a;"),
            ("1D_if_shadow_outer", 'private _a = 10; if (true) then { private _a = "str"; hint _a; }; private _n = _a + 1;'),
            ("2B_params_in_if_shadow", 'private _p = 10; if (true) then { ["hi"] params [["_p", "", [""]]]; hint _p; }; private _n = _p + 1;'),
            ("2C_params_in_call_shadow", 'private _p = 10; ["hi"] call { params [["_p", "", [""]]]; hint _p; }; private _n = _p + 1;'),
            ("2D_priv_str_shadow", 'private _p = 10; if (true) then { private "_p"; _p = "hi"; hint _p; }; private _n = _p + 1;'),
            ("2E_priv_str_outer_assign", 'private "_p"; if (true) then { _p = 42; }; hint str _p;'),
            ("3B_for_from_shadow_outer", 'private _i = "hi"; for "_i" from 0 to 1 do { private _n = _i + 1; }; hint _i;'),
            ("3D_for_cstyle_priv_inbody", "private _seen = -1; for [{ private _i = 0 }, { _i < 2 }, { _i = _i + 1 }] do { _seen = _i; }; hint str _seen;"),
            ("3E_for_cstyle_outer_mutate", "private _i = 99; for [{ _i = 0 }, { _i < 2 }, { _i = _i + 1 }] do {}; hint str _i;"),
            ("3F_for_cstyle_outer_shadow", 'private _i = "hi"; for [{ private _i = 0 }, { _i < 2 }, { _i = _i + 1 }] do { private _n = _i + 1; }; hint _i;'),
            ("4E_array_ops_read_outer", "private _outer = 5; private _s = [1] select { _outer == 5 }; private _ap = [1] apply { _outer }; private _fi = [1] findIf { _outer == 5 }; private _ct = { _outer == 5 } count [1]; hint str [_s, _ap, _fi, _ct];"),
            ("4F_lazy_bool_read_outer", "private _outer = 5; private _ok1 = true && { _outer == 5 }; private _ok2 = false || { _outer == 5 }; hint str [_ok1, _ok2];"),
            ("4H_getOrDefaultCall_read_outer", 'private _outer = 5; private _hm = createHashMap; private _v = _hm getOrDefaultCall ["k", { _outer }]; hint str _v;'),
            ("4I_waitUntil_read_outer", "private _outer = true; waitUntil { _outer }; waitUntil [{ _outer }, 0.01];"),
            ("5B_call_mutate_outer", "private _x1 = 10; call { _x1 = 20; }; hint str _x1;"),
            ("5C_call_shadow_outer", 'private _x1 = 10; call { private _x1 = "hi"; hint _x1; }; private _n = _x1 + 1;'),
        ]
        for label, code in must_be_clean:
            res = self._analyze(code)
            self.assertEqual(res.diagnostics, [], f"[{label}] unexpected diagnostics: {res.diagnostics}")

        # Verified against Arma 3 engine: async / isolated blocks cannot read outer locals
        must_be_oos = [
            ("4D_spawn", "private _outer = 123; [] spawn { hint str _outer; };"),
            ("4K_eventHandler", 'private _outer = 123; addMissionEventHandler ["EachFrame", { hint str _outer; }];'),
        ]
        for label, code in must_be_oos:
            res = self._analyze(code)
            self.assertTrue(
                any(d.code == "LNT006" for d in res.diagnostics),
                f"[{label}] expected LNT006, got {res.diagnostics}",
            )

    def test_hashmap_object_self_and_dynamic_private(self) -> None:
        # createHashMapObject methods (inline, via _decl var, and via method var) inject `_self: HashMap`
        hmo_code = '''
private _getMethod = { _self get "v" };
private _decl = [
    ["#create", { _self set ["v", 7]; }],
    ["getInfo", _getMethod]
];
private _obj = createHashMapObject [_decl];
private _obj2 = createHashMapObject [[
    ["#create", { _self set ["x", 1]; }]
]];
hint str [_obj, _obj2];
'''
        res_hmo = self._analyze(hmo_code)
        self.assertEqual(res_hmo.diagnostics, [], res_hmo.diagnostics)

        # Hover on `_self` shows Implicit Local Variable with type `HashMap`
        srv = SQFLanguageServer()
        uri = "file:///tmp/hmo_self.sqf"
        srv.handle_message({
            "jsonrpc": "2.0", "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": hmo_code}},
        })
        h_self = srv._hover(uri, 1, 24)
        self.assertIsNotNone(h_self)
        assert h_self is not None
        self.assertIn("HashMap", h_self["contents"]["value"])

        # Dynamic `private _names;` works when `_names` is an Array or String local
        res_dyn_arr = self._analyze('private _names = ["_a"]; private _names;')
        self.assertEqual(res_dyn_arr.diagnostics, [], res_dyn_arr.diagnostics)

        res_dyn_str = self._analyze('private _name = "_a"; private _name;')
        self.assertEqual(res_dyn_str.diagnostics, [], res_dyn_str.diagnostics)

        # Undeclared `private _x;` still reports SYN005
        res_undef = self._analyze("private _x;")
        self.assertTrue(any(d.code == "SYN005" for d in res_undef.diagnostics), res_undef.diagnostics)

        # Wrong-typed `private _num;` reports LNT008
        res_num = self._analyze("private _num = 5; private _num;")
        self.assertTrue(any(d.code == "LNT008" for d in res_num.diagnostics), res_num.diagnostics)

    def test_single_arg_wiki_function_direct_call(self) -> None:
        # Functions taking 1 required argument (min <= 1) accept direct values or wrapped arrays
        good_code = '''
private _helmetCfg = (headgear _x) call CBA_fnc_getItemConfig;
private _helmetCfg2 = [headgear _x] call CBA_fnc_getItemConfig;
private _trimmed = "  hi  " call CBA_fnc_trim;
private _awake = player call ace_common_fnc_isAwake;
private _num = 123 call CBA_fnc_formatNumber;
private _pos1 = player call CBA_fnc_getPos;
private _pos2 = [0, 0, 0] call CBA_fnc_getPos;
hint str [_helmetCfg, _helmetCfg2, _trimmed, _awake, _num, _pos1, _pos2];
'''
        res_good = self._analyze(good_code)
        self.assertEqual(res_good.diagnostics, [], res_good.diagnostics)

        # Wrong direct type and wrong array element type are still caught
        for bad in (
            "private _a = 123 call CBA_fnc_getItemConfig;",
            "private _b = [123] call CBA_fnc_getItemConfig;",
            'private _c = "bad" call CBA_fnc_formatNumber;',
            "private _d = 123 call CBA_fnc_getPos;",
        ):
            res_bad = self._analyze(bad)
            self.assertTrue(
                any(d.code == "LNT008" for d in res_bad.diagnostics),
                f"Expected LNT008 for: {bad}, got {res_bad.diagnostics}",
            )

    def test_command_case_diag_underscore_canonical(self) -> None:
        opts = AnalyzerOptions(check_command_case=True)
        res_ok = self._analyze('diag_log "ok";\nprivate _t = diag_tickTime;\nprivate _f = diag_fps;\nhint str [_t, _f];', opts=opts)
        self.assertEqual(res_ok.diagnostics, [], res_ok.diagnostics)

        res_bad = self._analyze('diag_LOG "hi";\nprivate _t = diag_ticktime;\nhint str _t;', opts=opts)
        lnt003 = [d.message for d in res_bad.diagnostics if d.code == "LNT003"]
        self.assertEqual(len(lnt003), 2, lnt003)
        self.assertTrue(any("'diag_log'" in m for m in lnt003), lnt003)
        self.assertTrue(any("'diag_tickTime'" in m for m in lnt003), lnt003)

    def test_code_actions_and_fix_command_case(self) -> None:
        srv = SQFLanguageServer()
        uri = "file:///tmp/fix_case.sqf"
        code = (
            '#define LOG(m) diag_log m\n'
            '// createvehicle in comment should not change\n'
            'private _s = "createvehicle in string";\n'
            'LOG("keep macro");\n'
            'diag_LOG "hello";\n'
            'private _t = diag_ticktime;\n'
            'private _v = createvehicle ["B_Quadbike_01_F", [0, 0, 0], [], 0, "NONE"];\n'
            'hint str [_s, _t, _v];\n'
        )
        srv.handle_message({
            "jsonrpc": "2.0", "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": code}},
        })

        # 1. sqfLinter/fixCommandCase returns edits for diag_LOG, diag_ticktime, createvehicle ONLY
        fix_resp = srv.handle_message({
            "jsonrpc": "2.0", "id": 10, "method": "sqfLinter/fixCommandCase",
            "params": {"textDocument": {"uri": uri}},
        })
        edits = fix_resp[0]["result"]["edits"]
        replaced = [(e["range"]["start"]["line"], e["newText"]) for e in edits]
        self.assertEqual(
            replaced,
            [(4, "diag_log"), (5, "diag_tickTime"), (6, "createVehicle")],
        )

        # 2. textDocument/codeAction on diag_LOG offers single Quick Fix + Fix all
        ca_resp = srv.handle_message({
            "jsonrpc": "2.0", "id": 11, "method": "textDocument/codeAction",
            "params": {
                "textDocument": {"uri": uri},
                "range": {"start": {"line": 4, "character": 2}, "end": {"line": 4, "character": 2}},
                "context": {},
            },
        })
        actions = ca_resp[0]["result"]
        titles = [a["title"] for a in actions]
        self.assertTrue(any("Change 'diag_LOG' to 'diag_log'" in t for t in titles), titles)
        self.assertTrue(any("Fix all SQF command casing in file (3)" in t for t in titles), titles)

        # 3. source.fixAll only returns the fix-all action
        fixall_resp = srv.handle_message({
            "jsonrpc": "2.0", "id": 12, "method": "textDocument/codeAction",
            "params": {
                "textDocument": {"uri": uri},
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
                "context": {"only": ["source.fixAll"]},
            },
        })
        fixall_actions = fixall_resp[0]["result"]
        self.assertEqual(len(fixall_actions), 1)
        self.assertEqual(fixall_actions[0]["kind"], "source.fixAll")
        self.assertEqual(len(fixall_actions[0]["edit"]["changes"][uri]), 3)

    def test_ignored_files_setting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cba_settings = root / "cba_settings.sqf"
            cba_settings.write_text("force ace_medical_enabled = true;\n", encoding="utf-8")
            (root / "legacy").mkdir()
            legacy_sqf = root / "legacy" / "old_script.sqf"
            legacy_sqf.write_text("hint _neverDefined;\n", encoding="utf-8")
            normal_sqf = root / "init.sqf"
            normal_sqf.write_text("hint _alsoUndefined;\n", encoding="utf-8")

            srv = SQFLanguageServer()
            srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"rootUri": root.as_uri()},
            })
            init_msgs = srv.handle_message({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            by_uri = {m["params"]["uri"]: m["params"]["diagnostics"] for m in init_msgs}

            cba_uri = cba_settings.resolve().as_uri()
            legacy_uri = legacy_sqf.resolve().as_uri()
            normal_uri = normal_sqf.resolve().as_uri()

            # cba_settings.sqf is ignored by default (not scanned in workspace and opening it produces [])
            self.assertNotIn(cba_uri, by_uri)
            self.assertEqual(len(by_uri[legacy_uri]), 1)
            self.assertEqual(len(by_uri[normal_uri]), 1)

            open_cba = srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": cba_uri, "languageId": "sqf", "version": 1,
                        "text": "force ace_medical_enabled = true;\n",
                    }
                },
            })
            self.assertEqual(open_cba[0]["params"]["diagnostics"], [])

            # Updating ignoredFiles to include 'legacy/*.sqf' clears legacy_sqf diagnostics immediately
            cfg_msgs = srv.handle_message({
                "jsonrpc": "2.0", "method": "workspace/didChangeConfiguration",
                "params": {"settings": {"ignoredFiles": ["cba_settings.sqf", "legacy/*.sqf"]}},
            })
            cfg_by_uri = {m["params"]["uri"]: m["params"]["diagnostics"] for m in cfg_msgs}
            self.assertEqual(cfg_by_uri.get(legacy_uri), [])
            self.assertEqual(len(cfg_by_uri.get(normal_uri, [])), 1)


if __name__ == "__main__":
    unittest.main()
