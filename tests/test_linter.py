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

    def test_custom_function_live_updates_without_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "functions" / "utils").mkdir(parents=True)
            (root / "addons" / "patrol" / "functions").mkdir(parents=True)

            (root / "description.ext").write_text(
                '''
class CfgFunctions {
    class DEMO {
        class Utils {
            file = "functions\\utils";
            class greet {
                description = "Config fallback greet.";
            };
            class later {
                description = "Config fallback later.";
            };
        };
    };
};
''',
                encoding="utf-8",
            )
            greet_sqf = root / "functions" / "utils" / "fn_greet.sqf"
            greet_sqf.write_text(
                '/*\n * Author: Alice\n * Description: Original greet.\n * Arguments:\n *   0: Name <STRING>\n * Return Value:\n *   None\n */\nparams ["_name"];\nhint _name;\n',
                encoding="utf-8",
            )
            # PREP function
            (root / "addons" / "patrol" / "script_component.hpp").write_text(
                "#define PREFIX mymod\n#define COMPONENT patrol\n",
                encoding="utf-8",
            )
            (root / "addons" / "patrol" / "XEH_PREP.hpp").write_text(
                "PREP(startPatrol);\n",
                encoding="utf-8",
            )
            patrol_sqf = root / "addons" / "patrol" / "functions" / "fnc_startPatrol.sqf"
            patrol_sqf.write_text(
                '#include "..\\script_component.hpp"\n// Description: Initial patrol.\nparams ["_grp"];\n',
                encoding="utf-8",
            )
            # SQF-assigned functions
            helpers_sqf = root / "helpers.sqf"
            helpers_sqf.write_text(
                '/*\n * Description: Helper one.\n */\nDEMO_fnc_one = {\n    1\n};\n\n/*\n * Description: Helper two.\n */\nDEMO_fnc_two = {\n    2\n};\n',
                encoding="utf-8",
            )
            caller_sqf = root / "caller.sqf"
            caller_text = (
                '["hi"] call DEMO_fnc_greet;\n'
                'call DEMO_fnc_later;\n'
                '[group player] call mymod_patrol_fnc_startPatrol;\n'
                'call DEMO_fnc_one;\n'
                'call DEMO_fnc_two;\n'
            )
            caller_sqf.write_text(caller_text, encoding="utf-8")

            srv = SQFLanguageServer()
            srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"rootUri": root.as_uri()},
            })
            srv.handle_message({"jsonrpc": "2.0", "method": "initialized", "params": {}})

            caller_uri = caller_sqf.resolve().as_uri()
            greet_uri = greet_sqf.resolve().as_uri()
            patrol_uri = patrol_sqf.resolve().as_uri()
            helpers_uri = helpers_sqf.resolve().as_uri()

            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": caller_uri, "languageId": "sqf", "version": 1, "text": caller_text}},
            })

            # Initial hover checks (including PREP with leading #include and separate SQF function doc comments)
            h_greet = srv._hover(caller_uri, 0, 15)
            assert h_greet is not None
            self.assertIn("Original greet.", h_greet["contents"]["value"])
            self.assertIn("Alice", h_greet["contents"]["value"])

            h_patrol = srv._hover(caller_uri, 2, 25)
            assert h_patrol is not None
            self.assertIn("Initial patrol.", h_patrol["contents"]["value"])

            h_one = srv._hover(caller_uri, 3, 8)
            h_two = srv._hover(caller_uri, 4, 8)
            assert h_one is not None and h_two is not None
            self.assertIn("Helper one.", h_one["contents"]["value"])
            self.assertIn("Helper two.", h_two["contents"]["value"])
            self.assertNotIn("Helper one.", h_two["contents"]["value"])

            # 1. Edit fn_greet.sqf via didChange (unsaved) -> hover updates immediately!
            updated_greet = (
                '/*\n * Author: Bob\n * Description: Live updated greet.\n * Arguments:\n *   0: Target <OBJECT>\n * Return Value:\n *   Success <BOOLEAN>\n */\nparams ["_unit"];\ntrue\n'
            )
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": greet_uri, "languageId": "sqf", "version": 1, "text": greet_sqf.read_text(encoding="utf-8")}},
            })
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didChange",
                "params": {"textDocument": {"uri": greet_uri, "version": 2}, "contentChanges": [{"text": updated_greet}]},
            })
            h_greet2 = srv._hover(caller_uri, 0, 15)
            assert h_greet2 is not None
            self.assertIn("Live updated greet.", h_greet2["contents"]["value"])
            self.assertIn("Bob", h_greet2["contents"]["value"])
            self.assertIn("Success <BOOLEAN>", h_greet2["contents"]["value"])

            # 2. Close fn_greet.sqf WITHOUT saving -> reverts to on-disk doc header!
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didClose",
                "params": {"textDocument": {"uri": greet_uri}},
            })
            h_greet_reverted = srv._hover(caller_uri, 0, 15)
            assert h_greet_reverted is not None
            self.assertIn("Original greet.", h_greet_reverted["contents"]["value"])
            self.assertNotIn("Live updated greet.", h_greet_reverted["contents"]["value"])

            # 3. External edit on disk via didChangeWatchedFiles -> updates immediately!
            disk_updated = '// Description: Updated externally on disk.\nparams ["_name"];\n'
            greet_sqf.write_text(disk_updated, encoding="utf-8")
            srv.handle_message({
                "jsonrpc": "2.0", "method": "workspace/didChangeWatchedFiles",
                "params": {"changes": [{"uri": greet_uri, "type": 2}]},
            })
            h_greet_disk = srv._hover(caller_uri, 0, 15)
            assert h_greet_disk is not None
            self.assertIn("Updated externally on disk.", h_greet_disk["contents"]["value"])

            # 4. Edit PREP function file via didSave -> updates immediately!
            new_patrol = '#include "..\\script_component.hpp"\n// Description: Updated patrol logic.\nparams ["_grp"];\n'
            patrol_sqf.write_text(new_patrol, encoding="utf-8")
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didSave",
                "params": {"textDocument": {"uri": patrol_uri}, "text": new_patrol},
            })
            h_patrol2 = srv._hover(caller_uri, 2, 25)
            assert h_patrol2 is not None
            self.assertIn("Updated patrol logic.", h_patrol2["contents"]["value"])

            # 5. Previously missing CfgFunctions .sqf file created later -> resolves file & doc, and deleting reverts
            h_later_missing = srv._hover(caller_uri, 1, 8)
            assert h_later_missing is not None
            self.assertIn("Config fallback later.", h_later_missing["contents"]["value"])
            self.assertIn("Declared in [description.ext]", h_later_missing["contents"]["value"])

            later_sqf = root / "functions" / "utils" / "fn_later.sqf"
            later_sqf.write_text("// Description: Created later!\ntrue\n", encoding="utf-8")
            later_uri = later_sqf.resolve().as_uri()
            srv.handle_message({
                "jsonrpc": "2.0", "method": "workspace/didChangeWatchedFiles",
                "params": {"changes": [{"uri": later_uri, "type": 1}]},
            })
            h_later_created = srv._hover(caller_uri, 1, 8)
            assert h_later_created is not None
            self.assertIn("Created later!", h_later_created["contents"]["value"])
            self.assertIn("Defined in [fn_later.sqf]", h_later_created["contents"]["value"])
            defn_later = srv._definition(caller_uri, 1, 8)
            assert defn_later is not None
            self.assertEqual(defn_later["uri"], later_uri)

            later_sqf.unlink()
            srv.handle_message({
                "jsonrpc": "2.0", "method": "workspace/didChangeWatchedFiles",
                "params": {"changes": [{"uri": later_uri, "type": 3}]},
            })
            h_later_deleted = srv._hover(caller_uri, 1, 8)
            assert h_later_deleted is not None
            self.assertIn("Config fallback later.", h_later_deleted["contents"]["value"])
            self.assertIn("Declared in [description.ext]", h_later_deleted["contents"]["value"])

            # 6. SQF-assigned function moved down & doc edited -> hover & definition line update accurately
            moved_helpers = (
                '\n\n/*\n * Description: Helper one.\n */\nDEMO_fnc_one = {\n    1\n};\n\n\n\n/*\n * Description: Helper two v2.\n */\nDEMO_fnc_two = {\n    2\n};\n'
            )
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": helpers_uri, "languageId": "sqf", "version": 1, "text": moved_helpers}},
            })
            h_two2 = srv._hover(caller_uri, 4, 8)
            assert h_two2 is not None
            self.assertIn("Helper two v2.", h_two2["contents"]["value"])
            defn_two = srv._definition(caller_uri, 4, 8)
            assert defn_two is not None
            self.assertEqual(defn_two["uri"], helpers_uri)
            self.assertEqual(defn_two["range"]["start"]["line"], 14)

    def test_global_variable_hover_definition_and_live_updates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "scripts").mkdir()

            init_sqf = root / "init.sqf"
            init_text = (
                'MISSION_PHASE = 1;\n'
                'missionNamespace setVariable ["SHARED_LABEL", "Alpha"];\n'
                'GAME_SCORE = 0;\n'
            )
            init_sqf.write_text(init_text, encoding="utf-8")

            update_sqf = root / "scripts" / "update.sqf"
            update_sqf.write_text(
                'if (isServer) then { GAME_SCORE = 10; };\n'
                'publicVariable "GAME_SCORE";\n',
                encoding="utf-8",
            )

            preinit_sqf = root / "XEH_preInit.sqf"
            preinit_sqf.write_text(
                '[\n'
                '    "my_mod_enabled",\n'
                '    "CHECKBOX",\n'
                '    ["Enable", "Enables feature"],\n'
                '    "My Mod",\n'
                '    true\n'
                '] call CBA_fnc_addSetting;\n',
                encoding="utf-8",
            )

            worker_sqf = root / "scripts" / "worker.sqf"
            worker_text = (
                'hint str MISSION_PHASE;\n'
                'hint SHARED_LABEL;\n'
                'hint str GAME_SCORE;\n'
                'if (my_mod_enabled) then { hint str CBA_missionTime; };\n'
                'hint str myEdenObj;\n'
                'hint str UNDECLARED_GLOBAL;\n'
            )
            worker_sqf.write_text(worker_text, encoding="utf-8")

            srv = SQFLanguageServer()
            srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "rootUri": root.as_uri(),
                    "initializationOptions": {"settings": {"ignoredGlobals": ["myEdenObj"]}},
                },
            })
            srv.handle_message({"jsonrpc": "2.0", "method": "initialized", "params": {}})

            init_uri = init_sqf.resolve().as_uri()
            worker_uri = worker_sqf.resolve().as_uri()
            preinit_uri = preinit_sqf.resolve().as_uri()

            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": worker_uri, "languageId": "sqf", "version": 1, "text": worker_text}},
            })

            # 1. Cross-file direct global assignment hover & definition
            h_phase = srv._hover(worker_uri, 0, 12)
            assert h_phase is not None
            val_phase = h_phase["contents"]["value"]
            self.assertIn("`MISSION_PHASE`", val_phase)
            self.assertIn("Global Variable", val_phase)
            self.assertIn("`Number`", val_phase)
            self.assertIn(f"[init.sqf:1]({init_uri}#L1)", val_phase)

            d_phase = srv._definition(worker_uri, 0, 12)
            assert d_phase is not None
            self.assertEqual(d_phase["uri"], init_uri)
            self.assertEqual(d_phase["range"]["start"]["line"], 0)
            self.assertEqual(d_phase["range"]["start"]["character"], 0)

            # 2. missionNamespace setVariable hover & definition
            h_label = srv._hover(worker_uri, 1, 8)
            assert h_label is not None
            val_label = h_label["contents"]["value"]
            self.assertIn("`SHARED_LABEL`", val_label)
            self.assertIn("`String`", val_label)
            self.assertIn("missionNamespace setVariable", val_label)
            self.assertIn(f"[init.sqf:2]({init_uri}#L2)", val_label)

            d_label = srv._definition(worker_uri, 1, 8)
            assert d_label is not None
            self.assertEqual(d_label["uri"], init_uri)
            self.assertEqual(d_label["range"]["start"]["line"], 1)

            # 3. Multiple assignments + publicVariable: type stays Number, init.sqf is primary definition
            h_score = srv._hover(worker_uri, 2, 12)
            assert h_score is not None
            val_score = h_score["contents"]["value"]
            self.assertIn("`GAME_SCORE`", val_score)
            self.assertIn("`Number`", val_score)
            self.assertIn("init.sqf:3", val_score)
            self.assertIn("scripts/update.sqf:1", val_score)
            self.assertIn("publicVariable", val_score)

            d_score = srv._definition(worker_uri, 2, 12)
            assert d_score is not None
            self.assertEqual(d_score["uri"], init_uri)
            self.assertEqual(d_score["range"]["start"]["line"], 2)

            # 4. CBA_fnc_addSetting global hover & definition
            h_cba = srv._hover(worker_uri, 3, 8)
            assert h_cba is not None
            val_cba = h_cba["contents"]["value"]
            self.assertIn("Global Variable (CBA Setting)", val_cba)
            self.assertIn("`Boolean`", val_cba)
            self.assertIn(f"[XEH_preInit.sqf:2]({preinit_uri}#L2)", val_cba)

            d_cba = srv._definition(worker_uri, 3, 8)
            assert d_cba is not None
            self.assertEqual(d_cba["uri"], preinit_uri)
            self.assertEqual(d_cba["range"]["start"]["line"], 1)

            # 5. Magic global & ignored global hover; undeclared global returns None
            h_magic = srv._hover(worker_uri, 3, 40)
            assert h_magic is not None
            self.assertIn("Magic Global Variable", h_magic["contents"]["value"])

            h_ignored = srv._hover(worker_uri, 4, 12)
            assert h_ignored is not None
            self.assertIn("ignored via settings", h_ignored["contents"]["value"])

            self.assertIsNone(srv._hover(worker_uri, 5, 12))
            self.assertIsNone(srv._definition(worker_uri, 5, 12))

            # 6. Live update to init.sqf moves & retypes MISSION_PHASE -> hover & definition update immediately
            new_init = '\n\n\nMISSION_PHASE = "two";\n'
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": init_uri, "languageId": "sqf", "version": 1, "text": init_text}},
            })
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didChange",
                "params": {"textDocument": {"uri": init_uri, "version": 2}, "contentChanges": [{"text": new_init}]},
            })
            h_phase2 = srv._hover(worker_uri, 0, 12)
            assert h_phase2 is not None
            self.assertIn("`String`", h_phase2["contents"]["value"])
            self.assertIn(f"[init.sqf:4]({init_uri}#L4)", h_phase2["contents"]["value"])
            d_phase2 = srv._definition(worker_uri, 0, 12)
            assert d_phase2 is not None
            self.assertEqual(d_phase2["range"]["start"]["line"], 3)

            # 7. Completion includes workspace global variables
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didChange",
                "params": {"textDocument": {"uri": worker_uri, "version": 2}, "contentChanges": [{"text": worker_text + "MISS"}]},
            })
            comp = srv._completion(worker_uri, 6, 4)
            labels = [it["label"] for it in comp["items"]]
            self.assertIn("MISSION_PHASE", labels)

    def test_standalone_file_global_hover_and_definition(self) -> None:
        srv = SQFLanguageServer()
        uri = "file:///tmp/standalone_globals.sqf"
        code = (
            'MY_ITEMS = [1, 2, 3];\n'
            'hint str MY_ITEMS;\n'
        )
        srv.handle_message({
            "jsonrpc": "2.0", "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": code}},
        })
        h = srv._hover(uri, 1, 12)
        assert h is not None
        self.assertIn("`MY_ITEMS`", h["contents"]["value"])
        self.assertIn("Global Variable", h["contents"]["value"])
        self.assertIn("`Array`", h["contents"]["value"])
        self.assertIn(":1]", h["contents"]["value"])

        d = srv._definition(uri, 1, 12)
        assert d is not None
        self.assertEqual(d["uri"], uri)
        self.assertEqual(d["range"]["start"]["line"], 0)
        self.assertEqual(d["range"]["start"]["character"], 0)

    def test_global_variable_type_checking_same_file_and_cross_file(self) -> None:
        # 1. Same-file global type checking, propagation to locals, tuple checks, nil resets, unions, dynamic fallback
        bad_cases = [
            "MY_NUM = 5;\nhint MY_NUM;\n",
            "MY_NUM = 5;\nprivate _x = MY_NUM;\nhint _x;\n",
            "MY_NUM = 5;\nprivate _v = createVehicle [MY_NUM, player];\nhint str _v;\n",
            'MY_STR = "hello";\nif (MY_STR) then { hint "x"; };\n',
            "MY_OBJ = nil;\nMY_OBJ = player;\nhint MY_OBJ;\n",
            'MY_UNION = 5;\nMY_UNION = "five";\nprivate _a = alive MY_UNION;\nhint str _a;\n',
            "hint CBA_missionTime;\n",
        ]
        for code in bad_cases:
            res = self._analyze(code)
            lnt008 = [d for d in res.diagnostics if d.code == "LNT008"]
            self.assertGreater(len(lnt008), 0, f"Expected LNT008 for:\n{code}\ngot: {res.diagnostics}")

        good_cases = [
            "MY_NUM = 5;\nprivate _n = MY_NUM + 1;\nhint str _n;\n",
            "MY_OBJ = nil;\nMY_OBJ = player;\nif (alive MY_OBJ) then { hint name MY_OBJ; };\n",
            'MY_UNION = 5;\nMY_UNION = "five";\nhint MY_UNION;\nprivate _n = MY_UNION + 1;\nhint str _n;\n',
            "MY_DYN = 5;\nMY_DYN = _this;\nhint MY_DYN;\n",
            'SHARED_NS = 42;\nuiNamespace setVariable ["SHARED_NS", displayNull];\nprivate _n = SHARED_NS + 1;\nhint str _n;\n',
            "private _dt = CBA_missionTime + 1;\nhint str _dt;\n",
        ]
        for code in good_cases:
            res = self._analyze(code)
            self.assertEqual(res.diagnostics, [], f"Unexpected diagnostics for:\n{code}\ngot: {res.diagnostics}")

        # 2. Cross-file AST-inferred global types (even when consumer file sorts before initializer file)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            consumer = root / "a_consumer.sqf"
            initializer = root / "z_init.sqf"

            consumer.write_text(
                'private _units = units MY_GROUP;\n'
                'hint MY_GROUP;\n'
                'if (MY_COUNT) then { hint "bad"; };\n'
                'private _badCba = my_flag + 1;\n'
                'hint str [_units, _badCba];\n',
                encoding="utf-8",
            )
            initializer.write_text(
                'MY_GROUP = [[0, 0, 0], west, 5] call BIS_fnc_spawnGroup;\n'
                'MY_COUNT = count allPlayers;\n'
                '["my_flag", "CHECKBOX", ["Flag", "desc"], "Cat", true] call CBA_fnc_addSetting;\n',
                encoding="utf-8",
            )

            srv = SQFLanguageServer()
            srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"rootUri": root.as_uri()},
            })
            init_msgs = srv.handle_message({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            by_uri = {m["params"]["uri"]: m["params"]["diagnostics"] for m in init_msgs}
            cons_uri = consumer.resolve().as_uri()
            init_uri = initializer.resolve().as_uri()

            self.assertEqual(by_uri[init_uri], [])
            cons_lnt008 = [d for d in by_uri[cons_uri] if d["code"] == "LNT008"]
            self.assertEqual(len(cons_lnt008), 3, cons_lnt008)
            msgs_text = " | ".join(d["message"] for d in cons_lnt008)
            self.assertIn("Group", msgs_text)
            self.assertIn("Number", msgs_text)
            self.assertIn("Boolean", msgs_text)

            # Live change in z_init.sqf: changing MY_COUNT to Boolean clears the `if (MY_COUNT)` type error on save
            updated_init = (
                'MY_GROUP = [[0, 0, 0], west, 5] call BIS_fnc_spawnGroup;\n'
                'MY_COUNT = alive player;\n'
                '["my_flag", "CHECKBOX", ["Flag", "desc"], "Cat", true] call CBA_fnc_addSetting;\n'
            )
            initializer.write_text(updated_init, encoding="utf-8")
            srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": init_uri, "languageId": "sqf", "version": 1, "text": updated_init}},
            })
            save_msgs = srv.handle_message({
                "jsonrpc": "2.0", "method": "textDocument/didSave",
                "params": {"textDocument": {"uri": init_uri}, "text": updated_init},
            })
            save_by_uri = {m["params"]["uri"]: m["params"]["diagnostics"] for m in save_msgs}
            cons_lnt008_after = [d for d in save_by_uri.get(cons_uri, []) if d["code"] == "LNT008"]
            self.assertEqual(len(cons_lnt008_after), 2, cons_lnt008_after)
            # Only lines 1 (hint MY_GROUP) and 3 (my_flag + 1) remain; line 2 (if MY_COUNT) is now clean
            self.assertEqual(sorted(d["range"]["start"]["line"] for d in cons_lnt008_after), [1, 3])


