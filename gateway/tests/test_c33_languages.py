"""C-33: what the Gateway says and what the watch shows, in every language. The pages are tested in tests/ui/test_new_console_language.py."""
from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import affection_store, lang
from app.config import ConfigManager, RuntimeConfigUpdate
from app.context import AppContext
from app.lang import tr
from app.lang.en import EN
from app.main import create_app
from app.voice_profiles import QWEN3_TTS_PRESET_VOICES
from app.voice_providers import VOICE_PROVIDERS
from app.voice_service import format_service_error

APP = Path(lang.__file__).resolve().parent.parent
REPO = APP.parent.parent
WATCH = REPO / "wear-app" / "app" / "src" / "main"
HAN = re.compile(r"[\u3400-\u9fff]")
FIELD = re.compile(r"\{(\w+[^}]*)\}|(%\d\$\w+)")
CODE = {p: ast.parse(p.read_text(encoding="utf-8")) for p in APP.rglob("*.py") if "muse_sdk" not in p.parts and p.parent.name != "lang"}


def _fields(text: str) -> list[str]:
    return sorted("".join(f) for f in FIELD.findall(text))


def _words(node: ast.AST) -> list[tuple[int, str]]:
    """The texts inside of an expression that do not go through tr()."""
    if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("tr", "say"):
        return []
    if isinstance(node, ast.Constant):
        return [(node.lineno, node.value)] if isinstance(node.value, str) and HAN.search(node.value) else []
    return [word for child in ast.iter_child_nodes(node) for word in _words(child)]


def test_everything_that_is_said_has_its_english() -> None:
    missing = []
    for path, tree in CODE.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("tr", "say") and node.args and isinstance(node.args[0], ast.Constant):
                if node.args[0].value not in EN:
                    missing.append(f"{path.name}:{node.lineno}: {node.args[0].value}")
            elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "tr":
                assert not isinstance(node.args[0], ast.JoinedStr), f"{path.name}:{node.lineno}: values go behind the text, or it cannot be found in the table"
    shown = [w for v in QWEN3_TTS_PRESET_VOICES for w in (v["label"], v["native_lang"])]
    shown += [w for w in affection_store._OUR_TITLES] + [p.label for p in VOICE_PROVIDERS.values()]
    missing += [w for w in shown if HAN.search(w) and w not in EN]
    assert missing == []
    assert [zh for zh, en in EN.items() if _fields(zh) != _fields(en) or HAN.search(en)] == []


def test_whatever_people_are_told_goes_through_the_table() -> None:
    said = {"error", "reason", "message", "detail", "hint"}
    found = []
    for path, tree in CODE.items():
        if path.name == "mcp_ical_server.py":  # a program of its own, whose answers are read by models
            continue
        for node in ast.walk(tree):
            words: list[ast.AST] = []
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                words = [*node.exc.args, *(k.value for k in node.exc.keywords)]
            elif isinstance(node, ast.Dict):
                words = [v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant) and k.value in said]
            elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "on_error":
                words = [*node.args]
            found += [f"{path.name}:{line}: {text}" for word in words for line, text in _words(word)]
    assert found == []


def test_no_answer_of_a_page_is_only_in_english() -> None:
    found = []
    for path, tree in CODE.items():
        for node in ast.walk(tree):
            said: list[ast.AST] = []
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "HTTPException":
                said = [*node.args[1:], *(k.value for k in node.keywords if k.arg == "detail")]
            elif path.parent.name == "routes" and isinstance(node, ast.Dict):
                said = [v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant) and k.value == "error"]
            found += [f"{path.name}:{node.lineno}" for s in said if isinstance(s, ast.JoinedStr) or (isinstance(s, ast.Constant) and s.value)]
    assert found == []


def test_the_gateway_speaks_the_language_of_the_console(tmp_path: Path) -> None:
    app = create_app()
    client = TestClient(app)
    refused = lambda: client.delete("/api/rigs/qianwen").json()["detail"]
    assert 'data-lang=""' in client.get("/").text  # nobody has chosen one: the page takes that of the browser
    assert refused() == "無法刪除內建立繪"
    for language, words in (("en", "Built-in avatars can’t be deleted"), ("zh-CN", "无法删除内置立绘"), ("zh-TW", "無法刪除內建立繪")):
        assert client.post("/api/config", json={"ui_language": language}).status_code == 200
        assert refused() == words
        for page in ("/", "/rig"):
            assert f'data-lang="{language}"' in client.get(page).text
        assert ConfigManager().language == language  # also after a restart
    assert client.post("/api/config", json={"ui_language": "fr"}).status_code == 422
    assert client.post("/api/config", json={"ui_language": ""}).status_code == 422


