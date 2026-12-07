"""Semantic & scope analyzer for Arma 3 SQF ASTs."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config_loader import _CBA_SETTING_TYPES, ConfigRegistry, GlobalVarDef, compute_global_type
from .lexer import SQFLexer, Token
from .parser import (
    ArrayNode,
    AssignNode,
    BinaryNode,
    BlockNode,
    ErrorNode,
    IdentNode,
    LiteralNode,
    Node,
    ProgramNode,
    SQFParser,
    UnaryNode,
)
from .preprocessor import MacroDef, Preprocessor
from .wiki_db import WikiDatabase

MAGIC_LOCAL_VARS = {
    "_this",
    "_x",
    "_y",
    "_foreachindex",
    "_exception",
    "_thisevent",
    "_thiseventhandler",
    "_thisargs",
    "_thisscript",
    "_thisfsm",
    "_fnc_scriptname",
    "_fnc_scriptnameparent",
    "_fnc_scriptmap",
    "_fnc_scriptname_parent",
}

MAGIC_LOCAL_TYPES: dict[str, frozenset[str]] = {
    "_foreachindex": frozenset({"Number"}),
    "_thisevent": frozenset({"String"}),
    "_thiseventhandler": frozenset({"Number"}),
    "_thisscript": frozenset({"ScriptHandle"}),
    "_thisfsm": frozenset({"Number"}),
    "_fnc_scriptname": frozenset({"String"}),
    "_fnc_scriptnameparent": frozenset({"String"}),
    "_fnc_scriptname_parent": frozenset({"String"}),
}

MAGIC_GLOBAL_VARS = {
    "this",
    "thislist",
    "thistrigger",
    "thisfsm",
    "bis_fnc_initparams",
    "cba_missiontime",
}

MAGIC_GLOBAL_TYPES: dict[str, frozenset[str]] = {
    "cba_missiontime": frozenset({"Number"}),
}


@dataclass
class LintDiagnostic:
    line: int
    col: int
    end_line: int
    end_col: int
    message: str
    severity: str = "error"  # "error" | "warning" | "info" | "hint"
    code: str = "LNT001"


TYPE_ANY: frozenset[str] = frozenset({"Anything"})


@dataclass
class LocalVarDef:
    name: str
    line: int
    col: int
    end_line: int
    end_col: int
    kind: str = "private"  # "private" | "params" | "for" | "implicit"
    inferred_type: frozenset[str] = TYPE_ANY


@dataclass
class LocalVarRef:
    name: str
    line: int
    col: int
    end_line: int
    end_col: int
    defn: LocalVarDef | None
    inferred_type: frozenset[str] = TYPE_ANY
    is_definition: bool = False
    out_of_scope: bool = False


@dataclass
class AnalyzerOptions:
    check_missing_private: bool = False
    check_command_case: bool = False
    unknown_global_severity: str = "warning"  # "error" | "warning" | "info" | "off"
    type_check_severity: str = "warning"      # "error" | "warning" | "info" | "off"
    check_unused_locals: bool = False
    ignored_globals: set[str] = field(default_factory=set)
    disabled_rules: set[str] = field(default_factory=set)


_RE_SUPPRESS_DIRECTIVE = re.compile(
    r"//\s*sqf-(disable-next-line|disable-line|disable-file|disable|enable)\b(?:\s*:?\s*([^\r\n]*))?",
    re.IGNORECASE,
)
_RE_IGNORE_PRIVATE_WARNING = re.compile(
    r"//\s*IGNORE_PRIVATE_WARNING\s*\[([^\]]*)\]",
    re.IGNORECASE,
)
_RE_QUOTED_LOCAL = re.compile(r'''["'](_[A-Za-z0-9_]+)["']''')
_RE_DIAG_CODE = re.compile(r"^[A-Za-z]{2,4}\d{3}$")


def _find_line_comment_outside_strings(line: str, in_block_comment: bool) -> tuple[str | None, bool]:
    """Return (comment_text_starting_with_slashes_or_None, next_in_block_comment)."""
    in_dq = False
    in_sq = False
    i = 0
    n = len(line)
    while i < n:
        if in_block_comment:
            close_c = line.find("*/", i)
            if close_c == -1:
                return None, True
            in_block_comment = False
            i = close_c + 2
            continue
        c = line[i]
        if in_dq:
            if c == '"':
                if i + 1 < n and line[i + 1] == '"':
                    i += 2
                    continue
                in_dq = False
            i += 1
            continue
        if in_sq:
            if c == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
            i += 1
            continue
        if c == '"':
            in_dq = True
            i += 1
        elif c == "'":
            in_sq = True
            i += 1
        elif c == "/" and i + 1 < n and line[i + 1] == "/":
            return line[i:], False
        elif c == "/" and i + 1 < n and line[i + 1] == "*":
            in_block_comment = True
            i += 2
        else:
            i += 1
    return None, False


def _parse_suppression_codes(raw_tail: str | None) -> set[str] | None:
    """Parse diagnostic codes from a directive tail; returns None when suppressing all codes."""
    if not raw_tail:
        return None
    head = raw_tail.split("--", 1)[0].strip()
    if not head:
        return None
    codes: set[str] = set()
    for tok in re.split(r"[\s,]+", head):
        if not tok:
            continue
        if _RE_DIAG_CODE.match(tok):
            codes.add(tok.upper())
        else:
            break
    return codes if codes else None


class _SuppressionMap:
    """Tracks per-line, next-line, block, and file-wide `// sqf-disable-*` comment suppressions."""

    def __init__(self) -> None:
        self.file_all: bool = False
        self.file_codes: set[str] = set()
        self.line_all: set[int] = set()
        self.line_codes: dict[int, set[str]] = {}

    def is_suppressed(self, line: int, code: str) -> bool:
        if self.file_all or line in self.line_all:
            return True
        code_up = code.upper()
        if code_up in self.file_codes:
            return True
        return code_up in self.line_codes.get(line, ())


def parse_inline_suppressions(text: str) -> _SuppressionMap:
    """Parse `// sqf-disable-next-line`, `// sqf-disable-line`, `// sqf-disable-file`,
    `// sqf-disable`, and `// sqf-enable` directives from raw SQF text.
    """
    smap = _SuppressionMap()
    raw_lines = text.splitlines()
    n_lines = len(raw_lines)

    # First pass: extract directive (action, codes, is_comment_only) per line
    line_directives: list[tuple[str, set[str] | None, bool] | None] = [None] * n_lines
    in_block = False
    for idx, raw_line in enumerate(raw_lines):
        comment, in_block = _find_line_comment_outside_strings(raw_line, in_block)
        if comment is None:
            continue
        m = _RE_SUPPRESS_DIRECTIVE.search(comment)
        if not m:
            continue
        action = m.group(1).lower()
        codes = _parse_suppression_codes(m.group(2))
        prefix_before_comment = raw_line[: len(raw_line) - len(comment)].strip()
        line_directives[idx] = (action, codes, prefix_before_comment == "")

    active_all = False
    active_codes: set[str] = set()

    for idx, entry in enumerate(line_directives):
        if active_all:
            smap.line_all.add(idx)
        elif active_codes:
            smap.line_codes.setdefault(idx, set()).update(active_codes)

        if entry is None:
            continue
        action, codes, _ = entry

        if action == "disable-file":
            if codes is None:
                smap.file_all = True
            else:
                smap.file_codes.update(codes)
        elif action == "disable-line":
            if codes is None:
                smap.line_all.add(idx)
            else:
                smap.line_codes.setdefault(idx, set()).update(codes)
        elif action == "disable-next-line":
            target = idx + 1
            while (
                target < n_lines
                and line_directives[target] is not None
                and line_directives[target][0] == "disable-next-line"
                and line_directives[target][2]
            ):
                target += 1
            if target < n_lines:
                if codes is None:
                    smap.line_all.add(target)
                else:
                    smap.line_codes.setdefault(target, set()).update(codes)
        elif action == "disable":
            if codes is None:
                active_all = True
                smap.line_all.add(idx)
            else:
                active_codes.update(codes)
                smap.line_codes.setdefault(idx, set()).update(codes)
        elif action == "enable":
            if codes is None:
                active_all = False
                active_codes.clear()
            else:
                active_codes.difference_update(codes)

    return smap


def parse_ignore_private_warnings(text: str) -> list[tuple[int, list[str]]]:
    """Parse CBA/ACE `//IGNORE_PRIVATE_WARNING ["_var1", ...]` comments by 0-based line."""
    results: list[tuple[int, list[str]]] = []
    in_block = False
    for idx, raw_line in enumerate(text.splitlines()):
        comment, in_block = _find_line_comment_outside_strings(raw_line, in_block)
        if comment is None:
            continue
        m = _RE_IGNORE_PRIVATE_WARNING.search(comment)
        if not m:
            continue
        names = _RE_QUOTED_LOCAL.findall(m.group(1))
        if names:
            results.append((idx, names))
    return results


@dataclass
class AnalysisResult:
    diagnostics: list[LintDiagnostic]
    tokens: list[Token]
    ast: ProgramNode
    local_defs: dict[str, list[LocalVarDef]]
    macros: dict[str, MacroDef]
    var_refs: list[LocalVarRef] = field(default_factory=list)
    global_defs: dict[str, list[GlobalVarDef]] = field(default_factory=dict)
    sync_call_sites: dict[str, list[dict[str, frozenset[str]]]] = field(default_factory=dict)


class _Scope:
    def __init__(self, parent: _Scope | None = None, isolated: bool = False) -> None:
        self.parent = parent
        self.isolated = isolated  # e.g. `spawn { ... }` or `privateAll` does not inherit outer locals
        self.vars: dict[str, LocalVarDef] = {}
        self.types: dict[str, frozenset[str]] = {}
        self.used: set[str] = set()
        self.code_blocks: dict[str, list[BlockNode]] = {}

    def declare(self, var_def: LocalVarDef) -> None:
        low = var_def.name.lower()
        self.vars[low] = var_def
        self.types[low] = var_def.inferred_type

    def isolate_here(self, line: int, col: int) -> None:
        """Apply `privateAll`: disable implicit inheritance of parent local variables."""
        self.isolated = True
        for mv in MAGIC_LOCAL_VARS:
            if mv not in self.vars:
                self.declare(
                    LocalVarDef(
                        mv, line, col, line, col, "implicit",
                        inferred_type=MAGIC_LOCAL_TYPES.get(mv, TYPE_ANY),
                    )
                )

    def set_code_block(self, name: str, blocks: list[BlockNode]) -> None:
        low = name.lower()
        cur: _Scope | None = self
        while cur is not None:
            if low in cur.vars:
                if cur is not self and blocks:
                    existing = cur.code_blocks.setdefault(low, [])
                    for b in blocks:
                        if b not in existing:
                            existing.append(b)
                else:
                    cur.code_blocks[low] = list(blocks)
                return
            if cur.isolated:
                break
            cur = cur.parent
        self.code_blocks[low] = list(blocks)

    def get_code_block(self, name: str) -> list[BlockNode]:
        low = name.lower()
        cur: _Scope | None = self
        while cur is not None:
            if low in cur.code_blocks:
                return cur.code_blocks[low]
            if low in cur.vars:
                return []
            if cur.isolated:
                return []
            cur = cur.parent
        return []

    def visible_locals(self) -> dict[str, frozenset[str]]:
        """Snapshot all non-magic local variables visible from this scope and their current types."""
        result: dict[str, frozenset[str]] = {}
        cur: _Scope | None = self
        while cur is not None:
            for low in cur.vars:
                if low not in result and low not in MAGIC_LOCAL_VARS:
                    result[low] = self.get_type(low)
            if cur.isolated:
                break
            cur = cur.parent
        return result

    def lookup(self, name: str) -> tuple[LocalVarDef | None, bool]:
        """Return (definition, crossed_isolated_boundary)."""
        low = name.lower()
        cur: _Scope | None = self
        crossed = False
        while cur is not None:
            if low in cur.vars:
                return cur.vars[low], crossed
            if cur.isolated:
                crossed = True
            cur = cur.parent
        return None, crossed

    def get_type(self, name: str) -> frozenset[str]:
        low = name.lower()
        cur: _Scope | None = self
        while cur is not None:
            if low in cur.types:
                return cur.types[low]
            if cur.isolated:
                return TYPE_ANY
            cur = cur.parent
        return TYPE_ANY

    def set_type(self, name: str, typ: frozenset[str], widen: bool = False) -> None:
        low = name.lower()
        cur: _Scope | None = self
        while cur is not None:
            if low in cur.vars:
                if widen and cur is not self:
                    cur.types[low] = _merge_types(cur.types.get(low, TYPE_ANY), typ)
                    self.types[low] = typ
                else:
                    cur.types[low] = typ
                return
            if widen and cur is not self and low in cur.types:
                cur.types[low] = _merge_types(cur.types[low], typ)
            if cur.isolated:
                break
            cur = cur.parent
        self.types[low] = typ

    def mark_used(self, name: str) -> None:
        low = name.lower()
        cur: _Scope | None = self
        while cur is not None:
            if low in cur.vars:
                cur.used.add(low)
                return
            if cur.isolated:
                return
            cur = cur.parent


def _merge_types(a: frozenset[str], b: frozenset[str]) -> frozenset[str]:
    if "Anything" in a or "Anything" in b or not a or not b:
        return TYPE_ANY
    return a | b


def _types_compatible(actual: frozenset[str], expected: list[str] | frozenset[str]) -> bool:
    if not actual or not expected:
        return True
    if "Anything" in actual or "Anything" in expected:
        return True
    exp_set = set(expected)
    if actual & exp_set:
        return True
    # Subtype compatibility: NetObject covers Object & Group
    if "NetObject" in exp_set and (actual & {"Object", "Group"}):
        return True
    if "NetObject" in actual and (exp_set & {"Object", "Group"}):
        return True
    return False


def _format_type_set(ts: frozenset[str] | list[str]) -> str:
    items = sorted(set(ts))
    if len(items) > 4:
        return " | ".join(items[:4]) + " | ..."
    return " | ".join(items)


class SQFAnalyzer:
    """Runs preprocessing, lexing, parsing, and semantic linting on SQF code."""

    def __init__(
        self,
        wiki_db: WikiDatabase,
        config_registry: ConfigRegistry,
        workspace_roots: list[Path] | None = None,
    ) -> None:
        self.wiki_db = wiki_db
        self.config_registry = config_registry
        self.preprocessor = Preprocessor(workspace_roots or [])
        self.lexer = SQFLexer(wiki_db)

    def set_workspace_roots(self, roots: list[Path]) -> None:
        self.preprocessor = Preprocessor(roots)

    def analyze(
        self,
        text: str,
        file_path: Path | None = None,
        options: AnalyzerOptions | None = None,
    ) -> AnalysisResult:
        opts = options or AnalyzerOptions()
        diagnostics: list[LintDiagnostic] = []

        pp_res = self.preprocessor.process(text, file_path=file_path)
        for d in pp_res.diagnostics:
            diagnostics.append(
                LintDiagnostic(d.line, d.col, d.end_line, d.end_col, d.message, d.severity, d.code)
            )

        lex_res = self.lexer.tokenize(pp_res.text, line_map=pp_res.line_map)
        for d in lex_res.diagnostics:
            diagnostics.append(
                LintDiagnostic(d.line, d.col, d.end_line, d.end_col, d.message, d.severity, d.code)
            )

        custom_cmds = set(self.config_registry.custom_commands.keys())
        parser = SQFParser(self.wiki_db, custom_commands=custom_cmds)
        parse_res = parser.parse(lex_res.tokens)
        for d in parse_res.diagnostics:
            diagnostics.append(
                LintDiagnostic(d.line, d.col, d.end_line, d.end_col, d.message, d.severity, d.code)
            )

        # Semantic walk
        caller_locals = self.config_registry.get_caller_locals_for_file(file_path)
        if caller_locals:
            caller_scope = _Scope(parent=None, isolated=False)
            for vlow, vtype in caller_locals.items():
                caller_scope.declare(
                    LocalVarDef(vlow, 0, 0, 0, 0, kind="implicit", inferred_type=vtype)
                )
            root_scope = _Scope(parent=caller_scope, isolated=False)
        else:
            root_scope = _Scope(parent=None, isolated=False)
        for mv in MAGIC_LOCAL_VARS:
            root_scope.declare(
                LocalVarDef(
                    mv, 0, 0, 0, 0, kind="implicit",
                    inferred_type=MAGIC_LOCAL_TYPES.get(mv, TYPE_ANY),
                )
            )

        local_defs: dict[str, list[LocalVarDef]] = {}
        var_refs: list[LocalVarRef] = []
        file_globals: set[str] = set()
        self._current_file_path: Path | None = file_path
        self._current_file_key: Path | None = (
            ConfigRegistry._file_key(file_path) if file_path is not None else None
        )
        self._file_globals: set[str] = file_globals
        self._global_defs: dict[str, list[GlobalVarDef]] = {}
        self._collect_file_globals(parse_res.ast, file_globals)
        self._ace_action_blocks = self._collect_ace_action_blocks(parse_res.ast)
        self._hmo_method_blocks = self._collect_hashmap_object_blocks(parse_res.ast)
        (
            self._sync_called_block_ids,
            self._block_owner_global,
        ) = self._collect_sync_code_blocks(parse_res.ast)
        self._deferred_blocks: dict[int, tuple[BlockNode, _Scope]] = {}
        self._file_global_code_blocks: dict[str, list[BlockNode]] = {}
        self._visited_block_ids: set[int] = set()
        self._active_called_blocks: set[int] = set()
        self._called_block_memo: set[tuple[int, int, frozenset[tuple[str, frozenset[str]]]]] = set()
        self._sync_call_sites: dict[str, list[dict[str, frozenset[str]]]] = {}
        self._isnil_guarded_globals: set[str] = set()
        self._ignore_private_warnings = parse_ignore_private_warnings(text)
        self._in_isnil_depth = 0

        self._visit_node(
            parse_res.ast,
            root_scope,
            opts,
            diagnostics,
            local_defs,
            file_globals,
            var_refs,
        )

        # Deduplicate diagnostics by (line, col, code, message) and apply suppressions
        suppressions = parse_inline_suppressions(text)
        disabled_rules = {r.upper() for r in opts.disabled_rules}
        seen: set[tuple[int, int, str, str]] = set()
        deduped: list[LintDiagnostic] = []
        for d in diagnostics:
            if d.code.upper() in disabled_rules or suppressions.is_suppressed(d.line, d.code):
                continue
            key = (d.line, d.col, d.code, d.message)
            if key not in seen:
                seen.add(key)
                deduped.append(d)

        # Deduplicate var_refs (a deferred block may be visited across multiple call sites)
        seen_refs: set[tuple[int, int, str, bool, bool]] = set()
        deduped_refs: list[LocalVarRef] = []
        for r in var_refs:
            rkey = (r.line, r.col, r.name.lower(), r.is_definition, r.out_of_scope)
            if rkey not in seen_refs:
                seen_refs.add(rkey)
                deduped_refs.append(r)

        return AnalysisResult(
            diagnostics=deduped,
            tokens=lex_res.tokens,
            ast=parse_res.ast,
            local_defs=local_defs,
            macros=pp_res.macros,
            var_refs=deduped_refs,
            global_defs=self._global_defs,
            sync_call_sites=self._sync_call_sites,
        )

    @classmethod
    def _extract_returned_blocks(cls, expr: Node) -> list[BlockNode]:
        """Extract Code BlockNode(s) directly produced or returned by an expression."""
        if isinstance(expr, BlockNode):
            return [expr]
        if isinstance(expr, BinaryNode) and expr.op.lower() == "call" and isinstance(expr.right, BlockNode):
            return cls._extract_blocks_returned_from_body(expr.right)
        if isinstance(expr, UnaryNode) and expr.op.lower() == "call" and isinstance(expr.operand, BlockNode):
            return cls._extract_blocks_returned_from_body(expr.operand)
        return []

    @classmethod
    def _extract_blocks_returned_from_body(cls, body: BlockNode) -> list[BlockNode]:
        found: list[BlockNode] = []

        def walk(n: Node) -> None:
            if isinstance(n, BinaryNode):
                if n.op.lower() == "exitwith" and isinstance(n.right, BlockNode):
                    if n.right.statements and isinstance(n.right.statements[-1], BlockNode):
                        found.append(n.right.statements[-1])
                    return
                walk(n.left)
                walk(n.right)
            elif isinstance(n, UnaryNode):
                walk(n.operand)
            elif isinstance(n, BlockNode):
                for s in n.statements:
                    walk(s)

        for stmt in body.statements:
            walk(stmt)
        if body.statements and isinstance(body.statements[-1], BlockNode):
            found.append(body.statements[-1])
        return found

    def _collect_sync_code_blocks(self, root: ProgramNode) -> tuple[set[int], dict[int, str]]:
        """Identify BlockNodes bound to variables that are invoked synchronously (via call / lazy ops)."""
        sync_local_vars: set[str] = set()
        sync_global_vars: set[str] = set()
        local_block_assigns: list[tuple[str, BlockNode]] = []
        global_block_assigns: list[tuple[str, BlockNode]] = []
        global_returned_blocks: list[tuple[str, BlockNode]] = []

        def mark_ident(ident: IdentNode) -> None:
            low = ident.name.lower()
            if ident.is_local:
                sync_local_vars.add(low)
            elif self.wiki_db.get_command(low) is None:
                sync_global_vars.add(low)

        def walk(n: Node) -> None:
            if isinstance(n, (ProgramNode, BlockNode)):
                for s in n.statements:
                    walk(s)
            elif isinstance(n, ArrayNode):
                for e in n.elements:
                    walk(e)
            elif isinstance(n, AssignNode):
                if isinstance(n.value, BlockNode):
                    if n.target.is_local:
                        local_block_assigns.append((n.target.name.lower(), n.value))
                    else:
                        global_block_assigns.append((n.target.name.lower(), n.value))
                if not n.target.is_local:
                    for b in self._extract_returned_blocks(n.value):
                        global_returned_blocks.append((n.target.name.lower(), b))
                walk(n.value)
            elif isinstance(n, UnaryNode):
                op_low = n.op.lower()
                if op_low in {"call", "while", "waituntil", "default", "try", "collect3denhistory", "ignore3denhistory"}:
                    if isinstance(n.operand, IdentNode):
                        mark_ident(n.operand)
                    elif op_low == "waituntil" and isinstance(n.operand, ArrayNode):
                        for el in n.operand.elements:
                            if isinstance(el, IdentNode):
                                mark_ident(el)
                walk(n.operand)
            elif isinstance(n, BinaryNode):
                op_low = n.op.lower()
                if op_low in {"call", "exitwith", "catch", ":", "select", "apply", "findif", "try", "collect3denhistory"}:
                    if isinstance(n.right, IdentNode):
                        mark_ident(n.right)
                elif op_low == "then":
                    if isinstance(n.right, IdentNode):
                        mark_ident(n.right)
                    elif isinstance(n.right, ArrayNode):
                        for el in n.right.elements:
                            if isinstance(el, IdentNode):
                                mark_ident(el)
                elif op_low in {"else", "&&", "||", "and", "or"}:
                    if isinstance(n.left, IdentNode):
                        mark_ident(n.left)
                    if isinstance(n.right, IdentNode):
                        mark_ident(n.right)
                elif op_low in {
                    "foreach", "foreachreversed", "foreachmember",
                    "foreachmemberagent", "foreachmemberteam", "count",
                }:
                    if isinstance(n.left, IdentNode):
                        mark_ident(n.left)
                elif op_low == "getordefaultcall":
                    if isinstance(n.right, ArrayNode) and len(n.right.elements) >= 2:
                        if isinstance(n.right.elements[1], IdentNode):
                            mark_ident(n.right.elements[1])
                walk(n.left)
                walk(n.right)

        walk(root)

        sync_block_ids: set[int] = set()
        for vlow, blk in local_block_assigns:
            if vlow in sync_local_vars:
                sync_block_ids.add(id(blk))
        for glow, blk in global_block_assigns:
            if glow in sync_global_vars:
                sync_block_ids.add(id(blk))

        block_owner_global: dict[int, str] = {}
        for glow, blk in global_returned_blocks:
            block_owner_global[id(blk)] = glow

        return sync_block_ids, block_owner_global

    @classmethod
    def _extract_non_nil_globals(cls, cond: Node) -> set[str]:
        """Extract global variable names guarded by `!isNil "varName"` in a condition."""
        if isinstance(cond, BlockNode):
            if len(cond.statements) == 1:
                return cls._extract_non_nil_globals(cond.statements[0])
            return set()
        if isinstance(cond, UnaryNode):
            op_low = cond.op.lower()
            if op_low in {"!", "not"}:
                inner = cond.operand
                if (
                    isinstance(inner, UnaryNode)
                    and inner.op.lower() == "isnil"
                    and isinstance(inner.operand, LiteralNode)
                    and inner.operand.kind == "STRING"
                ):
                    vname = cls._unquote(inner.operand.value)
                    if vname and not vname.startswith("_"):
                        return {vname.lower()}
            return set()
        if isinstance(cond, BinaryNode) and cond.op.lower() in {"&&", "and"}:
            return cls._extract_non_nil_globals(cond.left) | cls._extract_non_nil_globals(cond.right)
        return set()

    def _collect_ace_action_blocks(self, root: ProgramNode) -> set[int]:
        """Identify inline or variable-bound code blocks passed to ACE interact_menu actions."""
        block_ids: set[int] = set()
        var_names: set[str] = set()
        assignments: list[tuple[str, int]] = []

        def walk(n: Node) -> None:
            if isinstance(n, ProgramNode) or isinstance(n, BlockNode):
                for s in n.statements:
                    walk(s)
            elif isinstance(n, ArrayNode):
                for e in n.elements:
                    walk(e)
            elif isinstance(n, AssignNode):
                if n.target.is_local and isinstance(n.value, BlockNode):
                    assignments.append((n.target.name.lower(), id(n.value)))
                walk(n.value)
            elif isinstance(n, UnaryNode):
                walk(n.operand)
            elif isinstance(n, BinaryNode):
                if (
                    n.op.lower() == "call"
                    and isinstance(n.right, IdentNode)
                    and n.right.name.lower() == "ace_interact_menu_fnc_createaction"
                    and isinstance(n.left, ArrayNode)
                ):
                    for idx in (3, 4, 5, 7, 10):
                        if idx < len(n.left.elements):
                            arg = n.left.elements[idx]
                            if isinstance(arg, BlockNode):
                                block_ids.add(id(arg))
                            elif isinstance(arg, IdentNode) and arg.is_local:
                                var_names.add(arg.name.lower())
                walk(n.left)
                walk(n.right)

        walk(root)
        for vname, bid in assignments:
            if vname in var_names:
                block_ids.add(bid)
        return block_ids

    def _collect_hashmap_object_blocks(self, root: ProgramNode) -> set[int]:
        """Identify inline or variable-bound method code blocks passed to createHashMapObject."""
        block_ids: set[int] = set()
        method_var_names: set[str] = set()
        decl_var_names: set[str] = set()
        block_assigns: list[tuple[str, int]] = []
        array_assigns: list[tuple[str, ArrayNode]] = []

        def inspect_decl_array(arr: ArrayNode) -> None:
            for entry in arr.elements:
                if isinstance(entry, ArrayNode) and len(entry.elements) >= 2:
                    val = entry.elements[1]
                    if isinstance(val, BlockNode):
                        block_ids.add(id(val))
                    elif isinstance(val, IdentNode) and val.is_local:
                        method_var_names.add(val.name.lower())

        def walk(n: Node) -> None:
            if isinstance(n, ProgramNode) or isinstance(n, BlockNode):
                for s in n.statements:
                    walk(s)
            elif isinstance(n, ArrayNode):
                for e in n.elements:
                    walk(e)
            elif isinstance(n, AssignNode):
                if n.target.is_local:
                    if isinstance(n.value, BlockNode):
                        block_assigns.append((n.target.name.lower(), id(n.value)))
                    elif isinstance(n.value, ArrayNode):
                        array_assigns.append((n.target.name.lower(), n.value))
                walk(n.value)
            elif isinstance(n, UnaryNode):
                if n.op.lower() == "createhashmapobject":
                    opnd = n.operand
                    if isinstance(opnd, ArrayNode) and opnd.elements:
                        first = opnd.elements[0]
                        if isinstance(first, ArrayNode):
                            inspect_decl_array(first)
                        elif isinstance(first, IdentNode) and first.is_local:
                            decl_var_names.add(first.name.lower())
                        # Also handle direct declaration array if passed as top-level elements
                        inspect_decl_array(opnd)
                    elif isinstance(opnd, IdentNode) and opnd.is_local:
                        decl_var_names.add(opnd.name.lower())
                walk(n.operand)
            elif isinstance(n, BinaryNode):
                walk(n.left)
                walk(n.right)

        walk(root)
        for vname, arr in array_assigns:
            if vname in decl_var_names:
                inspect_decl_array(arr)
        for vname, bid in block_assigns:
            if vname in method_var_names:
                block_ids.add(bid)
        return block_ids

    def _collect_file_globals(self, node: Node, out: set[str]) -> None:
        if isinstance(node, ProgramNode):
            for s in node.statements:
                self._collect_file_globals(s, out)
        elif isinstance(node, BlockNode):
            for s in node.statements:
                self._collect_file_globals(s, out)
        elif isinstance(node, ArrayNode):
            for e in node.elements:
                self._collect_file_globals(e, out)
        elif isinstance(node, AssignNode):
            if not node.target.is_local:
                out.add(node.target.name.lower())
            self._collect_file_globals(node.value, out)
        elif isinstance(node, UnaryNode):
            if node.op.lower() == "publicvariable" and isinstance(node.operand, LiteralNode) and node.operand.kind == "STRING":
                out.add(self._unquote(node.operand.value).lower())
            self._collect_file_globals(node.operand, out)
        elif isinstance(node, BinaryNode):
            op_low = node.op.lower()
            if op_low == "setvariable" and isinstance(node.right, ArrayNode) and node.right.elements:
                first = node.right.elements[0]
                if isinstance(first, LiteralNode) and first.kind == "STRING":
                    out.add(self._unquote(first.value).lower())
            elif (
                op_low == "call"
                and isinstance(node.right, IdentNode)
                and node.right.name.lower() in {"cba_fnc_addsetting", "cba_settings_fnc_init"}
                and isinstance(node.left, ArrayNode)
                and node.left.elements
            ):
                first = node.left.elements[0]
                if isinstance(first, LiteralNode) and first.kind == "STRING":
                    out.add(self._unquote(first.value).lower())
            self._collect_file_globals(node.left, out)
            self._collect_file_globals(node.right, out)

    def _record_global_def(self, gdef: GlobalVarDef) -> None:
        if not gdef.name:
            return
        self._global_defs.setdefault(gdef.name.lower(), []).append(gdef)

    def _get_global_type(self, low: str) -> frozenset[str]:
        if low in MAGIC_GLOBAL_TYPES:
            return MAGIC_GLOBAL_TYPES[low]
        defs: list[GlobalVarDef] = []
        for d in self.config_registry.get_global_defs(low):
            if (
                self._current_file_key is not None
                and d.file_path is not None
                and ConfigRegistry._file_key(d.file_path) == self._current_file_key
            ):
                continue
            defs.append(d)
        local_file_defs = self._global_defs.get(low)
        if local_file_defs:
            defs.extend(local_file_defs)
        if defs:
            return compute_global_type(defs)
        all_cfg_defs = self.config_registry.get_global_defs(low)
        if all_cfg_defs:
            return compute_global_type(all_cfg_defs)
        return TYPE_ANY

    def _record_def(
        self,
        scope: _Scope,
        var_def: LocalVarDef,
        local_defs: dict[str, list[LocalVarDef]],
    ) -> None:
        scope.declare(var_def)
        local_defs.setdefault(var_def.name.lower(), []).append(var_def)

    def _visit_node(
        self,
        node: Node,
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
        local_defs: dict[str, list[LocalVarDef]],
        file_globals: set[str],
        var_refs: list[LocalVarRef],
    ) -> frozenset[str]:
        if isinstance(node, ProgramNode):
            last_t = TYPE_ANY
            for stmt in node.statements:
                last_t = self._visit_node(stmt, scope, opts, diagnostics, local_defs, file_globals, var_refs)
            # Analyze any deferred code blocks that were never reached at a call site
            for bid, (blk, def_scope) in list(self._deferred_blocks.items()):
                if bid not in self._visited_block_ids:
                    self._visited_block_ids.add(bid)
                    self._visit_block_with_env(
                        blk, def_scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=True
                    )
            self._check_unused_in_scope(scope, opts, diagnostics)
            return last_t

        if isinstance(node, BlockNode):
            # Standalone / assigned / array-stored code blocks do not inherit outer local scope
            self._visit_block_with_env(
                node, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=True
            )
            return frozenset({"Code"})

        if isinstance(node, ArrayNode):
            for el in node.elements:
                self._visit_node(el, scope, opts, diagnostics, local_defs, file_globals, var_refs)
            return frozenset({"Array"})

        if isinstance(node, LiteralNode):
            if node.kind == "NUMBER":
                return frozenset({"Number"})
            if node.kind == "STRING":
                return frozenset({"String"})
            return TYPE_ANY

        if isinstance(node, ErrorNode):
            return TYPE_ANY

        if isinstance(node, AssignNode):
            target = node.target
            if isinstance(node.value, BlockNode) and id(node.value) in self._sync_called_block_ids:
                # Defer visiting synchronously-called code blocks until their call site(s)
                # so they inherit the caller's dynamic local variable scope (SQF `call` semantics).
                self._deferred_blocks[id(node.value)] = (node.value, scope)
                val_type: frozenset[str] = frozenset({"Code"})
            else:
                val_type = self._visit_node(node.value, scope, opts, diagnostics, local_defs, file_globals, var_refs)
            if target.is_local:
                if node.is_private:
                    vdef = LocalVarDef(
                        target.name, target.line, target.col, target.end_line, target.end_col,
                        "private", inferred_type=val_type,
                    )
                    self._record_def(scope, vdef, local_defs)
                    if isinstance(node.value, BlockNode):
                        scope.code_blocks[target.name.lower()] = [node.value]
                    else:
                        scope.code_blocks[target.name.lower()] = []
                    var_refs.append(
                        LocalVarRef(
                            target.name, target.line, target.col, target.end_line, target.end_col,
                            defn=vdef, inferred_type=val_type, is_definition=True, out_of_scope=False,
                        )
                    )
                else:
                    existing, crossed = scope.lookup(target.name)
                    if existing is None or crossed:
                        if opts.check_missing_private and target.name.lower() not in MAGIC_LOCAL_VARS:
                            diagnostics.append(
                                LintDiagnostic(
                                    target.line, target.col, target.end_line, target.end_col,
                                    f"Local variable '{target.name}' assigned without 'private'",
                                    "warning",
                                    "LNT002",
                                )
                            )
                        vdef = LocalVarDef(
                            target.name, target.line, target.col, target.end_line, target.end_col,
                            "assign", inferred_type=val_type,
                        )
                        self._record_def(scope, vdef, local_defs)
                        if isinstance(node.value, BlockNode):
                            scope.code_blocks[target.name.lower()] = [node.value]
                        else:
                            scope.code_blocks[target.name.lower()] = []
                        var_refs.append(
                            LocalVarRef(
                                target.name, target.line, target.col, target.end_line, target.end_col,
                                defn=vdef, inferred_type=val_type, is_definition=True, out_of_scope=False,
                            )
                        )
                    else:
                        scope.set_type(target.name, val_type, widen=True)
                        if isinstance(node.value, BlockNode):
                            scope.set_code_block(target.name, [node.value])
                        else:
                            scope.set_code_block(target.name, [])
                        var_refs.append(
                            LocalVarRef(
                                target.name, target.line, target.col, target.end_line, target.end_col,
                                defn=existing, inferred_type=val_type, is_definition=False, out_of_scope=False,
                            )
                        )
            else:
                if isinstance(node.value, BlockNode):
                    self._file_global_code_blocks[target.name.lower()] = [node.value]
                else:
                    ret_blks = self._extract_returned_blocks(node.value)
                    if ret_blks:
                        self._file_global_code_blocks[target.name.lower()] = ret_blks
                if self.wiki_db.get_command(target.name.lower()) is None:
                    is_nil_val = (
                        isinstance(node.value, IdentNode)
                        and not node.value.is_local
                        and node.value.name.lower() == "nil"
                    )
                    self._record_global_def(
                        GlobalVarDef(
                            name=target.name,
                            file_path=self._current_file_path,
                            line=target.line,
                            col=target.col,
                            end_line=target.end_line,
                            end_col=target.end_col,
                            kind="assign",
                            inferred_type=val_type,
                            is_nil=is_nil_val,
                        )
                    )
            return TYPE_ANY

        if isinstance(node, IdentNode):
            if not node.is_local and node.name.lower() == "privateall":
                scope.isolate_here(node.line, node.col)
            return self._check_ident(node, scope, opts, diagnostics, file_globals, var_refs)

        if isinstance(node, UnaryNode):
            op_low = node.op.lower()
            self._check_command_case(node.op_token, opts, diagnostics)

            if op_low == "private":
                self._handle_private_unary(
                    node, scope, opts, diagnostics, local_defs, file_globals, var_refs
                )
                return frozenset({"Nothing"})

            if op_low == "params":
                self._handle_params_array(node.operand, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                return frozenset({"Boolean"})

            if op_low == "spawn" and isinstance(node.operand, BlockNode):
                self._visit_block_with_env(
                    node.operand, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=True
                )
                return frozenset({"ScriptHandle"})

            if op_low == "call" and isinstance(node.operand, BlockNode):
                self._visit_block_with_env(
                    node.operand, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                )
                return TYPE_ANY

            if op_low == "waituntil" and isinstance(node.operand, ArrayNode):
                for el in node.operand.elements:
                    if isinstance(el, BlockNode):
                        self._visit_block_with_env(
                            el, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                        )
                    else:
                        self._visit_node(el, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                        if isinstance(el, IdentNode):
                            self._invoke_sync_ident(
                                el, scope, opts, diagnostics, local_defs, file_globals, var_refs
                            )
                return self._check_unary_types(node, frozenset({"Array"}), scope, opts, diagnostics)

            if op_low in {"while", "try", "waituntil", "default", "isnil", "collect3denhistory", "ignore3denhistory"} and isinstance(node.operand, BlockNode):
                if op_low == "isnil":
                    self._in_isnil_depth += 1
                try:
                    self._visit_block_with_env(
                        node.operand, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                    )
                finally:
                    if op_low == "isnil":
                        self._in_isnil_depth -= 1
                return self._check_unary_types(node, frozenset({"Code"}), scope, opts, diagnostics)

            if op_low == "publicvariable" and isinstance(node.operand, LiteralNode) and node.operand.kind == "STRING":
                vname = self._unquote(node.operand.value)
                if vname:
                    self._record_global_def(
                        GlobalVarDef(
                            name=vname,
                            file_path=self._current_file_path,
                            line=node.operand.line,
                            col=node.operand.col,
                            end_line=node.operand.end_line,
                            end_col=node.operand.end_col,
                            kind="publicVariable",
                            inferred_type=TYPE_ANY,
                        )
                    )

            opnd_type = self._visit_node(node.operand, scope, opts, diagnostics, local_defs, file_globals, var_refs)
            if isinstance(node.operand, IdentNode):
                if op_low in {"call", "while", "waituntil", "default", "try", "collect3denhistory", "ignore3denhistory"}:
                    self._invoke_sync_ident(
                        node.operand, scope, opts, diagnostics, local_defs, file_globals, var_refs
                    )
                elif op_low == "spawn":
                    self._invoke_isolated_ident(
                        node.operand, scope, opts, diagnostics, local_defs, file_globals, var_refs
                    )
            return self._check_unary_types(node, opnd_type, scope, opts, diagnostics)

        if isinstance(node, BinaryNode):
            op_low = node.op.lower()
            self._check_command_case(node.op_token, opts, diagnostics)

            # Handle `for ... do { ... }` loop variable scoping
            if op_low == "do":
                for_vars = self._extract_for_loop_vars(node.left)
                loop_scope = _Scope(parent=scope, isolated=False)
                for lv in for_vars:
                    self._record_def(loop_scope, lv, local_defs)

                if self._is_cstyle_for_header(node.left):
                    self._visit_cstyle_for_header(
                        node.left, loop_scope, opts, diagnostics, local_defs, file_globals, var_refs
                    )
                else:
                    left_t = self._visit_node(node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                    self._check_binary_left_type(node, left_t, opts, diagnostics)

                if isinstance(node.right, BlockNode):
                    for stmt in node.right.statements:
                        self._visit_node(stmt, loop_scope, opts, diagnostics, local_defs, file_globals, var_refs)
                    self._check_unused_in_scope(loop_scope, opts, diagnostics)
                else:
                    right_t = self._visit_node(node.right, loop_scope, opts, diagnostics, local_defs, file_globals, var_refs)
                    self._check_binary_right_type(node, right_t, opts, diagnostics)
                return TYPE_ANY

            # Handle `params` binary form: `_arr params ["_a", ["_b", 1]]`
            if op_low == "params":
                self._visit_node(node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                self._handle_params_array(node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                return frozenset({"Boolean"})

            # Handle `spawn` binary form: `[args] spawn { ... }` or `[args] spawn _fn`
            if op_low == "spawn":
                left_t = self._visit_node(node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                if isinstance(node.right, BlockNode):
                    self._visit_block_with_env(
                        node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=True
                    )
                    return frozenset({"ScriptHandle"})
                right_t = self._visit_node(node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                if isinstance(node.right, IdentNode):
                    self._invoke_isolated_ident(
                        node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs
                    )
                return self._check_binary_types(node, left_t, right_t, scope, opts, diagnostics)

            # Handle `if (cond) then { ... }` and `if (cond) then [{ ... }, { ... }]`
            if op_low == "then":
                left_t = self._visit_node(node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                guarded: set[str] = set()
                if isinstance(node.left, UnaryNode) and node.left.op.lower() == "if":
                    guarded = self._extract_non_nil_globals(node.left.operand) - self._isnil_guarded_globals
                self._isnil_guarded_globals.update(guarded)
                try:
                    if isinstance(node.right, BlockNode):
                        self._visit_block_with_env(
                            node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                        )
                        right_t = frozenset({"Code"})
                    elif isinstance(node.right, ArrayNode):
                        for idx, el in enumerate(node.right.elements):
                            if idx > 0 and guarded:
                                self._isnil_guarded_globals.difference_update(guarded)
                            if isinstance(el, BlockNode):
                                self._visit_block_with_env(
                                    el, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                                )
                            else:
                                self._visit_node(el, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                                if isinstance(el, IdentNode):
                                    self._invoke_sync_ident(
                                        el, scope, opts, diagnostics, local_defs, file_globals, var_refs
                                    )
                        right_t = frozenset({"Array"})
                    else:
                        right_t = self._visit_node(node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                        if isinstance(node.right, IdentNode):
                            self._invoke_sync_ident(
                                node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs
                            )
                finally:
                    self._isnil_guarded_globals.difference_update(guarded)
                return self._check_binary_types(node, left_t, right_t, scope, opts, diagnostics)

            # Inline control-flow / lazy boolean ops where both sides may be inline blocks
            if op_low in {"else", "&&", "||", "and", "or"}:
                if isinstance(node.left, BlockNode):
                    self._visit_block_with_env(
                        node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                    )
                    left_t = frozenset({"Code"})
                else:
                    left_t = self._visit_node(node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                    if isinstance(node.left, IdentNode):
                        self._invoke_sync_ident(
                            node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs
                        )
                guarded_and: set[str] = set()
                if op_low in {"&&", "and"}:
                    guarded_and = self._extract_non_nil_globals(node.left) - self._isnil_guarded_globals
                    self._isnil_guarded_globals.update(guarded_and)
                try:
                    if isinstance(node.right, BlockNode):
                        self._visit_block_with_env(
                            node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                        )
                        right_t = frozenset({"Code"})
                    else:
                        right_t = self._visit_node(node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                        if isinstance(node.right, IdentNode):
                            self._invoke_sync_ident(
                                node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs
                            )
                finally:
                    self._isnil_guarded_globals.difference_update(guarded_and)
                return self._check_binary_types(node, left_t, right_t, scope, opts, diagnostics)

            # Inline commands where right operand is a synchronous inline block
            if op_low in {"exitwith", "catch", ":", "select", "apply", "findif", "call", "try", "collect3denhistory"}:
                left_t = self._visit_node(node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                if (
                    op_low == "call"
                    and isinstance(node.right, IdentNode)
                    and node.right.name.lower() in {"cba_fnc_addsetting", "cba_settings_fnc_init"}
                    and isinstance(node.left, ArrayNode)
                    and node.left.elements
                ):
                    first = node.left.elements[0]
                    if isinstance(first, LiteralNode) and first.kind == "STRING":
                        vname = self._unquote(first.value)
                        if vname:
                            stype = TYPE_ANY
                            if len(node.left.elements) >= 2:
                                second = node.left.elements[1]
                                if isinstance(second, LiteralNode) and second.kind == "STRING":
                                    stype = _CBA_SETTING_TYPES.get(self._unquote(second.value).lower(), TYPE_ANY)
                            self._record_global_def(
                                GlobalVarDef(
                                    name=vname,
                                    file_path=self._current_file_path,
                                    line=first.line,
                                    col=first.col,
                                    end_line=first.end_line,
                                    end_col=first.end_col,
                                    kind="CBA_fnc_addSetting",
                                    inferred_type=stype,
                                )
                            )
                if isinstance(node.right, BlockNode):
                    self._visit_block_with_env(
                        node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                    )
                    right_t = frozenset({"Code"})
                else:
                    right_t = self._visit_node(node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                    if isinstance(node.right, IdentNode):
                        self._invoke_sync_ident(
                            node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs
                        )
                return self._check_binary_types(node, left_t, right_t, scope, opts, diagnostics)

            # Inline commands where left operand is a synchronous inline block
            if op_low in {
                "foreach", "foreachreversed", "foreachmember", "foreachmemberagent",
                "foreachmemberteam", "count",
            }:
                if isinstance(node.left, BlockNode):
                    self._visit_block_with_env(
                        node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                    )
                    left_t = frozenset({"Code"})
                else:
                    left_t = self._visit_node(node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                    if isinstance(node.left, IdentNode):
                        self._invoke_sync_ident(
                            node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs
                        )
                right_t = self._visit_node(node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                return self._check_binary_types(node, left_t, right_t, scope, opts, diagnostics)

            # Handle `getOrDefaultCall [key, { ... }]` (inline fallback block)
            if op_low == "getordefaultcall":
                left_t = self._visit_node(node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                if isinstance(node.right, ArrayNode) and len(node.right.elements) >= 2:
                    self._visit_node(node.right.elements[0], scope, opts, diagnostics, local_defs, file_globals, var_refs)
                    code_arg = node.right.elements[1]
                    if isinstance(code_arg, BlockNode):
                        self._visit_block_with_env(
                            code_arg, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                        )
                    else:
                        self._visit_node(code_arg, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                        if isinstance(code_arg, IdentNode):
                            self._invoke_sync_ident(
                                code_arg, scope, opts, diagnostics, local_defs, file_globals, var_refs
                            )
                    for extra in node.right.elements[2:]:
                        self._visit_node(extra, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                    right_t = frozenset({"Array"})
                else:
                    right_t = self._visit_node(node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                return self._check_binary_types(node, left_t, right_t, scope, opts, diagnostics)

            # Handle `addEventHandler ["...", { ... }]` / `addMissionEventHandler`
            if op_low in {"addeventhandler", "addmissioneventhandler", "addmpeventhandler"}:
                left_t = self._visit_node(node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                if isinstance(node.right, ArrayNode) and len(node.right.elements) >= 2:
                    self._visit_node(node.right.elements[0], scope, opts, diagnostics, local_defs, file_globals, var_refs)
                    code_arg = node.right.elements[1]
                    if isinstance(code_arg, BlockNode):
                        self._visit_block_with_env(
                            code_arg, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=True
                        )
                    else:
                        self._visit_node(code_arg, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                        if isinstance(code_arg, IdentNode):
                            self._invoke_isolated_ident(
                                code_arg, scope, opts, diagnostics, local_defs, file_globals, var_refs
                            )
                    for extra in node.right.elements[2:]:
                        self._visit_node(extra, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                    right_t = frozenset({"Array"})
                else:
                    right_t = self._visit_node(node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs)
                return self._check_binary_types(node, left_t, right_t, scope, opts, diagnostics)

            # Handle `for [{_i = 0}, ...]` / `from` / `to` / `step` and all other binary ops
            left_t = self._visit_node(node.left, scope, opts, diagnostics, local_defs, file_globals, var_refs)
            right_t = self._visit_node(node.right, scope, opts, diagnostics, local_defs, file_globals, var_refs)
            if (
                op_low == "setvariable"
                and isinstance(node.left, IdentNode)
                and node.left.name.lower() in {"missionnamespace", "uinamespace", "profilenamespace", "localnamespace"}
                and isinstance(node.right, ArrayNode)
                and node.right.elements
            ):
                first = node.right.elements[0]
                if isinstance(first, LiteralNode) and first.kind == "STRING":
                    vname = self._unquote(first.value)
                    if vname:
                        val_node = node.right.elements[1] if len(node.right.elements) >= 2 else None
                        val_type = (
                            self._quick_node_type(val_node, scope)
                            if val_node is not None
                            else TYPE_ANY
                        )
                        is_nil_val = (
                            isinstance(val_node, IdentNode)
                            and not val_node.is_local
                            and val_node.name.lower() == "nil"
                        )
                        self._record_global_def(
                            GlobalVarDef(
                                name=vname,
                                file_path=self._current_file_path,
                                line=first.line,
                                col=first.col,
                                end_line=first.end_line,
                                end_col=first.end_col,
                                kind="setVariable",
                                inferred_type=val_type,
                                namespace=node.left.name,
                                is_nil=is_nil_val,
                            )
                        )
            return self._check_binary_types(node, left_t, right_t, scope, opts, diagnostics)

        return TYPE_ANY

    def _invoke_sync_ident(
        self,
        ident: IdentNode,
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
        local_defs: dict[str, list[LocalVarDef]],
        file_globals: set[str],
        var_refs: list[LocalVarRef],
    ) -> None:
        """Analyze synchronously invoked code variable (e.g. `call _fn`, `|| GVAR(code)`) with caller scope."""
        low = ident.name.lower()
        if ident.is_local:
            blocks = scope.get_code_block(ident.name)
        else:
            if self.wiki_db.get_command(low) is not None:
                return
            visible = scope.visible_locals()
            self._sync_call_sites.setdefault(low, []).append(visible)
            blocks = self._file_global_code_blocks.get(low, ())
        if not blocks:
            return
        caller_sig = frozenset(scope.visible_locals().items())
        for blk in blocks:
            bid = id(blk)
            if bid in self._active_called_blocks:
                continue
            memo_key = (bid, id(scope), caller_sig)
            if memo_key in self._called_block_memo:
                continue
            self._called_block_memo.add(memo_key)
            self._visited_block_ids.add(bid)
            self._active_called_blocks.add(bid)
            try:
                self._visit_block_with_env(
                    blk, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=False
                )
            finally:
                self._active_called_blocks.discard(bid)

    def _invoke_isolated_ident(
        self,
        ident: IdentNode,
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
        local_defs: dict[str, list[LocalVarDef]],
        file_globals: set[str],
        var_refs: list[LocalVarRef],
    ) -> None:
        """Analyze async/isolated invoked code variable (e.g. `spawn _fn`, `addEventHandler`)."""
        if not ident.is_local:
            return
        blocks = scope.get_code_block(ident.name)
        for blk in blocks:
            bid = id(blk)
            if bid in self._active_called_blocks:
                continue
            self._visited_block_ids.add(bid)
            self._active_called_blocks.add(bid)
            try:
                self._visit_block_with_env(
                    blk, scope, opts, diagnostics, local_defs, file_globals, var_refs, isolated=True
                )
            finally:
                self._active_called_blocks.discard(bid)

    def _visit_block_with_env(
        self,
        block: BlockNode,
        parent_scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
        local_defs: dict[str, list[LocalVarDef]],
        file_globals: set[str],
        var_refs: list[LocalVarRef],
        isolated: bool,
    ) -> None:
        owner_global = getattr(self, "_block_owner_global", {}).get(id(block))
        effective_parent = parent_scope
        effective_isolated = isolated
        if isolated and owner_global:
            ext_caller_locals = self.config_registry.get_sync_call_locals(owner_global)
            if ext_caller_locals:
                ext_scope = _Scope(parent=parent_scope, isolated=True)
                for mv in MAGIC_LOCAL_VARS:
                    ext_scope.declare(
                        LocalVarDef(
                            mv, block.line, block.col, block.line, block.col,
                            "implicit", inferred_type=MAGIC_LOCAL_TYPES.get(mv, TYPE_ANY),
                        )
                    )
                for vlow, vtype in ext_caller_locals.items():
                    ext_scope.declare(
                        LocalVarDef(vlow, block.line, block.col, block.line, block.col, "implicit", inferred_type=vtype)
                    )
                effective_parent = ext_scope
                effective_isolated = False

        child = _Scope(parent=effective_parent, isolated=effective_isolated)
        if effective_isolated:
            for mv in MAGIC_LOCAL_VARS:
                child.declare(
                    LocalVarDef(
                        mv, block.line, block.col, block.line, block.col,
                        "implicit", inferred_type=MAGIC_LOCAL_TYPES.get(mv, TYPE_ANY),
                    )
                )
        if id(block) in getattr(self, "_ace_action_blocks", ()):
            for mv, mtype in (
                ("_target", frozenset({"Object"})),
                ("_player", frozenset({"Object"})),
                ("_actionParams", TYPE_ANY),
            ):
                child.declare(
                    LocalVarDef(mv, block.line, block.col, block.line, block.col, "implicit", inferred_type=mtype)
                )
        if id(block) in getattr(self, "_hmo_method_blocks", ()):
            child.declare(
                LocalVarDef(
                    "_self", block.line, block.col, block.line, block.col,
                    "implicit", inferred_type=frozenset({"HashMap"}),
                )
            )
        for ipw_line, ipw_names in getattr(self, "_ignore_private_warnings", ()):
            if block.line <= ipw_line <= block.end_line:
                for vname in ipw_names:
                    child.declare(
                        LocalVarDef(vname, ipw_line, 0, ipw_line, 0, "implicit", inferred_type=TYPE_ANY)
                    )
        for stmt in block.statements:
            self._visit_node(stmt, child, opts, diagnostics, local_defs, file_globals, var_refs)
        self._check_unused_in_scope(child, opts, diagnostics)

    def _handle_private_unary(
        self,
        node: UnaryNode,
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
        local_defs: dict[str, list[LocalVarDef]],
        file_globals: set[str],
        var_refs: list[LocalVarRef],
    ) -> None:
        operand = node.operand
        if isinstance(operand, LiteralNode) and operand.kind == "STRING":
            vname = self._unquote(operand.value)
            if vname:
                if not vname.startswith("_"):
                    diagnostics.append(
                        LintDiagnostic(
                            operand.line, operand.col, operand.end_line, operand.end_col,
                            f"Private variable '{vname}' must start with '_'",
                            "error",
                            "SYN004",
                        )
                    )
                else:
                    self._record_def(
                        scope,
                        LocalVarDef(
                            vname, operand.line, operand.col, operand.end_line, operand.end_col, "private"
                        ),
                        local_defs,
                    )
        elif isinstance(operand, ArrayNode):
            for el in operand.elements:
                if isinstance(el, LiteralNode) and el.kind == "STRING":
                    vname = self._unquote(el.value)
                    if vname:
                        if not vname.startswith("_"):
                            diagnostics.append(
                                LintDiagnostic(
                                    el.line, el.col, el.end_line, el.end_col,
                                    f"Private variable '{vname}' must start with '_'",
                                    "error",
                                    "SYN004",
                                )
                            )
                        else:
                            self._record_def(
                                scope,
                                LocalVarDef(vname, el.line, el.col, el.end_line, el.end_col, "private"),
                                local_defs,
                            )
                else:
                    el_type = self._visit_node(
                        el, scope, opts, diagnostics, local_defs, file_globals, var_refs
                    )
                    if not _types_compatible(el_type, ["String"]):
                        self._emit_type_error(
                            el,
                            f"Type mismatch for 'private' array element: expected String, got {_format_type_set(el_type)}",
                            opts,
                            diagnostics,
                        )
        else:
            if isinstance(operand, IdentNode) and operand.is_local:
                defn, _ = scope.lookup(operand.name)
                if defn is None or defn.kind == "implicit":
                    diagnostics.append(
                        LintDiagnostic(
                            operand.line, operand.col, operand.end_line, operand.end_col,
                            f"Invalid declaration 'private {operand.name}': use 'private \"{operand.name}\"' or 'private {operand.name} = ...'",
                            "error",
                            "SYN005",
                        )
                    )
                    return
            opnd_type = self._visit_node(
                operand, scope, opts, diagnostics, local_defs, file_globals, var_refs
            )
            self._check_unary_types(node, opnd_type, scope, opts, diagnostics)

    def _handle_params_array(
        self,
        operand: Node,
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
        local_defs: dict[str, list[LocalVarDef]],
        file_globals: set[str],
        var_refs: list[LocalVarRef],
    ) -> None:
        if not isinstance(operand, ArrayNode):
            self._visit_node(operand, scope, opts, diagnostics, local_defs, file_globals, var_refs)
            return

        for el in operand.elements:
            if isinstance(el, LiteralNode) and el.kind == "STRING":
                vname = self._unquote(el.value)
                if vname:  # empty string "" skips a param in SQF
                    if not vname.startswith("_"):
                        diagnostics.append(
                            LintDiagnostic(
                                el.line, el.col, el.end_line, el.end_col,
                                f"Param variable '{vname}' must start with '_'",
                                "error",
                                "LNT005",
                            )
                        )
                    else:
                        self._record_def(
                            scope,
                            LocalVarDef(vname, el.line, el.col, el.end_line, el.end_col, "params"),
                            local_defs,
                        )
            elif isinstance(el, ArrayNode) and el.elements:
                first = el.elements[0]
                if isinstance(first, LiteralNode) and first.kind == "STRING":
                    vname = self._unquote(first.value)
                    if vname:
                        if not vname.startswith("_"):
                            diagnostics.append(
                                LintDiagnostic(
                                    first.line, first.col, first.end_line, first.end_col,
                                    f"Param variable '{vname}' must start with '_'",
                                    "error",
                                    "LNT005",
                                )
                            )
                        else:
                            inferred = TYPE_ANY
                            if len(el.elements) >= 3:
                                inferred = self._infer_params_sample_types(el.elements[2])
                            self._record_def(
                                scope,
                                LocalVarDef(
                                    vname, first.line, first.col, first.end_line, first.end_col,
                                    "params", inferred_type=inferred,
                                ),
                                local_defs,
                            )
                for rest in el.elements[1:]:
                    self._visit_node(rest, scope, opts, diagnostics, local_defs, file_globals, var_refs)
            else:
                self._visit_node(el, scope, opts, diagnostics, local_defs, file_globals, var_refs)

    def _extract_for_loop_vars(self, left: Node) -> list[LocalVarDef]:
        """Extract loop variable(s) from `for "_i" from ...`."""
        vars_found: list[LocalVarDef] = []
        # Walk down binary chain (from / to / step) to find Unary("for", ...)
        cur: Node | None = left
        while isinstance(cur, BinaryNode):
            cur = cur.left
        if isinstance(cur, UnaryNode) and cur.op.lower() == "for":
            opnd = cur.operand
            if isinstance(opnd, LiteralNode) and opnd.kind == "STRING":
                vname = self._unquote(opnd.value)
                if vname.startswith("_"):
                    vars_found.append(
                        LocalVarDef(
                            vname, opnd.line, opnd.col, opnd.end_line, opnd.end_col,
                            "for", inferred_type=frozenset({"Number"}),
                        )
                    )
        return vars_found

    @staticmethod
    def _is_cstyle_for_header(node: Node) -> bool:
        return (
            isinstance(node, UnaryNode)
            and node.op.lower() == "for"
            and isinstance(node.operand, ArrayNode)
        )

    def _visit_cstyle_for_header(
        self,
        node: Node,
        loop_scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
        local_defs: dict[str, list[LocalVarDef]],
        file_globals: set[str],
        var_refs: list[LocalVarRef],
    ) -> None:
        if not isinstance(node, UnaryNode) or not isinstance(node.operand, ArrayNode):
            return
        for el in node.operand.elements:
            if isinstance(el, BlockNode):
                for stmt in el.statements:
                    self._visit_node(stmt, loop_scope, opts, diagnostics, local_defs, file_globals, var_refs)
            else:
                self._visit_node(el, loop_scope, opts, diagnostics, local_defs, file_globals, var_refs)

    def _check_ident(
        self,
        node: IdentNode,
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
        file_globals: set[str],
        var_refs: list[LocalVarRef],
    ) -> frozenset[str]:
        if node.is_local:
            defn, crossed = scope.lookup(node.name)
            if defn is None:
                if getattr(self, "_in_isnil_depth", 0) == 0:
                    diagnostics.append(
                        LintDiagnostic(
                            node.line, node.col, node.end_line, node.end_col,
                            f"Undefined local variable '{node.name}'",
                            "error",
                            "LNT001",
                        )
                    )
                var_refs.append(
                    LocalVarRef(
                        node.name, node.line, node.col, node.end_line, node.end_col,
                        defn=None, inferred_type=TYPE_ANY, is_definition=False, out_of_scope=False,
                    )
                )
                return TYPE_ANY
            if crossed:
                diagnostics.append(
                    LintDiagnostic(
                        node.line, node.col, node.end_line, node.end_col,
                        f"Local variable '{node.name}' is defined in an outer scope (line {defn.line + 1}) and is not accessible in this code block (pass via arguments or declare it inside this scope)",
                        "error",
                        "LNT006",
                    )
                )
                var_refs.append(
                    LocalVarRef(
                        node.name, node.line, node.col, node.end_line, node.end_col,
                        defn=defn, inferred_type=TYPE_ANY, is_definition=False, out_of_scope=True,
                    )
                )
                return TYPE_ANY
            scope.mark_used(node.name)
            cur_type = scope.get_type(node.name)
            var_refs.append(
                LocalVarRef(
                    node.name, node.line, node.col, node.end_line, node.end_col,
                    defn=defn, inferred_type=cur_type, is_definition=False, out_of_scope=False,
                )
            )
            return cur_type

        low = node.name.lower()
        cmd = self.wiki_db.get_command(low)
        if cmd is not None:
            canonical_name = cmd.name.replace(" ", "_")
            if opts.check_command_case and node.name != canonical_name:
                diagnostics.append(
                    LintDiagnostic(
                        node.line, node.col, node.end_line, node.end_col,
                        f"Command casing '{node.name}' differs from wiki canonical '{canonical_name}'",
                        "info",
                        "LNT003",
                    )
                )
            if low == "nil":
                return TYPE_ANY
            nular_rets: set[str] = set()
            for sig in cmd.typed_signatures:
                if sig.get("arity") == "nular":
                    nular_rets.update(sig.get("ret") or ())
            return frozenset(nular_rets) if nular_rets else TYPE_ANY

        if self.wiki_db.get_function(low) is not None:
            return frozenset({"Code"})
        if self.config_registry.get_function(low) is not None:
            return frozenset({"Code"})
        if self.config_registry.get_custom_command(low) is not None:
            return TYPE_ANY
        if low in MAGIC_GLOBAL_VARS or low in file_globals:
            return self._get_global_type(low)
        if self.config_registry.is_workspace_global(low):
            return self._get_global_type(low)
        if low in opts.ignored_globals or low in getattr(self, "_isnil_guarded_globals", ()):
            return TYPE_ANY

        if opts.unknown_global_severity != "off" and getattr(self, "_in_isnil_depth", 0) == 0:
            diagnostics.append(
                LintDiagnostic(
                    node.line, node.col, node.end_line, node.end_col,
                    f"Unknown global identifier or function '{node.name}'",
                    opts.unknown_global_severity,
                    "LNT004",
                )
            )
        return TYPE_ANY

    def _infer_params_sample_types(self, sample_node: Node) -> frozenset[str]:
        """Infer expected SQF types from a `params` type-sample array like `[0, ""]`."""
        if not isinstance(sample_node, ArrayNode) or not sample_node.elements:
            return TYPE_ANY
        inferred: set[str] = set()
        for el in sample_node.elements:
            el_types: set[str] = set()
            if isinstance(el, LiteralNode):
                if el.kind == "NUMBER":
                    el_types.add("Number")
                elif el.kind == "STRING":
                    el_types.add("String")
            elif isinstance(el, ArrayNode):
                el_types.add("Array")
            elif isinstance(el, BlockNode):
                el_types.add("Code")
            elif isinstance(el, UnaryNode):
                op_low = el.op.lower()
                if op_low in {"+", "-"}:
                    el_types.add("Number")
                elif op_low in {"!", "not"}:
                    el_types.add("Boolean")
                else:
                    cmd = self.wiki_db.get_command(op_low)
                    if cmd:
                        for sig in cmd.typed_signatures:
                            if sig.get("arity") == "unary":
                                el_types.update(sig.get("ret") or ())
            elif isinstance(el, IdentNode):
                if el.name.lower() == "nil":
                    return TYPE_ANY
                cmd = self.wiki_db.get_command(el.name)
                if cmd:
                    for sig in cmd.typed_signatures:
                        if sig.get("arity") == "nular":
                            el_types.update(sig.get("ret") or ())
            if not el_types or "Anything" in el_types:
                return TYPE_ANY
            inferred.update(el_types)
        if not inferred or "Anything" in inferred:
            return TYPE_ANY
        return frozenset(inferred)

    def _emit_type_error(
        self,
        node: Node,
        message: str,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
    ) -> None:
        if opts.type_check_severity == "off":
            return
        diagnostics.append(
            LintDiagnostic(
                node.line, node.col, node.end_line, node.end_col,
                message,
                opts.type_check_severity,
                "LNT008",
            )
        )

    def _check_tuple_elements(
        self,
        arr: ArrayNode,
        matched_sigs: list[dict[str, Any]],
        label: str,
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
    ) -> None:
        """Check literal array elements against tuple signatures when all matched sigs share a tuple."""
        tuples = [s["right_tuple"] for s in matched_sigs if "right_tuple" in s]
        if not tuples or len(tuples) != len(matched_sigs):
            return
        # Collect elem types per index across all matching tuple overloads
        for idx, el_node in enumerate(arr.elements):
            el_type = self._quick_node_type(el_node, scope)
            if "Anything" in el_type:
                continue
            allowed_at_idx: set[str] = set()
            has_spec = False
            for tup in tuples:
                elems = tup.get("elems") or []
                if idx < len(elems):
                    has_spec = True
                    allowed_at_idx.update(elems[idx].get("types") or ())
                elif tup.get("max") is None and elems:
                    has_spec = True
                    allowed_at_idx.update(elems[-1].get("types") or ())
            if has_spec and allowed_at_idx and not _types_compatible(el_type, allowed_at_idx):
                self._emit_type_error(
                    el_node,
                    f"Type mismatch for '{label}' argument {idx}: expected {_format_type_set(allowed_at_idx)}, got {_format_type_set(el_type)}",
                    opts,
                    diagnostics,
                )

    def _quick_node_type(self, node: Node, scope: _Scope) -> frozenset[str]:
        """Lightweight non-mutating type lookup for array elements."""
        if isinstance(node, LiteralNode):
            if node.kind == "NUMBER":
                return frozenset({"Number"})
            if node.kind == "STRING":
                return frozenset({"String"})
        elif isinstance(node, ArrayNode):
            return frozenset({"Array"})
        elif isinstance(node, BlockNode):
            return frozenset({"Code"})
        elif isinstance(node, IdentNode):
            if node.is_local:
                return scope.get_type(node.name)
            low = node.name.lower()
            if low == "nil":
                return TYPE_ANY
            cmd = self.wiki_db.get_command(low)
            if cmd:
                rets: set[str] = set()
                for s in cmd.typed_signatures:
                    if s.get("arity") == "nular":
                        rets.update(s.get("ret") or ())
                return frozenset(rets) if rets else TYPE_ANY
            if self.wiki_db.get_function(low) or self.config_registry.get_function(low):
                return frozenset({"Code"})
            if (
                low in MAGIC_GLOBAL_VARS
                or low in getattr(self, "_file_globals", ())
                or self.config_registry.is_workspace_global(low)
            ):
                return self._get_global_type(low)
        elif isinstance(node, UnaryNode):
            cmd = self.wiki_db.get_command(node.op)
            if cmd:
                rets = set()
                for s in cmd.typed_signatures:
                    if s.get("arity") == "unary":
                        rets.update(s.get("ret") or ())
                return frozenset(rets) if rets else TYPE_ANY
        elif isinstance(node, BinaryNode):
            op_low = node.op.lower()
            if op_low == "call" and isinstance(node.right, IdentNode):
                fn = self.wiki_db.get_function(node.right.name)
                if fn:
                    rets = set()
                    for s in fn.typed_signatures:
                        rets.update(s.get("ret") or ())
                    return frozenset(rets) if rets else TYPE_ANY
            cmd = self.wiki_db.get_command(op_low)
            if cmd:
                rets = set()
                for s in cmd.typed_signatures:
                    if s.get("arity") == "binary":
                        rets.update(s.get("ret") or ())
                return frozenset(rets) if rets else TYPE_ANY
        return TYPE_ANY

    def _check_unary_types(
        self,
        node: UnaryNode,
        opnd_type: frozenset[str],
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
    ) -> frozenset[str]:
        op_low = node.op.lower()
        # `call fn` / `spawn fn`: check wiki function unary sig if present
        if op_low in {"call", "spawn"} and isinstance(node.operand, IdentNode):
            fn = self.wiki_db.get_function(node.operand.name)
            if fn and fn.typed_signatures:
                rets: set[str] = set()
                for s in fn.typed_signatures:
                    rets.update(s.get("ret") or ())
                if op_low == "spawn":
                    return frozenset({"ScriptHandle"})
                return frozenset(rets) if rets else TYPE_ANY

        cmd = self.wiki_db.get_command(op_low)
        if not cmd or not cmd.typed_signatures:
            return TYPE_ANY

        unary_sigs = [s for s in cmd.typed_signatures if s.get("arity") == "unary"]
        if not unary_sigs:
            return TYPE_ANY

        matched = [s for s in unary_sigs if _types_compatible(opnd_type, s.get("right") or ["Anything"])]
        if not matched:
            expected: set[str] = set()
            for s in unary_sigs:
                expected.update(s.get("right") or ())
            self._emit_type_error(
                node.operand,
                f"Type mismatch for '{cmd.name}': expected {_format_type_set(expected)}, got {_format_type_set(opnd_type)}",
                opts,
                diagnostics,
            )
            rets = set()
            for s in unary_sigs:
                rets.update(s.get("ret") or ())
            return frozenset(rets) if rets else TYPE_ANY

        if isinstance(node.operand, ArrayNode):
            self._check_tuple_elements(node.operand, matched, cmd.name, scope, opts, diagnostics)

        rets = set()
        for s in matched:
            rets.update(s.get("ret") or ())
        return frozenset(rets) if rets else TYPE_ANY

    def _check_binary_left_type(
        self,
        node: BinaryNode,
        left_t: frozenset[str],
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
    ) -> None:
        op_low = node.op.lower()
        if op_low == "do":
            allowed = {"WhileType", "WithType", "ForType", "SwitchType"}
            if not _types_compatible(left_t, allowed):
                self._emit_type_error(
                    node.left,
                    f"Type mismatch for left operand of 'do': expected {_format_type_set(allowed)}, got {_format_type_set(left_t)}",
                    opts,
                    diagnostics,
                )
            return
        cmd = self.wiki_db.get_command(op_low)
        if not cmd:
            return
        bin_sigs = [s for s in cmd.typed_signatures if s.get("arity") == "binary"]
        if not bin_sigs:
            return
        if not any(_types_compatible(left_t, s.get("left") or ["Anything"]) for s in bin_sigs):
            exp = {t for s in bin_sigs for t in (s.get("left") or ())}
            self._emit_type_error(
                node.left,
                f"Type mismatch for left operand of '{cmd.name}': expected {_format_type_set(exp)}, got {_format_type_set(left_t)}",
                opts,
                diagnostics,
            )

    def _check_binary_right_type(
        self,
        node: BinaryNode,
        right_t: frozenset[str],
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
    ) -> None:
        cmd = self.wiki_db.get_command(node.op.lower())
        if not cmd:
            return
        bin_sigs = [s for s in cmd.typed_signatures if s.get("arity") == "binary"]
        if not bin_sigs:
            return
        if not any(_types_compatible(right_t, s.get("right") or ["Anything"]) for s in bin_sigs):
            exp = {t for s in bin_sigs for t in (s.get("right") or ())}
            self._emit_type_error(
                node.right,
                f"Type mismatch for right operand of '{cmd.name}': expected {_format_type_set(exp)}, got {_format_type_set(right_t)}",
                opts,
                diagnostics,
            )

    def _check_cba_notify_line(
        self,
        elements: list[Node],
        label: str,
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
    ) -> None:
        """Validate a single CBA_fnc_notify line tuple: [text, size?, color?]."""
        specs: tuple[tuple[str, set[str]], ...] = (
            ("text", {"Number", "String"}),
            ("size", {"Number"}),
            ("color", {"Array"}),
        )
        for idx, el_node in enumerate(elements):
            el_type = self._quick_node_type(el_node, scope)
            if idx < len(specs):
                field_name, allowed = specs[idx]
                if "Anything" not in el_type and not _types_compatible(el_type, allowed):
                    self._emit_type_error(
                        el_node,
                        f"Type mismatch for '{label}' {field_name} (argument {idx}): expected {_format_type_set(allowed)}, got {_format_type_set(el_type)}",
                        opts,
                        diagnostics,
                    )
                elif idx == 2 and isinstance(el_node, ArrayNode):
                    for c_idx, c_node in enumerate(el_node.elements):
                        c_type = self._quick_node_type(c_node, scope)
                        if "Anything" not in c_type and not _types_compatible(c_type, ["Number"]):
                            self._emit_type_error(
                                c_node,
                                f"Type mismatch for '{label}' color component {c_idx}: expected Number, got {_format_type_set(c_type)}",
                                opts,
                                diagnostics,
                            )
            else:
                self._emit_type_error(
                    el_node,
                    f"Unexpected extra argument {idx} in '{label}' line (expected at most [text, size, color])",
                    opts,
                    diagnostics,
                )

    def _check_cba_notify(
        self,
        left_node: Node,
        left_t: frozenset[str],
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
    ) -> None:
        """Validate variadic CBA_fnc_notify calls:
        - "text" / 123
        - [text, size?, color?, skippable?]
        - [[text, size?, color?], ..., skippable?]
        """
        top_allowed = {"Array", "Number", "String"}
        if not _types_compatible(left_t, top_allowed):
            self._emit_type_error(
                left_node,
                f"Type mismatch calling 'CBA_fnc_notify': expected {_format_type_set(top_allowed)}, got {_format_type_set(left_t)}",
                opts,
                diagnostics,
            )
            return

        if not isinstance(left_node, ArrayNode) or not left_node.elements:
            return

        elems = list(left_node.elements)
        first = elems[0]
        first_t = self._quick_node_type(first, scope)

        is_multiline = isinstance(first, ArrayNode) or (
            "Anything" not in first_t
            and _types_compatible(first_t, ["Array"])
            and not _types_compatible(first_t, ["String", "Number"])
        )

        if is_multiline:
            last_idx = len(elems) - 1
            for idx, el_node in enumerate(elems):
                el_type = self._quick_node_type(el_node, scope)
                if isinstance(el_node, ArrayNode):
                    self._check_cba_notify_line(
                        el_node.elements, f"CBA_fnc_notify line {idx}", scope, opts, diagnostics
                    )
                elif idx == last_idx:
                    allowed_last = {"Array", "Boolean", "Number", "String"}
                    if "Anything" not in el_type and not _types_compatible(el_type, allowed_last):
                        self._emit_type_error(
                            el_node,
                            f"Type mismatch for 'CBA_fnc_notify' argument {idx}: expected {_format_type_set(allowed_last)}, got {_format_type_set(el_type)}",
                            opts,
                            diagnostics,
                        )
                else:
                    allowed_mid = {"Array", "Number", "String"}
                    if "Anything" not in el_type and not _types_compatible(el_type, allowed_mid):
                        self._emit_type_error(
                            el_node,
                            f"Type mismatch for 'CBA_fnc_notify' line {idx}: expected {_format_type_set(allowed_mid)}, got {_format_type_set(el_type)}",
                            opts,
                            diagnostics,
                        )
            return

        line_elems = elems
        if len(line_elems) >= 2:
            last_t = self._quick_node_type(line_elems[-1], scope)
            if (
                "Anything" not in last_t
                and _types_compatible(last_t, ["Boolean"])
                and not _types_compatible(last_t, ["Number", "String", "Array"])
            ):
                line_elems = line_elems[:-1]
        self._check_cba_notify_line(line_elems, "CBA_fnc_notify", scope, opts, diagnostics)

    def _check_binary_types(
        self,
        node: BinaryNode,
        left_t: frozenset[str],
        right_t: frozenset[str],
        scope: _Scope,
        opts: AnalyzerOptions,
        diagnostics: list[LintDiagnostic],
    ) -> frozenset[str]:
        op_low = node.op.lower()

        # Check `[args] call fn` / `[args] spawn fn` against HEMTT wiki function signatures
        if op_low in {"call", "spawn"} and isinstance(node.right, IdentNode):
            fn = self.wiki_db.get_function(node.right.name)
            if fn and fn.name.lower() == "cba_fnc_notify":
                self._check_cba_notify(node.left, left_t, scope, opts, diagnostics)
                return frozenset({"ScriptHandle"}) if op_low == "spawn" else frozenset({"Nothing"})
            if fn and fn.typed_signatures:
                fn_sigs = list(fn.typed_signatures)

                def _fn_accepted_types(sig: dict[str, Any]) -> list[str]:
                    accepted = list(sig.get("right") or ["Anything"])
                    rt = sig.get("right_tuple")
                    # In Arma 3 SQF, functions using `params` (or single-arg functions) accept
                    # a single argument directly without wrapping it in an array when min <= 1.
                    if rt and rt.get("min", 0) <= 1 and rt.get("elems"):
                        for t in rt["elems"][0].get("types") or ():
                            if t not in accepted:
                                accepted.append(t)
                    return accepted

                matched_fn = [
                    s for s in fn_sigs if _types_compatible(left_t, _fn_accepted_types(s))
                ]
                if not matched_fn:
                    exp = {t for s in fn_sigs for t in _fn_accepted_types(s)}
                    self._emit_type_error(
                        node.left,
                        f"Type mismatch calling '{fn.name}': expected {_format_type_set(exp)}, got {_format_type_set(left_t)}",
                        opts,
                        diagnostics,
                    )
                elif isinstance(node.left, ArrayNode):
                    # If the single argument itself can be an Array (e.g. `[0,0,0] call CBA_fnc_getPos`),
                    # don't treat the array literal's elements as a positional parameter tuple.
                    direct_array_arg = any(
                        (s.get("right_tuple") or {}).get("min", 0) <= 1
                        and bool((s.get("right_tuple") or {}).get("elems"))
                        and "Array" in (((s.get("right_tuple") or {}).get("elems")[0]).get("types") or ())
                        for s in matched_fn
                    )
                    if not direct_array_arg:
                        self._check_tuple_elements(node.left, matched_fn, fn.name, scope, opts, diagnostics)

                if op_low == "spawn":
                    return frozenset({"ScriptHandle"})
                rets = {t for s in (matched_fn or fn_sigs) for t in (s.get("ret") or ())}
                return frozenset(rets) if rets else TYPE_ANY

        cmd = self.wiki_db.get_command(op_low)
        if not cmd or not cmd.typed_signatures:
            return TYPE_ANY

        bin_sigs = [s for s in cmd.typed_signatures if s.get("arity") == "binary"]
        if not bin_sigs:
            return TYPE_ANY

        matched = [
            s
            for s in bin_sigs
            if _types_compatible(left_t, s.get("left") or ["Anything"])
            and _types_compatible(right_t, s.get("right") or ["Anything"])
        ]

        if not matched:
            left_matches = [s for s in bin_sigs if _types_compatible(left_t, s.get("left") or ["Anything"])]
            right_matches = [s for s in bin_sigs if _types_compatible(right_t, s.get("right") or ["Anything"])]
            if not left_matches:
                exp_l = {t for s in bin_sigs for t in (s.get("left") or ())}
                self._emit_type_error(
                    node.left,
                    f"Type mismatch for left operand of '{cmd.name}': expected {_format_type_set(exp_l)}, got {_format_type_set(left_t)}",
                    opts,
                    diagnostics,
                )
            elif not right_matches:
                exp_r = {t for s in left_matches for t in (s.get("right") or ())}
                self._emit_type_error(
                    node.right,
                    f"Type mismatch for right operand of '{cmd.name}': expected {_format_type_set(exp_r)}, got {_format_type_set(right_t)}",
                    opts,
                    diagnostics,
                )
            else:
                self._emit_type_error(
                    node,
                    f"Incompatible operand types for '{cmd.name}': got {_format_type_set(left_t)} and {_format_type_set(right_t)}",
                    opts,
                    diagnostics,
                )
            rets = {t for s in bin_sigs for t in (s.get("ret") or ())}
            return frozenset(rets) if rets else TYPE_ANY

        if isinstance(node.right, ArrayNode):
            self._check_tuple_elements(node.right, matched, cmd.name, scope, opts, diagnostics)

        rets = {t for s in matched for t in (s.get("ret") or ())}
        return frozenset(rets) if rets else TYPE_ANY

    def _check_command_case(
        self, tok: Token, opts: AnalyzerOptions, diagnostics: list[LintDiagnostic]
    ) -> None:
        if not opts.check_command_case or tok.kind != "IDENT":
            return
        cmd = self.wiki_db.get_command(tok.value)
        if cmd is not None:
            canonical_name = cmd.name.replace(" ", "_")
            if tok.value != canonical_name:
                diagnostics.append(
                    LintDiagnostic(
                        tok.line, tok.col, tok.end_line, tok.end_col,
                        f"Command casing '{tok.value}' differs from wiki canonical '{canonical_name}'",
                        "info",
                        "LNT003",
                    )
                )

    @staticmethod
    def _check_unused_in_scope(
        scope: _Scope, opts: AnalyzerOptions, diagnostics: list[LintDiagnostic]
    ) -> None:
        if not opts.check_unused_locals:
            return
        for low, vdef in scope.vars.items():
            if vdef.kind == "implicit" or low in MAGIC_LOCAL_VARS:
                continue
            if low not in scope.used and vdef.line >= 0:
                diagnostics.append(
                    LintDiagnostic(
                        vdef.line, vdef.col, vdef.end_line, vdef.end_col,
                        f"Unused local variable '{vdef.name}'",
                        "hint",
                        "LNT007",
                    )
                )

    @staticmethod
    def _unquote(s: str) -> str:
        if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
            q = s[0]
            return s[1:-1].replace(q + q, q)
        return s
