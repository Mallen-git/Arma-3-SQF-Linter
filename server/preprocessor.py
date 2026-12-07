"""SQF preprocessor: handles #include, #define, #undef, #ifdef/#ifndef/#else/#endif,
line continuations, and source-position tracking.
"""

from __future__ import annotations

import ast
import operator
import os
import re
try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable


@dataclass
class SourceLoc:
    line: int  # 0-based line in original document
    col: int   # 0-based column in original document
    end_line: int
    end_col: int


@dataclass
class PreprocessorDiagnostic:
    line: int
    col: int
    end_line: int
    end_col: int
    message: str
    severity: str = "error"  # "error" | "warning" | "info"
    code: str = "PP001"


@dataclass
class MacroDef:
    name: str
    params: list[str] | None  # None for object-like, list[str] for function-like
    body: str
    varargs: bool = False
    line: int = 0
    file_path: str | None = None


@dataclass
class SourceChar:
    ch: str
    line: int
    col: int


@dataclass
class PreprocessResult:
    text: str
    line_map: list[tuple[int, int]]  # per-char (orig_line, orig_col) in expanded text
    macros: dict[str, MacroDef]
    diagnostics: list[PreprocessorDiagnostic]
    included_files: list[str]


_RE_DEFINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\(([^)]*)\)\s*(.*)|\s+(.*)|)$")
_RE_INCLUDE = re.compile(r'^(?:"([^"]+)"|<([^>]+)>)\s*(?://.*)?$')
_RE_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Common CBA / ACE fallback macros used only if not already defined by an included header
_CBA_FALLBACK_FUNC_MACROS = {
    "GVAR", "EGVAR", "GVARMAIN", "QGVAR", "QEGVAR", "QGVARMAIN", "QQGVAR", "QQEGVAR",
    "FUNC", "DFUNC", "EFUNC", "FUNCMAIN", "QFUNC", "QEFUNC", "QFUNCMAIN",
    "LINKFUNC", "PREP", "PREPMAIN", "QUOTE", "DOUBLES", "TRIPLES",
    "LSTRING", "ELSTRING", "CSTRING", "ECSTRING", "LLSTRING", "LELSTRING",
    "PATHTOF", "PATHTOEF", "QPATHTOF", "QPATHTOEF",
    "ARR_1", "ARR_2", "ARR_3", "ARR_4", "ARR_5", "ARR_6", "ARR_7", "ARR_8",
    "PARAMS_1", "PARAMS_2", "PARAMS_3", "PARAMS_4", "PARAMS_5", "PARAMS_6",
    "DEFAULT_PARAM", "TRACE_1", "TRACE_2", "TRACE_3", "TRACE_4", "TRACE_5",
    "LOG", "WARNING", "ERROR", "INFO", "IS_ARRAY", "IS_BOOL", "IS_CODE",
    "IS_CONFIG", "IS_NUMBER", "IS_OBJECT", "IS_SCALAR", "IS_STRING",
    "IS_GROUP", "IS_SIDE",
}
_CBA_FALLBACK_OBJ_MACROS = {"ADDON", "MAIN_ADDON"}

_SKIP_PREFIX_SCAN_DIRS = {".git", "node_modules", ".hemttout", "__pycache__", ".vscode"}


def _strip_comments_from_directive(line: str) -> str:
    """Strip // line comments and /* ... */ block comments from a directive outside strings."""
    out: list[str] = []
    in_dq = False
    in_sq = False
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if in_dq:
            out.append(c)
            if c == '"':
                if i + 1 < n and line[i + 1] == '"':
                    out.append(line[i + 1])
                    i += 2
                    continue
                in_dq = False
            i += 1
        elif in_sq:
            out.append(c)
            if c == "'":
                if i + 1 < n and line[i + 1] == "'":
                    out.append(line[i + 1])
                    i += 2
                    continue
                in_sq = False
            i += 1
        else:
            if c == '"':
                in_dq = True
                out.append(c)
                i += 1
            elif c == "'":
                in_sq = True
                out.append(c)
                i += 1
            elif c == "/" and i + 1 < n and line[i + 1] == "/":
                break
            elif c == "/" and i + 1 < n and line[i + 1] == "*":
                end = line.find("*/", i + 2)
                if end == -1:
                    break
                out.append(" ")
                i = end + 2
            else:
                out.append(c)
                i += 1
    return "".join(out)


def _find_file_case_insensitive(base_dir: Path, rel_parts: list[str]) -> Path | None:
    """Resolve `rel_parts` under `base_dir`, falling back to case-insensitive lookup on POSIX."""
    direct = base_dir.joinpath(*rel_parts) if rel_parts else base_dir
    try:
        if direct.is_file():
            return direct.resolve()
    except OSError:
        pass
    if not rel_parts:
        return None
    cur = base_dir
    try:
        if not cur.is_dir():
            return None
    except OSError:
        return None
    for part in rel_parts:
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.parent
            continue
        exact = cur / part
        try:
            if exact.exists():
                cur = exact
                continue
        except OSError:
            return None
        low = part.lower()
        matched: Path | None = None
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if entry.name.lower() == low:
                        matched = Path(entry.path)
                        break
        except OSError:
            return None
        if matched is None:
            return None
        cur = matched
    try:
        if cur.is_file():
            return cur.resolve()
    except OSError:
        pass
    return None