class HemttCompatibilityTests(unittest.TestCase):
    def test_hemtt_compat_hover_completion_semantic_tokens_and_definition(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "functions").mkdir()
            (root / ".hemtt" / "commands").mkdir(parents=True)
            (root / "description.ext").write_text(
                'class CfgFunctions {\n'
                '    class MY {\n'
                '        class Utils {\n'
                '            file = "functions";\n'
                '            class helper {};\n'
                '        };\n'
                '    };\n'
                '};\n',
                encoding="utf-8",
            )
            helper_fn = root / "functions" / "fn_helper.sqf"
            helper_fn.write_text(
                '/*\n'
                ' * Author: Test\n'
                ' * Description: Custom workspace helper\n'
                ' */\n'
                'params ["_x"];\n'
                '_x\n',
                encoding="utf-8",
            )
            (root / ".hemtt" / "commands" / "bananize.yml").write_text(
                'name: bananize\n'
                'description: Turns an object into a banana\n'
                'syntax:\n'
                '  - call: "bananize object"\n',
                encoding="utf-8",
            )

            script_path = root / "test.sqf"
            code = (
                '#define MY_MACRO 42\n'
                'MY_GLOBAL = 123;\n'
                'private _myLocal = "hello";\n'
                'hint _myLocal;\n'
                'private _grp = [[0, 0, 0], west, 5] call BIS_fnc_spawnGroup;\n'
                'private _v = bananize player;\n'
                'private _r = [_myLocal] call MY_fnc_helper;\n'
                'private _m = MY_MACRO;\n'
                'player addEventHandler ["Killed", {}];\n'
                'private _g = MY_GLOBAL;\n'
                'private _bad = _undefinedVar;\n'
                'createV\n'
                'BIS_fnc_spawn\n'
                'CBA_fnc_addPer\n'
                'MY_fnc_\n'
                'helper\n'
                'MY_GL\n'
                '_my\n'
            )
            script_path.write_text(code, encoding="utf-8")
            uri = script_path.resolve().as_uri()

            srv = SQFLanguageServer()
            srv.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "rootUri": root.as_uri(),
                    "initializationOptions": {
                        "settings": {
                            "hemttCompatibility": "auto",
                            "hemttCompatibilityActive": True,
                        }
                    },
                },
            })
            srv.handle_message({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            open_msgs = srv.handle_message({
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": code}},
            })

            # Linting diagnostics still work in HEMTT compatibility mode
            diag_codes = [d["code"] for m in open_msgs for d in m["params"]["diagnostics"]]
            self.assertIn("LNT001", diag_codes)

            # Hover: overlapping built-in SQF commands and .hemtt commands are suppressed
            self.assertIsNone(srv._hover(uri, 3, 1))   # hint (SQF command)
            self.assertIsNone(srv._hover(uri, 5, 16))  # bananize (.hemtt custom command)
            self.assertIsNone(srv._hover(uri, 5, 25))  # player (SQF command)

            # Hover: BI / mod wiki functions remain active in HEMTT compatibility mode
            h_bis = srv._hover(uri, 4, 44)  # BIS_fnc_spawnGroup (wiki function)
            self.assertIsNotNone(h_bis)
            assert h_bis is not None
            self.assertIn("BIS_fnc_spawnGroup", h_bis["contents"]["value"])

            # Hover: SQF Linter unique hovers remain active
            h_local = srv._hover(uri, 3, 7)  # _myLocal
            self.assertIsNotNone(h_local)
            assert h_local is not None
            self.assertIn("`String`", h_local["contents"]["value"])

            h_custom = srv._hover(uri, 6, 32)  # MY_fnc_helper
            self.assertIsNotNone(h_custom)
            assert h_custom is not None
            self.assertIn("MY_fnc_helper", h_custom["contents"]["value"])

            h_macro = srv._hover(uri, 7, 15)  # MY_MACRO
            self.assertIsNotNone(h_macro)
            assert h_macro is not None
            self.assertIn("Macro `MY_MACRO`", h_macro["contents"]["value"])

            h_ev = srv._hover(uri, 8, 26)  # "Killed" event handler
            self.assertIsNotNone(h_ev)
            assert h_ev is not None
            self.assertIn("Event Handler", h_ev["contents"]["value"])

            h_global = srv._hover(uri, 9, 15)  # MY_GLOBAL
            self.assertIsNotNone(h_global)
            assert h_global is not None
            self.assertIn("Global Variable", h_global["contents"]["value"])
            self.assertIn("`Number`", h_global["contents"]["value"])

            # Completion: built-in SQF commands and local variables are suppressed
            comp_cmd = srv._completion(uri, 11, 7)  # prefix 'createv'
            cmd_labels = [it["label"].lower() for it in comp_cmd["items"]]
            self.assertNotIn("createvehicle", cmd_labels)

            comp_local = srv._completion(uri, 17, 3)  # prefix '_my'
            self.assertEqual(comp_local["items"], [])

            # Completion: BI/mod wiki functions, custom workspace functions, and globals remain
            comp_bis = srv._completion(uri, 12, 13)  # prefix 'bis_fnc_spawn'
            self.assertIn("bis_fnc_spawngroup", [it["label"].lower() for it in comp_bis["items"]])

            comp_cba = srv._completion(uri, 13, 14)  # prefix 'cba_fnc_addper'
            self.assertIn("cba_fnc_addperframehandler", [it["label"].lower() for it in comp_cba["items"]])

            comp_custom_prefix = srv._completion(uri, 14, 7)  # prefix 'my_fnc_'
            self.assertIn("MY_fnc_helper", [it["label"] for it in comp_custom_prefix["items"]])

            comp_custom_substr = srv._completion(uri, 15, 6)  # substring 'helper'
            self.assertIn("MY_fnc_helper", [it["label"] for it in comp_custom_substr["items"]])

            comp_global = srv._completion(uri, 16, 5)  # prefix 'my_gl'
            self.assertIn("MY_GLOBAL", [it["label"] for it in comp_global["items"]])

            # Semantic tokens stay active in HEMTT compatibility mode
            self.assertTrue(len(srv._semantic_tokens(uri)["data"]) > 0)

            # Go to Definition remains active
            def_fn = srv._definition(uri, 6, 32)  # MY_fnc_helper
            self.assertIsNotNone(def_fn)
            assert def_fn is not None
            self.assertEqual(def_fn["uri"], helper_fn.resolve().as_uri())

            def_local = srv._definition(uri, 3, 7)  # _myLocal
            self.assertIsNotNone(def_local)
            assert def_local is not None
            self.assertEqual(def_local["range"]["start"]["line"], 2)

            def_global = srv._definition(uri, 9, 15)  # MY_GLOBAL
            self.assertIsNotNone(def_global)
            assert def_global is not None
            self.assertEqual(def_global["range"]["start"]["line"], 1)

            # Disabling HEMTT compatibility via workspace/didChangeConfiguration restores everything
            srv.handle_message({
                "jsonrpc": "2.0",
                "method": "workspace/didChangeConfiguration",
                "params": {"settings": {"hemttCompatibility": "off", "hemttCompatibilityActive": False}},
            })
            self.assertIsNotNone(srv._hover(uri, 3, 1))   # hint restored
            self.assertIsNotNone(srv._hover(uri, 5, 16))  # bananize restored
            self.assertIn("createvehicle", [it["label"].lower() for it in srv._completion(uri, 11, 7)["items"]])
            self.assertIn("_myLocal", [it["label"] for it in srv._completion(uri, 17, 3)["items"]])
            self.assertTrue(len(srv._semantic_tokens(uri)["data"]) > 0)

            # Direct string mode "on" without hemttCompatibilityActive also activates compatibility
            srv.handle_message({
                "jsonrpc": "2.0",
                "method": "workspace/didChangeConfiguration",
                "params": {"settings": {"hemttCompatibility": "on"}},
            })
            self.assertIsNone(srv._hover(uri, 3, 1))
            self.assertEqual(srv._completion(uri, 17, 3)["items"], [])
            self.assertTrue(len(srv._semantic_tokens(uri)["data"]) > 0)

    def test_wiki_function_completion_without_trailing_underscore(self) -> None:
        srv = SQFLanguageServer()
        srv.handle_message({
            "jsonrpc": "2.0",
            "method": "workspace/didChangeConfiguration",
            "params": {"settings": {"hemttCompatibility": "on"}},
        })
        uri = "file:///tmp/mod_prefix_comp.sqf"
        lines = [
            "B",
            "BI",
            "BIS",
            "C",
            "CBA",
            "A",
            "AC",
            "ACE",
            "ACR",
            "T",
            "TFAR",
            "Z",
            "ZEN",
        ]
        srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {
                "textDocument": {
                    "uri": uri,
                    "languageId": "sqf",
                    "version": 1,
                    "text": "\n".join(lines) + "\n",
                }
            },
        })

        expected_prefixes = [
            (0, "bis_fnc_"),   # B -> includes BIS_fnc_* (not starved by BIN_fnc_* or empty!)
            (1, "bis_fnc_"),   # BI -> includes BIS_fnc_*
            (2, "bis_fnc_"),   # BIS -> includes BIS_fnc_*
            (3, "cba_"),       # C -> includes CBA_*
            (4, "cba_fnc_"),   # CBA -> includes CBA_fnc_*
            (5, "ace_"),       # A -> includes ace_*
            (5, "acre_"),      # A -> also includes acre_*
            (6, "ace_"),       # AC -> includes ace_*
            (6, "acre_"),      # AC -> also includes acre_*
            (7, "ace_"),       # ACE -> includes ace_*
            (8, "acre_"),      # ACR -> includes acre_*
            (9, "tfar_"),      # T -> includes TFAR_*
            (10, "tfar_fnc_"), # TFAR -> includes TFAR_fnc_*
            (11, "zen_"),      # Z -> includes zen_*
            (12, "zen_"),      # ZEN -> includes zen_*
        ]
        for line_idx, expected_prefix in expected_prefixes:
            col = len(lines[line_idx])
            comp = srv._completion(uri, line_idx, col)
            self.assertTrue(comp["isIncomplete"], f"line {lines[line_idx]!r} should be incomplete")
            labels = [it["label"].lower() for it in comp["items"]]
            self.assertTrue(
                any(lbl.startswith(expected_prefix) for lbl in labels),
                f"Expected prefix {expected_prefix!r} when typing {lines[line_idx]!r}, got {labels[:10]}",
            )


class CallScopingAndPreprocessorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = WikiDatabase()

    def _analyze(self, code: str, tmp_dir: Path | None = None, opts: AnalyzerOptions | None = None):
        roots = [tmp_dir] if tmp_dir else []
        reg = ConfigRegistry(roots)
        analyzer = SQFAnalyzer(self.db, reg, roots)
        return analyzer.analyze(code, file_path=(tmp_dir / "test.sqf") if tmp_dir else None, options=opts)

    def test_call_transfers_caller_locals_to_local_function(self) -> None:
        # Caller defines `_namespace` later inside a loop and calls `_getColorFromHex`
        code = '''
private _getColorFromHex = {
    params ["_key", "_hex"];
    _hex = toArray toUpper _hex;
    _hex deleteAt 0;
    private _nums = toArray "0123456789ABCDEF";
    private _r = (_nums find (_hex select 0)) * 16 + (_nums find (_hex select 1));
    _namespace setVariable [format ["%1_compass", _key], _r / 255];
};

{
    private _namespace = [] call CBA_fnc_createNamespace;
    _namespace setVariable ["main", "#FFFFFF"];
    ["main", _namespace getVariable "main"] call _getColorFromHex;
    _namespace setVariable ["red", "#FF0000"];
    ["red", _namespace getVariable "red"] call _getColorFromHex;
} forEach [1, 2, 3, 4];
'''
        res = self._analyze(code)
        self.assertEqual(res.diagnostics, [], res.diagnostics)

        # Mutating caller's variable without `private` pushes value/type back to caller scope
        code_mutate = '''
private _val = 1;
private _fn = {
    _val = "now_string";
};
call _fn;
private _len = count _val;
'''
        res_mut = self._analyze(code_mutate)
        self.assertEqual(res_mut.diagnostics, [], res_mut.diagnostics)

        # Mutating WITH `private` does NOT change caller's variable type
        code_private_shadow = '''
private _val = 1;
private _fn = {
    private _val = "shadowed";
    hint _val;
};
call _fn;
private _n = _val + 1;
'''
        res_priv = self._analyze(code_private_shadow)
        self.assertEqual(res_priv.diagnostics, [], res_priv.diagnostics)

        # Calling at a site where the variable is NOT defined still flags LNT001
        code_missing_at_second = '''
private _fn = { hint str _shared; };
{
    private _shared = 1;
    call _fn;
} forEach [1];
call _fn;
'''
        res_miss = self._analyze(code_missing_at_second)
        self.assertTrue(
            any(d.code == "LNT001" and "_shared" in d.message for d in res_miss.diagnostics),
            res_miss.diagnostics,
        )

        # Spawning a local code block still enforces isolated scope (LNT006)
        code_spawn_fn = '''
private _outer = 123;
private _fn = { hint str _outer; };
[] spawn _fn;
'''
        res_spawn = self._analyze(code_spawn_fn)
        self.assertTrue(
            any(d.code == "LNT006" and "_outer" in d.message for d in res_spawn.diagnostics),
            res_spawn.diagnostics,
        )

        # Recursive local function and if/else branch assignment work cleanly
        code_rec_and_branch = '''
private _rec = {
    if (_n > 0) then {
        _n = _n - 1;
        call _rec;
    };
};
private _n = 3;
call _rec;

private _cb = {};
if (true) then {
    _cb = { _n = _n + 1; };
} else {
    _cb = { _n = _n + 2; };
};
call _cb;
hint str _n;
'''
        res_rec = self._analyze(code_rec_and_branch)
        self.assertEqual(res_rec.diagnostics, [], res_rec.diagnostics)

    def test_privateall_disables_parent_local_inheritance(self) -> None:
        # Reading outer local after privateAll -> LNT006
        res_inline = self._analyze("private _a = 1; call { privateAll; hint str _a; };")
        self.assertTrue(
            any(d.code == "LNT006" and "_a" in d.message for d in res_inline.diagnostics),
            res_inline.diagnostics,
        )

        # Reading caller local inside called _fn after privateAll -> LNT006
        res_fn = self._analyze("private _fn = { privateAll; hint str _a; }; private _a = 1; call _fn;")
        self.assertTrue(
            any(d.code == "LNT006" and "_a" in d.message for d in res_fn.diagnostics),
            res_fn.diagnostics,
        )

        # Assigning after privateAll creates inner local and does NOT alter outer variable type
        code_isolated_assign = '''
private _a = 1;
private _fn = {
    privateAll;
    _a = "inner_only";
    hint (_a + str _this);
};
[42] call _fn;
private _n = _a + 2;
'''
        res_iso = self._analyze(code_isolated_assign)
        self.assertEqual(res_iso.diagnostics, [], res_iso.diagnostics)

    def test_cross_file_sync_call_locals_for_global_code_and_functions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "functions").mkdir()
            (root / "description.ext").write_text(
                '''
class CfgFunctions {
    class TEST {
        class Core {
            file = "functions";
            class helper {};
            class strictHelper {};
        };
    };
};
''',
                encoding="utf-8",
            )
            (root / "init.sqf").write_text(
                '''
my_specCheck = configFile call {
    if (isClass (_this >> "CfgPatches" >> "tfar_core")) exitWith { {_player getVariable ["TFAR_forceSpectator", false]} };
    {false};
};
''',
                encoding="utf-8",
            )
            (root / "caller.sqf").write_text(
                '''
params ["_player"];
private _ok = !(my_specCheck || {false});
call TEST_fnc_helper;
call TEST_fnc_strictHelper;
_ok
''',
                encoding="utf-8",
            )
            (root / "functions" / "fn_helper.sqf").write_text(
                '''
if (alive _player) then {
    hint name _player;
};
''',
                encoding="utf-8",
            )
            (root / "functions" / "fn_strictHelper.sqf").write_text(
                '''
privateAll;
hint name _player;
''',
                encoding="utf-8",
            )

            srv = SQFLanguageServer()
            srv.set_workspace_roots([root])
            msgs = srv._analyze_workspace_files()
            by_name = {Path(m["params"]["uri"].replace("file://", "")).name: m["params"]["diagnostics"] for m in msgs}
            self.assertEqual(by_name["init.sqf"], [], by_name["init.sqf"])
            self.assertEqual(by_name["caller.sqf"], [], by_name["caller.sqf"])
            self.assertEqual(by_name["fn_helper.sqf"], [], by_name["fn_helper.sqf"])
            self.assertTrue(
                any(d["code"] == "LNT006" and "_player" in d["message"] for d in by_name["fn_strictHelper.sqf"]),
                by_name["fn_strictHelper.sqf"],
            )

    def test_pboprefix_hemtt_include_and_cba_macro_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".hemtt").mkdir()
            (root / ".hemtt" / "project.toml").write_text(
                'name = "Test Mod"\nprefix = "my_mod"\nmainprefix = "z"\n',
                encoding="utf-8",
            )
            (root / "include" / "x" / "cba" / "addons" / "main").mkdir(parents=True)
            (root / "include" / "a3" / "ui_f" / "hpp").mkdir(parents=True)
            (root / "addons" / "main").mkdir(parents=True)
            (root / "addons" / "buddy" / "functions").mkdir(parents=True)

            (root / "include" / "x" / "cba" / "addons" / "main" / "script_macros_common.hpp").write_text(
                '''
#ifndef MAINPREFIX
    #define MAINPREFIX x
#endif
#ifndef SUBPREFIX
    #define SUBPREFIX addons
#endif
#define DOUBLES(var1,var2) var1##_##var2
#define TRIPLES(var1,var2,var3) var1##_##var2##_##var3
#define QUOTE(var1) #var1
#define ADDON DOUBLES(PREFIX,COMPONENT)
#define GVAR(var1) DOUBLES(ADDON,var1)
#define EGVAR(var1,var2) TRIPLES(PREFIX,var1,var2)
#define QGVAR(var1) QUOTE(GVAR(var1))
#define QEGVAR(var1,var2) QUOTE(EGVAR(var1,var2))
#define FUNC(var1) TRIPLES(ADDON,fnc,var1)
#define EFUNC(var1,var2) TRIPLES(DOUBLES(PREFIX,var1),fnc,var2)
#define QFUNC(var1) QUOTE(FUNC(var1))
#define LSTRING(var1) QUOTE(TRIPLES(STR,ADDON,var1))
#define PATHTOF_SYS(var1,var2,var3) \\MAINPREFIX\\var1\\SUBPREFIX\\var2\\var3
#define PATHTOF(var1) PATHTOF_SYS(PREFIX,COMPONENT,var1)
#define QPATHTOF(var1) QUOTE(PATHTOF(var1))
#define LOG_PREFIX format ['[%1] (%2)', toUpper 'PREFIX', 'COMPONENT']
''',
                encoding="utf-8",
            )
            (root / "include" / "a3" / "ui_f" / "hpp" / "defineDIKCodes.inc").write_text(
                "#define DIK_MINUS 0x0C /* - on main keyboard */\n",
                encoding="utf-8",
            )
            (root / "addons" / "main" / "$PBOPREFIX$").write_text("z\\my_mod\\addons\\main\n", encoding="utf-8")
            (root / "addons" / "main" / "script_mod.hpp").write_text(
                "#define MAINPREFIX z\n#define PREFIX my_mod\n#define ADDON_MAIN my_mod_main\n",
                encoding="utf-8",
            )
            (root / "addons" / "main" / "script_macros.hpp").write_text(
                '''
#include "\\x\\cba\\addons\\main\\script_macros_common.hpp"
#undef PREP
#define PREP(fncName) [QPATHTOF(functions\\DOUBLES(fnc,fncName).sqf), QFUNC(fncName)] call CBA_fnc_compileFunction
''',
                encoding="utf-8",
            )
            (root / "addons" / "main" / "script_component.hpp").write_text(
                '#define COMPONENT main\n#include "\\z\\my_mod\\addons\\main\\script_mod.hpp"\n#include "\\z\\my_mod\\addons\\main\\script_macros.hpp"\n',
                encoding="utf-8",
            )
            (root / "addons" / "main" / "XEH_preInit.sqf").write_text(
                '#include "script_component.hpp"\nADDON = true;\n',
                encoding="utf-8",
            )

            (root / "addons" / "buddy" / "$PBOPREFIX$").write_text("z\\my_mod\\addons\\buddy\n", encoding="utf-8")
            (root / "addons" / "buddy" / "script_component.hpp").write_text(
                '#define COMPONENT buddy\n#include "\\z\\my_mod\\addons\\main\\script_mod.hpp"\n#include "\\z\\my_mod\\addons\\main\\script_macros.hpp"\n#define MAX_DIST 50\n',
                encoding="utf-8",
            )
            (root / "addons" / "buddy" / "functions" / "script_component.hpp").write_text(
                '#include "\\z\\my_mod\\addons\\buddy\\script_component.hpp"\n',
                encoding="utf-8",
            )
            (root / "addons" / "buddy" / "XEH_PREP.hpp").write_text(
                "PREP(pairBuddies);\n",
                encoding="utf-8",
            )
            (root / "addons" / "buddy" / "settings.inc.sqf").write_text(
                '''
[
    QGVAR(enabled),
    "CHECKBOX",
    LSTRING(enabled),
    "My Mod",
    true
] call CBA_fnc_addSetting;
private _d = MAX_DIST;
hint str _d;
''',
                encoding="utf-8",
            )
            (root / "addons" / "buddy" / "XEH_preInit.sqf").write_text(
                '''
#include "script_component.hpp"
ADDON = false;
if !(ADDON_MAIN) exitWith {};
#include "XEH_PREP.hpp"
#include "\\a3\\ui_f\\hpp\\defineDIKCodes.inc"
#include "settings.inc.sqf"
GVAR(key) = DIK_MINUS;
ADDON = true;
''',
                encoding="utf-8",
            )
            (root / "addons" / "buddy" / "functions" / "fnc_pairBuddies.sqf").write_text(
                '''
#include "script_component.hpp"
if (GVAR(enabled)) then {
    private _icon = QPATHTOF(UI\\buddy_dot.paa);
    private _lbl = LOG_PREFIX;
    private _k = GVAR(key) + 1;
    if (!isNil QGVAR(customHook) && {GVAR(customHook) isEqualType {}}) then {
        call GVAR(customHook);
    };
    hint format ["%1 %2 %3", _icon, _lbl, _k];
};
call FUNC(pairBuddies);
''',
                encoding="utf-8",
            )

            srv = SQFLanguageServer()
            srv.set_workspace_roots([root])
            self.assertIsNotNone(srv.config_registry.get_function("my_mod_buddy_fnc_pairBuddies"))
            msgs = srv._analyze_workspace_files()
            for m in msgs:
                self.assertEqual(
                    m["params"]["diagnostics"],
                    [],
                    f"Unexpected diagnostics in {m['params']['uri']}: {m['params']['diagnostics']}",
                )

    def test_cba_fallback_macros_without_vendored_headers(self) -> None:
        code = '''
#define PREFIX mymod
#define COMPONENT core
ADDON = false;
PREP(run);
[QGVAR(enabled), "CHECKBOX", LSTRING(enabled), "MyMod", true] call CBA_fnc_addSetting;
private _icon = QPATHTOF(UI\\dot.paa);
if (GVAR(enabled)) then {
    hint format ["%1 %2", _icon, QFUNC(run)];
};
ADDON = true;
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "script_component.hpp").write_text("#define PREFIX mymod\n#define COMPONENT core\n", encoding="utf-8")
            (root / "XEH_PREP.hpp").write_text("PREP(run);\n", encoding="utf-8")
            res = self._analyze(code, tmp_dir=root)
            self.assertEqual(res.diagnostics, [], res.diagnostics)

    def test_cba_fnc_notify_variadic_lines_and_validation(self) -> None:
        valid_code = '''
