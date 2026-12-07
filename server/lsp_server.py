"""JSON-RPC 2.0 Language Server for Arma 3 SQF (stdio transport)."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from .analyzer import (
    MAGIC_GLOBAL_TYPES,
    MAGIC_GLOBAL_VARS,
    MAGIC_LOCAL_TYPES,
    MAGIC_LOCAL_VARS,
    TYPE_ANY,
    AnalysisResult,
    AnalyzerOptions,
    LintDiagnostic,
    LocalVarRef,
    SQFAnalyzer,
    _format_type_set,
)
from .config_loader import ConfigRegistry, GlobalVarDef, compute_global_type
from .lexer import SQFLexer
from .wiki_db import WikiDatabase, sanitize_hover_desc

SEMANTIC_TOKEN_TYPES = ["keyword", "type", "function", "macro", "variable", "parameter"]
_CONTROL_KW_SET = {
    "if", "then", "else", "while", "do", "for", "from", "to", "step",
    "switch", "case", "default", "try", "catch", "throw", "with",
    "waituntil", "exitwith", "foreach", "exit", "break", "breakout",
    "breakto", "breakwith", "continue", "continuewith", "call", "spawn",
    "execvm", "remoteexec", "remoteexeccall", "scopename",
    "private", "params", "param", "and", "or", "not", "in",
}
_CONST_KW_SET = {
    "true", "false", "nil", "objnull", "grpnull", "locationnull", "tasknull",
    "controlnull", "displaynull", "scriptnull", "confignull", "teammembernull",
    "netobjnull", "west", "blufor", "east", "opfor", "independent", "resistance",
    "civilian", "sidelogic", "sideempty", "sideunknown", "sidefriendly",
    "sideenemy", "sideambientlife", "pi", "endl", "linebreak", "missionnamespace",
    "uinamespace", "profilenamespace", "parsingnamespace", "localnamespace",
    "configfile", "missionconfigfile", "campaignconfigfile", "player", "this",
    "thislist", "thistrigger", "thisfsm",
}

_SEVERITY_MAP = {
    "error": 1,
    "warning": 2,
    "info": 3,
    "hint": 4,
}


def uri_to_path(uri: str) -> Path | None:
    if not uri.startswith("file://"):
        return None
    parsed = urllib.parse.urlparse(uri)
    raw_path = urllib.parse.unquote(parsed.path)
    if os.name == "nt" and raw_path.startswith("/") and len(raw_path) > 2 and raw_path[2] == ":":
        raw_path = raw_path[1:]
    return Path(raw_path)


def path_to_uri(p: Path) -> str:
    return p.resolve().as_uri()


_RE_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_EH_COMMANDS = {
    "addeventhandler",
    "addmissioneventhandler",
    "addmpeventhandler",
    "displayaddeventhandler",
    "ctrladdeventhandler",
    "add3deneventhandler",
    "addmusiceventhandler",
    "adduseractioneventhandler",
    "removeeventhandler",
    "removemissioneventhandler",
    "removempeventhandler",
    "displayremoveeventhandler",
    "ctrlremoveeventhandler",
    "remove3deneventhandler",
    "removemusiceventhandler",
    "removeuseractioneventhandler",
    "ingameuiseteventhandler",
    "displayseteventhandler",
    "ctrlseteventhandler",
    "editorseteventhandler",
    "setmusiceventhandler",
}

_SKIP_DIRS = {".git", "node_modules", ".hemttout", "__pycache__", ".vscode"}


class SQFLanguageServer:
    """LSP server managing documents, diagnostics, hover, completion, and definitions."""

    def __init__(self, index_path: Path | None = None) -> None:
        self.wiki_db = WikiDatabase(index_path=index_path)
        self.workspace_roots: list[Path] = []
        self.config_registry = ConfigRegistry([])
        self.analyzer = SQFAnalyzer(self.wiki_db, self.config_registry, [])
        self.options = AnalyzerOptions()
        self.ignored_files: list[str] = ["cba_settings.sqf"]
        self.hemtt_compat: bool = False
        self.documents: dict[str, str] = {}
        self.analyses: dict[str, AnalysisResult] = {}
        self._path_to_uri: dict[Path, str] = {}
        self._published_uris: set[str] = set()
        self._last_broadcast_symbols: tuple[
            frozenset[str],
            frozenset[str],
            frozenset[tuple[str, frozenset[str]]],
            frozenset[tuple[str, frozenset[tuple[str, frozenset[str]]]]],
        ] = (frozenset(), frozenset(), frozenset(), frozenset())
        self._recent_config_mtimes: dict[Path, int] = {}
        self._shutdown_requested = False

    def handle_message(self, msg: dict[str, Any]) -> list[dict[str, Any]]:
        """Process one JSON-RPC message and return outbound messages (responses/notifications)."""
        outbound: list[dict[str, Any]] = []
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            roots: list[Path] = []
            for wf in params.get("workspaceFolders") or []:
                p = uri_to_path(wf.get("uri", ""))
                if p:
                    roots.append(p)
            if not roots and params.get("rootUri"):
                p = uri_to_path(params["rootUri"])
                if p:
                    roots.append(p)
            elif not roots and params.get("rootPath"):
                roots.append(Path(params["rootPath"]))

            self._apply_settings((params.get("initializationOptions") or {}).get("settings") or params.get("initializationOptions") or {})
            if roots:
                self.set_workspace_roots(roots)

            outbound.append(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "capabilities": {
                            "textDocumentSync": 1,  # Full document sync
                            "hoverProvider": True,
                            "definitionProvider": True,
                            "completionProvider": {
                                "triggerCharacters": ["_", "."],
                                "resolveProvider": False,
                            },
                            "semanticTokensProvider": {
                                "legend": {
                                    "tokenTypes": SEMANTIC_TOKEN_TYPES,
                                    "tokenModifiers": [],
                                },
                                "full": True,
                            },
                            "codeActionProvider": {
                                "codeActionKinds": ["quickfix", "source.fixAll"],
                            },
                        },
                        "serverInfo": {
                            "name": "arma3-sqf-linter",
                            "version": "1.2.0",
                        },
                    },
                }
            )
            return outbound

        if method == "initialized":
            outbound.extend(self._analyze_workspace_files())
            return outbound

        if method == "shutdown":
            self._shutdown_requested = True
            outbound.append({"jsonrpc": "2.0", "id": msg_id, "result": None})
            return outbound

        if method == "exit":
            raise SystemExit(0 if self._shutdown_requested else 1)

        if method == "workspace/didChangeConfiguration":
            settings = params.get("settings") or {}
            if "sqfLinter" in settings and isinstance(settings["sqfLinter"], dict):
                settings = settings["sqfLinter"]
            self._apply_settings(settings)
            outbound.extend(self._analyze_all_tracked_and_workspace())
            return outbound

        if method == "workspace/didChangeWatchedFiles":
            changes = params.get("changes") or []
            config_changed = False
            config_paths_changed: list[tuple[Path, int]] = []
            sqf_changed: list[tuple[str, int]] = []
            for ch in changes:
                c_uri = ch.get("uri", "")
                c_type = int(ch.get("type", 2))
                cp = uri_to_path(c_uri)
                if not cp or self._is_ignored_path(cp):
                    continue
                low_name = cp.name.lower()
                if low_name in {"description.ext", "config.cpp"} or low_name.endswith((".hpp", ".ext", ".yml")):
                    config_paths_changed.append((cp, c_type))
                elif low_name.endswith(".sqf"):
                    sqf_changed.append((c_uri, c_type))

            if config_paths_changed:
                for cp, c_type in config_paths_changed:
                    if c_type != 2:
                        config_changed = True
                        break
                    resolved_cp = self._safe_resolve(cp)
                    try:
                        cur_mtime = resolved_cp.stat().st_mtime_ns
                    except OSError:
                        config_changed = True
                        break
                    if self._recent_config_mtimes.get(resolved_cp) != cur_mtime:
                        config_changed = True
                        break
                if config_changed:
                    self._recent_config_mtimes.clear()
                    self._reload_configs()
                    outbound.extend(self._analyze_all_tracked_and_workspace())
                    return outbound

            symbols_changed = False
            deleted_any = False
            for c_uri, c_type in sqf_changed:
                cp = uri_to_path(c_uri)
                norm_uri = self._canonical_uri(c_uri, cp)
                if c_type == 3:  # Deleted
                    deleted_any = True
                    if cp is not None:
                        if self.config_registry.remove_sqf_file(cp):
                            symbols_changed = True
                    if norm_uri not in self.documents:
                        self.analyses.pop(norm_uri, None)
                        self._published_uris.discard(norm_uri)
                        if cp is not None:
                            self._path_to_uri.pop(self._safe_resolve(cp), None)
                        outbound.append(self._empty_diagnostics_msg(norm_uri))
                else:
                    if cp is not None and cp.is_file():
                        if norm_uri not in self.documents:
                            if self.config_registry.index_sqf_file(cp):
                                symbols_changed = True
                            outbound.append(self._analyze_file_on_disk(cp, uri_override=norm_uri))
            if deleted_any or symbols_changed or self._current_symbols() != self._last_broadcast_symbols:
                outbound.extend(self._analyze_all_tracked_and_workspace())
            return outbound

        if method == "sqfLinter/reloadConfigs":
            self._recent_config_mtimes.clear()
            self._reload_configs()
            outbound.extend(self._analyze_all_tracked_and_workspace())
            if msg_id is not None:
                outbound.append({"jsonrpc": "2.0", "id": msg_id, "result": {"functions": len(self.config_registry.functions)}})
            return outbound

        if method == "textDocument/didOpen":
            td = params.get("textDocument") or {}
            uri = td.get("uri", "")
            text = td.get("text", "")
            if uri:
                stale_uri = self._remember_uri(uri)
                if stale_uri:
                    outbound.append(self._empty_diagnostics_msg(stale_uri))
                self.documents[uri] = text
                p = uri_to_path(uri)
                if p and p.name.lower().endswith(".sqf"):
                    self.config_registry.index_sqf_file(p, text)
                outbound.append(self._analyze_and_publish(uri))
            return outbound

        if method == "textDocument/didChange":
            td = params.get("textDocument") or {}
            uri = td.get("uri", "")
            changes = params.get("contentChanges") or []
            if uri and changes:
                stale_uri = self._remember_uri(uri)
                if stale_uri:
                    outbound.append(self._empty_diagnostics_msg(stale_uri))
                self.documents[uri] = changes[-1].get("text", "")
                p = uri_to_path(uri)
                if p and p.name.lower().endswith((".hpp", ".ext", ".cpp")):
                    self._reload_configs()
                elif p and p.name.lower().endswith(".sqf"):
                    self.config_registry.index_sqf_file(p, self.documents[uri])
                outbound.append(self._analyze_and_publish(uri))
            return outbound

        if method == "textDocument/didSave":
            td = params.get("textDocument") or {}
            uri = td.get("uri", "")
            p = uri_to_path(uri)
            is_config_file = bool(
                p
                and (
                    p.name.lower() in {"description.ext", "config.cpp"}
                    or p.name.lower().endswith((".hpp", ".ext", ".yml"))
                )
            )
            if "text" in params and uri and not is_config_file:
                stale_uri = self._remember_uri(uri)
                if stale_uri:
                    outbound.append(self._empty_diagnostics_msg(stale_uri))
                self.documents[uri] = params["text"]
            if p:
                if is_config_file:
                    resolved_p = self._safe_resolve(p)
                    try:
                        self._recent_config_mtimes[resolved_p] = resolved_p.stat().st_mtime_ns
                    except OSError:
                        pass
                    self._reload_configs()
                    outbound.extend(self._analyze_all_tracked_and_workspace())
                    return outbound
                if p.name.lower().endswith(".sqf"):
                    text_for_index = self.documents.get(uri)
                    self.config_registry.index_sqf_file(p, text_for_index)
                    saved_msg = self._analyze_and_publish(uri) if uri in self.documents else None
                    if self._current_symbols() != self._last_broadcast_symbols:
                        outbound.extend(self._analyze_all_tracked_and_workspace())
                        return outbound
                    if saved_msg is not None:
                        outbound.append(saved_msg)
                    return outbound
            if uri and uri in self.documents:
                outbound.append(self._analyze_and_publish(uri))
            return outbound

        if method == "textDocument/didClose":
            td = params.get("textDocument") or {}
            uri = td.get("uri", "")
            self.documents.pop(uri, None)
            if uri:
                fpath = uri_to_path(uri)
                if fpath is not None and fpath.is_file() and fpath.suffix.lower() == ".sqf":
                    # Restore on-disk symbol table & diagnostics for saved files
                    self.config_registry.index_sqf_file(fpath)
                    disk_msg = self._analyze_file_on_disk(fpath, uri_override=uri)
                    if self._current_symbols() != self._last_broadcast_symbols:
                        outbound.extend(self._analyze_all_tracked_and_workspace())
                    else:
                        outbound.append(disk_msg)
                else:
                    if fpath is not None and fpath.suffix.lower() == ".sqf":
                        self.config_registry.remove_sqf_file(fpath)
                    self.analyses.pop(uri, None)
                    self._published_uris.discard(uri)
                    outbound.append(self._empty_diagnostics_msg(uri))
            return outbound

        if method == "textDocument/hover":
            td = params.get("textDocument") or {}
            pos = params.get("position") or {}
            uri = td.get("uri", "")
            result = self._hover(uri, int(pos.get("line", 0)), int(pos.get("character", 0)))
            outbound.append({"jsonrpc": "2.0", "id": msg_id, "result": result})
            return outbound

        if method == "textDocument/definition":
            td = params.get("textDocument") or {}
            pos = params.get("position") or {}
            uri = td.get("uri", "")
            result = self._definition(uri, int(pos.get("line", 0)), int(pos.get("character", 0)))
            outbound.append({"jsonrpc": "2.0", "id": msg_id, "result": result})
            return outbound

        if method == "textDocument/completion":
            td = params.get("textDocument") or {}
            pos = params.get("position") or {}
            uri = td.get("uri", "")
            result = self._completion(uri, int(pos.get("line", 0)), int(pos.get("character", 0)))
            outbound.append({"jsonrpc": "2.0", "id": msg_id, "result": result})
            return outbound

        if method == "textDocument/semanticTokens/full":
            td = params.get("textDocument") or {}
            uri = td.get("uri", "")
            result = self._semantic_tokens(uri)
            outbound.append({"jsonrpc": "2.0", "id": msg_id, "result": result})
            return outbound

        if method == "textDocument/codeAction":
            td = params.get("textDocument") or {}
            uri = td.get("uri", "")
            req_range = params.get("range") or {}
            context = params.get("context") or {}
            result = self._code_actions(uri, req_range, context)
            outbound.append({"jsonrpc": "2.0", "id": msg_id, "result": result})
            return outbound

        if method == "sqfLinter/fixCommandCase":
            td = params.get("textDocument") or {}
            uri = td.get("uri", "")
            edits = self._collect_command_case_edits(uri)
            outbound.append({"jsonrpc": "2.0", "id": msg_id, "result": {"edits": edits}})
            return outbound

        if msg_id is not None:
            outbound.append(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )
        return outbound

    def set_workspace_roots(self, roots: list[Path]) -> None:
        self.workspace_roots = roots
        self.config_registry.set_workspace_roots(roots)
        self.analyzer.set_workspace_roots(roots)

    def _reload_configs(self) -> None:
        self.config_registry.reload()
        for doc_uri, doc_text in self.documents.items():
            p = uri_to_path(doc_uri)
            if p and p.name.lower().endswith(".sqf"):
                self.config_registry.index_sqf_file(p, doc_text)

    def _apply_settings(self, cfg: dict[str, Any]) -> None:
        if not isinstance(cfg, dict):
            return
        pkgs = {"arma3"}
        known_mods = (self.wiki_db.available_packages - {"arma3"}) or {
            "cba",
            "ace",
            "acre",
            "tfar",
            "zen",
        }
        enabled_mods = cfg.get("enabledMods")
        if isinstance(enabled_mods, dict):
            all_mods = known_mods | {str(k).lower() for k in enabled_mods}
            for mod in all_mods:
                if enabled_mods.get(mod, True):
                    pkgs.add(mod)
        elif isinstance(enabled_mods, list):
            pkgs.update(str(m).lower() for m in enabled_mods)
        else:
            pkgs.update(known_mods)
        self.wiki_db.set_enabled_packages(pkgs)

        ignored = cfg.get("ignoredGlobals")
        ignored_set = {str(x).lower() for x in ignored} if isinstance(ignored, list) else set()

        disabled_raw = cfg.get("disabledRules")
        disabled_rules = (
            {str(x).strip().upper() for x in disabled_raw if str(x).strip()}
            if isinstance(disabled_raw, list)
            else set()
        )

        if "ignoredFiles" in cfg:
            raw_ignored_files = cfg.get("ignoredFiles")
            if isinstance(raw_ignored_files, list):
                self.ignored_files = [
                    str(p).strip().replace("\\", "/").lower()
                    for p in raw_ignored_files
                    if str(p).strip()
                ]
            else:
                self.ignored_files = []

        if "hemttCompatibilityActive" in cfg:
            self.hemtt_compat = bool(cfg.get("hemttCompatibilityActive"))
        elif "hemttCompatibility" in cfg:
            raw_hc = cfg.get("hemttCompatibility")
            if isinstance(raw_hc, bool):
                self.hemtt_compat = raw_hc
            elif isinstance(raw_hc, str):
                self.hemtt_compat = raw_hc.strip().lower() == "on"

        self.options = AnalyzerOptions(
            check_missing_private=bool(cfg.get("checkMissingPrivate", False)),
            check_command_case=bool(cfg.get("checkCommandCase", False)),
            unknown_global_severity=str(cfg.get("unknownGlobalSeverity", "warning")),
            type_check_severity=str(cfg.get("typeCheckSeverity", "warning")),
            check_unused_locals=bool(cfg.get("checkUnusedLocals", False)),
            ignored_globals=ignored_set,
            disabled_rules=disabled_rules,
        )

    @staticmethod
    def _safe_resolve(p: Path) -> Path:
        try:
            return p.resolve()
        except OSError:
            return p

    def _current_symbols(
        self,
    ) -> tuple[
        frozenset[str],
        frozenset[str],
        frozenset[tuple[str, frozenset[str]]],
        frozenset[tuple[str, frozenset[tuple[str, frozenset[str]]]]],
    ]:
        return (
            frozenset(self.config_registry.workspace_globals),
            frozenset(self.config_registry.functions),
            self.config_registry.global_type_signature(),
            self.config_registry.sync_call_locals_signature(),
        )

    def _is_ignored_path(self, p: Path) -> bool:
        resolved = self._safe_resolve(p)
        for root in self.workspace_roots:
            resolved_root = self._safe_resolve(root)
            try:
                rel = resolved.relative_to(resolved_root)
                return any(part in _SKIP_DIRS for part in rel.parts)
            except ValueError:
                continue
        return any(part in _SKIP_DIRS for part in p.parts)

    def _is_ignored_file(self, p: Path | None) -> bool:
        if p is None or not self.ignored_files:
            return False
        name_low = p.name.lower()
        resolved = self._safe_resolve(p)
        rel_candidates: list[str] = []
        for root in self.workspace_roots:
            resolved_root = self._safe_resolve(root)
            try:
                rel_candidates.append(resolved.relative_to(resolved_root).as_posix().lower())
            except ValueError:
                continue
        full_posix = resolved.as_posix().lower()

        for pat in self.ignored_files:
            if "/" not in pat:
                if fnmatch.fnmatch(name_low, pat):
                    return True
            else:
                for rel in rel_candidates:
                    if fnmatch.fnmatch(rel, pat):
                        return True
                    if pat.startswith("**/") and fnmatch.fnmatch(rel, pat[3:]):
                        return True
                if fnmatch.fnmatch(full_posix, pat) or fnmatch.fnmatch(full_posix, f"*/{pat.lstrip('/')}"):
                    return True
        return False

    def _remember_uri(self, uri: str) -> str | None:
        fpath = uri_to_path(uri)
        if fpath is not None:
            resolved = self._safe_resolve(fpath)
            old_uri = self._path_to_uri.get(resolved)
            stale_uri: str | None = None
            if old_uri and old_uri != uri:
                self.analyses.pop(old_uri, None)
                if old_uri in self._published_uris:
                    self._published_uris.discard(old_uri)
                    stale_uri = old_uri
            self._path_to_uri[resolved] = uri
            return stale_uri
        return None

    def _canonical_uri(self, uri: str, fpath: Path | None = None) -> str:
        p = fpath if fpath is not None else uri_to_path(uri)
        if p is not None:
            resolved = self._safe_resolve(p)
            if resolved in self._path_to_uri:
                return self._path_to_uri[resolved]
        return uri

    @staticmethod
    def _empty_diagnostics_msg(uri: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {"uri": uri, "diagnostics": []},
        }

    def _iter_workspace_sqf_files(self) -> list[Path]:
        files: list[Path] = []
        seen: set[Path] = set()
        for root in self.workspace_roots:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
                for fname in sorted(filenames):
                    if not fname.lower().endswith(".sqf"):
                        continue
                    fpath = Path(dirpath) / fname
                    if self._is_ignored_file(fpath):
                        continue
                    resolved = self._safe_resolve(fpath)
                    if resolved not in seen:
                        seen.add(resolved)
                        files.append(fpath)
        return files

    def _analyze_text_and_publish(self, uri: str, text: str, fpath: Path | None) -> dict[str, Any]:
        # Skip full SQF parsing for non-SQF files (e.g. .hpp / description.ext) or user-ignored files
        if fpath and (fpath.suffix.lower() not in {".sqf", ""} or self._is_ignored_file(fpath)):
            self.analyses.pop(uri, None)
            self._published_uris.discard(uri)
            return self._empty_diagnostics_msg(uri)

        res = self.analyzer.analyze(text, file_path=fpath, options=self.options)
        self.analyses[uri] = res
        if fpath is not None:
            self.config_registry.update_analyzed_globals(fpath, res.global_defs)
            self.config_registry.update_sync_call_sites(fpath, res.sync_call_sites)
        self._published_uris.add(uri)
        lsp_diags = [self._to_lsp_diag(d) for d in res.diagnostics]
        return {
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {"uri": uri, "diagnostics": lsp_diags},
        }

    def _analyze_and_publish(self, uri: str) -> dict[str, Any]:
        text = self.documents.get(uri, "")
        fpath = uri_to_path(uri)
        return self._analyze_text_and_publish(uri, text, fpath)

    def _analyze_file_on_disk(self, fpath: Path, uri_override: str | None = None) -> dict[str, Any]:
        resolved = self._safe_resolve(fpath)
        uri = uri_override or self._path_to_uri.get(resolved) or path_to_uri(resolved)
        self._path_to_uri.setdefault(resolved, uri)
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            self.analyses.pop(uri, None)
            self._published_uris.discard(uri)
            return self._empty_diagnostics_msg(uri)
        return self._analyze_text_and_publish(uri, text, fpath)

    def _analyze_workspace_files(self) -> list[dict[str, Any]]:
        prev_types = self.config_registry.global_type_signature()
        prev_calls = self.config_registry.sync_call_locals_signature()
        msgs_by_uri: dict[str, dict[str, Any]] = {}
        active_uris: set[str] = set()
        sqf_files = self._iter_workspace_sqf_files()

        def _run_pass() -> None:
            for fpath in sqf_files:
                resolved = self._safe_resolve(fpath)
                uri = self._path_to_uri.get(resolved) or path_to_uri(resolved)
                self._path_to_uri.setdefault(resolved, uri)
                active_uris.add(uri)
                if uri in self.documents:
                    msgs_by_uri[uri] = self._analyze_and_publish(uri)
                else:
                    msgs_by_uri[uri] = self._analyze_file_on_disk(fpath, uri_override=uri)

        _run_pass()
        # If AST analysis refined any global variable types or cross-file synchronous call-site
        # locals, run one follow-up pass so files analyzed earlier see the updated context.
        if (
            self.config_registry.global_type_signature() != prev_types
            or self.config_registry.sync_call_locals_signature() != prev_calls
        ):
            _run_pass()

        self._last_broadcast_symbols = self._current_symbols()
        msgs = list(msgs_by_uri.values())
        # Clear diagnostics for stale or newly-ignored URIs that are not open
        for old_uri in list(self._published_uris):
            if old_uri not in active_uris and old_uri not in self.documents:
                old_path = uri_to_path(old_uri)
                if old_path is None or not old_path.is_file() or self._is_ignored_file(old_path):
                    self.analyses.pop(old_uri, None)
                    self._published_uris.discard(old_uri)
                    msgs.append(self._empty_diagnostics_msg(old_uri))
        return msgs

    def _analyze_all_tracked_and_workspace(self) -> list[dict[str, Any]]:
        msgs = self._analyze_workspace_files()
        seen_uris = {m["params"]["uri"] for m in msgs if m.get("method") == "textDocument/publishDiagnostics"}
        for uri in list(self.documents):
            if uri not in seen_uris:
                msgs.append(self._analyze_and_publish(uri))
        return msgs

    @staticmethod
    def _to_lsp_diag(d: LintDiagnostic) -> dict[str, Any]:
        return {
            "range": {
                "start": {"line": max(0, d.line), "character": max(0, d.col)},
                "end": {"line": max(0, d.end_line), "character": max(0, d.end_col)},
            },
            "severity": _SEVERITY_MAP.get(d.severity, 1),
            "code": d.code,
            "source": "arma3-sqf-linter",
            "message": d.message,
        }

    def _word_at(self, text: str, line: int, char: int) -> tuple[str, tuple[int, int, int, int]] | None:
        lines = text.splitlines()
        if line < 0 or line >= len(lines):
            return None
        row = lines[line]
        for m in _RE_WORD.finditer(row):
            if m.start() <= char <= m.end():
                word = m.group(0)
                start_col, end_col = m.start(), m.end()
                # Check two-word command (e.g. `diag log`)
                if word.lower() in self.wiki_db.two_word_prefixes:
                    rest = row[end_col:].lstrip(" \t")
                    m2 = _RE_WORD.match(rest)
                    if m2 and (word.lower(), m2.group(0).lower()) in self.wiki_db.two_word_commands:
                        ws = len(row[end_col:]) - len(rest)
                        return f"{word} {m2.group(0)}", (line, start_col, line, end_col + ws + m2.end())
                # Also check if cursor is on the second word of a two-word command
                prefix_part = row[:start_col].rstrip(" \t")
                m_prev = re.search(r"([A-Za-z_][A-Za-z0-9_]*)$", prefix_part)
                if m_prev and (m_prev.group(1).lower(), word.lower()) in self.wiki_db.two_word_commands:
                    return f"{m_prev.group(1)} {word}", (line, m_prev.start(1), line, end_col)
                return word, (line, start_col, line, end_col)
        return None

    @staticmethod
    def _cursor_context(
        text: str, target_line: int, target_char: int
    ) -> tuple[str, str | None, str | None]:
        """Return (context, string_value, preceding_ident_lower) at (target_line, target_char).

        context is one of: 'code', 'string', 'comment'.
        """
        cur_line = 0
        cur_col = 0
        i = 0
        n = len(text)
        last_ident: str | None = None

        while i < n:
            if (cur_line, cur_col) > (target_line, target_char):
                break
            ch = text[i]

            if ch == "\n":
                cur_line += 1
                cur_col = 0
                i += 1
                continue

            # Line comment //
            if ch == "/" and i + 1 < n and text[i + 1] == "/":
                start_l, start_c = cur_line, cur_col
                nl = text.find("\n", i + 2)
                end_i = n if nl == -1 else nl
                end_c = start_c + (end_i - i)
                if start_l == target_line and start_c <= target_char <= end_c:
                    return "comment", None, None
                cur_col = end_c
                i = end_i
                continue

            # Block comment /* ... */
            if ch == "/" and i + 1 < n and text[i + 1] == "*":
                start_l, start_c = cur_line, cur_col
                i += 2
                cur_col += 2
                while i < n:
                    if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                        i += 2
                        cur_col += 2
                        break
                    if text[i] == "\n":
                        cur_line += 1
                        cur_col = 0
                    else:
                        cur_col += 1
                    i += 1
                if (start_l, start_c) <= (target_line, target_char) < (cur_line, cur_col):
                    return "comment", None, None
                continue

            # String literal "..." or '...'
            if ch in ('"', "'"):
                quote = ch
                start_l, start_c = cur_line, cur_col
                i += 1
                cur_col += 1
                buf: list[str] = []
                while i < n:
                    c2 = text[i]
                    if c2 == quote:
                        if i + 1 < n and text[i + 1] == quote:
                            buf.append(quote)
                            i += 2
                            cur_col += 2
                            continue
                        i += 1
                        cur_col += 1
                        break
                    buf.append(c2)
                    if c2 == "\n":
                        cur_line += 1
                        cur_col = 0
                    else:
                        cur_col += 1
                    i += 1
                if (start_l, start_c) <= (target_line, target_char) < (cur_line, cur_col):
                    return "string", "".join(buf), last_ident
                last_ident = None
                continue

            if ch.isalpha() or ch == "_":
                start = i
                i += 1
                cur_col += 1
                while i < n and (text[i].isalnum() or text[i] == "_"):
                    i += 1
                    cur_col += 1
                last_ident = text[start:i].lower()
                continue

            if ch not in " \t\r[":
                last_ident = None

            i += 1
            cur_col += 1

        return "code", None, None

    @staticmethod
    def _find_var_ref(
        analysis: AnalysisResult, line: int, char: int, low_name: str
    ) -> LocalVarRef | None:
        for ref in analysis.var_refs:
            if ref.name.lower() != low_name:
                continue
            if (ref.line, ref.col) <= (line, char) <= (ref.end_line, ref.end_col):
                return ref
        return None

    def _format_display_path(self, def_uri: str | None, fpath: Path | None) -> str:
        target = fpath if fpath is not None else (uri_to_path(def_uri) if def_uri else None)
        if target is not None:
            resolved = self._safe_resolve(target)
            for root in self.workspace_roots:
                resolved_root = self._safe_resolve(root)
                try:
                    return resolved.relative_to(resolved_root).as_posix()
                except ValueError:
                    continue
            return target.name
        return def_uri or ""

    def _resolve_global_defs(self, current_uri: str, low_name: str) -> list[tuple[str | None, GlobalVarDef]]:
        """Collect and prioritize all known assignments for a global variable across the workspace."""
        by_file: dict[str, list[tuple[str | None, GlobalVarDef]]] = {}

        for d in self.config_registry.get_global_defs(low_name):
            if d.file_path is not None:
                resolved = self._safe_resolve(d.file_path)
                def_uri = self._path_to_uri.get(resolved) or path_to_uri(resolved)
                fkey = str(resolved)
            else:
                def_uri = None
                fkey = ""
            by_file.setdefault(fkey, []).append((def_uri, d))

        for a_uri, a_res in self.analyses.items():
            a_defs = a_res.global_defs.get(low_name)
            if not a_defs:
                continue
            a_path = uri_to_path(a_uri)
            fkey = str(self._safe_resolve(a_path)) if a_path is not None else a_uri
            by_file[fkey] = [(a_uri, d) for d in a_defs]

        results: list[tuple[str | None, GlobalVarDef]] = []
        seen: set[tuple[str | None, int, int, str]] = set()
        for entries in by_file.values():
            for def_uri, d in entries:
                dedup_key = (def_uri, d.line, d.col, d.kind)
                if dedup_key not in seen:
                    seen.add(dedup_key)
                    results.append((def_uri, d))

        def sort_key(item: tuple[str | None, GlobalVarDef]) -> tuple[int, int, int, int, str, int, int]:
            def_uri, d = item
            is_broadcast = 1 if d.kind == "publicVariable" else 0
            is_cba = 0 if d.kind == "CBA_fnc_addSetting" else 1
            fname = (
                d.file_path.name.lower()
                if d.file_path is not None
                else (uri_to_path(def_uri).name.lower() if def_uri and uri_to_path(def_uri) else "")
            )
            is_init = (
                0
                if fname.startswith(("init", "xeh_preinit", "fn_preinit", "fn_init", "fnc_preinit", "fnc_init"))
                else 1
            )
            is_current = 0 if def_uri == current_uri else 1
            return (is_broadcast, is_cba, is_init, is_current, def_uri or "", d.line, d.col)

        results.sort(key=sort_key)
        return results

    @staticmethod
    def _global_assign_verb(d: GlobalVarDef) -> str:
        if d.kind == "setVariable":
            if d.namespace:
                return f"Assigned via `{d.namespace} setVariable`"
            return "Assigned via `setVariable`"
        if d.kind == "CBA_fnc_addSetting":
            return "Defined via `CBA_fnc_addSetting`"
        if d.kind == "publicVariable":
            return "Broadcast via `publicVariable`"
        return "Assigned"

    def _format_global_hover(
        self, word: str, gdefs: list[tuple[str | None, GlobalVarDef]]
    ) -> str:
        primary_def = gdefs[0][1]
        display_name = primary_def.name or word
        badge = "Global Variable (CBA Setting)" if primary_def.kind == "CBA_fnc_addSetting" else "Global Variable"

        inferred_type = compute_global_type([d for _, d in gdefs])
        type_str = _format_type_set(inferred_type)

        # Deduplicate display lines by (def_uri, line, kind)
        loc_entries: list[tuple[str | None, GlobalVarDef]] = []
        seen_locs: set[tuple[str | None, int, str]] = set()
        for def_uri, d in gdefs:
            lkey = (def_uri, d.line, d.kind)
            if lkey not in seen_locs:
                seen_locs.add(lkey)
                loc_entries.append((def_uri, d))

        def fmt_loc(def_uri: str | None, d: GlobalVarDef) -> str:
            verb = self._global_assign_verb(d)
            if def_uri:
                disp = self._format_display_path(def_uri, d.file_path)
                return f"{verb} in [{disp}:{d.line + 1}]({def_uri}#L{d.line + 1})"
            return f"{verb} on line {d.line + 1}"

        header = f"`{display_name}` — *{badge}*"
        if len(loc_entries) == 1:
            def_uri, d = loc_entries[0]
            return f"{header}\n\n**Type:** `{type_str}` · {fmt_loc(def_uri, d)}"

        max_show = 5
        bullets = [f"- {fmt_loc(def_uri, d)}" for def_uri, d in loc_entries[:max_show]]
        if len(loc_entries) > max_show:
            bullets.append(f"- *...and {len(loc_entries) - max_show} more*")
        return f"{header}\n\n**Type:** `{type_str}`\n\n**Assigned in:**\n" + "\n".join(bullets)

    def _hover(self, uri: str, line: int, char: int) -> dict[str, Any] | None:
        text = self.documents.get(uri)
        if text is None:
            return None

        ctx, str_val, prev_cmd = self._cursor_context(text, line, char)
        if ctx == "comment":
            return None
        if ctx == "string":
            # Only show Event Handler hover when inside an event handler command's string argument
            if str_val and prev_cmd in _EH_COMMANDS:
                ev_list = self.wiki_db.get_event(str_val)
                if ev_list:
                    ev = ev_list[0]
                    parts = [f"### Event Handler: `{ev['id']}` (*{ev['namespace']}*)"]
                    clean_desc = sanitize_hover_desc(ev.get("desc") or "")
                    if clean_desc:
                        parts.append(clean_desc)
                    if ev.get("params"):
                        p_str = ", ".join(f"`{p['name']}: {p['type']}`" for p in ev["params"])
                        parts.append(f"**Params (`_this`):** {p_str}")
                    parts.append(f"[HEMTT Wiki]({ev['wiki_url']})")
                    return {"contents": {"kind": "markdown", "value": "\n\n".join(parts)}}
            return None

        found = self._word_at(text, line, char)
        if not found:
            return None
        word, (sl, sc, el, ec) = found

        # Suppress SQF command hover on preprocessor directive keywords like #if / #else / #define
        lines = text.splitlines()
        if 0 <= sl < len(lines):
            before_word = lines[sl][:sc].lstrip()
            if before_word.startswith("#") and before_word[1:].strip() == "":
                return None

        hover_range = {
            "start": {"line": sl, "character": sc},
            "end": {"line": el, "character": ec},
        }

        analysis = self.analyses.get(uri)

        # 1. Exact case-sensitive macro match takes priority over case-insensitive SQF commands
        if analysis and word in analysis.macros:
            m = analysis.macros[word]
            sig = f"{m.name}({', '.join(m.params)})" if m.params is not None else m.name
            return {
                "contents": {
                    "kind": "markdown",
                    "value": f"### Macro `{sig}`\n\n```sqf\n#define {sig} {m.body}\n```",
                },
                "range": hover_range,
            }

        # 2. Built-in SQF command (suppressed in HEMTT compat mode)
        wiki_cmd = self.wiki_db.get_command(word)
        if wiki_cmd is not None:
            if self.hemtt_compat:
                return None
            return {
                "contents": {"kind": "markdown", "value": wiki_cmd.format_hover_markdown()},
                "range": hover_range,
            }

        # 2b. BI / mod wiki function (kept in HEMTT compat mode)
        wiki_fn = self.wiki_db.get_function(word)
        if wiki_fn is not None:
            return {
                "contents": {"kind": "markdown", "value": wiki_fn.format_hover_markdown()},
                "range": hover_range,
            }

        # 3. Custom workspace function (CfgFunctions / PREP / SQF)
        custom_fn = self.config_registry.get_function(word)
        if custom_fn is not None:
            return {
                "contents": {"kind": "markdown", "value": custom_fn.format_hover_markdown()},
                "range": hover_range,
            }

        # 4. Custom .hemtt command
        custom_cmd = self.config_registry.get_custom_command(word)
        if custom_cmd is not None:
            if self.hemtt_compat:
                return None
            return {
                "contents": {"kind": "markdown", "value": custom_cmd.format_hover_markdown()},
                "range": hover_range,
            }

        # 5. Local variable info
        if analysis:
            if word.startswith("_"):
                low = word.lower()
                ref = self._find_var_ref(analysis, line, char, low)
                if ref is not None:
                    if ref.out_of_scope and ref.defn is not None:
                        return {
                            "contents": {
                                "kind": "markdown",
                                "value": (
                                    f"`{word}` — *Local Variable (out of scope)*\n\n"
                                    f"Defined in an outer scope on line {ref.defn.line + 1} (`{ref.defn.kind}`), "
                                    f"which is not accessible inside this code block."
                                ),
                            },
                            "range": hover_range,
                        }
                    if ref.defn is None:
                        return {
                            "contents": {
                                "kind": "markdown",
                                "value": f"`{word}` — *Local Variable (undefined)*\n\nNot declared in the current scope.",
                            },
                            "range": hover_range,
                        }
                    type_str = _format_type_set(ref.inferred_type)
                    if ref.defn.kind == "implicit" and low in MAGIC_LOCAL_VARS:
                        return {
                            "contents": {
                                "kind": "markdown",
                                "value": f"`{word}` — *SQF Magic Local Variable*\n\n**Type:** `{type_str}`",
                            },
                            "range": hover_range,
                        }
                    if ref.defn.kind == "implicit":
                        return {
                            "contents": {
                                "kind": "markdown",
                                "value": f"`{word}` — *Implicit Local Variable*\n\n**Type:** `{type_str}`",
                            },
                            "range": hover_range,
                        }
                    return {
                        "contents": {
                            "kind": "markdown",
                            "value": (
                                f"`{ref.defn.name}` — *Local Variable*\n\n"
                                f"**Type:** `{type_str}` · Declared via `{ref.defn.kind}` on line {ref.defn.line + 1}"
                            ),
                        },
                        "range": hover_range,
                    }
                if low in MAGIC_LOCAL_VARS:
                    type_str = _format_type_set(MAGIC_LOCAL_TYPES.get(low, TYPE_ANY))
                    return {
                        "contents": {
                            "kind": "markdown",
                            "value": f"`{word}` — *SQF Magic Local Variable*\n\n**Type:** `{type_str}`",
                        },
                        "range": hover_range,
                    }

        # 6. Global variable info (workspace & current file)
        if not word.startswith("_"):
            low = word.lower()
            gdefs = self._resolve_global_defs(uri, low)
            if gdefs:
                return {
                    "contents": {
                        "kind": "markdown",
                        "value": self._format_global_hover(word, gdefs),
                    },
                    "range": hover_range,
                }
            if low in MAGIC_GLOBAL_VARS:
                m_type = MAGIC_GLOBAL_TYPES.get(low)
                md_val = f"`{word}` — *SQF Magic Global Variable*"
                if m_type:
                    md_val += f"\n\n**Type:** `{_format_type_set(m_type)}`"
                return {
                    "contents": {
                        "kind": "markdown",
                        "value": md_val,
                    },
                    "range": hover_range,
                }
            if low in self.options.ignored_globals:
                return {
                    "contents": {
                        "kind": "markdown",
                        "value": f"`{word}` — *Global Variable (ignored via settings)*",
                    },
                    "range": hover_range,
                }

        return None

    def _definition(self, uri: str, line: int, char: int) -> dict[str, Any] | None:
        text = self.documents.get(uri)
        if text is None:
            return None
        ctx, _, _ = self._cursor_context(text, line, char)
        if ctx != "code":
            return None
        found = self._word_at(text, line, char)
        if not found:
            return None
        word, _ = found

        custom_fn = self.config_registry.get_function(word)
        if custom_fn is not None:
            target_path = custom_fn.file_path if (custom_fn.file_path and custom_fn.file_path.exists()) else custom_fn.config_path
            if target_path is not None:
                return {
                    "uri": path_to_uri(target_path),
                    "range": {
                        "start": {"line": custom_fn.line, "character": 0},
                        "end": {"line": custom_fn.line, "character": 0},
                    },
                }

        analysis = self.analyses.get(uri)
        if analysis and word.startswith("_"):
            ref = self._find_var_ref(analysis, line, char, word.lower())
            if ref is not None and ref.defn is not None and not ref.out_of_scope and ref.defn.kind != "implicit":
                d = ref.defn
                return {
                    "uri": uri,
                    "range": {
                        "start": {"line": d.line, "character": d.col},
                        "end": {"line": d.end_line, "character": d.end_col},
                    },
                }

        if (
            not word.startswith("_")
            and self.wiki_db.lookup(word) is None
            and self.config_registry.get_custom_command(word) is None
        ):
            gdefs = self._resolve_global_defs(uri, word.lower())
            if gdefs:
                target_uri, d = gdefs[0]
                dest_uri = target_uri or (path_to_uri(d.file_path) if d.file_path else uri)
                return {
                    "uri": dest_uri,
                    "range": {
                        "start": {"line": d.line, "character": d.col},
                        "end": {"line": d.end_line, "character": d.end_col},
                    },
                }
        return None

    def _completion(self, uri: str, line: int, char: int) -> dict[str, Any]:
        text = self.documents.get(uri, "")
        lines = text.splitlines()
        prefix = ""
        if 0 <= line < len(lines):
            row = lines[line][:char]
            m = re.search(r"([A-Za-z_][A-Za-z0-9_]*)$", row)
            if m:
                prefix = m.group(1).lower()

        items: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add_item(
            label: str,
            kind: int,
            detail: str,
            sort_group: str,
            doc: str = "",
        ) -> None:
            low = label.lower()
            if low in seen:
                return
            seen.add(low)
            entry: dict[str, Any] = {
                "label": label,
                "kind": kind,
                "detail": detail,
                "sortText": f"{sort_group}_{low}",
            }
            if doc:
                entry["documentation"] = doc
            items.append(entry)

        # 1. In-scope / file local variables (suppressed in HEMTT compat mode)
        analysis = self.analyses.get(uri)
        if not self.hemtt_compat and analysis:
            for low, defs in analysis.local_defs.items():
                if not prefix or low.startswith(prefix):
                    add_item(defs[0].name, 6, f"local ({defs[0].kind})", "0")
        if prefix.startswith("_"):
            return {"isIncomplete": False, "items": items[:100]}

        # 2. Prefix matches: SQF commands, custom functions, and wiki functions
        cmd_prefix: list[tuple[str, str, Any]] = []
        cmd_substr: list[tuple[str, str, Any]] = []
        if not self.hemtt_compat:
            for low, cmd in self.wiki_db.commands.items():
                if " " in low or not (low[0].isalpha() or low[0] == "_"):
                    continue
                label = cmd.name.replace(" ", "_")
                if not prefix or low.startswith(prefix):
                    cmd_prefix.append((low, label, cmd))
                elif len(prefix) >= 2 and prefix in low:
                    cmd_substr.append((low, label, cmd))

            for _, label, cmd in sorted(cmd_prefix, key=lambda x: x[0])[:200]:
                sig = cmd.signatures[0]["signature"] if cmd.signatures else "SQF Command"
                add_item(
                    label,
                    14,
                    sig,
                    "1",
                    cmd.desc[:240] if cmd.desc else "",
                )

        custom_prefix = []
        custom_substr = []
        for low, fn in self.config_registry.functions.items():
            if not prefix or low.startswith(prefix):
                custom_prefix.append((low, fn))
            elif len(prefix) >= 2 and prefix in low:
                custom_substr.append((low, fn))

        for _, fn in sorted(custom_prefix, key=lambda x: x[0])[:100]:
            add_item(
                fn.name,
                3,
                f"Custom ({fn.source_kind})",
                "1",
                fn.description or "",
            )

        # Workspace & current-file global variables
        global_candidates: dict[str, str] = {}
        if analysis:
            for low, defs in analysis.global_defs.items():
                if defs and not low.startswith("_"):
                    global_candidates[low] = defs[0].name
        for low, defs in self.config_registry.global_vars.items():
            if defs and not low.startswith("_") and low not in global_candidates:
                global_candidates[low] = defs[0].name

        global_prefix = [
            (low, name)
            for low, name in global_candidates.items()
            if not prefix or low.startswith(prefix)
        ]
        for _, name in sorted(global_prefix, key=lambda x: x[0])[:100]:
            add_item(name, 6, "Global variable", "2")

        # Wiki functions (BI / CBA / ACE3 / ACRE2 / TFAR / ZEN) — match prefixes from the 1st character
        # so VS Code keeps this completion provider active while typing e.g. `B` -> `BI` -> `BIS`.
        fn_prefix: list[tuple[str, Any]] = []
        fn_substr: list[tuple[str, Any]] = []
        for low, fn in self.wiki_db.functions.items():
            if (fn.package or "arma3").lower() not in self.wiki_db.enabled_packages:
                continue
            if not prefix or low.startswith(prefix):
                fn_prefix.append((low, fn))
            elif len(prefix) >= 2 and prefix in low:
                fn_substr.append((low, fn))

        fn_prefix.sort(key=lambda x: x[0])
        if len(fn_prefix) > 120:
            groups: dict[str, list[tuple[str, Any]]] = {}
            for item in fn_prefix:
                tag = item[0].split("_", 1)[0]
                groups.setdefault(tag, []).append(item)
            if len(groups) > 1:
                tag_order = sorted(
                    groups.keys(),
                    key=lambda t: (0 if t == "bis" else 1, t),
                )
                fn_prefix_limited: list[tuple[str, Any]] = []
                idx = 0
                while len(fn_prefix_limited) < 120:
                    added = False
                    for t in tag_order:
                        g = groups[t]
                        if idx < len(g):
                            fn_prefix_limited.append(g[idx])
                            added = True
                            if len(fn_prefix_limited) >= 120:
                                break
                    if not added:
                        break
                    idx += 1
            else:
                fn_prefix_limited = fn_prefix[:120]
        else:
            fn_prefix_limited = fn_prefix

        for _, fn in fn_prefix_limited:
            add_item(
                fn.name,
                3,
                f"Function ({fn.package})",
                "2",
                fn.desc[:240] if fn.desc else "",
            )

        if len(prefix) >= 2:
            if not self.hemtt_compat:
                for _, label, cmd in sorted(cmd_substr, key=lambda x: x[0])[:80]:
                    add_item(
                        label,
                        14,
                        "SQF Command",
                        "3",
                        cmd.desc[:240] if cmd.desc else "",
                    )
            for _, fn in sorted(custom_substr, key=lambda x: x[0])[:60]:
                add_item(
                    fn.name,
                    3,
                    f"Custom ({fn.source_kind})",
                    "3",
                    fn.description or "",
                )
            for _, fn in sorted(fn_substr, key=lambda x: x[0])[:80]:
                add_item(
                    fn.name,
                    3,
                    f"Function ({fn.package})",
                    "4",
                    fn.desc[:240] if fn.desc else "",
                )

        return {"isIncomplete": True, "items": items}

    @staticmethod
    def _mask_preprocessor_directives(text: str) -> str:
        """Replace preprocessor directive lines (including '\\' continuations) with blank lines
        while preserving lines inside /* ... */ block comments and string literals."""
        raw_lines = text.splitlines(keepends=True)
        out: list[str] = []
        in_block_comment = False
        in_dq = False
        in_sq = False
        in_directive_cont = False

        for line in raw_lines:
            stripped_nl = line.rstrip("\r\n")
            newline_part = line[len(stripped_nl) :]

            if in_directive_cont:
                out.append(newline_part or "\n")
                in_directive_cont = stripped_nl.rstrip().endswith("\\")
                continue

            if not in_block_comment and not in_dq and not in_sq:
                lstr = stripped_nl.lstrip()
                if lstr.startswith("#") and not lstr.startswith("#!"):
                    out.append(newline_part or "\n")
                    in_directive_cont = stripped_nl.rstrip().endswith("\\")
                    continue

            out.append(line)
            # Update comment / string state across this line
            i = 0
            n = len(stripped_nl)
            while i < n:
                if in_block_comment:
                    if stripped_nl[i : i + 2] == "*/":
                        in_block_comment = False
                        i += 2
                        continue
                    i += 1
                elif in_dq:
                    if stripped_nl[i] == '"':
                        if i + 1 < n and stripped_nl[i + 1] == '"':
                            i += 2
                            continue
                        in_dq = False
                    i += 1
                elif in_sq:
                    if stripped_nl[i] == "'":
                        if i + 1 < n and stripped_nl[i + 1] == "'":
                            i += 2
                            continue
                        in_sq = False
                    i += 1
                else:
                    if stripped_nl[i : i + 2] == "//":
                        break
                    if stripped_nl[i : i + 2] == "/*":
                        in_block_comment = True
                        i += 2
                        continue
                    if stripped_nl[i] == '"':
                        in_dq = True
                    elif stripped_nl[i] == "'":
                        in_sq = True
                    i += 1

        return "".join(out)

    def _semantic_tokens(self, uri: str) -> dict[str, list[int]]:
        text = self.documents.get(uri)
        if not text:
            return {"data": []}

        # Tokenize raw document text (skipping #directives safely) so positions match editor offsets exactly
        masked = self._mask_preprocessor_directives(text)
        lex_res = SQFLexer(self.wiki_db).tokenize(masked)
        analysis = self.analyses.get(uri)
        macros = analysis.macros if analysis else {}

        data: list[int] = []
        prev_line = 0
        prev_char = 0

        for tok in lex_res.tokens:
            if tok.kind != "IDENT" or tok.line != tok.end_line:
                continue
            length = tok.end_col - tok.col
            if length <= 0:
                continue

            val = tok.value
            low = val.lower()
            tok_type: int | None = None

            if val in macros:
                tok_type = 3  # macro
            elif val.startswith("_"):
                if low in MAGIC_LOCAL_VARS:
                    # Leave engine magic variables (_this, _x, _forEachIndex, ...) to TextMate's variable.language.magic.sqf
                    tok_type = None
                else:
                    # Always color all user local variables consistently as `variable`
                    tok_type = 4  # variable
            elif low in _CONTROL_KW_SET:
                tok_type = 0  # keyword
            elif low in _CONST_KW_SET:
                # Leave language constants (true, false, nil, player, west, ...) to TextMate's constant.language.sqf
                # so they are colored distinctly from control-flow keywords (if, then, else, ...).
                tok_type = None
            elif self.wiki_db.get_function(low) is not None or self.config_registry.get_function(low) is not None:
                tok_type = 2  # function
            elif self.wiki_db.get_command(low) is not None or self.config_registry.get_custom_command(low) is not None:
                tok_type = 1  # type (distinct color for built-in commands)
            elif self.config_registry.is_workspace_global(low):
                tok_type = 4  # variable

            if tok_type is None:
                continue

            delta_line = tok.line - prev_line
            delta_start = tok.col if delta_line > 0 else tok.col - prev_char
            data.extend((delta_line, delta_start, length, tok_type, 0))
            prev_line = tok.line
            prev_char = tok.col

        return {"data": data}

    def _collect_command_case_edits(self, uri: str) -> list[dict[str, Any]]:
        """Return LSP TextEdits fixing SQF command casing in raw document text."""
        text = self.documents.get(uri)
        if not text:
            return []
        masked = self._mask_preprocessor_directives(text)
        lex_res = SQFLexer(self.wiki_db).tokenize(masked)
        analysis = self.analyses.get(uri)
        macros = analysis.macros if analysis else {}

        edits: list[dict[str, Any]] = []
        for tok in lex_res.tokens:
            if tok.kind != "IDENT" or tok.line != tok.end_line:
                continue
            val = tok.value
            if val.startswith("_") or val in macros:
                continue
            cmd = self.wiki_db.get_command(val)
            if cmd is None:
                continue
            canonical = cmd.name.replace(" ", "_")
            if val != canonical:
                edits.append(
                    {
                        "range": {
                            "start": {"line": tok.line, "character": tok.col},
                            "end": {"line": tok.end_line, "character": tok.end_col},
                        },
                        "newText": canonical,
                        "_oldText": val,
                    }
                )
        return edits

    @staticmethod
    def _ranges_overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
        a_start = (int(a.get("start", {}).get("line", 0)), int(a.get("start", {}).get("character", 0)))
        a_end = (int(a.get("end", {}).get("line", 0)), int(a.get("end", {}).get("character", 0)))
        b_start = (int(b.get("start", {}).get("line", 0)), int(b.get("start", {}).get("character", 0)))
        b_end = (int(b.get("end", {}).get("line", 0)), int(b.get("end", {}).get("character", 0)))
        return a_start <= b_end and b_start <= a_end

    @staticmethod
    def _append_code_to_directive_line(line_text: str, directive_kind: str, code: str) -> str | None:
        """If `line_text` is a pure `// sqf-<directive_kind> CODE1, ...` comment, append `code`."""
        m = re.match(
            rf"^([ \t]*//\s*sqf-{re.escape(directive_kind)}\b(?:\s*:?\s*))(.*)$",
            line_text,
            re.IGNORECASE,
        )
        if not m:
            return None
        prefix, tail = m.group(1), m.group(2)
        reason_part = ""
        if "--" in tail:
            code_part, rest = tail.split("--", 1)
            reason_part = " --" + rest
        else:
            code_part = tail
        existing_codes: list[str] = []
        extra_tokens: list[str] = []
        for tok in re.split(r"[\s,]+", code_part.strip()):
            if not tok:
                continue
            if not extra_tokens and re.match(r"^[A-Za-z]{2,4}\d{3}$", tok):
                existing_codes.append(tok.upper())
            else:
                extra_tokens.append(tok)
        if not existing_codes:
            return None
        code_up = code.upper()
        if code_up not in existing_codes:
            existing_codes.append(code_up)
        extra_suffix = (" " + " ".join(extra_tokens)) if extra_tokens else ""
        sep = "" if prefix.endswith((" ", "\t")) else " "
        return f"{prefix}{sep}{', '.join(existing_codes)}{extra_suffix}{reason_part}"

    @classmethod
    def _build_suppress_line_edit(cls, text: str, target_line: int, code: str | None) -> dict[str, Any]:
        raw_lines = text.splitlines()
        line_idx = max(0, min(target_line, len(raw_lines)))
        if code and line_idx > 0:
            prev_line = raw_lines[line_idx - 1]
            updated = cls._append_code_to_directive_line(prev_line, "disable-next-line", code)
            if updated is not None:
                return {
                    "range": {
                        "start": {"line": line_idx - 1, "character": 0},
                        "end": {"line": line_idx - 1, "character": len(prev_line)},
                    },
                    "newText": updated,
                }
        indent = ""
        if line_idx < len(raw_lines):
            row = raw_lines[line_idx]
            indent = row[: len(row) - len(row.lstrip(" \t"))]
        directive = f"{indent}// sqf-disable-next-line {code.upper()}\n" if code else f"{indent}// sqf-disable-next-line\n"
        return {
            "range": {
                "start": {"line": line_idx, "character": 0},
                "end": {"line": line_idx, "character": 0},
            },
            "newText": directive,
        }

    @classmethod
    def _build_suppress_file_edit(cls, text: str, code: str | None) -> dict[str, Any]:
        raw_lines = text.splitlines()
        if code:
            for idx, row in enumerate(raw_lines[:10]):
                updated = cls._append_code_to_directive_line(row, "disable-file", code)
                if updated is not None:
                    return {
                        "range": {
                            "start": {"line": idx, "character": 0},
                            "end": {"line": idx, "character": len(row)},
                        },
                        "newText": updated,
                    }
        directive = f"// sqf-disable-file {code.upper()}\n" if code else "// sqf-disable-file\n"
        return {
            "range": {
                "start": {"line": 0, "character": 0},
                "end": {"line": 0, "character": 0},
            },
            "newText": directive,
        }

    def _code_actions(
        self, uri: str, req_range: dict[str, Any], context: dict[str, Any]
    ) -> list[dict[str, Any]]:
        raw_edits = self._collect_command_case_edits(uri)
        only_kinds = context.get("only") or []
        want_quickfix = not only_kinds or any(str(k).startswith("quickfix") for k in only_kinds)
        want_fixall = not only_kinds or any(str(k).startswith("source.fixAll") for k in only_kinds)

        actions: list[dict[str, Any]] = []
        overlapping_count = 0

        if raw_edits:
            if want_quickfix and req_range:
                for ed in raw_edits:
                    if self._ranges_overlap(ed["range"], req_range):
                        overlapping_count += 1
                        actions.append(
                            {
                                "title": f"Change '{ed['_oldText']}' to '{ed['newText']}'",
                                "kind": "quickfix",
                                "isPreferred": True,
                                "edit": {
                                    "changes": {
                                        uri: [
                                            {"range": ed["range"], "newText": ed["newText"]}
                                        ]
                                    }
                                },
                            }
                        )

            clean_all = [{"range": ed["range"], "newText": ed["newText"]} for ed in raw_edits]
            if want_fixall:
                actions.append(
                    {
                        "title": f"Fix all SQF command casing in file ({len(clean_all)})",
                        "kind": "source.fixAll",
                        "edit": {"changes": {uri: clean_all}},
                    }
                )
            if want_quickfix and overlapping_count > 0 and len(clean_all) > 1:
                actions.append(
                    {
                        "title": f"Fix all SQF command casing in file ({len(clean_all)})",
                        "kind": "quickfix",
                        "edit": {"changes": {uri: clean_all}},
                    }
                )

        # Per-diagnostic suppression Quick Fixes
        if want_quickfix and req_range:
            analysis = self.analyses.get(uri)
            text = self.documents.get(uri, "")
            if analysis and analysis.diagnostics:
                seen_line_codes: set[tuple[int, str]] = set()
                seen_file_codes: set[str] = set()
                seen_globals: set[str] = set()
                for d in analysis.diagnostics:
                    d_range = {
                        "start": {"line": max(0, d.line), "character": max(0, d.col)},
                        "end": {"line": max(0, d.end_line), "character": max(0, d.end_col)},
                    }
                    if not self._ranges_overlap(d_range, req_range):
                        continue
                    code = d.code.upper()
                    if (d.line, code) not in seen_line_codes:
                        seen_line_codes.add((d.line, code))
                        line_edit = self._build_suppress_line_edit(text, d.line, code)
                        actions.append(
                            {
                                "title": f"Suppress {code} on this line",
                                "kind": "quickfix",
                                "edit": {"changes": {uri: [line_edit]}},
                            }
                        )
                    if code == "LNT004":
                        gm = re.search(r"Unknown global identifier or function '([^']+)'", d.message)
                        if gm:
                            gname = gm.group(1)
                            if gname.lower() not in seen_globals:
                                seen_globals.add(gname.lower())
                                actions.append(
                                    {
                                        "title": f"Ignore global '{gname}' in workspace settings",
                                        "kind": "quickfix",
                                        "command": {
                                            "command": "sqfLinter.addIgnoredGlobal",
                                            "title": f"Ignore global '{gname}'",
                                            "arguments": [gname],
                                        },
                                    }
                                )
                    if code not in seen_file_codes:
                        seen_file_codes.add(code)
                        file_edit = self._build_suppress_file_edit(text, code)
                        actions.append(
                            {
                                "title": f"Suppress {code} in this file",
                                "kind": "quickfix",
                                "edit": {"changes": {uri: [file_edit]}},
                            }
                        )
                        actions.append(
                            {
                                "title": f"Disable rule {code} in workspace settings",
                                "kind": "quickfix",
                                "command": {
                                    "command": "sqfLinter.disableRule",
                                    "title": f"Disable rule {code}",
                                    "arguments": [code],
                                },
                            }
                        )

        return actions


def _read_message(stream: Any) -> dict[str, Any] | None:
    headers: dict[str, str] = {}
    while True:
        line_bytes = stream.readline()
        if not line_bytes:
            return None
        line = line_bytes.decode("ascii", errors="replace").strip()
        if not line:
            break
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    length = int(headers.get("content-length", "0"))
    if length <= 0:
        return None
    body = stream.read(length)
    if not body:
        return None
    return json.loads(body.decode("utf-8"))


def _write_message(stream: Any, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
    stream.write(header)
    stream.write(raw)
    stream.flush()


def main() -> int:
    server = SQFLanguageServer()
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        try:
            msg = _read_message(stdin)
            if msg is None:
                break
            outbound = server.handle_message(msg)
            for out_msg in outbound:
                _write_message(stdout, out_msg)
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else 0
        except Exception as exc:
            sys.stderr.write(f"[arma3-sqf-linter] Error: {exc}\n")
            sys.stderr.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