class IncludeResolver:
    """Resolves Arma 3 / HEMTT / CBA `#include` paths using relative paths, `$PBOPREFIX$`,
    `.hemtt/project.toml`, and workspace `include/` directories.
    """

    def __init__(self, workspace_roots: Iterable[Path] = ()) -> None:
        self.workspace_roots: list[Path] = [Path(r) for r in workspace_roots]
        self._prefix_map: list[tuple[str, Path]] = []
        self._include_dirs: list[Path] = []
        self._discovered_roots: set[Path] = set()
        self._index_roots(self.workspace_roots)

    def _index_roots(self, roots: Iterable[Path]) -> None:
        expanded_roots: list[Path] = []
        seen_raw: set[Path] = set()
        for r in roots:
            try:
                rr = r.resolve()
            except OSError:
                rr = r
            if rr not in seen_raw:
                seen_raw.add(rr)
                expanded_roots.append(rr)
            # If the user opened an addon subfolder (e.g. mod/addons/cargo), also discover
            # the enclosing mod root containing .hemtt/project.toml or addons/ + include/.
            for idx, parent in enumerate(rr.parents):
                if idx > 6:
                    break
                if (parent / ".hemtt" / "project.toml").is_file() or (
                    (parent / "addons").is_dir() and (parent / "include").is_dir()
                ):
                    if parent not in seen_raw:
                        seen_raw.add(parent)
                        expanded_roots.append(parent)
                    break

        new_prefixes: list[tuple[str, Path]] = list(self._prefix_map)
        seen_pairs: set[tuple[str, Path]] = set(new_prefixes)
        for resolved_root in expanded_roots:
            if resolved_root in self._discovered_roots or not resolved_root.is_dir():
                continue
            self._discovered_roots.add(resolved_root)

            inc_dir = resolved_root / "include"
            if inc_dir.is_dir() and inc_dir not in self._include_dirs:
                self._include_dirs.append(inc_dir)
            if resolved_root not in self._include_dirs:
                self._include_dirs.append(resolved_root)

            # Parse .hemtt/project.toml for mainprefix / prefix
            hemtt_toml = resolved_root / ".hemtt" / "project.toml"
            if hemtt_toml.is_file():
                mainprefix, prefix = self._read_hemtt_prefixes(hemtt_toml)
                if prefix:
                    pfx_str = f"{mainprefix}/{prefix}" if mainprefix else prefix
                    pfx_norm = pfx_str.replace("\\", "/").strip("/").lower()
                    pair = (pfx_norm, resolved_root)
                    if pfx_norm and pair not in seen_pairs:
                        seen_pairs.add(pair)
                        new_prefixes.append(pair)

            # Scan $PBOPREFIX$ files across the project
            for dirpath, dirnames, filenames in os.walk(resolved_root):
                dirnames[:] = [d for d in dirnames if d not in _SKIP_PREFIX_SCAN_DIRS]
                for fname in filenames:
                    if fname.lower() == "$pboprefix$" or fname.lower() == "$pboprefix$.txt":
                        pbo_file = Path(dirpath) / fname
                        try:
                            raw = pbo_file.read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            continue
                        first_line = ""
                        for ln in raw.splitlines():
                            s = ln.strip()
                            if s:
                                first_line = s
                                break
                        if first_line:
                            pfx_norm = first_line.replace("\\", "/").strip("/").lower()
                            pair = (pfx_norm, Path(dirpath))
                            if pfx_norm and pair not in seen_pairs:
                                seen_pairs.add(pair)
                                new_prefixes.append(pair)

        # Longest prefix first so more specific addon prefixes match before root prefix
        new_prefixes.sort(key=lambda item: len(item[0]), reverse=True)
        self._prefix_map = new_prefixes

    @staticmethod
    def _read_hemtt_prefixes(toml_path: Path) -> tuple[str, str]:
        try:
            raw = toml_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "", ""
        if tomllib is not None:
            try:
                data = tomllib.loads(raw)
                mp = str(data.get("mainprefix") or "").strip()
                pf = str(data.get("prefix") or "").strip()
                return mp, pf
            except Exception:
                pass
        mp_m = re.search(r'^\s*mainprefix\s*=\s*"([^"]+)"', raw, re.MULTILINE)
        pf_m = re.search(r'^\s*prefix\s*=\s*"([^"]+)"', raw, re.MULTILINE)
        return (mp_m.group(1).strip() if mp_m else ""), (pf_m.group(1).strip() if pf_m else "")

    def _ensure_file_root_indexed(self, current_file: Path | None) -> None:
        """If a file is outside known workspace roots, discover its nearest mod root."""
        if current_file is None:
            return
        try:
            resolved = current_file.resolve()
        except OSError:
            resolved = current_file
        for r in self._discovered_roots:
            try:
                resolved.relative_to(r)
                return
            except ValueError:
                continue
        # Walk up a few parents looking for .hemtt/project.toml or include/ + addons/
        for idx, parent in enumerate(resolved.parents):
            if idx > 6:
                break
            if (parent / ".hemtt" / "project.toml").is_file() or (
                (parent / "addons").is_dir() and (parent / "include").is_dir()
            ):
                self._index_roots([parent])
                return

    def resolve(self, inc_path: str, current_file: Path | None) -> Path | None:
        self._ensure_file_root_indexed(current_file)
        is_rooted = inc_path.startswith(("\\", "/"))
        cleaned = inc_path.replace("\\", "/").lstrip("/")
        if not cleaned:
            return None
        parts = [p for p in cleaned.split("/") if p]
        cleaned_low = cleaned.lower()

        # 1. Relative to current file first when not rooted with leading slash
        if not is_rooted and current_file is not None:
            found = _find_file_case_insensitive(current_file.parent, parts)
            if found is not None:
                return found

        # 2. Match PBO / HEMTT prefixes (e.g. \z\diwako_dui\addons\main\script_mod.hpp)
        for pfx, target_dir in self._prefix_map:
            if cleaned_low.startswith(pfx + "/"):
                rest = cleaned[len(pfx) + 1 :]
                rest_parts = [p for p in rest.split("/") if p]
                found = _find_file_case_insensitive(target_dir, rest_parts)
                if found is not None:
                    return found

        # 3. Search workspace include/ directories and workspace roots
        for base in self._include_dirs:
            found = _find_file_case_insensitive(base, parts)
            if found is not None:
                return found

        # 4. Walk up from current_file (relative addon paths or ancestor include/)
        if current_file is not None:
            for idx, parent in enumerate(current_file.parents):
                if idx > 8:
                    break
                found = _find_file_case_insensitive(parent, parts)
                if found is not None:
                    return found
                inc_sub = parent / "include"
                if inc_sub.is_dir():
                    found = _find_file_case_insensitive(inc_sub, parts)
                    if found is not None:
                        return found
                if parent in self._discovered_roots:
                    break

        return None


