"""Workspace config & custom function discovery for Arma 3 (CfgFunctions, PREP, .hemtt, globals)."""

from __future__ import annotations

import bisect
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .preprocessor import IncludeResolver

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

_TYPE_ANY: frozenset[str] = frozenset({"Anything"})


def _safe_file_uri(p: Path) -> str:
    try:
        return p.resolve().as_uri()
    except (OSError, ValueError):
        return p.as_uri()


@dataclass
class GlobalVarDef:
    name: str
    file_path: Path | None
    line: int  # 0-based
    col: int   # 0-based
    end_line: int
    end_col: int
    kind: str = "assign"  # "assign" | "setVariable" | "publicVariable" | "CBA_fnc_addSetting"
    inferred_type: frozenset[str] = _TYPE_ANY
    namespace: str = ""
    is_nil: bool = False


def compute_global_type(defs: list[GlobalVarDef]) -> frozenset[str]:
    """Compute the inferred union type across global variable definitions."""
    value_defs = [d for d in defs if d.kind != "publicVariable"]
    if not value_defs:
        return _TYPE_ANY

    mission_defs = [
        d
        for d in value_defs
        if d.kind != "setVariable" or not d.namespace or d.namespace.lower() == "missionnamespace"
    ]
    relevant = mission_defs if mission_defs else value_defs

    non_nil = [d for d in relevant if not d.is_nil]
    if non_nil:
        relevant = non_nil

    merged: set[str] = set()
    for d in relevant:
        if not d.inferred_type or "Anything" in d.inferred_type:
            return _TYPE_ANY
        merged.update(d.inferred_type)
    return frozenset(merged) if merged else _TYPE_ANY


@dataclass
class CustomFunction:
    name: str
    file_path: Path | None
    line: int = 0  # 0-based line in config or sqf
    config_path: Path | None = None
    description: str = ""
    arguments: str = ""
    returns: str = ""
    author: str = ""
    pre_init: bool = False
    post_init: bool = False
    source_kind: str = "CfgFunctions"  # "CfgFunctions" | "PREP" | "SQF"
    config_description: str = ""
    candidate_paths: tuple[Path, ...] = ()

    def format_hover_markdown(self) -> str:
        lines: list[str] = [f"### `{self.name}` — *Custom Function ({self.source_kind})*"]
        if self.description:
            lines.append(self.description)
        if self.arguments:
            lines.append(f"**Arguments:**\n{self.arguments}")
        if self.returns:
            lines.append(f"**Returns:** {self.returns}")
        flags: list[str] = []
        if self.pre_init:
            flags.append("`preInit`")
        if self.post_init:
            flags.append("`postInit`")
        if self.author:
            flags.append(f"Author: {self.author}")
        if flags:
            lines.append(" · ".join(flags))
        if self.file_path:
            uri = _safe_file_uri(self.file_path)
            if self.line > 0:
                lines.append(f"Defined in [{self.file_path.name}:{self.line + 1}]({uri}#L{self.line + 1})")
            else:
                lines.append(f"Defined in [{self.file_path.name}]({uri})")
        elif self.config_path:
            uri = _safe_file_uri(self.config_path)
            lines.append(f"Declared in [{self.config_path.name}]({uri})")
        return "\n\n".join(lines)


@dataclass
class CustomCommand:
    name: str
    description: str = ""
    syntax: list[str] = field(default_factory=list)

    def format_hover_markdown(self) -> str:
        lines = [f"### `{self.name}` — *Custom Command (.hemtt)*"]
        if self.syntax:
            lines.append("```sqf\n" + "\n".join(self.syntax) + "\n```")
        if self.description:
            lines.append(self.description)
        return "\n\n".join(lines)


_RE_INCLUDE = re.compile(r'^\s*#\s*include\s+(?:"([^"]+)"|<([^>]+)>)', re.MULTILINE)
_RE_DEFINE_VAL = re.compile(r"^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*$", re.MULTILINE)
_RE_PREP = re.compile(r"\bPREP(?:MAIN)?\s*\(\s*([A-Za-z0-9_]+)\s*\)")
_RE_PREP_SUB = re.compile(r"\bPREP_SUB\s*\(\s*([A-Za-z0-9_]+)\s*,\s*([A-Za-z0-9_]+)\s*\)")
_RE_SQF_FUNC_ASSIGN = re.compile(
    r"(?:^|[;{}])[ \t]*([A-Za-z][A-Za-z0-9_]*_fnc_[A-Za-z0-9_]+)[ \t]*=[ \t]*(?:compileFinal\b|compileScript\b|compile\b|[{])",
    re.MULTILINE | re.IGNORECASE,
)
_RE_SQF_GLOBAL_ASSIGN = re.compile(
    r"(?:^|[;{}])[ \t]*([A-Za-z][A-Za-z0-9_]*)[ \t]*=(?!=)",
    re.MULTILINE,
)
_RE_SQF_PUBLIC_VAR = re.compile(
    r"""\b(missionNamespace|uiNamespace|profileNamespace|localNamespace)\s+setVariable\s*\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']""",
    re.IGNORECASE,
)
_RE_PUBLIC_VAR_CMD = re.compile(
    r"""\bpublicVariable\s+["']([A-Za-z_][A-Za-z0-9_]*)["']""",
    re.IGNORECASE,
)
_RE_CBA_SETTING_CALL = re.compile(
    r"\]\s*call\s+(?:CBA_fnc_addSetting|CBA_settings_fnc_init)\b",
    re.IGNORECASE,
)
_RE_NUMBER_LIT = re.compile(r"^[+-]?(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)$")