"Banana" call CBA_fnc_notify;
42 call CBA_fnc_notify;
["Banana"] call CBA_fnc_notify;
["Banana", 1.5] call CBA_fnc_notify;
["Banana", 1.5, [1, 1, 0, 1]] call CBA_fnc_notify;
["Banana", 1.5, [1, 1, 0, 1], true] call CBA_fnc_notify;
["Banana", true] call CBA_fnc_notify;
[["Banana", 1.5, [1, 1, 0, 1]], ["Not Apple"], true] call CBA_fnc_notify;
[["Title", 2], ["Line 2"], ["Line 3"], ["Line 4"], ["Line 5"], false] call CBA_fnc_notify;
'''
        res = self._analyze(valid_code)
        self.assertEqual(res.diagnostics, [], res.diagnostics)

        invalid_cases = [
            'objNull call CBA_fnc_notify;',
            'true call CBA_fnc_notify;',
            '["Banana", "bad_size"] call CBA_fnc_notify;',
            '["Banana", 1.5, "bad_color"] call CBA_fnc_notify;',
            '["Banana", 1.5, [1, "bad_channel", 0]] call CBA_fnc_notify;',
            '[["Line 1", "bad_size"], ["Line 2"]] call CBA_fnc_notify;',
            '[["Line 1"], true, ["Line 2"]] call CBA_fnc_notify;',
            '[[objNull]] call CBA_fnc_notify;',
        ]
        for bad in invalid_cases:
            res_bad = self._analyze(bad)
            self.assertTrue(
                any(d.code == "LNT008" for d in res_bad.diagnostics),
                f"Expected LNT008 for {bad!r}, got {res_bad.diagnostics}",
            )

        # Hover signature reflects variadic lines rather than broken `content: Number`
        fn = self.db.get_function("CBA_fnc_notify")
        self.assertIsNotNone(fn)
        assert fn is not None
        md = fn.format_hover_markdown()
        self.assertIn("line1: Array, ...", md)
        self.assertNotIn("content: Number", md)

    def test_inline_suppression_directives_and_disabled_rules(self) -> None:
        # 1. disable-next-line suppresses only the specified code on the next line
        code_next = '''
