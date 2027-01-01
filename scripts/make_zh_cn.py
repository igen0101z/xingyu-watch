"""Makes the Simplified Chinese words of the console, the demo page and the watch from the ones for Taiwan.

    python scripts/make_zh_cn.py          writes the files
    python scripts/make_zh_cn.py --check  only says whether they are up to date

Run it after changing `lang/zh-TW.js` or `values-zh-rTW/strings.xml`, and read what changed: a word that nobody in
mainland China would write goes into `gateway/app/lang/zh_cn.py`.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "gateway"))

from app.lang import simplified  # noqa: E402

CONSOLE = ROOT / "gateway" / "static" / "console" / "lang"
DEMO = ROOT / "demo" / "lang"
WATCH = ROOT / "wear-app" / "app" / "src" / "main" / "res"
_KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa]")  # without ・, which stands between Chinese words as well


def console(source: str) -> str:
    """Whole lines, except for texts in Japanese."""
    pieces = re.split(r'("[^"\n]*")', source)
    text = "".join(p if _KANA.search(p) else simplified(p) for p in pieces)
    head = "// 由 scripts/make_zh_cn.py 从 zh-TW.js 产生，请勿直接修改\n"
    return head + text.split("\n", 1)[1].replace('locale: "zh-TW"', 'locale: "zh-CN"')


def watch(source: str) -> str:
    first, _, rest = source.split("\n", 2)
    return f"{first}\n<!-- Made by scripts/make_zh_cn.py from values-zh-rTW: do not edit -->\n{simplified(rest)}"


def made() -> dict[Path, str]:
    files = {folder / "zh-CN.js": console((folder / "zh-TW.js").read_text(encoding="utf-8")) for folder in (CONSOLE, DEMO)}
    taiwan = WATCH / "values-zh-rTW" / "strings.xml"
    if taiwan.is_file():  # the public repository may come without the watch
        files[WATCH / "values-zh-rCN" / "strings.xml"] = watch(taiwan.read_text(encoding="utf-8"))
    return files


def main() -> int:
    if simplified("體") != "体":  # the console would silently be written in Traditional Chinese
        print("OpenCC is missing: pip install -r gateway/requirements.txt")
        return 2
    old = 0
    for path, text in made().items():
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            continue
        old += 1
        print(f"{'out of date' if '--check' in sys.argv else 'written'}: {path.relative_to(ROOT)}")
        if "--check" not in sys.argv:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
    return 1 if old and "--check" in sys.argv else 0


if __name__ == "__main__":
    sys.exit(main())