_SIMPLE_IDENT_TYPES: dict[str, frozenset[str]] = {
    "true": frozenset({"Boolean"}),
    "false": frozenset({"Boolean"}),
    "objnull": frozenset({"Object"}),
    "player": frozenset({"Object"}),
    "grpnull": frozenset({"Group"}),
    "createhashmap": frozenset({"HashMap"}),
    "locationnull": frozenset({"Location"}),
    "tasknull": frozenset({"Task"}),
    "controlnull": frozenset({"Control"}),
    "displaynull": frozenset({"Display"}),
    "scriptnull": frozenset({"ScriptHandle"}),
    "confignull": frozenset({"Config"}),
    "configfile": frozenset({"Config"}),
    "missionconfigfile": frozenset({"Config"}),
    "campaignconfigfile": frozenset({"Config"}),
    "west": frozenset({"Side"}),
    "blufor": frozenset({"Side"}),
    "east": frozenset({"Side"}),
    "opfor": frozenset({"Side"}),
    "independent": frozenset({"Side"}),
    "resistance": frozenset({"Side"}),
    "civilian": frozenset({"Side"}),
    "sidelogic": frozenset({"Side"}),
    "sideempty": frozenset({"Side"}),
    "sideunknown": frozenset({"Side"}),
    "sidefriendly": frozenset({"Side"}),
    "sideenemy": frozenset({"Side"}),
    "sideambientlife": frozenset({"Side"}),
    "missionnamespace": frozenset({"Namespace"}),
    "uinamespace": frozenset({"Namespace"}),
    "profilenamespace": frozenset({"Namespace"}),
    "parsingnamespace": frozenset({"Namespace"}),
    "localnamespace": frozenset({"Namespace"}),
    "pi": frozenset({"Number"}),
    "endl": frozenset({"String"}),
    "linebreak": frozenset({"Text"}),
}

_CBA_SETTING_TYPES: dict[str, frozenset[str]] = {
    "checkbox": frozenset({"Boolean"}),
    "slider": frozenset({"Number"}),
    "time": frozenset({"Number"}),
    "editbox": frozenset({"String"}),
    "color": frozenset({"Array"}),
}


def _strip_comments(text: str, single_quotes: bool = False) -> str:
    # Remove /* ... */ and // ... while preserving strings and newlines
    out: list[str] = []
    i = 0
    n = len(text)
    in_dq = False
    in_sq = False
    while i < n:
        c = text[i]
        if in_dq:
            out.append(c)
            if c == '"':
                if i + 1 < n and text[i + 1] == '"':
                    out.append(text[i + 1])
                    i += 2
                    continue
                in_dq = False
            i += 1
        elif in_sq:
            out.append(c)
            if c == "'":
                if i + 1 < n and text[i + 1] == "'":
                    out.append(text[i + 1])
                    i += 2
                    continue
                in_sq = False
            i += 1
        else:
            if c == '"':
                in_dq = True
                out.append(c)
                i += 1
            elif single_quotes and c == "'":
                in_sq = True
                out.append(c)
                i += 1
            elif text[i : i + 2] == "//":
                while i < n and text[i] != "\n":
                    i += 1
            elif text[i : i + 2] == "/*":
                end = text.find("*/", i + 2)
                if end == -1:
                    break
                # preserve line breaks for accurate line numbers
                out.append("\n" * text[i : end + 2].count("\n"))
                i = end + 2
            else:
                out.append(c)
                i += 1
    return "".join(out)


def _blank_comments(text: str, single_quotes: bool = True) -> str:
    """Replace // and /* ... */ comment characters with spaces, preserving exact line/col offsets."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_dq = False
    in_sq = False
    while i < n:
        c = text[i]
        if in_dq:
            out.append(c)
            if c == '"':
                if i + 1 < n and text[i + 1] == '"':
                    out.append(text[i + 1])
                    i += 2
                    continue
                in_dq = False
            i += 1
        elif in_sq:
            out.append(c)
            if c == "'":
                if i + 1 < n and text[i + 1] == "'":
                    out.append(text[i + 1])
                    i += 2
                    continue
                in_sq = False
            i += 1
        else:
            if c == '"':
                in_dq = True
                out.append(c)
                i += 1
            elif single_quotes and c == "'":
                in_sq = True
                out.append(c)
                i += 1
            elif text[i : i + 2] == "//":
                while i < n and text[i] != "\n":
                    out.append(" ")
                    i += 1
            elif text[i : i + 2] == "/*":
                end = text.find("*/", i + 2)
                stop = n if end == -1 else end + 2
                for k in range(i, stop):
                    out.append("\n" if text[k] == "\n" else " ")
                i = stop
            else:
                out.append(c)
                i += 1
    return "".join(out)


def _mask_strings(text: str, single_quotes: bool = True) -> str:
    """Replace contents inside string literals with spaces, preserving quotes and exact offsets."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_dq = False
    in_sq = False
    while i < n:
        c = text[i]
        if in_dq:
            if c == '"':
                if i + 1 < n and text[i + 1] == '"':
                    out.append("  ")
                    i += 2
                    continue
                in_dq = False
                out.append(c)
            else:
                out.append("\n" if c == "\n" else " ")
            i += 1
        elif in_sq:
            if c == "'":
                if i + 1 < n and text[i + 1] == "'":
                    out.append("  ")
                    i += 2
                    continue
                in_sq = False
                out.append(c)
            else:
                out.append("\n" if c == "\n" else " ")
            i += 1
        else:
            if c == '"':
                in_dq = True
                out.append(c)
            elif single_quotes and c == "'":
                in_sq = True
                out.append(c)
            else:
                out.append(c)
            i += 1
    return "".join(out)


def _build_line_starts(text: str) -> list[int]:
    starts = [0]
    idx = 0
    while True:
        nl = text.find("\n", idx)
        if nl == -1:
            break
        starts.append(nl + 1)
        idx = nl + 1
    return starts


def _offset_to_line_col(line_starts: list[int], offset: int) -> tuple[int, int]:
    line = bisect.bisect_right(line_starts, offset) - 1
    return line, offset - line_starts[line]


