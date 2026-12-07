"""Runtime database for HEMTT wiki commands, functions, events, and hover rendering."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


_RE_TABLE_START = re.compile(r"^\s*:?\{\|?\s*(?:class|style)\s*=|^\s*:?\{\|", re.IGNORECASE)
_RE_TABLE_END = re.compile(r"^\s*\|?\}\s*$")
_RE_SETEXT_LINE = re.compile(r"^\s*[-=]+\s*$")
_RE_WIKI_OL = re.compile(r"^(#+)\s+(.*)$")
_RE_SPOILER_OR_DIV = re.compile(r"</?(?:spoiler|div)\b[^>]*>", re.IGNORECASE)


def sanitize_hover_desc(desc: str) -> str:
    """Strip MediaWiki table markup and prevent accidental Markdown H1/H2 headings."""
    if not desc:
        return ""
    text = _RE_SPOILER_OR_DIV.sub("", desc)
    raw_lines = text.splitlines()
    out: list[str] = []
    in_table = False
    in_code = False
    stripped_table_at_end = False

    for line in raw_lines:
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            out.append(line)
            continue
        if in_code:
            out.append(line)
            continue

        if in_table:
            if _RE_TABLE_END.match(line):
                in_table = False
            continue

        if _RE_TABLE_START.match(line):
            in_table = True
            stripped_table_at_end = True
            # Drop dangling intro line like "All available data types combinations:" right before table
            while out and not out[-1].strip():
                out.pop()
            if out and out[-1].rstrip().endswith(":"):
                out.pop()
            continue

        stripped_table_at_end = False

        # Neutralize standalone '-' or '=' lines that CommonMark treats as Setext H1/H2 headings
        if _RE_SETEXT_LINE.match(line):
            continue

        # Convert MediaWiki '# item' ordered lists so Markdown doesn't render them as H1 headings
        m_ol = _RE_WIKI_OL.match(line)
        if m_ol:
            indent = "  " * (len(m_ol.group(1)) - 1)
            out.append(f"{indent}- {m_ol.group(2)}")
            continue

        out.append(line)

    # Collapse excessive blank lines
    cleaned: list[str] = []
    blank_run = 0
    for line in out:
        if not line.strip():
            blank_run += 1
            if blank_run <= 1:
                cleaned.append("")
        else:
            blank_run = 0
            cleaned.append(line.rstrip())

    _ = stripped_table_at_end
    return "\n".join(cleaned).strip()


@dataclass(frozen=True)
class WikiEntry:
    name: str
    key: str
    kind: str  # "command" | "function"
    arities: tuple[str, ...]
    signatures: tuple[dict[str, str], ...]
    desc: str
    arg_loc: str
    effect_loc: str
    since: str | None
    wiki_url: str
    package: str | None = None
    source: str | None = None
    groups: tuple[str, ...] = ()
    typed_signatures: tuple[dict[str, Any], ...] = ()

    @property
    def is_nular(self) -> bool:
        return "nular" in self.arities

    @property
    def is_unary(self) -> bool:
        return "unary" in self.arities

    @property
    def is_binary(self) -> bool:
        return "binary" in self.arities

    def format_hover_markdown(self) -> str:
        lines: list[str] = []
        badge = "Command" if self.kind == "command" else f"Function ({self.package or 'arma3'})"
        header = f"### `{self.name}` — *{badge}*"
        lines.append(header)

        if self.signatures:
            sig_lines = "\n".join(s["signature"] for s in self.signatures[:4])
            lines.append(f"```sqf\n{sig_lines}\n```")

        clean_desc = sanitize_hover_desc(self.desc)
        if clean_desc:
            lines.append(clean_desc)

        meta_parts: list[str] = []
        if self.arg_loc and self.arg_loc != "Unspecified":
            meta_parts.append(f"Args: `{self.arg_loc}`")
        if self.effect_loc and self.effect_loc != "Unspecified":
            meta_parts.append(f"Effect: `{self.effect_loc}`")
        if self.since:
            meta_parts.append(f"Since: `{self.since}`")
        if meta_parts:
            lines.append(" · ".join(meta_parts))

        links: list[str] = [f"[HEMTT Wiki]({self.wiki_url})"]
        if self.source:
            links.append(f"[Source]({self.source})")
        lines.append(" | ".join(links))
        return "\n\n".join(lines)


class WikiDatabase:
    """In-memory lookup table for Arma 3 SQF commands, wiki functions, and events."""

    def __init__(self, index_path: Path | None = None) -> None:
        if index_path is None:
            index_path = Path(__file__).resolve().parent.parent / "data" / "wiki_index.json"
        self.index_path = index_path
        self.version: str = ""
        self.commands: dict[str, WikiEntry] = {}
        self.functions: dict[str, WikiEntry] = {}
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.two_word_prefixes: set[str] = set()
        self.two_word_commands: dict[tuple[str, str], WikiEntry] = {}
        self.available_packages: set[str] = {"arma3"}
        self.enabled_packages: set[str] = {"arma3", "cba", "ace", "acre", "tfar", "zen"}
        self._load()

    def _load(self) -> None:
        if not self.index_path.is_file():
            return
        with open(self.index_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)

        self.version = str((raw.get("meta") or {}).get("version") or "")

        for k, v in (raw.get("commands") or {}).items():
            entry = WikiEntry(
                name=v["name"],
                key=v["key"],
                kind="command",
                arities=tuple(v.get("arities") or ()),
                signatures=tuple(v.get("signatures") or ()),
                desc=v.get("desc") or "",
                arg_loc=v.get("arg_loc") or "Unspecified",
                effect_loc=v.get("effect_loc") or "Unspecified",
                since=v.get("since"),
                wiki_url=v["wiki_url"],
                groups=tuple(v.get("groups") or ()),
                typed_signatures=tuple(v.get("typed_signatures") or ()),
            )
            self.commands[k.lower()] = entry
            if " " in entry.name:
                self.commands[entry.name.replace(" ", "_").lower()] = entry
                parts = entry.name.lower().split(None, 1)
                if len(parts) == 2:
                    self.two_word_prefixes.add(parts[0])
                    self.two_word_commands[(parts[0], parts[1])] = entry

        for k, v in (raw.get("functions") or {}).items():
            entry = WikiEntry(
                name=v["name"],
                key=v["key"],
                kind="function",
                package=v.get("package") or "arma3",
                arities=tuple(v.get("arities") or ("unary",)),
                signatures=tuple(v.get("signatures") or ()),
                desc=v.get("desc") or "",
                arg_loc=v.get("arg_loc") or "Unspecified",
                effect_loc=v.get("effect_loc") or "Unspecified",
                since=v.get("since"),
                source=v.get("source"),
                wiki_url=v["wiki_url"],
                typed_signatures=tuple(v.get("typed_signatures") or ()),
            )
            self.functions[k.lower()] = entry
            self.available_packages.add(entry.package.lower())

        self.enabled_packages.update(self.available_packages)
        self.events = raw.get("events") or {}

        # Fix upstream HEMTT wiki signature for CBA_fnc_notify (variadic lines + optional skippable)
        cba_notify = self.functions.get("cba_fnc_notify")
        if cba_notify is not None:
            self.functions["cba_fnc_notify"] = WikiEntry(
                name=cba_notify.name,
                key=cba_notify.key,
                kind=cba_notify.kind,
                package=cba_notify.package,
                arities=cba_notify.arities,
                signatures=(
                    {
                        "arity": "unary",
                        "signature": "CBA_fnc_notify [line1: Array, ..., [skippable: Boolean]] -> Nothing",
                        "returns": "Nothing",
                    },
                    {
                        "arity": "unary",
                        "signature": "CBA_fnc_notify [text: String | Number, [size: Number], [color: Array], [skippable: Boolean]] -> Nothing",
                        "returns": "Nothing",
                    },
                    {
                        "arity": "unary",
                        "signature": "CBA_fnc_notify (text: String | Number) -> Nothing",
                        "returns": "Nothing",
                    },
                ),
                desc=cba_notify.desc,
                arg_loc=cba_notify.arg_loc,
                effect_loc=cba_notify.effect_loc,
                since=cba_notify.since,
                source=cba_notify.source,
                wiki_url=cba_notify.wiki_url,
                typed_signatures=cba_notify.typed_signatures,
            )

    def set_enabled_packages(self, packages: set[str]) -> None:
        self.enabled_packages = {p.lower() for p in packages} | {"arma3"}

    def get_command(self, name: str) -> WikiEntry | None:
        return self.commands.get(name.lower())

    def get_function(self, name: str) -> WikiEntry | None:
        entry = self.functions.get(name.lower())
        if entry is None:
            return None
        pkg = (entry.package or "arma3").lower()
        if pkg in self.enabled_packages:
            return entry
        return None

    def lookup(self, name: str) -> WikiEntry | None:
        return self.get_command(name) or self.get_function(name)

    def get_event(self, event_id: str) -> list[dict[str, Any]]:
        return self.events.get(event_id.lower(), [])
