"""Puts the demo page together: this folder, what it shares with the console, and the drawings.

    python demo/build.py site                              fetches the drawings, as the workflow that publishes it does
    python demo/build.py site --drawings gateway/data/rigs takes them from a folder

The drawings have a licence of their own (CC BY-NC-SA 4.0), so they are not kept with the program. Which version of them
is fetched, and what every file has to be, is in `gateway/app/drawings.json`. Needs nothing but Python.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATIC = HERE.parent / "gateway" / "static"
SHARED = {
    "portrait.js": "portrait.js",
    "hue.js": "console/hue.js",
    "favicon.png": "favicon.png",
    "icon-192.png": "icon-192.png",
    "fonts": "vendor/fonts",
}
TEXTS = ("LICENSE", "NOTICE")  # who drew them and what is allowed: always next to them


def characters() -> list[str]:
    return sorted(face.stem for face in (HERE / "faces").glob("*.webp"))


def fetched() -> dict[str, bytes]:
    """The files of our characters from the public repository. A file that is not what it should be ends everything."""
    listing = json.loads((HERE.parent / "gateway" / "app" / "drawings.json").read_text(encoding="utf-8"))
    address = f"https://github.com/{listing['repo']}/archive/refs/tags/{listing['version']}.zip"
    with urllib.request.urlopen(address, timeout=120) as answer:
        archive = zipfile.ZipFile(io.BytesIO(answer.read()))
    inside = {name.partition("/")[2]: name for name in archive.namelist()}  # GitHub puts everything in one folder
    files = {}
    for name, digest in listing["files"].items():
        if name in TEXTS or name.split("/")[0] in characters():
            files[name] = archive.read(inside[name])
            if hashlib.sha256(files[name]).hexdigest() != digest:
                raise SystemExit(f"{name} is not the file it should be")
    return files


def from_folder(folder: Path) -> dict[str, bytes]:
    paths = [folder / name for name in TEXTS] + [p for who in characters() for p in sorted((folder / who).rglob("*")) if p.is_file()]
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in paths}


def build(site: Path, drawings: dict[str, bytes]) -> None:
    for who in characters():
        if f"{who}/rig.json" not in drawings:
            raise SystemExit(f"There is no drawing of {who}")
    shutil.copytree(HERE, site, ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    for name, source in SHARED.items():
        (shutil.copytree if (STATIC / source).is_dir() else shutil.copyfile)(STATIC / source, site / name)
    for name, data in drawings.items():
        place = site / "art" / name
        place.parent.mkdir(parents=True, exist_ok=True)
        place.write_bytes(data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Puts the demo page together")
    parser.add_argument("site", type=Path, help="a folder that does not exist yet")
    parser.add_argument("--drawings", type=Path, help="take the drawings from this folder")
    asked = parser.parse_args()
    if asked.site.exists():
        raise SystemExit(f"{asked.site} is there already")
    build(asked.site, from_folder(asked.drawings) if asked.drawings else fetched())
    print(f"{asked.site}: {sum(p.stat().st_size for p in asked.site.rglob('*') if p.is_file()) / 1e6:.1f} MB")
