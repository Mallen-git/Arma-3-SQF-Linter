#!/usr/bin/env python3
"""Package the VS Code extension into a .vsix archive without requiring vsce/npm."""

from __future__ import annotations

import json
import os
import xml.sax.saxutils as saxutils
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CONTENT_TYPES_XML = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension=".json" ContentType="application/json" />
  <Default Extension=".js" ContentType="application/javascript" />
  <Default Extension=".py" ContentType="text/x-python" />
  <Default Extension=".md" ContentType="text/markdown" />
  <Default Extension=".vsixmanifest" ContentType="text/xml" />
  <Override PartName="/extension/LICENSE" ContentType="text/plain" />
</Types>
"""


def build_vsix_manifest(pkg: dict) -> str:
    name = saxutils.escape(str(pkg["name"]))
    publisher = saxutils.escape(str(pkg["publisher"]))
    version = saxutils.escape(str(pkg["version"]))
    display_name = saxutils.escape(str(pkg.get("displayName", name)))
    description = saxutils.escape(str(pkg.get("description", "")))
    categories = saxutils.escape(",".join(pkg.get("categories") or ["Programming Languages"]))
    tags = saxutils.escape(",".join(pkg.get("keywords") or []))
    engine = saxutils.escape(str((pkg.get("engines") or {}).get("vscode", "^1.80.0")))

    repo = pkg.get("repository")
    repo_url = repo.get("url", "") if isinstance(repo, dict) else str(repo or "")
    if repo_url.endswith(".git"):
        repo_url = repo_url[:-4]
    bugs = pkg.get("bugs")
    bugs_url = bugs.get("url", "") if isinstance(bugs, dict) else str(bugs or "")
    homepage_url = str(pkg.get("homepage") or repo_url)

    extra_props = []
    if repo_url:
        esc_repo = saxutils.escape(repo_url)
        extra_props.append(f'      <Property Id="Microsoft.VisualStudio.Services.Links.Source" Value="{esc_repo}" />')
        extra_props.append(f'      <Property Id="Microsoft.VisualStudio.Services.Links.GitHub" Value="{esc_repo}" />')
    if homepage_url:
        extra_props.append(f'      <Property Id="Microsoft.VisualStudio.Services.Links.Getstarted" Value="{saxutils.escape(homepage_url)}" />')
    if bugs_url:
        extra_props.append(f'      <Property Id="Microsoft.VisualStudio.Services.Links.Support" Value="{saxutils.escape(bugs_url)}" />')
    extra_props_xml = ("\n" + "\n".join(extra_props)) if extra_props else ""

    tags_xml = f"\n    <Tags>{tags}</Tags>" if tags else ""
    gallery_flags = ["Public"]
    if pkg.get("preview"):
        gallery_flags.append("Preview")
    gallery_flags_xml = " ".join(gallery_flags)

    assets = [
        '    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" />',
        '    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true" />',
    ]
    if (ROOT / "LICENSE").is_file():
        assets.append('    <Asset Type="Microsoft.VisualStudio.Services.Content.License" Path="extension/LICENSE" Addressable="true" />')
    assets_xml = "\n".join(assets)

    return f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">
  <Metadata>
    <Identity Language="en-US" Id="{name}" Version="{version}" Publisher="{publisher}" />
    <DisplayName>{display_name}</DisplayName>
    <Description xml:space="preserve">{description}</Description>{tags_xml}
    <Categories>{categories}</Categories>
    <GalleryFlags>{gallery_flags_xml}</GalleryFlags>
    <Properties>
      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="{engine}" />
      <Property Id="Microsoft.VisualStudio.Code.ExtensionDependencies" Value="" />
      <Property Id="Microsoft.VisualStudio.Code.ExtensionPack" Value="" />
      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="workspace" />{extra_props_xml}
    </Properties>
  </Metadata>
  <Installation>
    <InstallationTarget Id="Microsoft.VisualStudio.Code" />
  </Installation>
  <Dependencies />
  <Assets>
{assets_xml}
  </Assets>
</PackageManifest>
"""


def package_vsix(out_path: Path | None = None) -> Path:
    pkg = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    if out_path is None:
        out_path = ROOT / f"{pkg['name']}-{pkg['version']}.vsix"

    include_files = [
        ROOT / "package.json",
        ROOT / "extension.js",
        ROOT / "language-configuration.json",
        ROOT / "README.md",
        ROOT / "syntaxes" / "sqf.tmLanguage.json",
        ROOT / "data" / "wiki_index.json",
    ]
    if (ROOT / "LICENSE").is_file():
        include_files.append(ROOT / "LICENSE")
    for folder in ("server", "scripts"):
        for dirpath, dirnames, filenames in os.walk(ROOT / folder):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for fname in sorted(filenames):
                if fname.endswith(".py"):
                    include_files.append(Path(dirpath) / fname)

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        zf.writestr("extension.vsixmanifest", build_vsix_manifest(pkg))
        for fpath in include_files:
            rel = fpath.relative_to(ROOT).as_posix()
            zf.write(fpath, f"extension/{rel}")

    return out_path


def main() -> int:
    out = package_vsix()
    size_mb = out.stat().st_size / (1024 * 1024)
    print(f"Packaged {out} ({size_mb:.2f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