// sqf-disable-next-line LNT004 -- external global
private _a = externalGlobal + _missingLocal;
private _b = externalGlobal2;
hint str [_a, _b];
'''
        res_next = self._analyze(code_next)
        codes_and_lines = [(d.line, d.code) for d in res_next.diagnostics]
        self.assertNotIn((2, "LNT004"), codes_and_lines)
        self.assertIn((2, "LNT001"), codes_and_lines)
        self.assertIn((3, "LNT004"), codes_and_lines)

        # 2. Stacked disable-next-line and comma-separated codes + disable-line + wildcard
        code_multi = '''
// sqf-disable-next-line LNT004
// sqf-disable-next-line LNT001
private _a = externalGlobal + _missingLocal;
private _b = externalGlobal2 + _missing2; // sqf-disable-line LNT004, LNT001
// sqf-disable-next-line
private _c = 1 + "bad" + unknownEverywhere + _undefAll;
hint str [_a, _b, _c];
'''
        res_multi = self._analyze(code_multi)
        self.assertEqual(res_multi.diagnostics, [], res_multi.diagnostics)

        # 3. Block sqf-disable / sqf-enable
        code_block = '''
// sqf-disable LNT004
hint str extOne;
hint str extTwo;
// sqf-enable LNT004
hint str extThree;
'''
        res_block = self._analyze(code_block)
        self.assertEqual([(d.line, d.code) for d in res_block.diagnostics], [(5, "LNT004")])

        # 4. File-wide suppression
        code_file = '''