def _extract_rhs_expr(blanked: str, start_idx: int, stop_on_comma: bool = False) -> str:
    """Extract the RHS expression following '=' or ',' up to the statement/element terminator."""
    n = len(blanked)
    i = start_idx
    while i < n and blanked[i] in " \t\r\n":
        i += 1
    expr_start = i
    depth_paren = 0
    depth_brack = 0
    depth_brace = 0
    in_dq = False
    in_sq = False
    while i < n:
        c = blanked[i]
        if in_dq:
            if c == '"':
                if i + 1 < n and blanked[i + 1] == '"':
                    i += 2
                    continue
                in_dq = False
        elif in_sq:
            if c == "'":
                if i + 1 < n and blanked[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
        else:
            if c == '"':
                in_dq = True
            elif c == "'":
                in_sq = True
            elif c == "(":
                depth_paren += 1
            elif c == ")":
                if depth_paren == 0:
                    break
                depth_paren -= 1
            elif c == "[":
                depth_brack += 1
            elif c == "]":
                if depth_brack == 0:
                    break
                depth_brack -= 1
            elif c == "{":
                depth_brace += 1
            elif c == "}":
                if depth_brace == 0:
                    break
                depth_brace -= 1
            elif depth_paren == 0 and depth_brack == 0 and depth_brace == 0:
                if c == ";":
                    break
                if stop_on_comma and c == ",":
                    break
        i += 1
    return blanked[expr_start:i].strip()


def _is_single_quoted_literal(expr: str) -> bool:
    if len(expr) < 2 or expr[0] not in ('"', "'") or expr[-1] != expr[0]:
        return False
    q = expr[0]
    i = 1
    n = len(expr)
    while i < n - 1:
        if expr[i] == q:
            if i + 1 < n - 1 and expr[i + 1] == q:
                i += 2
                continue
            return False
        i += 1
    return True


def _is_balanced_wrapper(expr: str, open_ch: str, close_ch: str) -> bool:
    if len(expr) < 2 or expr[0] != open_ch or expr[-1] != close_ch:
        return False
    depth = 0
    in_dq = False
    in_sq = False
    n = len(expr)
    i = 0
    while i < n:
        c = expr[i]
        if in_dq:
            if c == '"':
                if i + 1 < n and expr[i + 1] == '"':
                    i += 2
                    continue
                in_dq = False
        elif in_sq:
            if c == "'":
                if i + 1 < n and expr[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
        else:
            if c == '"':
                in_dq = True
            elif c == "'":
                in_sq = True
            elif c == open_ch:
                depth += 1
            elif c == close_ch:
                depth -= 1
                if depth == 0 and i < n - 1:
                    return False
        i += 1
    return depth == 0


def _is_nil_expr(rhs_text: str) -> bool:
    expr = rhs_text.strip()
    while _is_balanced_wrapper(expr, "(", ")"):
        expr = expr[1:-1].strip()
    return expr.lower() == "nil"


def _infer_rhs_type(rhs_text: str) -> frozenset[str]:
    expr = rhs_text.strip()
    if not expr:
        return _TYPE_ANY
    # Unwrap outer parentheses if they wrap the whole expression
    while _is_balanced_wrapper(expr, "(", ")"):
        expr = expr[1:-1].strip()
        if not expr:
            return _TYPE_ANY
    if _is_single_quoted_literal(expr):
        return frozenset({"String"})
    if _RE_NUMBER_LIT.match(expr):
        return frozenset({"Number"})
    if _is_balanced_wrapper(expr, "[", "]"):
        return frozenset({"Array"})
    if _is_balanced_wrapper(expr, "{", "}"):
        return frozenset({"Code"})
    low = expr.lower()
    if low in _SIMPLE_IDENT_TYPES:
        return _SIMPLE_IDENT_TYPES[low]
    first_word = re.match(r"([a-z_][a-z0-9_]*)\b", low)
    if first_word:
        fw = first_word.group(1)
        if fw == "createhashmapobject":
            return frozenset({"HashMap"})
        if fw in {"compile", "compilefinal", "compilescript"}:
            return frozenset({"Code"})
    return _TYPE_ANY


def _parse_doc_comment_block(block: str) -> tuple[str, str, str, str]:
    """Parse (description, arguments, returns, author) from a comment body."""
    if not block:
        return "", "", "", ""

    cleaned_lines: list[str] = []
    for line in block.splitlines():
        s = line.strip()
        if s.startswith("*"):
            s = s[1:].strip()
        cleaned_lines.append(s)

    sections: dict[str, list[str]] = {"desc": [], "args": [], "ret": [], "author": []}
    current: str | None = None
    for line in cleaned_lines:
        low = line.lower()
        if low.startswith("author:"):
            current = "author"
            val = line.split(":", 1)[1].strip()
            if val:
                sections["author"].append(val)
        elif low.startswith("description:"):
            current = "desc"
            val = line.split(":", 1)[1].strip()
            if val:
                sections["desc"].append(val)
        elif low.startswith(("arguments:", "parameter(s):", "parameters:", "params:")):
            current = "args"
            val = line.split(":", 1)[1].strip()
            if val:
                sections["args"].append(val)
        elif low.startswith(("return value:", "returns:", "return:")):
            current = "ret"
            val = line.split(":", 1)[1].strip()
            if val:
                sections["ret"].append(val)
        elif low.startswith(("example:", "examples:", "public:")):
            current = None
        elif current is not None and line:
            sections[current].append(line)

    return (
        " ".join(sections["desc"]).strip(),
        "\n".join(f"- {a.lstrip('-* ').strip()}" for a in sections["args"] if a.strip() and a.strip().lower() != "none"),
        " ".join(sections["ret"]).strip(),
        ", ".join(sections["author"]).strip(),
    )


def _extract_sqf_doc_header(sqf_path: Path, text: str | None = None) -> tuple[str, str, str, str]:
    """Extract (description, arguments, returns, author) from leading SQF comment header."""
    if text is not None:
        content = text[:4096]
    else:
        try:
            content = sqf_path.read_text(encoding="utf-8", errors="replace")[:4096]
        except OSError:
            return "", "", "", ""

    # Skip leading whitespace and preprocessor directives (e.g. #include "script_component.hpp")
    pos = 0
    n = len(content)
    while pos < n:
        while pos < n and content[pos] in " \t\r\n":
            pos += 1
        if pos < n and content[pos] == "#":
            while pos < n:
                nl = content.find("\n", pos)
                if nl == -1:
                    pos = n
                    break
                line_txt = content[pos:nl].rstrip("\r")
                pos = nl + 1
                if not line_txt.rstrip().endswith("\\"):
                    break
            continue
        break

    stripped = content[pos:]
    block = ""
    if stripped.startswith("/*"):
        end = stripped.find("*/", 2)
        if end != -1:
            block = stripped[2:end]
    elif stripped.startswith("//"):
        lines = []
        for line in stripped.splitlines():
            s = line.lstrip()
            if s.startswith("//"):
                lines.append(s[2:].lstrip(" /*\t"))
            else:
                break
        block = "\n".join(lines)

    return _parse_doc_comment_block(block)


def _extract_preceding_doc_header(text: str, pos: int) -> tuple[str, str, str, str]:
    """Extract doc comment immediately preceding offset `pos` in `text`."""
    line_start = text.rfind("\n", 0, pos)
    before = text[: 0 if line_start == -1 else line_start].rstrip()
    if not before:
        return "", "", "", ""

    if before.endswith("*/"):
        start = before.rfind("/*")
        if start != -1:
            # Ensure the `/*` isn't preceded by code on the same line
            blk_line_start = before.rfind("\n", 0, start)
            prefix = before[0 if blk_line_start == -1 else blk_line_start + 1 : start]
            if not prefix.strip():
                return _parse_doc_comment_block(before[start + 2 : -2])
        return "", "", "", ""

    lines = before.splitlines()
    comment_lines: list[str] = []
    for raw in reversed(lines):
        s = raw.lstrip()
        if s.startswith("//"):
            comment_lines.append(s[2:].lstrip(" /*\t"))
        else:
            break
    if comment_lines:
        comment_lines.reverse()
        return _parse_doc_comment_block("\n".join(comment_lines))
    return "", "", "", ""


class ConfigRegistry:
    """Discovers and indexes custom functions, commands, and workspace globals."""

    def __init__(self, workspace_roots: list[Path] | None = None) -> None:
        self.workspace_roots: list[Path] = [Path(r) for r in (workspace_roots or [])]
        self.functions: dict[str, CustomFunction] = {}
        self.custom_commands: dict[str, CustomCommand] = {}
        self.workspace_globals: set[str] = set()
        self.global_vars: dict[str, list[GlobalVarDef]] = {}
        self._cfg_functions: dict[str, CustomFunction] = {}
        self._sqf_file_functions: dict[Path, dict[str, CustomFunction]] = {}
        self._sqf_file_globals: dict[Path, set[str]] = {}
        self._sqf_file_global_defs: dict[Path, dict[str, list[GlobalVarDef]]] = {}
        self._sqf_file_analyzed_globals: dict[Path, dict[str, list[GlobalVarDef]]] = {}
        self._sqf_file_sync_call_sites: dict[Path, dict[str, list[dict[str, frozenset[str]]]]] = {}
        self._sync_call_locals: dict[str, dict[str, frozenset[str]]] = {}
        self._file_to_func_names: dict[Path, list[str]] = {}
        self._include_resolver = IncludeResolver(self.workspace_roots)
        self.reload()

    def set_workspace_roots(self, roots: list[Path]) -> None:
        self.workspace_roots = [Path(r) for r in roots]
        self.reload()

    def reload(self) -> None:
        self.functions.clear()
        self.custom_commands.clear()
        self.workspace_globals.clear()
        self.global_vars.clear()
        self._cfg_functions.clear()
        self._sqf_file_functions.clear()
        self._sqf_file_globals.clear()
        self._sqf_file_global_defs.clear()
        self._sqf_file_analyzed_globals.clear()
        self._sqf_file_sync_call_sites.clear()
        self._sync_call_locals.clear()
        self._file_to_func_names.clear()
        self._include_resolver = IncludeResolver(self.workspace_roots)

        for root in self.workspace_roots:
            if not root.is_dir():
                continue
            self._scan_hemtt_commands(root)
            self._scan_config_files(root)
            self._scan_cba_prep(root)
            self._scan_sqf_files(root)
        self._rebuild_sqf_aggregates()

    def _rebuild_sqf_aggregates(self) -> None:
        merged_funcs: dict[str, CustomFunction] = {}
        for fdict in self._sqf_file_functions.values():
            for k, fn in fdict.items():
                if k not in self._cfg_functions:
                    merged_funcs[k] = fn
        merged_funcs.update(self._cfg_functions)
        self.functions = merged_funcs

        merged_globals: set[str] = set()
        merged_global_defs: dict[str, list[GlobalVarDef]] = {}
        for gset in self._sqf_file_globals.values():
            merged_globals.update(gset)
        all_keys = set(self._sqf_file_global_defs) | set(self._sqf_file_analyzed_globals)
        for fkey in all_keys:
            regex_map = self._sqf_file_global_defs.get(fkey) or {}
            ast_map = self._sqf_file_analyzed_globals.get(fkey) or {}
            for low in set(regex_map) | set(ast_map):
                defs = ast_map.get(low) or regex_map.get(low) or []
                if defs:
                    merged_globals.add(low)
                    merged_global_defs.setdefault(low, []).extend(defs)
        self.workspace_globals = merged_globals
        self.global_vars = merged_global_defs

        file_to_funcs: dict[Path, list[str]] = {}
        for fn_low, fn in self.functions.items():
            if fn.file_path is not None:
                file_to_funcs.setdefault(self._file_key(fn.file_path), []).append(fn_low)
        self._file_to_func_names = file_to_funcs
        self._rebuild_sync_call_locals()

    def _rebuild_sync_call_locals(self) -> None:
        by_target: dict[str, list[dict[str, frozenset[str]]]] = {}
        for file_map in self._sqf_file_sync_call_sites.values():
            for target_low, site_list in file_map.items():
                by_target.setdefault(target_low, []).extend(site_list)

        agg: dict[str, dict[str, frozenset[str]]] = {}
        for target_low, sites in by_target.items():
            if not sites:
                continue
            common_vars = set(sites[0].keys())
            for s in sites[1:]:
                common_vars &= set(s.keys())
            if not common_vars:
                continue
            merged_types: dict[str, frozenset[str]] = {}
            for vlow in common_vars:
                tset: set[str] = set()
                any_t = False
                for s in sites:
                    vt = s.get(vlow, _TYPE_ANY)
                    if not vt or "Anything" in vt:
                        any_t = True
                        break
                    tset.update(vt)
                merged_types[vlow] = _TYPE_ANY if any_t or not tset else frozenset(tset)
            agg[target_low] = merged_types
        self._sync_call_locals = agg

    @staticmethod
    def _file_key(fpath: Path) -> Path:
        try:
            return fpath.resolve()
        except OSError:
            return fpath

    def get_function(self, name: str) -> CustomFunction | None:
        return self.functions.get(name.lower())

    def get_custom_command(self, name: str) -> CustomCommand | None:
        return self.custom_commands.get(name.lower())

    def is_workspace_global(self, name: str) -> bool:
        return name.lower() in self.workspace_globals

    def get_global_defs(self, name: str) -> list[GlobalVarDef]:
        return list(self.global_vars.get(name.lower(), ()))

    def get_global_type(self, name: str, exclude_file: Path | None = None) -> frozenset[str]:
        defs = self.global_vars.get(name.lower())
        if not defs:
            return _TYPE_ANY
        if exclude_file is not None:
            ex_key = self._file_key(exclude_file)
            defs = [d for d in defs if d.file_path is None or self._file_key(d.file_path) != ex_key]
        return compute_global_type(defs)

    def global_type_signature(self) -> frozenset[tuple[str, frozenset[str]]]:
        return frozenset((k, compute_global_type(v)) for k, v in self.global_vars.items())

    def sync_call_locals_signature(self) -> frozenset[tuple[str, frozenset[tuple[str, frozenset[str]]]]]:
        return frozenset(
            (target, frozenset(vmap.items())) for target, vmap in self._sync_call_locals.items()
        )

    def get_sync_call_locals(self, target_name: str) -> dict[str, frozenset[str]]:
        return dict(self._sync_call_locals.get(target_name.lower(), ()))

    def get_caller_locals_for_file(self, fpath: Path | None) -> dict[str, frozenset[str]]:
        if fpath is None:
            return {}
        fn_names = self._file_to_func_names.get(self._file_key(fpath))
        if not fn_names:
            return {}
        sites = [self._sync_call_locals[fn] for fn in fn_names if fn in self._sync_call_locals]
        if not sites:
            return {}
        common = set(sites[0].keys())
        for s in sites[1:]:
            common &= set(s.keys())
        out: dict[str, frozenset[str]] = {}
        for vlow in common:
            tset: set[str] = set()
            any_t = False
            for s in sites:
                vt = s.get(vlow, _TYPE_ANY)
                if not vt or "Anything" in vt:
                    any_t = True
                    break
                tset.update(vt)
            out[vlow] = _TYPE_ANY if any_t or not tset else frozenset(tset)
        return out

    def update_sync_call_sites(
        self, fpath: Path, sync_call_sites: dict[str, list[dict[str, frozenset[str]]]]
    ) -> bool:
        """Store synchronous call-site caller locals for a file; return True if aggregate changed."""
        key = self._file_key(fpath)
        prev_sig = self.sync_call_locals_signature()
        if sync_call_sites:
            self._sqf_file_sync_call_sites[key] = sync_call_sites
        else:
            self._sqf_file_sync_call_sites.pop(key, None)
        self._rebuild_sync_call_locals()
        return self.sync_call_locals_signature() != prev_sig

    def update_analyzed_globals(self, fpath: Path, global_defs: dict[str, list[GlobalVarDef]]) -> bool:
        """Store AST-inferred global definitions for a file and return True if aggregate types/names changed."""
        key = self._file_key(fpath)
        prev_sig = self.global_type_signature()
        prev_names = frozenset(self.workspace_globals)
        if global_defs:
            self._sqf_file_analyzed_globals[key] = global_defs
        else:
            self._sqf_file_analyzed_globals.pop(key, None)
        self._rebuild_sqf_aggregates()
        return self.global_type_signature() != prev_sig or frozenset(self.workspace_globals) != prev_names

    # --- .hemtt/commands/*.yml ---

    def _scan_hemtt_commands(self, root: Path) -> None:
        if yaml is None:
            return
        cmd_dir = root / ".hemtt" / "commands"
        if not cmd_dir.is_dir():
            return
        for yml in cmd_dir.glob("*.yml"):
            try:
                data = yaml.safe_load(yml.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(data, dict) or not data.get("name"):
                continue
            name = str(data["name"])
            desc = str(data.get("description") or "")
            raw_syn = data.get("syntax") or []
            syntax = [re.sub(r"</?sqf[^>]*>", "", str(s)).strip() for s in raw_syn]
            self.custom_commands[name.lower()] = CustomCommand(
                name=name, description=desc, syntax=syntax
            )

    # --- CfgFunctions in description.ext / config.cpp / .hpp ---

    def _scan_config_files(self, root: Path) -> None:
        entry_names = ("description.ext", "config.cpp")
        found_entries: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", ".hemttout"}]
            for fname in filenames:
                if fname.lower() in entry_names:
                    found_entries.append(Path(dirpath) / fname)

        # Fallback: also scan standalone CfgFunctions*.hpp if no entry file existed
        if not found_entries:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", ".hemttout"}]
                for fname in filenames:
                    if fname.lower().endswith((".hpp", ".ext")) and "cfgfunctions" in fname.lower():
                        found_entries.append(Path(dirpath) / fname)

        for entry in found_entries:
            expanded = self._expand_config_includes(entry, root, visited=set())
            self._parse_cfg_functions(expanded, entry.parent, entry)

    def _expand_config_includes(self, file_path: Path, root: Path, visited: set[Path]) -> str:
        try:
            resolved = file_path.resolve()
        except OSError:
            return ""
        if resolved in visited or len(visited) > 128 or not resolved.is_file():
            return ""
        visited.add(resolved)

        try:
            text = _strip_comments(resolved.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return ""

        def _repl(m: re.Match[str]) -> str:
            raw_inc = m.group(1) or m.group(2)
            cand = self._include_resolver.resolve(raw_inc, resolved)
            if cand is not None and cand.is_file():
                return self._expand_config_includes(cand, root, visited)
            rel = raw_inc.replace("\\", "/").lstrip("/")
            for base in (resolved.parent, root):
                fallback = base / rel
                if fallback.is_file():
                    return self._expand_config_includes(fallback, root, visited)
            return ""

        return _RE_INCLUDE.sub(_repl, text)

    def _parse_cfg_functions(self, text: str, base_dir: Path, config_path: Path) -> None:
        clean = _strip_comments(text)
        # Find `class CfgFunctions` blocks
        for m in re.finditer(r"\bclass\s+CfgFunctions\b\s*\{", clean, re.IGNORECASE):
            body, _ = self._extract_brace_body(clean, m.end() - 1)
            if body is None:
                continue
            self._parse_cfg_functions_body(body, base_dir, config_path)

    def _parse_cfg_functions_body(self, body: str, base_dir: Path, config_path: Path) -> None:
        for tag_cls_name, tag_body in self._iter_classes(body):
            direct_tag = self._direct_class_body(tag_body)
            tag_prop = self._get_str_prop(direct_tag, "tag") or tag_cls_name
            tag_file = self._get_str_prop(direct_tag, "file")

            for cat_cls_name, cat_body in self._iter_classes(tag_body):
                direct_cat = self._direct_class_body(cat_body)
                cat_file = self._get_str_prop(direct_cat, "file")

                for fn_cls_name, fn_body in self._iter_classes(cat_body):
                    direct_fn = self._direct_class_body(fn_body)
                    fn_name = f"{tag_prop}_fnc_{fn_cls_name}"
                    fn_file_prop = self._get_str_prop(direct_fn, "file")
                    ext = self._get_str_prop(direct_fn, "ext") or ".sqf"
                    pre_init = bool(self._get_num_prop(direct_fn, "preInit"))
                    post_init = bool(self._get_num_prop(direct_fn, "postInit"))
                    desc_prop = self._get_str_prop(direct_fn, "description") or ""

                    sqf_path, candidates = self._resolve_cfg_function_file(
                        base_dir=base_dir,
                        tag_file=tag_file,
                        cat_name=cat_cls_name,
                        cat_file=cat_file,
                        fn_name=fn_cls_name,
                        fn_file=fn_file_prop,
                        ext=ext,
                    )

                    desc, args, ret, author = (
                        _extract_sqf_doc_header(sqf_path) if sqf_path else ("", "", "", "")
                    )
                    if desc_prop and not desc:
                        desc = desc_prop

                    self._cfg_functions[fn_name.lower()] = CustomFunction(
                        name=fn_name,
                        file_path=sqf_path,
                        config_path=config_path,
                        description=desc,
                        arguments=args,
                        returns=ret,
                        author=author,
                        pre_init=pre_init,
                        post_init=post_init,
                        source_kind="CfgFunctions",
                        config_description=desc_prop,
                        candidate_paths=candidates,
                    )

    @classmethod
    def _resolve_cfg_function_file(
        cls,
        base_dir: Path,
        tag_file: str | None,
        cat_name: str,
        cat_file: str | None,
        fn_name: str,
        fn_file: str | None,
        ext: str,
    ) -> tuple[Path | None, tuple[Path, ...]]:
        def norm(p: str) -> str:
            return p.replace("\\", "/").lstrip("/")

        def expand_bases(rel_path: str) -> list[Path]:
            out = [base_dir / rel_path, base_dir.parent / rel_path]
            prefix = base_dir.name.lower() + "/"
            if rel_path.lower().startswith(prefix):
                out.append(base_dir / rel_path[len(prefix) :])
            return out

        candidates: list[Path] = []
        if fn_file:
            nf = norm(fn_file)
            if nf.endswith((".sqf", ".fsm")):
                candidates.extend(expand_bases(nf))
            else:
                candidates.extend(expand_bases(f"{nf}/fn_{fn_name}{ext}"))
        elif cat_file:
            nc = norm(cat_file)
            candidates.extend(expand_bases(f"{nc}/fn_{fn_name}{ext}"))
        elif tag_file:
            nt = norm(tag_file)
            candidates.extend(expand_bases(f"{nt}/{cat_name}/fn_{fn_name}{ext}"))
            candidates.extend(expand_bases(f"{nt}/fn_{fn_name}{ext}"))
        else:
            candidates.append(base_dir / "functions" / cat_name / f"fn_{fn_name}{ext}")
            candidates.append(base_dir / cat_name / f"fn_{fn_name}{ext}")

        resolved_candidates = tuple(cls._file_key(c) for c in candidates)
        for cand in candidates:
            if cand.is_file():
                return cand.resolve(), resolved_candidates
        return None, resolved_candidates

    @staticmethod
    def _direct_class_body(body: str) -> str:
        """Return class body with nested `{ ... }` blocks stripped so child properties don't leak."""
        out: list[str] = []
        depth = 0
        in_dq = False
        i = 0
        n = len(body)
        while i < n:
            c = body[i]
            if in_dq:
                if depth == 0:
                    out.append(c)
                if c == '"':
                    if i + 1 < n and body[i + 1] == '"':
                        if depth == 0:
                            out.append(body[i + 1])
                        i += 2
                        continue
                    in_dq = False
                i += 1
                continue
            if c == '"':
                in_dq = True
                if depth == 0:
                    out.append(c)
            elif c == "{":
                depth += 1
            elif c == "}":
                depth = max(0, depth - 1)
            elif depth == 0:
                out.append(c)
            i += 1
        return "".join(out)

    @staticmethod
    def _extract_brace_body(text: str, open_brace_idx: int) -> tuple[str | None, int]:
        depth = 0
        in_dq = False
        i = open_brace_idx
        n = len(text)
        while i < n:
            c = text[i]
            if in_dq:
                if c == '"':
                    in_dq = False
            else:
                if c == '"':
                    in_dq = True
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        return text[open_brace_idx + 1 : i], i + 1
            i += 1
        return None, n

    def _iter_classes(self, body: str) -> list[tuple[str, str]]:
        classes: list[tuple[str, str]] = []
        i = 0
        pattern = re.compile(r"\bclass\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?::\s*[A-Za-z_][A-Za-z0-9_]*)?\s*\{")
        while True:
            m = pattern.search(body, i)
            if not m:
                break
            cls_name = m.group(1)
            cls_body, end_idx = self._extract_brace_body(body, m.end() - 1)
            if cls_body is None:
                break
            classes.append((cls_name, cls_body))
            i = end_idx
        return classes

    @staticmethod
    def _get_str_prop(body: str, prop: str) -> str | None:
        m = re.search(rf'\b{re.escape(prop)}\s*=\s*"([^"]*)"', body, re.IGNORECASE)
        return m.group(1) if m else None

    @staticmethod
    def _get_num_prop(body: str, prop: str) -> int:
        m = re.search(rf"\b{re.escape(prop)}\s*=\s*(\d+)", body, re.IGNORECASE)
        return int(m.group(1)) if m else 0

    # --- CBA / ACE PREP macros ---

    def _scan_cba_prep(self, root: Path) -> None:
        # Look for addon directories containing script_component.hpp
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", ".hemttout"}]
            lower_files = {f.lower(): f for f in filenames}
            if "script_component.hpp" not in lower_files:
                continue
            comp_dir = Path(dirpath)
            defines = self._collect_addon_defines(comp_dir / lower_files["script_component.hpp"], root)
            prefix = defines.get("PREFIX")
            component = defines.get("COMPONENT")
            if not prefix or not component:
                continue

            for fname in filenames:
                if not fname.lower().endswith((".hpp", ".h")):
                    continue
                fpath = comp_dir / fname
                try:
                    raw_txt = _strip_comments(fpath.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
                # Strip preprocessor directives (e.g. `#define PREP(fncName) ...`) so macro
                # definitions aren't misread as PREP function invocations.
                txt = "\n".join(
                    ln for ln in raw_txt.splitlines() if not ln.lstrip().startswith("#")
                )
                for m in _RE_PREP.finditer(txt):
                    fn_short = m.group(1)
                    full_name = f"{prefix}_{component}_fnc_{fn_short}"
                    sqf_cand, candidates = self._find_prep_sqf(comp_dir, f"fnc_{fn_short}.sqf")
                    desc, args, ret, author = (
                        _extract_sqf_doc_header(sqf_cand) if sqf_cand else ("", "", "", "")
                    )
                    self._cfg_functions[full_name.lower()] = CustomFunction(
                        name=full_name,
                        file_path=sqf_cand,
                        config_path=fpath,
                        description=desc,
                        arguments=args,
                        returns=ret,
                        author=author,
                        source_kind="PREP",
                        candidate_paths=candidates,
                    )
                for m in _RE_PREP_SUB.finditer(txt):
                    sub_dir, fn_short = m.group(1), m.group(2)
                    full_name = f"{prefix}_{component}_fnc_{sub_dir}_{fn_short}"
                    sqf_cand, candidates = self._find_prep_sqf(comp_dir, f"{sub_dir}/fnc_{fn_short}.sqf")
                    desc, args, ret, author = (
                        _extract_sqf_doc_header(sqf_cand) if sqf_cand else ("", "", "", "")
                    )
                    self._cfg_functions[full_name.lower()] = CustomFunction(
                        name=full_name,
                        file_path=sqf_cand,
                        config_path=fpath,
                        description=desc,
                        arguments=args,
                        returns=ret,
                        author=author,
                        source_kind="PREP",
                        candidate_paths=candidates,
                    )

    def _collect_addon_defines(self, comp_file: Path, root: Path) -> dict[str, str]:
        expanded = self._expand_config_includes(comp_file, root, visited=set())
        defines: dict[str, str] = {}
        for m in _RE_DEFINE_VAL.finditer(expanded):
            defines[m.group(1)] = m.group(2).strip().strip('"')
        return defines

    @classmethod
    def _find_prep_sqf(cls, comp_dir: Path, rel_name: str) -> tuple[Path | None, tuple[Path, ...]]:
        raw_cands = (comp_dir / "functions" / rel_name, comp_dir / rel_name)
        resolved_cands = tuple(cls._file_key(c) for c in raw_cands)
        for cand in raw_cands:
            if cand.is_file():
                return cand.resolve(), resolved_cands
        return None, resolved_cands

    def _refresh_cfg_functions_for_file(
        self, fpath: Path, text: str | None = None, removed: bool = False
    ) -> bool:
        """Refresh CfgFunctions / PREP entries backed by `fpath` when that SQF file changes."""
        key = self._file_key(fpath)
        updated = False
        for fn in self._cfg_functions.values():
            matches_current = fn.file_path is not None and self._file_key(fn.file_path) == key
            matches_candidate = key in fn.candidate_paths
            if not (matches_current or matches_candidate):
                continue

            if removed:
                fallback_path: Path | None = None
                for cand in fn.candidate_paths:
                    if cand != key and cand.is_file():
                        fallback_path = cand.resolve()
                        break
                fn.file_path = fallback_path
                if fallback_path is not None:
                    desc, args, ret, author = _extract_sqf_doc_header(fallback_path)
                    fn.description = desc or fn.config_description
                    fn.arguments = args
                    fn.returns = ret
                    fn.author = author
                else:
                    fn.description = fn.config_description
                    fn.arguments = ""
                    fn.returns = ""
                    fn.author = ""
                updated = True
            else:
                fn.file_path = key if fpath.exists() else fpath
                desc, args, ret, author = _extract_sqf_doc_header(fpath, text=text)
                fn.description = desc or fn.config_description
                fn.arguments = args
                fn.returns = ret
                fn.author = author
                updated = True
        return updated

    # --- SQF global assignments & functions ---

    def _scan_sqf_files(self, root: Path) -> None:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", ".hemttout"}]
            for fname in filenames:
                if not fname.lower().endswith(".sqf"):
                    continue
                fpath = Path(dirpath) / fname
                self._index_sqf_file_entries(fpath)

    def _index_sqf_file_entries(self, fpath: Path, text: str | None = None) -> bool:
        if text is None:
            try:
                text = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return False

        blanked = _blank_comments(text, single_quotes=True)
        masked = _mask_strings(blanked, single_quotes=True)
        line_starts = _build_line_starts(text)
        key = self._file_key(fpath)
        resolved_path = key if fpath.exists() else fpath

        file_funcs: dict[str, CustomFunction] = {}
        file_globals: set[str] = set()
        file_global_defs: dict[str, list[GlobalVarDef]] = {}

        func_matches = list(_RE_SQF_FUNC_ASSIGN.finditer(masked))
        file_header_cache: tuple[str, str, str, str] | None = None
        for idx, m in enumerate(func_matches):
            fn_name = m.group(1)
            fn_low = fn_name.lower()
            if fn_low not in self._cfg_functions and fn_low not in file_funcs:
                line, _ = _offset_to_line_col(line_starts, m.start(1))
                desc, args, ret, author = _extract_preceding_doc_header(text, m.start(1))
                if not (desc or args or ret or author) and (len(func_matches) == 1 or idx == 0):
                    if file_header_cache is None:
                        file_header_cache = _extract_sqf_doc_header(fpath, text=text)
                    desc, args, ret, author = file_header_cache
                file_funcs[fn_low] = CustomFunction(
                    name=fn_name,
                    file_path=resolved_path,
                    line=line,
                    description=desc,
                    arguments=args,
                    returns=ret,
                    author=author,
                    source_kind="SQF",
                )

        def add_global_def(gdef: GlobalVarDef) -> None:
            low = gdef.name.lower()
            file_globals.add(low)
            file_global_defs.setdefault(low, []).append(gdef)

        for m in _RE_SQF_GLOBAL_ASSIGN.finditer(masked):
            name = m.group(1)
            sl, sc = _offset_to_line_col(line_starts, m.start(1))
            el, ec = _offset_to_line_col(line_starts, m.end(1))
            rhs = _extract_rhs_expr(blanked, m.end(), stop_on_comma=False)
            add_global_def(
                GlobalVarDef(
                    name=name,
                    file_path=resolved_path,
                    line=sl,
                    col=sc,
                    end_line=el,
                    end_col=ec,
                    kind="assign",
                    inferred_type=_infer_rhs_type(rhs),
                    is_nil=_is_nil_expr(rhs),
                )
            )

        for m in _RE_SQF_PUBLIC_VAR.finditer(blanked):
            ns = m.group(1)
            name = m.group(2)
            sl, sc = _offset_to_line_col(line_starts, m.start(2))
            el, ec = _offset_to_line_col(line_starts, m.end(2))
            val_type = _TYPE_ANY
            is_nil = False
            rest = blanked[m.end() :].lstrip()
            if rest.startswith(","):
                comma_idx = blanked.find(",", m.end())
                if comma_idx != -1:
                    rhs = _extract_rhs_expr(blanked, comma_idx + 1, stop_on_comma=True)
                    val_type = _infer_rhs_type(rhs)
                    is_nil = _is_nil_expr(rhs)
            add_global_def(
                GlobalVarDef(
                    name=name,
                    file_path=resolved_path,
                    line=sl,
                    col=sc,
                    end_line=el,
                    end_col=ec,
                    kind="setVariable",
                    inferred_type=val_type,
                    namespace=ns,
                    is_nil=is_nil,
                )
            )

        for m in _RE_PUBLIC_VAR_CMD.finditer(blanked):
            name = m.group(1)
            sl, sc = _offset_to_line_col(line_starts, m.start(1))
            el, ec = _offset_to_line_col(line_starts, m.end(1))
            add_global_def(
                GlobalVarDef(
                    name=name,
                    file_path=resolved_path,
                    line=sl,
                    col=sc,
                    end_line=el,
                    end_col=ec,
                    kind="publicVariable",
                    inferred_type=_TYPE_ANY,
                )
            )

        cba_matches = list(_RE_CBA_SETTING_CALL.finditer(blanked))
        if cba_matches:
            bracket_pairs = self._build_bracket_pairs(blanked)
            for m in cba_matches:
                open_idx = bracket_pairs.get(m.start(), -1)
                if open_idx != -1:
                    head_m = re.match(
                        r"""\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["'](?:\s*,\s*["']([A-Za-z_]+)["'])?""",
                        blanked[open_idx:],
                    )
                    if head_m:
                        name = head_m.group(1)
                        name_start = open_idx + head_m.start(1)
                        name_end = open_idx + head_m.end(1)
                        sl, sc = _offset_to_line_col(line_starts, name_start)
                        el, ec = _offset_to_line_col(line_starts, name_end)
                        stype_raw = (head_m.group(2) or "").lower()
                        val_type = _CBA_SETTING_TYPES.get(stype_raw, _TYPE_ANY)
                        add_global_def(
                            GlobalVarDef(
                                name=name,
                                file_path=resolved_path,
                                line=sl,
                                col=sc,
                                end_line=el,
                                end_col=ec,
                                kind="CBA_fnc_addSetting",
                                inferred_type=val_type,
                            )
                        )

        prev_globals = self._sqf_file_globals.get(key)
        prev_funcs = set(self._sqf_file_functions.get(key, ()))
        self._sqf_file_globals[key] = file_globals
        self._sqf_file_global_defs[key] = file_global_defs
        self._sqf_file_functions[key] = file_funcs
        return prev_globals != file_globals or prev_funcs != set(file_funcs)

    def index_sqf_file(self, fpath: Path, text: str | None = None) -> bool:
        key = self._file_key(fpath)
        prev_all = (frozenset(self.workspace_globals), frozenset(self.functions), self.global_type_signature())
        self._sqf_file_analyzed_globals.pop(key, None)
        self._refresh_cfg_functions_for_file(fpath, text=text, removed=False)
        self._index_sqf_file_entries(fpath, text=text)
        self._rebuild_sqf_aggregates()
        curr_all = (frozenset(self.workspace_globals), frozenset(self.functions), self.global_type_signature())
        return curr_all != prev_all

    def remove_sqf_file(self, fpath: Path) -> bool:
        key = self._file_key(fpath)
        prev_all = (frozenset(self.workspace_globals), frozenset(self.functions), self.global_type_signature())
        refreshed_cfg = self._refresh_cfg_functions_for_file(fpath, removed=True)
        removed_g = self._sqf_file_globals.pop(key, None) is not None
        self._sqf_file_global_defs.pop(key, None)
        removed_ag = self._sqf_file_analyzed_globals.pop(key, None) is not None
        removed_sc = self._sqf_file_sync_call_sites.pop(key, None) is not None
        removed_f = self._sqf_file_functions.pop(key, None) is not None
        if refreshed_cfg or removed_g or removed_ag or removed_sc or removed_f:
            self._rebuild_sqf_aggregates()
        curr_all = (frozenset(self.workspace_globals), frozenset(self.functions), self.global_type_signature())
        return curr_all != prev_all

    @staticmethod
    def _build_bracket_pairs(text: str) -> dict[int, int]:
        """Map each ']' index to its matching '[' index, ignoring brackets inside strings."""
        stack: list[int] = []
        pairs: dict[int, int] = {}
        in_dq = False
        in_sq = False
        i = 0
        n = len(text)
        while i < n:
            c = text[i]
            if in_dq:
                if c == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        i += 2
                        continue
                    in_dq = False
            elif in_sq:
                if c == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    in_sq = False
            else:
                if c == '"':
                    in_dq = True
                elif c == "'":
                    in_sq = True
                elif c == "[":
                    stack.append(i)
                elif c == "]" and stack:
                    pairs[i] = stack.pop()
            i += 1
        return pairs