@pytest.mark.parametrize(("browser", "words"), [
    ("en-US,en;q=0.9", "Wrong password or access key"), ("zh-CN,zh;q=0.9,en;q=0.8", "密码或访问密钥错误"), ("zh-TW,zh;q=0.9", "密碼或存取金鑰錯誤"),
    ("zh-Hant-HK", "密碼或存取金鑰錯誤"), ("fr-FR,fr;q=0.9", "Wrong password or access key"), ("fr-FR,zh-HK;q=0.5", "密碼或存取金鑰錯誤"), ("*", "密碼或存取金鑰錯誤"), ("", "密碼或存取金鑰錯誤"),
])
def test_before_a_language_was_chosen_it_answers_like_the_page(monkeypatch: pytest.MonkeyPatch, browser: str, words: str) -> None:
    """Signing in for the first time comes before that, and the page is already in the language of the browser."""
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", "a-long-key-of-this-test")
    app = create_app()
    client = TestClient(app, client=("192.168.1.20", 50000), headers={"Accept-Language": browser})
    refused = lambda: client.post("/api/auth/login", json={"token": "wrong"}).json()["detail"]
    assert refused() == words
    app.state.config_mgr.update(RuntimeConfigUpdate(ui_language="zh-CN"))
    assert refused() == "密码或访问密钥错误"
    assert lang.current() == "zh-CN"


def test_of_two_new_browsers_the_first_one_decides() -> None:
    client = TestClient(create_app())
    visit = lambda language, zone: client.post("/api/config/first-visit", json={"ui_language": language, "timezone": zone})
    for answer in (visit("zh-CN", "Asia/Shanghai"), visit("en", "America/New_York")):
        assert answer.status_code == 200 and (answer.json()["ui_language"], answer.json()["timezone"]) == ("zh-CN", "Asia/Shanghai")
    assert ConfigManager().language == "zh-CN"
    assert visit("fr", "Europe/Paris").status_code == 422


def test_a_browser_that_does_not_know_its_time_zone_still_decides_the_language() -> None:
    client = TestClient(create_app())
    visit = lambda language, zone: client.post("/api/config/first-visit", json={"ui_language": language, "timezone": zone})
    for answer, zone in ((visit("en", "Etc/Unknown"), ""), (visit("en", "undefined"), ""), (visit("zh-TW", "Asia/Tokyo"), "Asia/Tokyo")):  # the zone waits for one that knows it
        assert answer.status_code == 200 and (answer.json()["ui_language"], answer.json()["timezone"]) == ("en", zone)


@pytest.mark.parametrize(("taiwan", "china"), [
    ("模型回傳空向量", "模型返回空向量"), ("沒有語音（純文字）", "没有语音（纯文本）"), ("請輸入文字", "请输入文字"), ("本機免費推論", "本机免费推理"), ("還有 3 筆", "还有 3 条"),
    ("累積溢出 {n}/{batch_messages} 則，暫緩更新以維持快取命中", "累积溢出 {n}/{batch_messages} 条，暂缓更新以维持缓存命中"), ("留空則使用名稱", "留空则使用名称"),
    ("尚未輸入逐字稿", "尚未输入录音文本"), ("HTTP 標頭", "HTTP 请求头"), ("基於安全考量", "出于安全考虑"),
])
def test_words_that_are_different_in_mainland_china(taiwan: str, china: str) -> None:
    assert lang.simplified(taiwan) == china


def test_a_sentence_in_english_begins_with_a_capital() -> None:
    lang.use("en")
    assert format_service_error(httpx.ConnectTimeout("x")) == "The speech service isn’t responding"
    assert format_service_error(httpx.ConnectError("x"), kind="llm") == "Can’t connect to the chat model"


def test_names_that_somebody_gave_are_left_alone() -> None:
    lang.use("zh-CN")
    assert tr("無法刪除使用中的模型（{names}），請先變更角色的模型", names="我的後備機") == "无法删除使用中的模型（我的後備機），请先更改角色的模型"
    assert affection_store.shown_title("熟悉") == "熟悉" and affection_store.shown_title("親近") == "亲近"
    assert affection_store.shown_title("庭中熟客") == "庭中熟客" and affection_store.shown_title("鐵粉") == "鐵粉"
    lang.use("en")
    assert affection_store.shown_title("親近") == "Close" and affection_store.shown_title("鐵粉") == "鐵粉"
    assert tr("沒有英文的句子") == "沒有英文的句子"


