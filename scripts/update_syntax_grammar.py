#!/usr/bin/env python3
"""Generate syntaxes/sqf.tmLanguage.json from data/wiki_index.json."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX_PATH = ROOT / "data" / "wiki_index.json"
OUT_PATH = ROOT / "syntaxes" / "sqf.tmLanguage.json"

CONTROL_KEYWORDS = {
    "if", "then", "else", "while", "do", "for", "from", "to", "step",
    "switch", "case", "default", "try", "catch", "throw", "with",
    "waituntil", "exitwith", "foreach", "exit", "break", "breakout",
    "breakto", "breakwith", "continue", "continuewith", "call", "spawn",
    "execvm", "remoteexec", "remoteexeccall", "scopeName",
}
CONTROL_KEYWORDS_LOWER = {k.lower() for k in CONTROL_KEYWORDS}

STORAGE_KEYWORDS_LOWER = {"private", "params", "param"}

LANGUAGE_CONSTANTS_LOWER = {
    "true", "false", "nil", "objnull", "grpnull", "locationnull", "tasknull",
    "controlnull", "displaynull", "scriptnull", "confignull", "teammembernull",
    "netobjnull", "west", "blufor", "east", "opfor", "independent", "resistance",
    "civilian", "sidelogic", "sideempty", "sideunknown", "sidefriendly",
    "sideenemy", "sideambientlife", "pi", "endl", "linebreak", "missionnamespace",
    "uinamespace", "profilenamespace", "parsingnamespace", "localnamespace",
    "configfile", "missionconfigfile", "campaignconfigfile", "player", "this",
    "thislist", "thistrigger", "thisfsm",
}

LOGICAL_OPS_LOWER = {"and", "or", "not", "in", "isequalto", "isequaltype", "isnIl".lower(), "isnull", "iskindof"}


def _chunk_regex_patterns(words: list[str], scope_name: str, chunk_size: int = 250) -> list[dict[str, str]]:
    """Build case-insensitive word-boundary TextMate patterns in safe chunk sizes."""
    sorted_words = sorted(set(words), key=lambda w: (-len(w), w.lower()))
    patterns: list[dict[str, str]] = []
    for i in range(0, len(sorted_words), chunk_size):
        chunk = sorted_words[i : i + chunk_size]
        escaped = "|".join(re.escape(w) for w in chunk)
        patterns.append({
            "name": scope_name,
            "match": f"(?i)\\b(?:{escaped})\\b",
        })
    return patterns


def generate_grammar() -> dict:
    raw = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    commands = raw.get("commands") or {}

    cmd_words: list[str] = []
    for low, entry in commands.items():
        name = entry["name"]
        if " " in name:
            name = name.replace(" ", "_")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            continue
        nl = name.lower()
        if nl in CONTROL_KEYWORDS_LOWER or nl in STORAGE_KEYWORDS_LOWER or nl in LANGUAGE_CONSTANTS_LOWER or nl in LOGICAL_OPS_LOWER:
            continue
        cmd_words.append(name)

    command_patterns = _chunk_regex_patterns(cmd_words, "support.function.command.sqf", chunk_size=220)

    grammar = {
        "$schema": "https://raw.githubusercontent.com/martinring/tmlanguage/master/tmlanguage.json",
        "name": "SQF",
        "scopeName": "source.sqf",
        "patterns": [
            {"include": "#comments"},
            {"include": "#preprocessor"},
            {"include": "#strings"},
            {"include": "#numbers"},
            {"include": "#functions"},
            {"include": "#keywords"},
            {"include": "#commands"},
            {"include": "#variables"},
            {"include": "#operators"},
        ],
        "repository": {
            "comments": {
                "patterns": [
                    {
                        "name": "comment.line.double-slash.sqf",
                        "match": "//.*$",
                    },
                    {
                        "name": "comment.block.sqf",
                        "begin": "/\\*",
                        "end": "\\*/",
                    },
                ]
            },
            "preprocessor": {
                "patterns": [
                    {
                        "name": "meta.preprocessor.sqf",
                        "begin": "^\\s*#\\s*(include|define|undef|ifdef|ifndef|if|elif|else|endif)\\b",
                        "beginCaptures": {
                            "0": {"name": "keyword.control.directive.sqf"}
                        },
                        "end": "(?<!\\\\)$",
                        "patterns": [
                            {"include": "#strings"},
                            {"include": "#comments"},
                            {
                                "name": "entity.name.function.preprocessor.sqf",
                                "match": "\\b[A-Za-z_][A-Za-z0-9_]*\\b",
                            },
                        ],
                    }
                ]
            },
            "strings": {
                "patterns": [
                    {
                        "name": "string.quoted.double.sqf",
                        "begin": "\"",
                        "end": "\"(?!\")",
                        "patterns": [
                            {"name": "constant.character.escape.sqf", "match": "\"\""}
                        ],
                    },
                    {
                        "name": "string.quoted.single.sqf",
                        "begin": "'",
                        "end": "'(?!')",
                        "patterns": [
                            {"name": "constant.character.escape.sqf", "match": "''"}
                        ],
                    },
                ]
            },
            "numbers": {
                "patterns": [
                    {
                        "name": "constant.numeric.hex.sqf",
                        "match": "\\b0[xX][0-9a-fA-F]+\\b|\\$[0-9a-fA-F]+\\b",
                    },
                    {
                        "name": "constant.numeric.float.sqf",
                        "match": "\\b\\d+(?:\\.\\d+)?(?:[eE][+-]?\\d+)?\\b",
                    },
                ]
            },
            "functions": {
                "patterns": [
                    {
                        "name": "entity.name.function.sqf",
                        "match": "\\b[A-Za-z][A-Za-z0-9_]*_fnc_[A-Za-z0-9_]+\\b",
                    }
                ]
            },
            "keywords": {
                "patterns": [
                    {
                        "name": "keyword.control.sqf",
                        "match": "(?i)\\b(?:if|then|else|while|do|for|from|to|step|switch|case|default|try|catch|throw|with|waitUntil|exitWith|forEach|exit|break|breakOut|breakTo|breakWith|continue|continueWith|call|spawn|execVM|remoteExec|remoteExecCall|scopeName)\\b",
                    },
                    {
                        "name": "storage.modifier.sqf",
                        "match": "(?i)\\b(?:private|params|param)\\b",
                    },
                    {
                        "name": "constant.language.sqf",
                        "match": "(?i)\\b(?:true|false|nil|objNull|grpNull|locationNull|taskNull|controlNull|displayNull|scriptNull|configNull|teamMemberNull|netObjNull|west|blufor|east|opfor|independent|resistance|civilian|sideLogic|sideEmpty|sideUnknown|sideFriendly|sideEnemy|sideAmbientLife|pi|endl|lineBreak|missionNamespace|uiNamespace|profileNamespace|parsingNamespace|localNamespace|configFile|missionConfigFile|campaignConfigFile|player|this|thisList|thisTrigger|thisFSM)\\b",
                    },
                    {
                        "name": "keyword.operator.logical.sqf",
                        "match": "(?i)\\b(?:and|or|not|in|isEqualTo|isEqualType|isNil|isNull|isKindOf)\\b",
                    },
                ]
            },
            "commands": {
                "patterns": command_patterns,
            },
            "variables": {
                "patterns": [
                    {
                        "name": "variable.language.magic.sqf",
                        "match": "(?i)\\b(?:_this|_x|_y|_forEachIndex|_exception|_thisEvent|_thisEventHandler|_thisArgs|_thisScript|_thisFSM|_fnc_scriptName|_fnc_scriptNameParent|_fnc_scriptMap)\\b",
                    },
                    {
                        "name": "variable.other.local.sqf",
                        "match": "\\b_[A-Za-z0-9_]+\\b",
                    },
                ]
            },
            "operators": {
                "patterns": [
                    {
                        "name": "keyword.operator.sqf",
                        "match": "==|!=|<=|>=|&&|\\|\\||>>|[+\\-*/%^<>!=:#]",
                    }
                ]
            },
        },
    }
    return grammar


def main() -> int:
    grammar = generate_grammar()
    OUT_PATH.write_text(json.dumps(grammar, indent=2) + "\n", encoding="utf-8")
    cmd_chunks = len(grammar["repository"]["commands"]["patterns"])
    print(f"Generated {OUT_PATH} with {cmd_chunks} command pattern chunks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
