#!/usr/bin/env python3
"""Compile HEMTT wiki YAML files (dist branch) into a fast JSON index."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

WIKI_BASE_URL = "https://wiki.hemtt.dev/#"


class WikiYamlLoader(yaml.SafeLoader):
    """YAML loader supporting custom HEMTT wiki tags and YAML 1.1 '=' value scalar."""


def _construct_value_scalar(loader: yaml.Loader, node: yaml.Node) -> str:
    return loader.construct_scalar(node)


def _construct_custom_tag(loader: yaml.Loader, tag_suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return {"__tag__": tag_suffix, "value": loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {"__tag__": tag_suffix, "items": loader.construct_sequence(node)}
    if isinstance(node, yaml.MappingNode):
        return {"__tag__": tag_suffix, **loader.construct_mapping(node)}
    return {"__tag__": tag_suffix}


WikiYamlLoader.add_constructor("tag:yaml.org,2002:value", _construct_value_scalar)
WikiYamlLoader.add_multi_constructor("!", _construct_custom_tag)


_RE_SQF_TAG = re.compile(r"<sqf(?:\s+inline)?>(.*?)</sqf>", re.DOTALL | re.IGNORECASE)
_RE_HL_TEMPLATE = re.compile(r"\{\{hl\|([^}]*)\}\}", re.IGNORECASE)
_RE_LINK_TEMPLATE = re.compile(r"\{\{Link\|([^|}]+)(?:\|([^}]*))?\}\}", re.IGNORECASE)
_RE_FEATURE_TEMPLATE = re.compile(
    r"\{\{Feature\|([^|}]+)\|(.*?)\}\}", re.DOTALL | re.IGNORECASE
)
_RE_GENERIC_TEMPLATE = re.compile(r"\{\{([^{}]*)\}\}")
_RE_WIKILINK = re.compile(r"\[\[([^|\]]+)\|([^\]]+)\]\]|\[\[([^\]]+)\]\]")
_RE_BOLD = re.compile(r"'''(.*?)'''")
_RE_ITALIC = re.compile(r"''(.*?)''")
_RE_HTML_TAG = re.compile(r"</?(?:u|b|i|br\s*/?|code|pre|nowiki|small|sup|sub|spoiler|div\b[^>]*)>", re.IGNORECASE)
_RE_WIKITABLE = re.compile(r":?\{\|[\s\S]*?\|\}", re.MULTILINE)
_RE_WIKI_OL_LINE = re.compile(r"^(#+)\s+(.*)$", re.MULTILINE)
_RE_SETEXT_LINE = re.compile(r"^\s*[-=]+\s*$")


def clean_wikitext(text: str | None, max_len: int | None = None) -> str:
    """Convert MediaWiki/HEMTT markup to clean readable Markdown/plain text."""
    if not text:
        return ""
    s = str(text)

    # Strip MediaWiki tables before template/link stripping so '|-' never becomes Markdown Setext headings
    s = _RE_WIKITABLE.sub("", s)

    # Convert inline/block <sqf> snippets to markdown code
    def _sqf_sub(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        if "\n" in inner:
            return f"\n```sqf\n{inner}\n```\n"
        return f"`{inner}`"

    s = _RE_SQF_TAG.sub(_sqf_sub, s)
    s = _RE_HL_TEMPLATE.sub(lambda m: f"`{m.group(1).strip()}`", s)
    s = _RE_LINK_TEMPLATE.sub(
        lambda m: f"[{m.group(2).strip()}]({m.group(1).strip()})"
        if m.group(2)
        else m.group(1).strip(),
        s,
    )

    # Unwrap {{Feature|kind|body}} iteratively (limited passes for nested templates)
    for _ in range(3):
        prev = s
        s = _RE_FEATURE_TEMPLATE.sub(lambda m: m.group(2).strip(), s)
        s = _RE_GENERIC_TEMPLATE.sub(_format_simple_template, s)
        if s == prev:
            break

    def _link_sub(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            return m.group(2).strip()
        target = m.group(3).strip()
        if target.startswith(":Category:"):
            return target.split(":", 2)[-1].strip()
        return target.split("#")[-1].strip()

    s = _RE_WIKILINK.sub(_link_sub, s)
    s = _RE_BOLD.sub(r"**\1**", s)
    s = _RE_ITALIC.sub(r"*\1*", s)
    s = _RE_HTML_TAG.sub(lambda m: "\n" if "br" in m.group(0).lower() else "", s)
    s = _RE_WIKI_OL_LINE.sub(
        lambda m: f"{'  ' * (len(m.group(1)) - 1)}- {m.group(2)}", s
    )

    # Collapse excessive blank lines and drop bare '-'/'=' Setext heading triggers
    lines = [line.rstrip() for line in s.splitlines()]
    cleaned_lines: list[str] = []
    blank_run = 0
    for line in lines:
        if _RE_SETEXT_LINE.match(line):
            continue
        if not line.strip():
            blank_run += 1
            if blank_run <= 1:
                cleaned_lines.append("")
        else:
            blank_run = 0
            cleaned_lines.append(line)

    result = "\n".join(cleaned_lines).strip()
    if max_len is not None and len(result) > max_len:
        cut = result[:max_len].rsplit(" ", 1)[0].rstrip()
        if not cut:
            cut = result[:max_len]
        result = cut + "..."
    return result


def _format_simple_template(m: re.Match[str]) -> str:
    content = m.group(1).strip()
    parts = [p.strip() for p in content.split("|")]
    head = parts[0].lower()
    if head in {"arma3", "arma 3"}:
        return "Arma 3"
    if head in {"arma2", "arma 2"}:
        return "Arma 2"
    if head == "arma2oa":
        return "Arma 2: OA"
    if head == "ofp":
        return "OFP"
    if head in {"=", "pipe"}:
        return "=" if head == "=" else "|"
    if head in {"gvi", "game version"} and len(parts) >= 3:
        return f"({parts[1]} {parts[2]})"
    if len(parts) >= 2:
        return parts[-1]
    return ""


def _format_type(t: Any) -> str:
    if t is None:
        return "Anything"
    if isinstance(t, str):
        return t
    if isinstance(t, dict):
        tag = t.get("__tag__")
        if tag == "ArrayUnsized":
            return f"Array<{_format_type(t.get('value'))}>"
        if tag == "ArraySized":
            items = t.get("items") or []
            inner = ", ".join(_format_type(i.get("type") if isinstance(i, dict) else i) for i in items)
            return f"[{inner}]"
        if tag == "OneOf":
            opts = t.get("items") or []
            seen: list[str] = []
            for o in opts:
                ft = _format_type(o.get("type") if isinstance(o, dict) else o)
                if ft not in seen:
                    seen.append(ft)
            return " | ".join(seen) if seen else "Anything"
        if tag == "StringEnum":
            vals = [f'"{i.get("value")}"' for i in (t.get("items") or []) if isinstance(i, dict)]
            return " | ".join(vals[:6]) + (" | ..." if len(vals) > 6 else "")
        if tag == "NumberEnum":
            vals = [str(i.get("value")) for i in (t.get("items") or []) if isinstance(i, dict)]
            return " | ".join(vals[:6])
        if tag == "NumberRange":
            return "Number"
        if tag == "Unknown":
            return "Anything"
        if "type" in t:
            return _format_type(t["type"])
    return "Anything"


def _format_arg_node(node: Any) -> str:
    if node is None:
        return ""
    if isinstance(node, dict):
        tag = node.get("__tag__")
        if tag == "Item":
            name = node.get("name", "arg")
            typ = _format_type(node.get("type"))
            opt = node.get("optional", False)
            return f"[{name}: {typ}]" if opt else f"{name}: {typ}"
        if tag == "Array":
            items = node.get("items") or []
            parts = []
            for it in items:
                if isinstance(it, dict) and it.get("__tag__") == "Infinite":
                    sub = ", ".join(_format_arg_node(x) for x in (it.get("items") or []))
                    parts.append(f"{sub}, ...")
                else:
                    parts.append(_format_arg_node(it))
            return "[" + ", ".join(p for p in parts if p) + "]"
        if tag == "OneOf":
            return " | ".join(_format_arg_node(x) for x in (node.get("items") or []))
        if tag == "Infinite":
            sub = ", ".join(_format_arg_node(x) for x in (node.get("items") or []))
            return f"{sub}, ..."
    return str(node)


_BASE_TYPE_MAP = {
    "anything": "Anything",
    "array": "Array",
    "arraycolorrgb": "Array",
    "arraycolorrgba": "Array",
    "arraydate": "Array",
    "arrayempty": "Array",
    "particlearray": "Array",
    "position": "Array",
    "position2d": "Array",
    "position3d": "Array",
    "position3dagl": "Array",
    "position3dagls": "Array",
    "position3dasl": "Array",
    "position3daslw": "Array",
    "position3datl": "Array",
    "position3drelative": "Array",
    "position3dworld": "Array",
    "treeviewpath": "Array",
    "turretpath": "Array",
    "unitloadoutarray": "Array",
    "vector2d": "Array",
    "vector3d": "Array",
    "waypoint": "Array",
    "boolean": "Boolean",
    "code": "Code",
    "config": "Config",
    "control": "Control",
    "diaryrecord": "DiaryRecord",
    "display": "Display",
    "edenentity": "Anything",
    "edenid": "Number",
    "exceptionhandle": "TryType",
    "fortype": "ForType",
    "group": "Group",
    "hashmapkey": "Anything",
    "hashmapunknown": "HashMap",
    "hashmap": "HashMap",
    "iftype": "IfType",
    "location": "Location",
    "namespace": "Namespace",
    "netobject": "NetObject",
    "nothing": "Nothing",
    "number": "Number",
    "scalar": "Number",
    "object": "Object",
    "scripthandle": "ScriptHandle",
    "side": "Side",
    "string": "String",
    "structuredtext": "StructuredText",
    "switchtype": "SwitchType",
    "task": "Task",
    "teammember": "TeamMember",
    "whiletype": "WhileType",
    "withtype": "WithType",
}


def _normalize_type_set(t: Any) -> list[str]:
    """Flatten a YAML type expression into a deduplicated list of base SQF type names."""
    out: list[str] = []

    def add(name: str) -> None:
        if name not in out:
            out.append(name)

    def walk(node: Any) -> None:
        if node is None:
            add("Anything")
            return
        if isinstance(node, str):
            mapped = _BASE_TYPE_MAP.get(node.strip().lower())
            add(mapped if mapped else node.strip())
            return
        if isinstance(node, dict):
            tag = node.get("__tag__")
            if tag in {"Array", "ArrayUnsized", "ArraySized"}:
                add("Array")
                return
            if tag == "StringEnum":
                add("String")
                return
            if tag in {"NumberEnum", "NumberRange"}:
                add("Number")
                return
            if tag == "Unknown":
                add("Anything")
                return
            if tag == "OneOf":
                for opt in node.get("items") or []:
                    walk(opt)
                return
            if "type" in node:
                walk(node["type"])
                return
        add("Anything")

    walk(t)
    return out or ["Anything"]


def _extract_arg_types(node: Any) -> tuple[list[str], dict[str, Any] | None]:
    """Return (accepted_top_level_types, optional_tuple_spec)."""
    if node is None:
        return ["Anything"], None
    if isinstance(node, dict):
        tag = node.get("__tag__")
        if tag == "Item":
            return _normalize_type_set(node.get("type")), None
        if tag == "Array":
            items = node.get("items") or []
            elems: list[dict[str, Any]] = []
            infinite = False
            min_len = 0
            for it in items:
                if isinstance(it, dict) and it.get("__tag__") == "Infinite":
                    infinite = True
                    sub_items = it.get("items") or []
                    if sub_items:
                        elems.append({"types": _normalize_type_set(sub_items[0]), "optional": True})
                elif isinstance(it, dict) and it.get("__tag__") == "Item":
                    opt = bool(it.get("optional", False))
                    if not opt and not elems and min_len == len(elems):
                        pass
                    if not opt:
                        min_len += 1
                    elems.append({"types": _normalize_type_set(it.get("type")), "optional": opt})
                else:
                    min_len += 1
                    elems.append({"types": _normalize_type_set(it), "optional": False})
            return ["Array"], {
                "min": min_len,
                "max": None if infinite else len(elems),
                "elems": elems,
            }
        if tag == "OneOf":
            merged: list[str] = []
            for opt in node.get("items") or []:
                ts, _ = _extract_arg_types(opt)
                for t in ts:
                    if t not in merged:
                        merged.append(t)
            return merged or ["Anything"], None
        if tag == "Infinite":
            return ["Array"], None
    return _normalize_type_set(node), None


def _extract_syntax_info(
    name: str, syntax_list: list[dict[str, Any]] | None
) -> tuple[list[str], list[dict[str, str]], list[dict[str, Any]]]:
    arities: set[str] = set()
    signatures: list[dict[str, str]] = []
    typed_sigs: list[dict[str, Any]] = []
    for entry in syntax_list or []:
        if not isinstance(entry, dict):
            continue
        call = entry.get("call")
        arity = "nular"
        if isinstance(call, str) and call.lower() == "nular":
            arity = "nular"
        elif isinstance(call, dict):
            tag = (call.get("__tag__") or "").lower()
            if tag in {"unary", "binary", "nular"}:
                arity = tag
        arities.add(arity)

        left_str = _format_arg_node(entry.get("left")) if "left" in entry else ""
        right_str = _format_arg_node(entry.get("right")) if "right" in entry else ""
        ret = entry.get("ret") or {}
        ret_raw = ret.get("type") if isinstance(ret, dict) else ret
        ret_type = _format_type(ret_raw)
        ret_types = _normalize_type_set(ret_raw)

        if arity == "nular":
            sig = f"{name} -> {ret_type}"
        elif arity == "unary":
            sig = f"{name} {right_str} -> {ret_type}".strip()
        else:
            sig = f"{left_str} {name} {right_str} -> {ret_type}".strip()

        signatures.append({"arity": arity, "signature": sig, "returns": ret_type})

        ts_entry: dict[str, Any] = {"arity": arity, "ret": ret_types}
        if "left" in entry:
            lt, _ = _extract_arg_types(entry.get("left"))
            ts_entry["left"] = lt
        if "right" in entry:
            rt, rt_tuple = _extract_arg_types(entry.get("right"))
            ts_entry["right"] = rt
            if rt_tuple is not None:
                ts_entry["right_tuple"] = rt_tuple
        typed_sigs.append(ts_entry)

    return sorted(arities), signatures, typed_sigs


def _extract_short_desc(desc: str | None) -> str:
    cleaned = clean_wikitext(desc)
    if not cleaned:
        return ""
    # Take first meaningful paragraph, capped neatly for hover
    paras = [p.strip() for p in cleaned.split("\n\n") if p.strip()]
    first = paras[0] if paras else cleaned
    if len(first) > 420:
        first = clean_wikitext(first, max_len=420)
    return first


def _latest_since(since: dict[str, Any] | None) -> str | None:
    if not isinstance(since, dict):
        return None
    if "arma3" in since and since["arma3"] is not None:
        return f"Arma 3 {since['arma3']}"
    for k in ("arma2oa", "arma2", "arma1", "ofp"):
        if k in since and since[k] is not None:
            return f"{k.upper()} {since[k]}"
    return None


def build_index(wiki_dir: Path, out_file: Path) -> dict[str, Any]:
    commands: dict[str, dict[str, Any]] = {}
    functions: dict[str, dict[str, Any]] = {}
    events: dict[str, list[dict[str, Any]]] = {}

    cmd_dir = wiki_dir / "commands"
    if cmd_dir.is_dir():
        for fname in sorted(os.listdir(cmd_dir)):
            if not fname.endswith(".yml"):
                continue
            fpath = cmd_dir / fname
            with open(fpath, "r", encoding="utf-8") as fh:
                data = yaml.load(fh, Loader=WikiYamlLoader)
            if not isinstance(data, dict) or "name" not in data:
                continue
            name = str(data["name"])
            stem = fname[:-4]
            arities, signatures, typed_sigs = _extract_syntax_info(name, data.get("syntax"))
            commands[name.lower()] = {
                "name": name,
                "key": stem,
                "kind": "command",
                "arities": arities,
                "signatures": signatures[:6],
                "typed_signatures": typed_sigs,
                "desc": _extract_short_desc(data.get("desc")),
                "arg_loc": data.get("argument_loc") or "Unspecified",
                "effect_loc": data.get("effect_loc") or "Unspecified",
                "since": _latest_since(data.get("since")),
                "groups": data.get("groups") or [],
                "wiki_url": f"{WIKI_BASE_URL}/commands/{stem}",
            }

    fn_root = wiki_dir / "functions"
    if fn_root.is_dir():
        for pkg in sorted(os.listdir(fn_root)):
            pkg_dir = fn_root / pkg
            if not pkg_dir.is_dir():
                continue
            for fname in sorted(os.listdir(pkg_dir)):
                if not fname.endswith(".yml"):
                    continue
                fpath = pkg_dir / fname
                with open(fpath, "r", encoding="utf-8") as fh:
                    data = yaml.load(fh, Loader=WikiYamlLoader)
                if not isinstance(data, dict) or "name" not in data:
                    continue
                name = str(data["name"])
                stem = fname[:-4]
                arities, signatures, typed_sigs = _extract_syntax_info(name, data.get("syntax"))
                functions[name.lower()] = {
                    "name": name,
                    "key": stem,
                    "package": pkg,
                    "kind": "function",
                    "arities": arities,
                    "signatures": signatures[:4],
                    "typed_signatures": typed_sigs,
                    "desc": _extract_short_desc(data.get("desc")),
                    "arg_loc": data.get("argument_loc") or "Unspecified",
                    "effect_loc": data.get("effect_loc") or "Unspecified",
                    "since": _latest_since(data.get("since")),
                    "source": data.get("source"),
                    "wiki_url": f"{WIKI_BASE_URL}/functions/{pkg}/{stem}",
                }

    ev_root = wiki_dir / "events"
    if ev_root.is_dir():
        for ns in sorted(os.listdir(ev_root)):
            ns_dir = ev_root / ns
            if not ns_dir.is_dir():
                continue
            for fname in sorted(os.listdir(ns_dir)):
                if not fname.endswith(".yml"):
                    continue
                fpath = ns_dir / fname
                with open(fpath, "r", encoding="utf-8") as fh:
                    data = yaml.load(fh, Loader=WikiYamlLoader)
                if not isinstance(data, dict):
                    continue
                ev_id = str(data.get("id") or fname[:-4])
                stem = fname[:-4]
                params = [
                    {
                        "name": p.get("name", ""),
                        "type": _format_type(p.get("type")),
                    }
                    for p in (data.get("params") or [])
                    if isinstance(p, dict)
                ]
                events.setdefault(ev_id.lower(), []).append(
                    {
                        "id": ev_id,
                        "namespace": ns,
                        "key": stem,
                        "desc": _extract_short_desc(data.get("desc")),
                        "params": params,
                        "wiki_url": f"{WIKI_BASE_URL}/events/{ns}/{stem}",
                    }
                )

    version = ""
    ver_file = wiki_dir / "version.txt"
    if ver_file.is_file():
        version = ver_file.read_text(encoding="utf-8").strip()

    index = {
        "meta": {
            "version": version,
            "commands_count": len(commands),
            "functions_count": len(functions),
            "events_count": sum(len(v) for v in events.values()),
        },
        "commands": commands,
        "functions": functions,
        "events": events,
    }

    out_file.parent.mkdir(parents=True, exist_ok=True)
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump(index, fh, ensure_ascii=False, separators=(",", ":"))
    return index


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wiki-dir",
        type=Path,
        default=Path("/tmp/hemtt-wiki"),
        help="Path to checked-out hemtt/wiki dist branch",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "data" / "wiki_index.json",
        help="Output JSON index file",
    )
    args = parser.parse_args()

    if not args.wiki_dir.is_dir():
        print(f"Error: wiki directory not found: {args.wiki_dir}", file=sys.stderr)
        return 1

    index = build_index(args.wiki_dir, args.out)
    meta = index["meta"]
    size_mb = os.path.getsize(args.out) / (1024 * 1024)
    print(
        f"Built {args.out} ({size_mb:.2f} MiB): "
        f"{meta['commands_count']} commands, "
        f"{meta['functions_count']} functions, "
        f"{meta['events_count']} events (Arma 3 v{meta['version']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
