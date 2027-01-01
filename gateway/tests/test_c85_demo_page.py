"""The demo page (C-85): what is in it, and how it is put together. How it behaves is in `ui/test_demo_page.py`."""
from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

from art_source import REAL, archive, drawings_of

REPO = Path(__file__).resolve().parents[2]
DEMO = REPO / "demo"
if not DEMO.is_dir():
    pytest.skip("without the demo page", allow_module_level=True)
sys.path.insert(0, str(DEMO))
import build as demo_build  # noqa: E402

APP = REPO / "gateway" / "app"
WORDS = {tag: (DEMO / "lang" / f"{tag}.js").read_text(encoding="utf-8") for tag in ("zh-TW", "zh-CN", "en")}


def _shape(text: str) -> list[tuple[str, int]]:
    """Every entry, and how many texts it has."""
    body = re.sub(r"^\s*//.*$", "", text, flags=re.M)
    return [(name, len(re.findall(r'"[^"\n]+"', rest))) for name, rest in re.findall(r"(\w+): ((?:\[[^\]]*\]|\"[^\"\n]*\"|\{))", body)]


def test_every_language_has_every_word() -> None:
    assert _shape(WORDS["en"]) == _shape(WORDS["zh-TW"]) == _shape(WORDS["zh-CN"])
    assert not re.search(r"[\u4e00-\u9fff]", WORDS["en"].split("export default", 1)[1].replace("XingYu 星語", ""))
    for text in WORDS.values():
        questions = len(re.findall(r'"[^"\n]+"', re.search(r"ask: \[(.*?)\]", text)[1]))
        assert [n for name, n in _shape(text) if name == "lines"] == [questions + 1] * len(demo_build.characters())


def test_words_are_only_in_the_language_files_and_are_written_like_those_of_the_console() -> None:
    for path in DEMO.glob("*.js"):
        code = re.sub(r"^\s*//.*$|\s//\s.*$|/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.M | re.S)
        assert not re.search(r"[\u3000-\u30ff\u4e00-\u9fff\uff00-\uffef]", code), path.name
    ours = WORDS["zh-TW"].partition("says: {")[0]  # what a character says may be anything
    assert not re.search(r"不對|連不上|沒辦法|拿掉|還沒|打開|接口|推薦|夥伴|現在|修改|自己|她", re.sub(r"^\s*//.*$|changed: .*$", "", ours, flags=re.M))


def test_its_characters_are_the_ones_whose_drawings_are_public() -> None:
    public = {name.split("/")[0] for name in json.loads((APP / "drawings.json").read_text(encoding="utf-8"))["files"] if "/" in name}
    colors = dict(re.findall(r'(\w+): "(#[0-9a-f]{6})"', (DEMO / "demo.js").read_text(encoding="utf-8")))
    defaults = json.loads((APP / "character_defaults.json").read_text(encoding="utf-8"))
    assert set(demo_build.characters()) == set(colors) == set(re.findall(r"(\w+): \{ name:", WORDS["en"])) == public
    assert colors == {who: defaults[who]["theme_color"] for who in colors}


def test_a_drawing_that_is_not_the_right_one_does_not_come_in(monkeypatch: pytest.MonkeyPatch) -> None:
    names = json.loads((APP / "drawings.json").read_text(encoding="utf-8"))["files"]
    monkeypatch.setattr(demo_build.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(archive(dict.fromkeys(names, b"something else"))))
    with pytest.raises(SystemExit):
        demo_build.fetched()


@pytest.mark.skipif(not REAL.is_dir(), reason="without the drawings")
def test_the_page_is_whole(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    drawings = drawings_of(demo_build.characters())
    monkeypatch.setattr(demo_build.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(archive({**drawings, "somebody/rig.json": b"{}"})))
    site = tmp_path / "site"
    demo_build.build(site, demo_build.fetched())
    assert {p.name for p in (site / "art").iterdir()} == {*demo_build.characters(), "LICENSE", "NOTICE"}
    assert not list(site.rglob("*.py")) and (site / "fonts" / "huninn" / "LICENSE").is_file()
    asked = {(page.parent / name) for page in site.glob("*.*") if page.suffix in (".html", ".js")
             for name in re.findall(r"""(?:src|href|from)=?\s*"((?!https?:|\$)[^"#?$]+\.\w+)\"""", page.read_text(encoding="utf-8"))}
    assert len(asked) > 10 and [str(p) for p in asked if not p.is_file()] == []


def test_the_page_is_published_again_when_a_part_of_it_changes() -> None:
    workflow = next((p for p in (REPO / "public/.github/workflows/pages.yml", REPO / ".github/workflows/pages.yml") if p.is_file()), None)
    assert workflow is not None
    text = workflow.read_text(encoding="utf-8")
    watched = re.findall(r"^      - (\S+)$", text.split("workflow_dispatch")[0], flags=re.M)
    for source in ("app/drawings.json", *(f"static/{name}" for name in demo_build.SHARED.values() if not name.endswith(".png"))):
        assert any(f"gateway/{source}" == w.removesuffix("/**") for w in watched), source
