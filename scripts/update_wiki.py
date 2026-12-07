#!/usr/bin/env python3
"""Clone or update the HEMTT wiki (dist branch) and rebuild data/wiki_index.json."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from build_wiki_index import build_index

WIKI_REPO_URL = "https://github.com/hemtt/wiki.git"
WIKI_BRANCH = "dist"


def update_wiki(cache_dir: Path | None, out_file: Path) -> int:
    cleanup_tmp = False
    if cache_dir is None:
        cache_dir = Path(tempfile.mkdtemp(prefix="hemtt-wiki-"))
        cleanup_tmp = True

    try:
        if (cache_dir / ".git").is_dir():
            print(f"Updating existing wiki checkout in {cache_dir}...")
            subprocess.run(
                ["git", "-C", str(cache_dir), "fetch", "--depth", "1", "origin", WIKI_BRANCH],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(cache_dir), "reset", "--hard", f"origin/{WIKI_BRANCH}"],
                check=True,
            )
        else:
            cache_dir.parent.mkdir(parents=True, exist_ok=True)
            print(f"Cloning {WIKI_REPO_URL} ({WIKI_BRANCH}) into {cache_dir}...")
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--depth",
                    "1",
                    "--branch",
                    WIKI_BRANCH,
                    WIKI_REPO_URL,
                    str(cache_dir),
                ],
                check=True,
            )

        index = build_index(cache_dir, out_file)
        meta = index["meta"]
        print(
            f"Updated {out_file}: {meta['commands_count']} commands, "
            f"{meta['functions_count']} functions, {meta['events_count']} events "
            f"(Arma 3 v{meta['version']})"
        )
        return 0
    finally:
        if cleanup_tmp and cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path("/tmp/hemtt-wiki"),
        help="Directory to cache the shallow git clone",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "data" / "wiki_index.json",
        help="Output JSON index file",
    )
    args = parser.parse_args()
    return update_wiki(args.cache_dir, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
