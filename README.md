<div align="center">

# Arma 3 SQF Linter

**Real-time Arma 3 SQF linting, type & scope checking, custom function discovery, semantic highlighting, and inline HEMTT Wiki documentation for Visual Studio Code.**

[![Arma 3](https://img.shields.io/badge/Arma%203-v2.22-4B5320?style=flat-square)](https://community.bistudio.com/wiki/Category:Arma_3:_Scripting_Commands)
[![VS Code](https://img.shields.io/badge/VS%20Code-%5E1.80.0-007ACC?style=flat-square&logo=visualstudiocode&logoColor=white)](https://code.visualstudio.com/)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue?style=flat-square)](LICENSE)

[Features](#features) · [Quick Start](#quick-start) · [Configuration](#configuration) · [Commands](#commands) · [Diagnostics](#diagnostic-codes) · [Attribution](#attribution--license)

</div>

---

## Overview

**Arma 3 SQF Linter** brings a dedicated, zero-dependency Python Language Server (`LSP`) for SQF directly into VS Code. Powered by an offline index of **2,683 SQF commands**, **6,394 BI / CBA / ACE3 / ACRE2 / TFAR / ZEN functions**, and **314 Event Handlers** from the [HEMTT Wiki](https://github.com/hemtt/wiki/tree/dist) (Arma 3 v2.22), it catches bugs as you type — across both open editors and your entire workspace.

---

## Features

### Real-Time Syntax & Preprocessor Linting

- **Arity-aware SQF parser** driven by Arma 3 command metadata, exact SQF operator precedence, and two-word commands (such as `diag log`).
- Catches unclosed `()`, `[]`, and `{}`, empty `()`, trailing commas in arrays, missing `;`, accidental `=` inside expressions (e.g. `if (_a = 1)`), invalid `private` declarations, assignments to reserved SQF commands, unterminated strings or `/* ... */` comments, invalid hex literals, and missing unary/binary operands.
- **Built-in SQF preprocessor** supporting `#include`, `#define` (object-like, function-like, variadic `...`/`__VA_ARGS__`, `#` stringification, `##` token pasting), `#undef`, `#if`/`#elif`/`#ifdef`/`#ifndef`/`#else`/`#endif`, and `\` line continuations, plus fallback expansion for common CBA/ACE macros (`GVAR`, `FUNC`, `ARR_*`, `QUOTE`, `DOUBLES`, `TRIPLES`, etc.).

### Engine-Verified Scope & Type Checking

- **Accurate SQF scoping**: detects undefined local variables (`_var`) and catches outer locals leaked across isolated boundaries (`spawn`, `addEventHandler`, `addMissionEventHandler`, `addMPEventHandler`, and stored `{ ... }` code blocks) while correctly allowing synchronous inline blocks (`if`/`then`/`else`, `while`, `for`, `forEach`, `call`, `select`, `apply`, `findIf`, `waitUntil`, `try`/`catch`, `getOrDefaultCall`, `isNil`, etc.).
- **Context-aware locals**: understands `private`, `params` (including type-sample inference), `for "_i" from ... to ... do`, C-style `for [{...}, {...}, {...}] do`, `createHashMapObject` (`_self`), ACE3 `interact_menu` magic locals (`_target`, `_player`, `_actionParams`), and engine magic locals (`_this`, `_x`, `_y`, `_forEachIndex`, `_exception`, `_thisEvent`, `_thisEventHandler`, `_thisArgs`, `_thisScript`, `_thisFSM`, `_fnc_scriptName`, etc.).
- **Flow-sensitive type checking**: infers local variable types from literals, `params` sample arrays, assignments, and command/function return types, then validates unary/binary operands, tuple array elements, and `[args] call` / `spawn` calls against BI, CBA, ACE3, ACRE2, TFAR, and ZEN signatures.
- **Optional hygiene checks**: enable warnings for assignments without `private` (`checkMissingPrivate`) and hints for unused local variables (`checkUnusedLocals`).

```sqf
params [["_unit", objNull, [objNull]], ["_delay", 5, [0]]];

private _msg = "Ready";
if (_delay = 5) then {                  // SYN008: Assignment '=' inside expression (did you mean '=='?)
    private _arr = [1, 2,];             // SYN016: Trailing comma in array literal
    _unit setDamage "high";             // LNT008: Type mismatch for 'setDamage': expected Number, got String
    [] spawn {
        systemChat _msg;                // LNT006: '_msg' is defined in outer scope and not accessible here
    };
};
```

### Custom Functions, Mods & Workspace Discovery

Automatically scans and live-reloads workspace definitions whenever files are created, edited, or saved:

| Source | What Gets Discovered |
|---|---|
| **`CfgFunctions`** | `description.ext`, `config.cpp`, and `#include`d `.hpp`/`.ext` files — parses SQF doc headers (`Author`, `Description`, `Arguments`, `Returns`) for hover cards |
| **CBA / ACE / HEMTT `PREP`** | `PREP(...)`, `PREPMAIN(...)`, and `PREP_SUB(...)` macros resolved via `script_component.hpp` (`PREFIX` & `COMPONENT`) |
| **Custom HEMTT Commands** | `.hemtt/commands/*.yml` definitions |
| **Workspace Globals & Functions** | `TAG_fnc_*` definitions, global assignments, `setVariable` on namespaces, `publicVariable`, and `CBA_fnc_addSetting` / `CBA_settings_fnc_init` |
| **Built-in Mod Packs** | Toggleable function databases for **CBA**, **ACE3**, **ACRE2**, **TFAR**, and **ZEN** alongside vanilla **Arma 3 / BI** functions |

All `.sqf` files in your workspace are analyzed automatically on startup (excluding `.git`, `node_modules`, `.hemttout`, and any paths matching `sqfLinter.ignoredFiles`).

### Hover Documentation, Autocomplete & Navigation

- **Rich Hover Cards**: Hover over SQF commands, BI/CBA/ACE3/ACRE2/TFAR/ZEN functions (with signatures, argument/effect locality, `since` version, and HEMTT Wiki / source links), Event Handler names inside `*AddEventHandler` strings, `#define` macros, custom `CfgFunctions`/`PREP` functions, and local variables (displaying the variable's inferred type at the cursor position and declaration line).
- **Autocomplete**: Context-aware suggestions for in-scope local variables, SQF commands, custom workspace functions, and enabled mod functions.
- **Go to Definition (`F12`)**: Jump directly to custom function source files (`CfgFunctions`, `PREP`, `TAG_fnc_*`) or local variable declarations.
- **Syntax & Semantic Highlighting**: Combines a full SQF TextMate grammar with LSP semantic tokens to clearly distinguish control flow, language constants, built-in commands, functions, preprocessor macros, magic variables, and user locals.

### HEMTT Extension Compatibility

- Automatically detects the [HEMTT VS Code extension](https://github.com/BrettMayson/HEMTT) (`BrettMayson.hemtt`) when `sqfLinter.hemttCompatibility` is set to `"auto"` (default).
- When active, suppresses SQF Linter's overlapping hover cards (built-in SQF commands and `.hemtt/commands/*.yml`) and overlapping autocomplete entries (built-in SQF commands and local variables) so HEMTT handles them without duplicates.
- Keeps SQF Linter's real-time diagnostics, scope/type checking, syntax & LSP semantic highlighting, command-casing Quick Fixes, Go to Definition (`F12`), inferred local/global variable hovers, `#define` macro hovers, event handler string hovers, custom workspace function (`CfgFunctions`/`PREP`) hovers & completions, global variable completions, and BI/CBA/ACE3/ACRE2/TFAR/ZEN mod function hovers & completions.
- Set `sqfLinter.hemttCompatibility` to `"on"` to force compatibility mode or `"off"` to always enable all SQF Linter features.

### Command Casing Auto-Fix

- Enable `sqfLinter.checkCommandCase` to highlight commands whose casing differs from their canonical wiki spelling (e.g. `setpos` → `setPos`).
- Fix a single command or every command in the file via the **Quick Fix** lightbulb (`Ctrl+.`).
- Run **`SQF Linter: Fix Command Casing in Current File`** from the Command Palette (`Ctrl+Shift+P`).
- Supports VS Code's `source.fixAll` action so you can normalize command casing automatically on save.

---

## Quick Start

### Requirements

- **VS Code `1.80.0` or later**
- **Python `3.10+`** available on your `PATH`
  - Automatically tries `python3`, `python`, and `py -3` (on Windows), or set a custom executable via `sqfLinter.pythonPath`.
  - No third-party Python packages are required for standard usage. *(Optional: `PyYAML` is used if your project defines custom commands in `.hemtt/commands/*.yml`.)*

### Installation

1. Install **Arma 3 SQF Linter** from the Visual Studio Code Marketplace — or install a `.vsix` package via **Extensions (`Ctrl+Shift+X`) → `⋯` → `Install from VSIX...`**.
2. Open any Arma 3 mission or mod folder containing `.sqf`, `description.ext`, or `config.cpp` files.
3. Linting, hover documentation, autocomplete, and workspace diagnostics activate automatically.

### Optional: Auto-Fix Command Casing on Save

Add the following to your VS Code `settings.json`:

```json
{
  "[sqf]": {
    "editor.codeActionsOnSave": {
      "source.fixAll": "explicit"
    }
  }
}
```

---

## Configuration

All settings can be configured per-user or per-workspace under `sqfLinter.*`:

| Setting | Type | Default | Description |
|---|---|---|---|
| `sqfLinter.pythonPath` | `string` | `"python3"` | Path to the Python 3 executable used to run the SQF Language Server. |
| `sqfLinter.enabledMods` | `object` | `{ cba, ace, acre, tfar, zen: true }` | Mod function packs to recognize (`cba`, `ace`, `acre`, `tfar`, `zen`). Vanilla Arma 3 / BI functions are always enabled. |
| `sqfLinter.unknownGlobalSeverity` | `string` | `"warning"` | Severity for unknown global identifiers or functions (`"error"`, `"warning"`, `"info"`, `"off"`). |
| `sqfLinter.typeCheckSeverity` | `string` | `"warning"` | Severity for command and function argument type mismatches (`"error"`, `"warning"`, `"info"`, `"off"`). |
| `sqfLinter.checkMissingPrivate` | `boolean` | `false` | Warn when a local variable (`_var`) is assigned without `private` or `params`. |
| `sqfLinter.checkUnusedLocals` | `boolean` | `false` | Show hints for declared local variables that are never read in their scope. |
| `sqfLinter.checkCommandCase` | `boolean` | `false` | Show info diagnostics when SQF command casing differs from canonical wiki spelling. |
| `sqfLinter.ignoredGlobals` | `string[]` | `[]` | Global variable names (e.g. Eden-placed objects or mission triggers) to ignore in unknown-global checks. |
| `sqfLinter.disabledRules` | `string[]` | `[]` | Diagnostic rule codes (e.g. `"LNT004"`, `"LNT008"`) to suppress across the workspace. |
| `sqfLinter.ignoredFiles` | `string[]` | `["cba_settings.sqf"]` | SQF filenames or glob patterns (e.g. `"legacy/*.sqf"`) excluded from linting diagnostics. |
| `sqfLinter.hemttCompatibility` | `string` | `"auto"` | Compatibility mode for `BrettMayson.hemtt` (`"auto"`, `"on"`, `"off"`). Suppresses overlapping built-in SQF command & `.hemtt` command hover cards and built-in SQF command & local-variable autocomplete entries while keeping linting, syntax/semantic highlighting, Go to Definition, variable type hovers, and BI/mod/custom function hovers & completions. |

#### Example `.vscode/settings.json`

```json
{
  "sqfLinter.enabledMods": {
    "cba": true,
    "ace": true,
    "acre": true,
    "tfar": true,
    "zen": false
  },
  "sqfLinter.checkMissingPrivate": true,
  "sqfLinter.checkUnusedLocals": true,
  "sqfLinter.ignoredGlobals": ["hq_flag", "arsenal_box_1"],
  "sqfLinter.ignoredFiles": ["cba_settings.sqf", "third_party/*.sqf"]
}
```

---

## Commands

Open the Command Palette (`Ctrl+Shift+P` / `Cmd+Shift+P`) to run:

| Command | Title | Description |
|---|---|---|
| `sqfLinter.fixCommandCase` | **SQF Linter: Fix Command Casing in Current File** | Normalizes all built-in SQF commands in the active file to their canonical wiki casing. |
| `sqfLinter.suppressDiagnostic` | **SQF Linter: Suppress Warning / Error...** | Suppress a warning or error on the current line, in the file, or via workspace settings (also available from the editor right-click menu). |
| `sqfLinter.reloadConfigs` | **SQF Linter: Reload Configs & Custom Functions** | Manually re-scans `CfgFunctions`, `PREP` macros, `.hemtt/commands/*.yml`, and workspace globals. |

---

## Suppressing Warnings & Errors

You can suppress individual warnings or errors in three ways:

1. **Right-click menu**: Right-click on any SQF warning/error (or anywhere on its line) and choose **SQF Linter: Suppress Warning / Error...**.
2. **Quick Fix (`Ctrl+.` / lightbulb / hover Quick Fix)**: Choose to suppress the code on the current line, in the file, add an unknown global to `sqfLinter.ignoredGlobals`, or disable the rule in `sqfLinter.disabledRules`.
3. **Inline comment directives**:
   ```sqf
   // sqf-disable-next-line LNT004 -- external mod global
   if (ACRE_IS_SPECTATOR) then {};

   hint str unknownVar; // sqf-disable-line LNT004

   // sqf-disable-file LNT004, LNT008

   // sqf-disable LNT004
   hint str externalA;
   hint str externalB;
   // sqf-enable LNT004
   ```
   Omit the diagnostic code (e.g., `// sqf-disable-next-line`) to suppress all diagnostics on that line or block.

---

## Diagnostic Codes

<details>
<summary><strong>Click to expand the full list of diagnostic codes</strong></summary>

#### Preprocessor (`PP`)
| Code | Severity | Description |
|---|---|---|
| `PP002` | Error | Unmatched `#elif`, `#else`, or `#endif` directive |
| `PP003` | Error | Malformed `#define` directive |
| `PP004` | Error | Malformed `#include` directive |
| `PP005` | Error | Unterminated `#if` / `#ifdef` / `#ifndef` block (missing `#endif`) |

#### Lexer (`LEX`)
| Code | Severity | Description |
|---|---|---|
| `LEX001` | Error | Unterminated block comment `/*` |
| `LEX002` | Error | Unterminated string literal (`"..."` or `'...'`) |
| `LEX003` | Error | Invalid hexadecimal literal (`0x...`) |
| `LEX004` | Error | Unexpected character |

#### Parser & Syntax (`SYN`)
| Code | Severity | Description |
|---|---|---|
| `SYN002` | Error | Unmatched closing delimiter (`)`, `]`, or `}`) |
| `SYN003` | Error | Missing `;` between statements |
| `SYN004` | Error | `private` variable name must start with `_` |
| `SYN005` | Error | Invalid `private _var` declaration without string quotes or assignment |
| `SYN006` | Error | Cannot assign to a reserved SQF command |
| `SYN007` | Error | Expected expression after assignment or operator |
| `SYN008` | Error | Assignment `=` used inside an expression (did you mean `==`?) |
| `SYN009` | Error | Missing right-hand operand for unary/binary command or operator |
| `SYN010` | Error | Empty parentheses `()` are invalid in SQF |
| `SYN011` | Error | Unclosed `(` — expected matching `)` |
| `SYN012` | Error | Unexpected operator (missing left operand) |
| `SYN013` | Error | Binary command missing left-hand operand |
| `SYN014` | Error | Unexpected token |
| `SYN015` | Error | Unclosed `[` — expected matching `]` |
| `SYN016` | Error | Trailing comma in array literal is invalid in SQF |
| `SYN017` | Error | Expected `,` or `]` in array literal |
| `SYN018` | Error | Unclosed `{` — expected matching `}` |

#### Semantic, Scope & Type Linter (`LNT`)
| Code | Default Severity | Description |
|---|---|---|
| `LNT001` | Error | Undefined local variable |
| `LNT002` | Warning *(opt-in)* | Local variable assigned without `private` or `params` |
| `LNT003` | Info *(opt-in)* | Command casing differs from canonical wiki spelling |
| `LNT004` | Warning *(configurable)* | Unknown global identifier or function |
| `LNT005` | Error | `params` variable name must start with `_` |
| `LNT006` | Error | Outer-scope local variable referenced inside an isolated code block |
| `LNT007` | Hint *(opt-in)* | Unused local variable |
| `LNT008` | Warning *(configurable)* | Argument or operand type mismatch |

</details>

---

## Development & Packaging

```bash
# Run the unit and end-to-end LSP test suite
python3 -m unittest discover -s tests -v

# Refresh the offline HEMTT Wiki index and TextMate grammar
python3 scripts/update_wiki.py
python3 scripts/update_syntax_grammar.py

# Build the .vsix package (no npm/vsce required)
python3 scripts/package_vsix.py
```

---

## Attribution & License

- SQF command, function, and event handler metadata is indexed from the [HEMTT Wiki (`dist` branch)](https://github.com/hemtt/wiki/tree/dist).
- Licensed under the **GNU General Public License v3.0 (GPL-3.0)**. See [LICENSE](LICENSE) for full terms.
- Found a bug or want to request a feature? Open an issue on [GitHub](https://github.com/Mallen-git/Arma-3-SQF-Linter/issues).