// sqf-disable-file LNT004
hint str extOne;
hint str extTwo;
hint str _stillUndef;
'''
        res_file = self._analyze(code_file)
        self.assertEqual([(d.line, d.code) for d in res_file.diagnostics], [(4, "LNT001")])

        # 5. Comment inside a string literal must NOT suppress diagnostics
        code_in_str = '''
private _s = "// sqf-disable-line LNT004";
hint str extStillFlagged;
hint _s;
'''
        res_str = self._analyze(code_in_str)
        self.assertTrue(any(d.code == "LNT004" for d in res_str.diagnostics), res_str.diagnostics)

        # 6. disabledRules via AnalyzerOptions / LSP configuration
        srv = SQFLanguageServer()
        srv.handle_message({
            "jsonrpc": "2.0",
            "method": "workspace/didChangeConfiguration",
            "params": {"settings": {"disabledRules": ["lnt004"]}},
        })
        uri = "file:///tmp/disabled_rule.sqf"
        msgs = srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {
                "textDocument": {
                    "uri": uri,
                    "languageId": "sqf",
                    "version": 1,
                    "text": "hint str extOne;\nhint str _undefLocal;\n",
                }
            },
        })
        diags = msgs[0]["params"]["diagnostics"]
        self.assertEqual([d["code"] for d in diags], ["LNT001"])

    def test_suppression_code_actions_and_smart_append(self) -> None:
        srv = SQFLanguageServer()
        uri = "file:///tmp/suppress_actions.sqf"
        code = (
            '    private _x1 = extGlobal + _missingVar;\n'
            '    hint str _x1;\n'
        )
        srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "languageId": "sqf", "version": 1, "text": code}},
        })

        # Request code actions on `extGlobal` (LNT004)
        ca_resp = srv.handle_message({
            "jsonrpc": "2.0",
            "id": 20,
            "method": "textDocument/codeAction",
            "params": {
                "textDocument": {"uri": uri},
                "range": {"start": {"line": 0, "character": 20}, "end": {"line": 0, "character": 20}},
                "context": {},
            },
        })
        actions = ca_resp[0]["result"]
        titles = [a["title"] for a in actions]
        self.assertIn("Suppress LNT004 on this line", titles)
        self.assertIn("Ignore global 'extGlobal' in workspace settings", titles)
        self.assertIn("Suppress LNT004 in this file", titles)
        self.assertIn("Disable rule LNT004 in workspace settings", titles)

        # Verify command payloads
        ign_act = next(a for a in actions if a["title"] == "Ignore global 'extGlobal' in workspace settings")
        self.assertEqual(ign_act["command"]["command"], "sqfLinter.addIgnoredGlobal")
        self.assertEqual(ign_act["command"]["arguments"], ["extGlobal"])
        dis_act = next(a for a in actions if a["title"] == "Disable rule LNT004 in workspace settings")
        self.assertEqual(dis_act["command"]["command"], "sqfLinter.disableRule")
        self.assertEqual(dis_act["command"]["arguments"], ["LNT004"])

        # Apply line suppression edit (preserves 4-space indentation) and verify LNT004 is gone
        line_act = next(a for a in actions if a["title"] == "Suppress LNT004 on this line")
        te = line_act["edit"]["changes"][uri][0]
        self.assertEqual(te["newText"], "    // sqf-disable-next-line LNT004\n")
        code2 = te["newText"] + code
        msgs2 = srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": code2}]},
        })
        self.assertEqual([d["code"] for d in msgs2[0]["params"]["diagnostics"]], ["LNT001"])

        # Now request code action on `_missingVar` (line 1) -> should append `, LNT001` to existing comment!
        ca_resp2 = srv.handle_message({
            "jsonrpc": "2.0",
            "id": 21,
            "method": "textDocument/codeAction",
            "params": {
                "textDocument": {"uri": uri},
                "range": {"start": {"line": 1, "character": 34}, "end": {"line": 1, "character": 34}},
                "context": {},
            },
        })
        actions2 = ca_resp2[0]["result"]
        line_act2 = next(a for a in actions2 if a["title"] == "Suppress LNT001 on this line")
        te2 = line_act2["edit"]["changes"][uri][0]
        self.assertEqual(te2["range"]["start"]["line"], 0)
        self.assertEqual(te2["newText"], "    // sqf-disable-next-line LNT004, LNT001")

        # Applying that edit leaves zero diagnostics!
        code3 = te2["newText"] + "\n" + code
        msgs3 = srv.handle_message({
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {"textDocument": {"uri": uri, "version": 3}, "contentChanges": [{"text": code3}]},
        })
        self.assertEqual(msgs3[0]["params"]["diagnostics"], [])

    def test_subfolder_root_prefix_resolution_config_precedence_and_ignore_private_warning(self) -> None:
        # 1. `>>` has lower precedence than `select` (e.g. `_config >> ["a", "b"] select cond`)
        code_prec = '''