def test_the_language_of_the_console_does_not_reach_the_characters() -> None:
    ctx = AppContext()

    def told() -> list[str]:
        return [ctx.affection_store.build_prompt_block(p.id, bond_profile=bond) for p in ctx.profile_mgr.all() for bond in (None, {"initial_score": 45})]

    before = told()
    for language in ("en", "zh-CN"):
        ctx.config_mgr.update(RuntimeConfigUpdate(ui_language=language))
        assert told() == before
    assert any("熟悉" in text for text in before)


def test_simplified_chinese_was_made_again() -> None:
    done = subprocess.run([sys.executable, str(REPO / "scripts" / "make_zh_cn.py"), "--check"], capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, f"run scripts/make_zh_cn.py: {done.stdout}{done.stderr}"


# ---------------- The watch ----------------


def _strings(folder: str) -> dict[str, str]:
    return {e.attrib["name"]: e.text or "" for e in ET.parse(WATCH / "res" / folder / "strings.xml").getroot()}


@pytest.mark.skipif(not WATCH.is_dir(), reason="without the watch app")
def test_the_watch_has_every_text_in_every_language() -> None:
    english, taiwan, china = (_strings(f) for f in ("values", "values-zh-rTW", "values-zh-rCN"))
    assert list(english) == list(taiwan) == list(china)
    assert [k for k in english if not _fields(english[k]) == _fields(taiwan[k]) == _fields(china[k])] == []
    assert [k for k, text in english.items() if HAN.search(text)] == []
    # An apostrophe or a quotation mark of the keyboard would be left out by Android
    assert [k for texts in (english, taiwan, china) for k, text in texts.items() if re.search(r"""(?<!\\)['"]""", text)] == []
    code = "".join(p.read_text(encoding="utf-8") for p in (WATCH / "java").rglob("*.kt")) + (WATCH / "AndroidManifest.xml").read_text(encoding="utf-8")
    assert set(re.findall(r"(?:R\.string\.|@string/)(\w+)", code)) == set(english)


@pytest.mark.skipif(not WATCH.is_dir(), reason="without the watch app")
def test_words_of_the_watch_are_not_in_its_code() -> None:
    names = {"千問", "哈基米", "中文", "日本語", "週", "周"}  # characters, languages in their own words, and a part of a date
    found = []
    for path in (WATCH / "java").rglob("*.kt"):
        code = re.sub(r"^\s*(?://|\*).*$|\s//\s.*$", "", path.read_text(encoding="utf-8"), flags=re.M)
        found += [f"{path.name}: {text}" for text in re.findall(r'"([^"\n]*)"', code) if HAN.search(text) and text not in names]
    assert found == []


SCRIPTS = ("docker-compose.yml", "searxng/*", "*.bat", "gateway/run.ps1", "gateway/Dockerfile", "gateway/deploy/*", "scripts/*.ps1", "scripts/*.sh", "scripts/muse-pair-*",
           "voice-cpu/*.sh", "voice-cpu/*.ps1", "voice-cpu/Dockerfile", "voice-cpu/README.md")


def test_scripts_are_in_english() -> None:
    """C-65: whoever installs this reads them before any page can be set to another language."""
    files = [p for pattern in SCRIPTS for p in REPO.glob(pattern) if p.is_file()]
    assert len(files) >= 10
    # The README names the words that are read in a special way, and its other language
    lines = [(p.name, line) for p in files for line in p.read_text(encoding="utf-8").splitlines() if HAN.search(re.sub(r"「[^」]*」|\[中文\]", "", line))]
    assert lines == []


def test_scripts_say_the_name_that_is_published() -> None:
    """C-80: the same window said "[WatchBot]" and "XingYu needs Python". Names of settings and services stay `watchbot`."""
    more = ("gateway/.env.example", "gateway/static/manifest.json", "voice-cpu/README*.md", "voice-cpu/NOTICE", "wear-app/NOTICE")
    assert [p.name for pattern in SCRIPTS + more for p in REPO.glob(pattern) if p.is_file() and "WatchBot" in p.read_text(encoding="utf-8")] == []


def test_the_plan_of_the_downloads_is_in_english() -> None:
    """`voice-cpu/install.sh` prints it."""
    for components in ("all", ""):
        plan = subprocess.run([sys.executable, "-m", "app.catalog", "plan", "--components", components], cwd=REPO / "voice-cpu",
                              capture_output=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, check=True).stdout
        assert plan.strip() and not HAN.search(plan)