def _strip_line_comments_outside_strings(line: str) -> str:
    in_dq = False
    in_sq = False
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if in_dq:
            if c == '"':
                if i + 1 < n and line[i + 1] == '"':
                    i += 2
                    continue
                in_dq = False
        elif in_sq:
            if c == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
        else:
            if c == '"':
                in_dq = True
            elif c == "'":
                in_sq = True
            elif c == "/" and i + 1 < n and line[i + 1] == "/":
                return line[:i]
        i += 1
    return line


def _join_physical_lines(text: str) -> list[tuple[int, str]]:
    """Join lines ending with backslash continuation, returning (start_line_idx, joined_text)."""
    raw_lines = text.splitlines()
    result: list[tuple[int, str]] = []
    i = 0
    n = len(raw_lines)
    while i < n:
        start_idx = i
        buf = raw_lines[i]
        while buf.rstrip("\r").endswith("\\") and i + 1 < n:
            buf = buf.rstrip("\r")[:-1] + " " + raw_lines[i + 1]
            i += 1
        result.append((start_idx, buf))
        i += 1
    return result


class Preprocessor:
    """SQF preprocessor supporting #include, #define, #ifdef/#ifndef/#else/#endif."""

    def __init__(self, workspace_roots: Iterable[Path] = ()) -> None:
        self.workspace_roots = [Path(r) for r in workspace_roots]
        self.include_resolver = IncludeResolver(self.workspace_roots)

    def process(
        self,
        text: str,
        file_path: Path | None = None,
        extra_macros: dict[str, MacroDef] | None = None,
    ) -> PreprocessResult:
        macros: dict[str, MacroDef] = dict(extra_macros or {})
        diagnostics: list[PreprocessorDiagnostic] = []
        included_files: list[str] = []
        active_stack: set[Path] = set()
        include_count = [0]
        if file_path is not None:
            try:
                active_stack.add(file_path.resolve())
            except OSError:
                pass

        out_chars: list[str] = []
        line_map: list[tuple[int, int]] = []

        # For included SQF fragment files (*.inc.sqf or inside an `include/` folder) that do not
        # explicitly include script_component.hpp, preload macro definitions from the enclosing
        # addon's script_component.hpp so macros like GVAR/QGVAR/FUNC/LSTRING resolve cleanly.
        if file_path is not None and not extra_macros:
            self._preload_fragment_macros(
                text, file_path, macros, included_files, active_stack, include_count
            )

        self._process_unit(
            text=text,
            file_path=file_path,
            is_root=True,
            macros=macros,
            diagnostics=diagnostics,
            included_files=included_files,
            active_stack=active_stack,
            include_count=include_count,
            out_chars=out_chars,
            line_map=line_map,
            origin_line_override=None,
            emit_code=True,
        )

        return PreprocessResult(
            text="".join(out_chars),
            line_map=line_map,
            macros=macros,
            diagnostics=diagnostics,
            included_files=included_files,
        )

    def _preload_fragment_macros(
        self,
        text: str,
        file_path: Path,
        macros: dict[str, MacroDef],
        included_files: list[str],
        active_stack: set[Path],
        include_count: list[int],
    ) -> None:
        name_low = file_path.name.lower()
        parent_low = file_path.parent.name.lower()
        if not (name_low.endswith(".inc.sqf") or parent_low == "include"):
            return
        if re.search(r"#\s*include\b.*script_component\.hpp", text, re.IGNORECASE):
            return
        for cand_dir in (file_path.parent, file_path.parent.parent):
            sc = _find_file_case_insensitive(cand_dir, ["script_component.hpp"])
            if sc is not None and sc not in active_stack:
                try:
                    sc_text = sc.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                active_stack.add(sc)
                try:
                    self._process_unit(
                        text=sc_text,
                        file_path=sc,
                        is_root=False,
                        macros=macros,
                        diagnostics=[],
                        included_files=included_files,
                        active_stack=active_stack,
                        include_count=include_count,
                        out_chars=[],
                        line_map=[],
                        origin_line_override=0,
                        emit_code=False,
                    )
                finally:
                    active_stack.discard(sc)
                return

    def _resolve_include(self, inc_path: str, current_file: Path | None) -> Path | None:
        return self.include_resolver.resolve(inc_path, current_file)

    def _process_unit(
        self,
        text: str,
        file_path: Path | None,
        is_root: bool,
        macros: dict[str, MacroDef],
        diagnostics: list[PreprocessorDiagnostic],
        included_files: list[str],
        active_stack: set[Path],
        include_count: list[int],
        out_chars: list[str],
        line_map: list[tuple[int, int]],
        origin_line_override: int | None,
        emit_code: bool = True,
    ) -> None:
        lines = _join_physical_lines(text)
        cond_stack: list[tuple[bool, bool]] = []  # (branch_active, any_branch_already_taken)
        in_block_comment = False
        skip_class_depth = 0
        current_file_label = f'"{file_path.name}"' if file_path else '""'

        def is_active() -> bool:
            return all(active for active, _ in cond_stack)

        for line_idx, raw_line in lines:
            stripped = raw_line.lstrip()

            # Track block comments so directives inside /* ... */ are ignored
            if not in_block_comment and stripped.startswith("#") and not stripped.startswith("#!"):
                directive_text = _strip_comments_from_directive(stripped[1:]).strip()
                parts = directive_text.split(None, 1)
                cmd = parts[0].lower() if parts else ""
                rest = parts[1].strip() if len(parts) > 1 else ""

                if cmd in {"ifdef", "ifndef"}:
                    macro_name = rest.split()[0] if rest else ""
                    defined = macro_name in macros
                    take = defined if cmd == "ifdef" else not defined
                    parent_ok = is_active()
                    active = parent_ok and take
                    cond_stack.append((active, active))
                    if is_root:
                        out_chars.append("\n")
                        line_map.append((line_idx, 0))
                    continue

                if cmd == "if":
                    parent_ok = is_active()
                    val = self._eval_if_expr(rest, macros) if parent_ok else False
                    active = parent_ok and val
                    cond_stack.append((active, active))
                    if is_root:
                        out_chars.append("\n")
                        line_map.append((line_idx, 0))
                    continue

                if cmd == "elif":
                    if not cond_stack:
                        if is_root:
                            diagnostics.append(
                                PreprocessorDiagnostic(
                                    line_idx, 0, line_idx, len(raw_line),
                                    "Unmatched #elif directive", "error", "PP002"
                                )
                            )
                    else:
                        _, already_taken = cond_stack[-1]
                        parent_ok = all(a for a, _ in cond_stack[:-1])
                        if parent_ok and not already_taken and self._eval_if_expr(rest, macros):
                            cond_stack[-1] = (True, True)
                        else:
                            cond_stack[-1] = (False, already_taken)
                    if is_root:
                        out_chars.append("\n")
                        line_map.append((line_idx, 0))
                    continue

                if cmd == "else":
                    if not cond_stack:
                        if is_root:
                            diagnostics.append(
                                PreprocessorDiagnostic(
                                    line_idx, 0, line_idx, len(raw_line),
                                    "Unmatched #else directive", "error", "PP002"
                                )
                            )
                    else:
                        _, already_taken = cond_stack[-1]
                        parent_ok = all(a for a, _ in cond_stack[:-1])
                        take = parent_ok and not already_taken
                        cond_stack[-1] = (take, True)
                    if is_root:
                        out_chars.append("\n")
                        line_map.append((line_idx, 0))
                    continue

                if cmd == "endif":
                    if not cond_stack:
                        if is_root:
                            diagnostics.append(
                                PreprocessorDiagnostic(
                                    line_idx, 0, line_idx, len(raw_line),
                                    "Unmatched #endif directive", "error", "PP002"
                                )
                            )
                    else:
                        cond_stack.pop()
                    if is_root:
                        out_chars.append("\n")
                        line_map.append((line_idx, 0))
                    continue

                if not is_active():
                    if is_root:
                        out_chars.append("\n")
                        line_map.append((line_idx, 0))
                    continue

                if cmd == "define":
                    m = _RE_DEFINE.match(rest)
                    if not m:
                        if is_root:
                            diagnostics.append(
                                PreprocessorDiagnostic(
                                    line_idx, 0, line_idx, len(raw_line),
                                    "Malformed #define directive", "error", "PP003"
                                )
                            )
                    else:
                        mname = m.group(1)
                        raw_params = m.group(2)
                        mbody = (m.group(3) if raw_params is not None else (m.group(4) or "")).strip()
                        params: list[str] | None = None
                        varargs = False
                        if raw_params is not None:
                            plist = [p.strip() for p in raw_params.split(",") if p.strip()]
                            if plist and plist[-1] == "...":
                                varargs = True
                                plist.pop()
                            params = plist
                        macros[mname] = MacroDef(
                            name=mname,
                            params=params,
                            body=mbody,
                            varargs=varargs,
                            line=line_idx,
                            file_path=str(file_path) if file_path else None,
                        )
                    if is_root:
                        out_chars.append("\n")
                        line_map.append((line_idx, 0))
                    continue

                if cmd == "undef":
                    mname = rest.split()[0] if rest else ""
                    macros.pop(mname, None)
                    if is_root:
                        out_chars.append("\n")
                        line_map.append((line_idx, 0))
                    continue

                if cmd == "include":
                    inc_m = _RE_INCLUDE.match(rest)
                    if inc_m:
                        inc_rel = inc_m.group(1) or inc_m.group(2)
                        resolved = self._resolve_include(inc_rel, file_path)
                        if resolved is not None and resolved not in active_stack and include_count[0] < 256:
                            active_stack.add(resolved)
                            include_count[0] += 1
                            included_files.append(str(resolved))
                            try:
                                inc_text = resolved.read_text(encoding="utf-8", errors="replace")
                                self._process_unit(
                                    text=inc_text,
                                    file_path=resolved,
                                    is_root=False,
                                    macros=macros,
                                    diagnostics=diagnostics,
                                    included_files=included_files,
                                    active_stack=active_stack,
                                    include_count=include_count,
                                    out_chars=out_chars,
                                    line_map=line_map,
                                    origin_line_override=line_idx if is_root else origin_line_override,
                                    emit_code=emit_code,
                                )
                            except OSError:
                                pass
                            finally:
                                active_stack.discard(resolved)
                    else:
                        if is_root:
                            diagnostics.append(
                                PreprocessorDiagnostic(
                                    line_idx, 0, line_idx, len(raw_line),
                                    "Malformed #include directive", "error", "PP004"
                                )
                            )
                    if is_root:
                        out_chars.append("\n")
                        line_map.append((line_idx, 0))
                    continue

                # Ignore unknown pragma-like directives without erroring, emit newline
                if is_root:
                    out_chars.append("\n")
                    line_map.append((line_idx, 0))
                continue

            if not is_active():
                if is_root:
                    out_chars.append("\n")
                    line_map.append((line_idx, 0))
                continue

            # Update simple block comment state tracking across lines
            was_in_block_comment = in_block_comment
            in_block_comment = self._scan_block_comment_state(raw_line, in_block_comment)

            # Expand macros on active code line
            orig_line = line_idx if is_root else (origin_line_override or 0)
            if is_root:
                expanded_chars, col_map = self._expand_line_with_map(
                    raw_line,
                    orig_line,
                    macros,
                    in_block_comment=was_in_block_comment,
                    file_label=current_file_label,
                )
                out_chars.extend(expanded_chars)
                line_map.extend(col_map)
                out_chars.append("\n")
                line_map.append((orig_line, len(raw_line)))
            elif emit_code:
                # For included files (like .hpp), skip config `class ... { ... };` blocks
                stripped_code = _strip_line_comments_outside_strings(raw_line).strip()
                if skip_class_depth > 0 or (
                    not was_in_block_comment and re.match(r"^class\s+[A-Za-z_]", stripped_code, re.IGNORECASE)
                ):
                    skip_class_depth = self._update_brace_depth(stripped_code, skip_class_depth)
                    continue
                if stripped_code:
                    expanded = self._expand_line(
                        raw_line,
                        macros,
                        in_block_comment=was_in_block_comment,
                        orig_line=orig_line,
                        file_label=current_file_label,
                    )
                    for ch in expanded:
                        out_chars.append(ch)
                        line_map.append((orig_line, 0))
                    out_chars.append("\n")
                    line_map.append((orig_line, 0))

        if is_root and cond_stack:
            diagnostics.append(
                PreprocessorDiagnostic(
                    max(0, len(lines) - 1), 0, max(0, len(lines) - 1), 1,
                    "Unterminated #ifdef / #if block (missing #endif)", "error", "PP005"
                )
            )

    @staticmethod
    def _scan_block_comment_state(line: str, in_comment: bool) -> bool:
        i = 0
        n = len(line)
        in_dq = False
        in_sq = False
        while i < n:
            if in_comment:
                if line[i : i + 2] == "*/":
                    in_comment = False
                    i += 2
                    continue
                i += 1
            elif in_dq:
                if line[i] == '"':
                    in_dq = False
                i += 1
            elif in_sq:
                if line[i] == "'":
                    in_sq = False
                i += 1
            else:
                if line[i : i + 2] == "//":
                    break
                if line[i : i + 2] == "/*":
                    in_comment = True
                    i += 2
                    continue
                if line[i] == '"':
                    in_dq = True
                elif line[i] == "'":
                    in_sq = True
                i += 1
        return in_comment

    @staticmethod
    def _update_brace_depth(line: str, depth: int) -> int:
        in_dq = False
        in_sq = False
        i = 0
        n = len(line)
        while i < n:
            c = line[i]
            if in_dq:
                if c == '"':
                    if i + 1 < n and line[i + 1] == '"':
                        i += 2
                        continue
                    in_dq = False
            elif in_sq:
                if c == "'":
                    if i + 1 < n and line[i + 1] == "'":
                        i += 2
                        continue
                    in_sq = False
            else:
                if c == '"':
                    in_dq = True
                elif c == "'":
                    in_sq = True
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth = max(0, depth - 1)
            i += 1
        return depth

    @classmethod
    def _safe_eval_ast(cls, node: ast.AST, depth: int = 0) -> int | float | bool:
        if depth > 64:
            raise ValueError("Expression too deeply nested")

        if isinstance(node, ast.Expression):
            return cls._safe_eval_ast(node.body, depth + 1)

        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float, bool)):
                return node.value
            raise ValueError(f"Unsupported constant type: {type(node.value).__name__}")

        if isinstance(node, ast.UnaryOp):
            operand = cls._safe_eval_ast(node.operand, depth + 1)
            if isinstance(node.op, ast.UAdd):
                return +operand
            if isinstance(node.op, ast.USub):
                return -operand
            if isinstance(node.op, ast.Not):
                return not operand
            if isinstance(node.op, ast.Invert) and isinstance(operand, int):
                return ~operand
            raise ValueError(f"Unsupported unary operator: {type(node.op).__name__}")

        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                val: int | float | bool = True
                for sub in node.values:
                    val = cls._safe_eval_ast(sub, depth + 1)
                    if not val:
                        return val
                return val
            if isinstance(node.op, ast.Or):
                val = False
                for sub in node.values:
                    val = cls._safe_eval_ast(sub, depth + 1)
                    if val:
                        return val
                return val
            raise ValueError(f"Unsupported boolean operator: {type(node.op).__name__}")

        if isinstance(node, ast.BinOp):
            left = cls._safe_eval_ast(node.left, depth + 1)
            right = cls._safe_eval_ast(node.right, depth + 1)
            bin_ops = {
                ast.Add: operator.add,
                ast.Sub: operator.sub,
                ast.Mult: operator.mul,
                ast.Div: operator.truediv,
                ast.FloorDiv: operator.floordiv,
                ast.Mod: operator.mod,
            }
            if type(node.op) in bin_ops:
                return bin_ops[type(node.op)](left, right)
            if isinstance(left, int) and isinstance(right, int):
                if isinstance(node.op, ast.BitOr):
                    return left | right
                if isinstance(node.op, ast.BitAnd):
                    return left & right
                if isinstance(node.op, ast.BitXor):
                    return left ^ right
                if isinstance(node.op, ast.LShift):
                    if not (0 <= right <= 64):
                        raise ValueError("Shift count out of range")
                    return left << right
                if isinstance(node.op, ast.RShift):
                    if not (0 <= right <= 64):
                        raise ValueError("Shift count out of range")
                    return left >> right
            raise ValueError(f"Unsupported binary operator: {type(node.op).__name__}")

        if isinstance(node, ast.Compare):
            cmp_ops = {
                ast.Eq: operator.eq,
                ast.NotEq: operator.ne,
                ast.Lt: operator.lt,
                ast.LtE: operator.le,
                ast.Gt: operator.gt,
                ast.GtE: operator.ge,
            }
            left = cls._safe_eval_ast(node.left, depth + 1)
            for op, comp in zip(node.ops, node.comparators):
                fn = cmp_ops.get(type(op))
                if fn is None:
                    raise ValueError(f"Unsupported comparison operator: {type(op).__name__}")
                right = cls._safe_eval_ast(comp, depth + 1)
                if not fn(left, right):
                    return False
                left = right
            return True

        raise ValueError(f"Unsupported AST node: {type(node).__name__}")

    def _eval_if_expr(self, expr: str, macros: dict[str, MacroDef]) -> bool:
        if not expr:
            return False
        def _rep_defined(m: re.Match[str]) -> str:
            name = m.group(1) or m.group(2)
            return "1" if name in macros else "0"
        s = re.sub(r"defined\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)|defined\s+([A-Za-z_][A-Za-z0-9_]*)", _rep_defined, expr)
        s = self._expand_line(s, macros)
        s = s.replace("&&", " and ").replace("||", " or ")
        s = re.sub(r"!(?!=)", " not ", s)
        # Replace remaining identifiers with 0
        s = re.sub(r"\b(?!(?:and|or|not)\b)[A-Za-z_][A-Za-z0-9_]*\b", "0", s)
        try:
            tree = ast.parse(s, mode="eval")
            return bool(self._safe_eval_ast(tree))
        except Exception:
            return False

    def _expand_line(
        self,
        line: str,
        macros: dict[str, MacroDef],
        depth: int = 0,
        expanding: frozenset[str] = frozenset(),
        in_block_comment: bool = False,
        orig_line: int = 0,
        file_label: str = '""',
    ) -> str:
        chars, _ = self._expand_line_with_map(
            line,
            orig_line,
            macros,
            depth=depth,
            expanding=expanding,
            in_block_comment=in_block_comment,
            file_label=file_label,
        )
        return "".join(chars)

    def _expand_line_with_map(
        self,
        line: str,
        orig_line: int,
        macros: dict[str, MacroDef],
        depth: int = 0,
        expanding: frozenset[str] = frozenset(),
        in_block_comment: bool = False,
        file_label: str = '""',
    ) -> tuple[list[str], list[tuple[int, int]]]:
        if depth > 64:
            return list(line), [(orig_line, idx) for idx in range(len(line))]
        out: list[str] = []
        cmap: list[tuple[int, int]] = []
        i = 0
        n = len(line)
        in_dq = False
        in_sq = False

        def emit_span(text_val: str, src_start: int, src_end: int) -> None:
            span_last = max(src_start, src_end - 1)
            for k, ch_val in enumerate(text_val):
                out.append(ch_val)
                cmap.append((orig_line, min(src_start + k, span_last)))

        while i < n:
            if in_block_comment:
                close_c = line.find("*/", i)
                if close_c == -1:
                    for k in range(i, n):
                        out.append(line[k])
                        cmap.append((orig_line, k))
                    break
                for k in range(i, close_c + 2):
                    out.append(line[k])
                    cmap.append((orig_line, k))
                i = close_c + 2
                in_block_comment = False
                continue

            c = line[i]
            if in_dq:
                out.append(c)
                cmap.append((orig_line, i))
                if c == '"':
                    if i + 1 < n and line[i + 1] == '"':
                        out.append(line[i + 1])
                        cmap.append((orig_line, i + 1))
                        i += 2
                        continue
                    in_dq = False
                i += 1
                continue

            if not in_sq:
                if c == '"':
                    in_dq = True
                    out.append(c)
                    cmap.append((orig_line, i))
                    i += 1
                    continue
                if c == "'":
                    in_sq = True
                    out.append(c)
                    cmap.append((orig_line, i))
                    i += 1
                    continue
                if c == "/" and i + 1 < n and line[i + 1] == "/":
                    for k in range(i, n):
                        out.append(line[k])
                        cmap.append((orig_line, k))
                    break
                if c == "/" and i + 1 < n and line[i + 1] == "*":
                    close_c = line.find("*/", i + 2)
                    if close_c == -1:
                        for k in range(i, n):
                            out.append(line[k])
                            cmap.append((orig_line, k))
                        break
                    for k in range(i, close_c + 2):
                        out.append(line[k])
                        cmap.append((orig_line, k))
                    i = close_c + 2
                    continue
            else:
                # In Arma 3's preprocessor, single-quoted strings still expand macros,
                # while keeping comment markers and double-quotes literal inside '...'.
                if c == "'":
                    out.append(c)
                    cmap.append((orig_line, i))
                    if i + 1 < n and line[i + 1] == "'":
                        out.append(line[i + 1])
                        cmap.append((orig_line, i + 1))
                        i += 2
                        continue
                    in_sq = False
                    i += 1
                    continue

            if c.isalpha() or c == "_":
                m = _RE_IDENT.match(line, i)
                assert m is not None
                ident = m.group(0)
                end_i = m.end()

                if ident == "__FILE__" and ident not in macros:
                    emit_span(file_label, i, end_i)
                    i = end_i
                    continue
                if ident == "__LINE__" and ident not in macros:
                    emit_span(str(orig_line + 1), i, end_i)
                    i = end_i
                    continue

                if ident in macros and ident not in expanding:
                    macro = macros[ident]
                    next_expanding = expanding | {ident}
                    if macro.params is None:
                        expanded_body = self._expand_line(
                            macro.body,
                            macros,
                            depth + 1,
                            expanding=next_expanding,
                            orig_line=orig_line,
                            file_label=file_label,
                        )
                        emit_span(expanded_body, i, end_i)
                        i = end_i
                        continue
                    # Function-like macro requires '('
                    j = end_i
                    while j < n and line[j].isspace():
                        j += 1
                    if j < n and line[j] == "(":
                        args, close_idx = self._parse_macro_args(line, j)
                        if close_idx != -1:
                            # Arma 3 preprocessor expands macro arguments before substituting
                            # into the body (including for `#` stringification and `##` pasting).
                            expanded_args = [
                                self._expand_line(
                                    a,
                                    macros,
                                    depth + 1,
                                    expanding=expanding,
                                    orig_line=orig_line,
                                    file_label=file_label,
                                )
                                for a in args
                            ]
                            rep = self._substitute_macro(macro, expanded_args)
                            expanded_rep = self._expand_line(
                                rep,
                                macros,
                                depth + 1,
                                expanding=next_expanding,
                                orig_line=orig_line,
                                file_label=file_label,
                            )
                            emit_span(expanded_rep, i, close_idx + 1)
                            i = close_idx + 1
                            continue

                # Check built-in CBA/ACE fallback macros if not explicitly defined
                if ident in _CBA_FALLBACK_OBJ_MACROS and ident not in expanding:
                    fb = self._expand_cba_fallback(ident, [], macros, depth + 1, expanding)
                    if fb is not None:
                        emit_span(fb, i, end_i)
                        i = end_i
                        continue

                if ident in _CBA_FALLBACK_FUNC_MACROS and ident not in expanding:
                    j = end_i
                    while j < n and line[j].isspace():
                        j += 1
                    if j < n and line[j] == "(":
                        args, close_idx = self._parse_macro_args(line, j)
                        if close_idx != -1:
                            expanded_args = [
                                self._expand_line(
                                    a,
                                    macros,
                                    depth + 1,
                                    expanding=expanding,
                                    orig_line=orig_line,
                                    file_label=file_label,
                                )
                                for a in args
                            ]
                            fb = self._expand_cba_fallback(
                                ident, expanded_args, macros, depth + 1, expanding | {ident}
                            )
                            if fb is not None:
                                emit_span(fb, i, close_idx + 1)
                                i = close_idx + 1
                                continue

                for k in range(i, end_i):
                    out.append(line[k])
                    cmap.append((orig_line, k))
                i = end_i
                continue

            out.append(c)
            cmap.append((orig_line, i))
            i += 1

        return out, cmap

    @staticmethod
    def _parse_macro_args(line: str, open_paren_idx: int) -> tuple[list[str], int]:
        args: list[str] = []
        depth = 0
        in_dq = False
        in_sq = False
        start = open_paren_idx + 1
        i = start
        n = len(line)
        while i < n:
            c = line[i]
            if in_dq:
                if c == '"':
                    in_dq = False
            elif in_sq:
                if c == "'":
                    in_sq = False
            else:
                if c == '"':
                    in_dq = True
                elif c == "'":
                    in_sq = True
                elif c in "([{":
                    depth += 1
                elif c in ")]}":
                    if c == ")" and depth == 0:
                        arg = line[start:i].strip()
                        if arg or args:
                            args.append(arg)
                        return args, i
                    depth = max(0, depth - 1)
                elif c == "," and depth == 0:
                    args.append(line[start:i].strip())
                    start = i + 1
            i += 1
        return [], -1

    @staticmethod
    def _substitute_macro(macro: MacroDef, args: list[str]) -> str:
        body = macro.body
        params = macro.params or []
        mapping = {p: (args[idx] if idx < len(args) else "") for idx, p in enumerate(params)}
        if macro.varargs:
            mapping["__VA_ARGS__"] = ", ".join(args[len(params) :])

        out: list[str] = []
        i = 0
        n = len(body)
        in_dq = False
        in_sq = False

        while i < n:
            c = body[i]
            if in_dq:
                out.append(c)
                if c == '"':
                    if i + 1 < n and body[i + 1] == '"':
                        out.append(body[i + 1])
                        i += 2
                        continue
                    in_dq = False
                i += 1
                continue

            if not in_sq:
                if c == '"':
                    in_dq = True
                    out.append(c)
                    i += 1
                    continue
                if c == "'":
                    in_sq = True
                    out.append(c)
                    i += 1
                    continue
            else:
                if c == "'":
                    out.append(c)
                    if i + 1 < n and body[i + 1] == "'":
                        out.append(body[i + 1])
                        i += 2
                        continue
                    in_sq = False
                    i += 1
                    continue

            # Token pasting ## (outside double-quoted strings)
            if c == "#" and i + 1 < n and body[i + 1] == "#":
                while out and out[-1] in " \t":
                    out.pop()
                i += 2
                while i < n and body[i] in " \t":
                    i += 1
                continue

            # Stringification #param (outside double-quoted strings)
            if c == "#":
                j = i + 1
                while j < n and body[j] in " \t":
                    j += 1
                m_str = _RE_IDENT.match(body, j)
                if m_str and m_str.group(0) in mapping:
                    out.append(f'"{mapping[m_str.group(0)]}"')
                    i = m_str.end()
                    continue
                out.append(c)
                i += 1
                continue

            if c.isalpha() or c == "_":
                m = _RE_IDENT.match(body, i)
                assert m is not None
                tok = m.group(0)
                out.append(mapping.get(tok, tok))
                i = m.end()
                continue

            out.append(c)
            i += 1

        return "".join(out)

    def _expand_cba_fallback(
        self,
        ident: str,
        args: list[str],
        macros: dict[str, MacroDef],
        depth: int = 0,
        expanding: frozenset[str] = frozenset(),
    ) -> str | None:
        def _macro_val(name: str, default: str) -> str:
            if name in macros and name not in expanding:
                val = self._expand_line(macros[name].body, macros, depth + 1, expanding | {name}).strip()
                if val:
                    return val
            return default

        mainprefix = _macro_val("MAINPREFIX", "x")
        prefix = _macro_val("PREFIX", "TAG")
        subprefix = _macro_val("SUBPREFIX", "addons")
        comp = _macro_val("COMPONENT", "MAIN")
        addon = f"{prefix}_{comp}"

        if ident == "ADDON":
            return addon
        if ident == "MAIN_ADDON":
            return f"{prefix}_main"
        if ident == "GVAR" and len(args) >= 1:
            return f"{addon}_{args[0]}"
        if ident == "EGVAR" and len(args) >= 2:
            return f"{prefix}_{args[0]}_{args[1]}"
        if ident == "GVARMAIN" and len(args) >= 1:
            return f"{prefix}_{args[0]}"
        if ident == "QGVAR" and len(args) >= 1:
            return f'"{addon}_{args[0]}"'
        if ident == "QEGVAR" and len(args) >= 2:
            return f'"{prefix}_{args[0]}_{args[1]}"'
        if ident == "QGVARMAIN" and len(args) >= 1:
            return f'"{prefix}_{args[0]}"'
        if ident == "QQGVAR" and len(args) >= 1:
            return f'""{addon}_{args[0]}""'
        if ident == "QQEGVAR" and len(args) >= 2:
            return f'""{prefix}_{args[0]}_{args[1]}""'
        if ident == "QUOTE" and len(args) >= 1:
            return f'"{args[0]}"'
        if ident in {"FUNC", "DFUNC", "LINKFUNC"} and len(args) >= 1:
            return f"{addon}_fnc_{args[0]}"
        if ident == "EFUNC" and len(args) >= 2:
            return f"{prefix}_{args[0]}_fnc_{args[1]}"
        if ident == "FUNCMAIN" and len(args) >= 1:
            return f"{prefix}_fnc_{args[0]}"
        if ident == "QFUNC" and len(args) >= 1:
            return f'"{addon}_fnc_{args[0]}"'
        if ident == "QEFUNC" and len(args) >= 2:
            return f'"{prefix}_{args[0]}_fnc_{args[1]}"'
        if ident == "QFUNCMAIN" and len(args) >= 1:
            return f'"{prefix}_fnc_{args[0]}"'
        if ident in {"LSTRING", "CSTRING"} and len(args) >= 1:
            return f'"STR_{addon}_{args[0]}"'
        if ident in {"ELSTRING", "ECSTRING"} and len(args) >= 2:
            return f'"STR_{prefix}_{args[0]}_{args[1]}"'
        if ident == "LLSTRING" and len(args) >= 1:
            return f'localize "STR_{addon}_{args[0]}"'
        if ident == "LELSTRING" and len(args) >= 2:
            return f'localize "STR_{prefix}_{args[0]}_{args[1]}"'
        if ident == "PATHTOF" and len(args) >= 1:
            return f"\\{mainprefix}\\{prefix}\\{subprefix}\\{comp}\\{args[0]}"
        if ident == "PATHTOEF" and len(args) >= 2:
            return f"\\{mainprefix}\\{prefix}\\{subprefix}\\{args[0]}\\{args[1]}"
        if ident == "QPATHTOF" and len(args) >= 1:
            return f'"\\{mainprefix}\\{prefix}\\{subprefix}\\{comp}\\{args[0]}"'
        if ident == "QPATHTOEF" and len(args) >= 2:
            return f'"\\{mainprefix}\\{prefix}\\{subprefix}\\{args[0]}\\{args[1]}"'
        if ident == "PREP" and len(args) >= 1:
            return (
                f'["\\{mainprefix}\\{prefix}\\{subprefix}\\{comp}\\functions\\fnc_{args[0]}.sqf", '
                f'"{addon}_fnc_{args[0]}"] call CBA_fnc_compileFunction'
            )
        if ident == "PREPMAIN" and len(args) >= 1:
            return (
                f'["\\{mainprefix}\\{prefix}\\{subprefix}\\{comp}\\functions\\fnc_{args[0]}.sqf", '
                f'"{prefix}_fnc_{args[0]}"] call CBA_fnc_compileFunction'
            )
        if ident.startswith("ARR_") and args:
            return ", ".join(args)
        if ident.startswith("PARAMS_") and args:
            quoted = ", ".join(f'"{a}"' for a in args)
            return f"params [{quoted}]"
        if ident == "DEFAULT_PARAM" and len(args) >= 3:
            return f"private {args[1]} = _this param [{args[0]}, {args[2]}]"
        if ident in {"TRACE_1", "TRACE_2", "TRACE_3", "TRACE_4", "TRACE_5", "LOG", "WARNING", "ERROR", "INFO"}:
            return "nil"
        if ident.startswith("IS_") and len(args) == 1:
            return f"({args[0]} isEqualType [])"
        if ident == "DOUBLES" and len(args) >= 2:
            return f"{args[0]}_{args[1]}"
        if ident == "TRIPLES" and len(args) >= 3:
            return f"{args[0]}_{args[1]}_{args[2]}"
        return None