private _cfg = configFile >> "CfgWeapons";
private _name = getText (_cfg >> ["displayName", "displayNameShort"] select true);
hint _name;
'''
        res_prec = self._analyze(code_prec)
        self.assertEqual(res_prec.diagnostics, [], res_prec.diagnostics)

        # 2. CBA/ACE `//IGNORE_PRIVATE_WARNING ["_player"];` suppresses undefined local inside block
        code_ipw = '''
private _cb = {
    //IGNORE_PRIVATE_WARNING ["_player"];
    _player distance [0, 0, 0] < 10
};
hint str _cb;
'''
        res_ipw = self._analyze(code_ipw)
        self.assertEqual(res_ipw.diagnostics, [], res_ipw.diagnostics)

        # 3. Opening an addon subfolder still resolves parent .hemtt/project.toml, $PBOPREFIX$, and include/,
        #    and `#define PREP(fncName)` in script_macros.hpp does NOT register a fake `*_fnc_fncname`.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".hemtt").mkdir()
            (root / ".hemtt" / "project.toml").write_text(
                'name = "Sub"\nprefix = "sub_mod"\nmainprefix = "z"\n',
                encoding="utf-8",
            )
            (root / "include" / "x" / "cba" / "addons" / "main").mkdir(parents=True)
            (root / "include" / "x" / "cba" / "addons" / "main" / "script_macros_common.hpp").write_text(
                "#define DOUBLES(a,b) a##_##b\n#define TRIPLES(a,b,c) a##_##b##_##c\n#define ADDON DOUBLES(PREFIX,COMPONENT)\n#define GVAR(v) DOUBLES(ADDON,v)\n#define FUNC(v) TRIPLES(ADDON,fnc,v)\n",
                encoding="utf-8",
            )
            (root / "addons" / "main").mkdir(parents=True)
            (root / "addons" / "main" / "$PBOPREFIX$").write_text("z\\sub_mod\\addons\\main\n", encoding="utf-8")
            (root / "addons" / "main" / "script_mod.hpp").write_text("#define PREFIX sub_mod\n", encoding="utf-8")
            (root / "addons" / "main" / "script_macros.hpp").write_text(
                '#include "\\x\\cba\\addons\\main\\script_macros_common.hpp"\n#define PREP(fncName) FUNC(fncName) = {}\n',
                encoding="utf-8",
            )
            (root / "addons" / "main" / "script_component.hpp").write_text(
                '#define COMPONENT main\n#include "\\z\\sub_mod\\addons\\main\\script_mod.hpp"\n#include "\\z\\sub_mod\\addons\\main\\script_macros.hpp"\n',
                encoding="utf-8",
            )
            (root / "addons" / "cargo").mkdir(parents=True)
            (root / "addons" / "cargo" / "$PBOPREFIX$").write_text("z\\sub_mod\\addons\\cargo\n", encoding="utf-8")
            (root / "addons" / "cargo" / "script_component.hpp").write_text(
                '#define COMPONENT cargo\n#include "\\z\\sub_mod\\addons\\main\\script_mod.hpp"\n#include "\\z\\sub_mod\\addons\\main\\script_macros.hpp"\n',
                encoding="utf-8",
            )
            cargo_sqf = root / "addons" / "cargo" / "XEH_preInit.sqf"
            cargo_sqf.write_text('#include "script_component.hpp"\nGVAR(ready) = true;\nhint str GVAR(ready);\n', encoding="utf-8")

            # Open ONLY the `addons/cargo` subfolder as workspace root
            srv_sub = SQFLanguageServer()
            srv_sub.set_workspace_roots([root / "addons" / "cargo"])
            res_sub = srv_sub.analyzer.analyze(cargo_sqf.read_text(encoding="utf-8"), file_path=cargo_sqf)
            self.assertEqual(res_sub.diagnostics, [], res_sub.diagnostics)
            self.assertIn("PREFIX", res_sub.macros)
            self.assertEqual(res_sub.macros["PREFIX"].body, "sub_mod")

            # Verify ConfigRegistry on full root does NOT register fake `sub_mod_main_fnc_fncname`
            reg_full = ConfigRegistry([root])
            self.assertIsNone(reg_full.get_function("sub_mod_main_fnc_fncname"))


if __name__ == "__main__":
    unittest.main()
