"""Workspace config & custom function discovery for Arma 3 (CfgFunctions, PREP, .hemtt, globals)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]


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
            uri = self.file_path.as_uri()
            lines.append(f"Defined in [{self.file_path.name}]({uri})")
        elif self.config_path:
            uri = self.config_path.as_uri()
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
    r"^\s*([A-Za-z][A-Za-z0-9_]*_fnc_[A-Za-z0-9_]+)\s*=\s*(?:compileFinal\s+|compile\s+|[{])",
    re.MULTILINE,
)
_RE_SQF_GLOBAL_ASSIGN = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*=(?!=)",
    re.MULTILINE,
)
_RE_SQF_PUBLIC_VAR = re.compile(
    r"""\b(?:missionNamespace|uiNamespace|profileNamespace|localNamespace)\s+setVariable\s*\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']""",
)
_RE_PUBLIC_VAR_CMD = re.compile(r"""\bpublicVariable\s+["']([A-Za-z_][A-Za-z0-9_]*)["']""")
_RE_CBA_SETTING_CALL = re.compile(
    r"\]\s*call\s+(?:CBA_fnc_addSetting|CBA_settings_fnc_init)\b",
    re.IGNORECASE,
)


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


def _extract_sqf_doc_header(sqf_path: Path, text: str | None = None) -> tuple[str, str, str, str]:
    """Extract (description, arguments, returns, author) from leading SQF comment header."""
    if text is not None:
        content = text[:4096]
    else:
        try:
            content = sqf_path.read_text(encoding="utf-8", errors="replace")[:4096]
        except OSError:
            return "", "", "", ""

    stripped = content.lstrip()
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

    if not block:
        return "", "", "", ""

    # Clean leading '*' or '//' per line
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


class ConfigRegistry:
    """Discovers and indexes custom functions, commands, and workspace globals."""

    def __init__(self, workspace_roots: list[Path] | None = None) -> None:
        self.workspace_roots: list[Path] = [Path(r) for r in (workspace_roots or [])]
        self.functions: dict[str, CustomFunction] = {}
        self.custom_commands: dict[str, CustomCommand] = {}
        self.workspace_globals: set[str] = set()
        self._cfg_functions: dict[str, CustomFunction] = {}
        self._sqf_file_functions: dict[Path, dict[str, CustomFunction]] = {}
        self._sqf_file_globals: dict[Path, set[str]] = {}
        self.reload()

    def set_workspace_roots(self, roots: list[Path]) -> None:
        self.workspace_roots = [Path(r) for r in roots]
        self.reload()

    def reload(self) -> None:
        self.functions.clear()
        self.custom_commands.clear()
        self.workspace_globals.clear()
        self._cfg_functions.clear()
        self._sqf_file_functions.clear()
        self._sqf_file_globals.clear()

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
        for gset in self._sqf_file_globals.values():
            merged_globals.update(gset)
        self.workspace_globals = merged_globals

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
            rel = (m.group(1) or m.group(2)).replace("\\", "/").lstrip("/")
            for base in (resolved.parent, root):
                cand = base / rel
                if cand.is_file():
                    return self._expand_config_includes(cand, root, visited)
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

                    sqf_path = self._resolve_cfg_function_file(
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
                    )

    @staticmethod
    def _resolve_cfg_function_file(
        base_dir: Path,
        tag_file: str | None,
        cat_name: str,
        cat_file: str | None,
        fn_name: str,
        fn_file: str | None,
        ext: str,
    ) -> Path | None:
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

        for cand in candidates:
            if cand.is_file():
                return cand.resolve()
        return None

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
                    txt = _strip_comments(fpath.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
                for m in _RE_PREP.finditer(txt):
                    fn_short = m.group(1)
                    full_name = f"{prefix}_{component}_fnc_{fn_short}"
                    sqf_cand = self._find_prep_sqf(comp_dir, f"fnc_{fn_short}.sqf")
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
                    )
                for m in _RE_PREP_SUB.finditer(txt):
                    sub_dir, fn_short = m.group(1), m.group(2)
                    full_name = f"{prefix}_{component}_fnc_{sub_dir}_{fn_short}"
                    sqf_cand = self._find_prep_sqf(comp_dir, f"{sub_dir}/fnc_{fn_short}.sqf")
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
                    )

    def _collect_addon_defines(self, comp_file: Path, root: Path) -> dict[str, str]:
        expanded = self._expand_config_includes(comp_file, root, visited=set())
        defines: dict[str, str] = {}
        for m in _RE_DEFINE_VAL.finditer(expanded):
            defines[m.group(1)] = m.group(2).strip().strip('"')
        return defines

    @staticmethod
    def _find_prep_sqf(comp_dir: Path, rel_name: str) -> Path | None:
        for cand in (comp_dir / "functions" / rel_name, comp_dir / rel_name):
            if cand.is_file():
                return cand.resolve()
        return None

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

        clean = _strip_comments(text, single_quotes=True)
        key = self._file_key(fpath)
        file_funcs: dict[str, CustomFunction] = {}
        file_globals: set[str] = set()

        for m in _RE_SQF_FUNC_ASSIGN.finditer(clean):
            fn_name = m.group(1)
            fn_low = fn_name.lower()
            if fn_low not in self._cfg_functions and fn_low not in file_funcs:
                line = clean[: m.start()].count("\n")
                desc, args, ret, author = _extract_sqf_doc_header(fpath, text=text)
                file_funcs[fn_low] = CustomFunction(
                    name=fn_name,
                    file_path=fpath.resolve() if fpath.exists() else fpath,
                    line=line,
                    description=desc,
                    arguments=args,
                    returns=ret,
                    author=author,
                    source_kind="SQF",
                )

        for m in _RE_SQF_GLOBAL_ASSIGN.finditer(clean):
            file_globals.add(m.group(1).lower())
        for m in _RE_SQF_PUBLIC_VAR.finditer(clean):
            file_globals.add(m.group(1).lower())
        for m in _RE_PUBLIC_VAR_CMD.finditer(clean):
            file_globals.add(m.group(1).lower())

        cba_matches = list(_RE_CBA_SETTING_CALL.finditer(clean))
        if cba_matches:
            bracket_pairs = self._build_bracket_pairs(clean)
            for m in cba_matches:
                open_idx = bracket_pairs.get(m.start(), -1)
                if open_idx != -1:
                    head_m = re.match(r"""\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']""", clean[open_idx:])
                    if head_m:
                        file_globals.add(head_m.group(1).lower())

        prev_globals = self._sqf_file_globals.get(key)
        prev_funcs = set(self._sqf_file_functions.get(key, ()))
        self._sqf_file_globals[key] = file_globals
        self._sqf_file_functions[key] = file_funcs
        return prev_globals != file_globals or prev_funcs != set(file_funcs)

    def index_sqf_file(self, fpath: Path, text: str | None = None) -> bool:
        prev_all = (frozenset(self.workspace_globals), frozenset(self.functions))
        self._index_sqf_file_entries(fpath, text=text)
        self._rebuild_sqf_aggregates()
        curr_all = (frozenset(self.workspace_globals), frozenset(self.functions))
        return curr_all != prev_all

    def remove_sqf_file(self, fpath: Path) -> bool:
        key = self._file_key(fpath)
        prev_all = (frozenset(self.workspace_globals), frozenset(self.functions))
        removed_g = self._sqf_file_globals.pop(key, None) is not None
        removed_f = self._sqf_file_functions.pop(key, None) is not None
        if removed_g or removed_f:
            self._rebuild_sqf_aggregates()
        curr_all = (frozenset(self.workspace_globals), frozenset(self.functions))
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
