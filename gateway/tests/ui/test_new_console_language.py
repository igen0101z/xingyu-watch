"""Browser tests for C-33: the console in three languages, and Settings -> 語言與地區 (its time zone: C-36)."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

import pytest

from .fake_ai import tone
from .test_new_console import pick

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect

HAN = r"/[\u3400-\u9fff]/"
# What stands on the page in Chinese, apart from the names of languages
CHINESE = f"""() => {{
  const found = [];
  const words = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (words.nextNode()) {{
    const box = words.currentNode.parentElement;
    if (!/SCRIPT|STYLE|TEXTAREA/.test(box.tagName) && !box.closest('[lang]:not(html)')) found.push(words.currentNode.textContent.trim());
  }}
  for (const at of ['aria-label', 'title', 'placeholder']) for (const e of document.querySelectorAll(`[${{at}}]`)) found.push(e.getAttribute(at));
  return [...new Set(found.filter((t) => {HAN}.test(t)))];
}}"""


@pytest.mark.parametrize(("browser_says", "language", "title"), [
    ("en-US", "en", "Settings"), ("zh-CN", "zh-CN", "设置"), ("zh-HK", "zh-TW", "設定"), ("zh-SG", "zh-CN", "设置"), ("fr-FR", "en", "Settings"),
])
def test_the_first_visit_takes_the_language_of_the_browser(make_server, open_page, browser_says, language, title) -> None:
    server = make_server(UI_LANGUAGE="")
    page = open_page(server, "settings", locale=browser_says)
    expect(page.locator(".list h1")).to_have_text(title)
    expect(page.locator("html")).to_have_attribute("lang", language)
    for _ in range(50):
        if server.api("/api/config")["ui_language"]:
            break
        page.wait_for_timeout(100)
    assert server.api("/api/config")["ui_language"] == language
    # From now on it is the language of this Gateway, whatever another browser speaks
    expect(open_page(server, "settings", locale="ja-JP").locator("html")).to_have_attribute("lang", language)


def test_changing_the_language(server, open_page) -> None:
    page = open_page(server, "settings/language", allow=("WebSocket", "Failed to load resource"))  # her portrait may be on its way when the Gateway stops
    expect(pick(page, "語言與地區").locator(".sub")).to_have_text("繁體中文")
    page.get_by_label(re.compile("^介面")).select_option("en")
    expect(page.get_by_role("heading", name="Language & region", exact=True)).to_be_visible()
    expect(page.locator("html")).to_have_attribute("lang", "en")
    # The Gateway answers in it too, and it stays after a restart
    assert "Built-in" in _refused(server, "/api/rigs/qianwen")
    server.stop()
    server.start()
    assert "Built-in" in _refused(server, "/api/rigs/qianwen")
    page.goto(f"{server.url}/#settings/language")
    page.reload()
    page.get_by_label(re.compile("Interface")).select_option("zh-CN")
    expect(page.get_by_role("heading", name="语言与地区", exact=True)).to_be_visible()
    assert "无法删除内置立绘" in _refused(server, "/api/rigs/qianwen")


def test_who_a_new_character_can_be_made_from_is_in_the_new_language(server, open_page) -> None:
    names = lambda: [t["name"] for t in server.api("/api/templates")["templates"]]
    page, other, chinese = open_page(server, "settings/language"), open_page(server, "character"), names()
    other.get_by_role("button", name="新增角色").first.click()
    expect(other.locator(".templates button b")).to_have_text([*chinese, "空白角色"])
    page.get_by_label(re.compile("^介面")).select_option("en")
    expect(page.locator("html")).to_have_attribute("lang", "en")
    page.goto(f"{server.url}/#character")
    page.get_by_role("button", name="Add character").first.click()
    assert names() != chinese
    expect(page.locator(".templates button b")).to_have_text([*names(), "Blank"])
    # A page that was open before stays as it is, all of it, until it is loaded again
    expect(other.locator(".templates button b")).to_have_text([*chinese, "空白角色"])


def _refused(server, path: str) -> str:
    with pytest.raises(urllib.error.HTTPError) as error:
        server.api(path, method="DELETE")
    return json.loads(error.value.read())["detail"]


def test_something_half_typed_is_asked_about_first(server, open_page) -> None:
    page = open_page(server, "character/qianwen")
    page.get_by_label("名稱", exact=True).fill("還沒打完")
    page.goto(f"{server.url}/#settings/language")
    chosen = page.get_by_label(re.compile("^介面"))
    chosen.select_option("en")
    ask = page.get_by_role("dialog")
    expect(ask).to_contain_text("未儲存的變更將會遺失")
    ask.get_by_role("button", name="取消").click()
    expect(chosen).to_have_value("zh-TW")
    page.goto(f"{server.url}/#character/qianwen")
    expect(page.get_by_label("名稱", exact=True)).to_have_value("還沒打完")
    page.goto(f"{server.url}/#settings/language")
    chosen.select_option("en")
    ask.get_by_role("button", name="繼續").click()
    expect(page.get_by_role("heading", name="Language & region", exact=True)).to_be_visible()


def _change_memory(page) -> None:
    page.locator(".memories li").get_by_role("button", name="編輯").click()
    page.locator(".memories textarea").fill("打到一半")


def _add_memory(page) -> None:
    page.get_by_role("button", name="新增記憶").click()
    page.get_by_label("內容").fill("打到一半")


def _move_drawing(page) -> None:
    studio = page.frame_locator(".studio iframe")
    expect(studio.locator("#layerList select").first).to_be_visible()
    slider = studio.locator("#slScale")
    slider.evaluate("(e) => { e.value = 1.3; e.dispatchEvent(new Event('input', { bubbles: true })); }")


def _message(page) -> None:
    page.locator(".composer textarea, .composer input").first.fill("打到一半")


@pytest.mark.parametrize(("where", "begin"), [("memory", _change_memory), ("memory", _add_memory), ("rig/qianwen", _move_drawing), ("chat", _message)])
def test_whatever_is_half_done_is_asked_about_first(server, open_page, where, begin) -> None:
    server.api("/api/memories", {"content": "喜歡咖啡"})
    page = open_page(server, where)
    begin(page)
    page.evaluate("location.hash = '#settings/language'")
    chosen, ask = page.get_by_label(re.compile("^介面")), page.get_by_role("dialog", name="有未儲存的變更")
    chosen.select_option("en")
    expect(ask).to_be_visible()
    ask.get_by_role("button", name="取消").click()
    expect(chosen).to_have_value("zh-TW")
    assert server.api("/api/config")["ui_language"] == "zh-TW"


def test_nothing_is_asked_when_nothing_was_changed(server, open_page) -> None:
    server.api("/api/memories", {"content": "喜歡咖啡"})
    page = open_page(server, "rig/qianwen")
    expect(page.frame_locator(".studio iframe").locator("#layerList select").first).to_be_visible()
    page.evaluate("location.hash = '#memory'")
    page.locator(".memories li").get_by_role("button", name="編輯").click()
    page.evaluate("location.hash = '#settings/language'")
    page.get_by_label(re.compile("^介面")).select_option("en")
    expect(page.locator("html")).to_have_attribute("lang", "en")


@pytest.mark.parametrize("late", ["the first answer", "the page"])
def test_two_browsers_open_a_new_gateway_at_once(make_server, open_page, late) -> None:
    """Both were drawn before anybody had chosen a language. The first one decides, and the other one follows."""
    server = make_server(UI_LANGUAGE="", TIMEZONE="")
    second = open_page(server, "settings/language", locale="en-US", zone="America/New_York", first=lambda p: p.add_init_script("""
        const Real = WebSocket, go = new Promise((r) => { window.goOn = r; });
        window.WebSocket = class { static OPEN = 1; constructor(url) { go.then(() => { const s = new Real(url); s.binaryType = 'arraybuffer'; for (const on of ['onmessage', 'onclose']) s[on] = (e) => this[on]?.(e); }); } close() {} send() {} };
        const send = window.fetch, held = new Promise((r) => { window.letGo = r; });
        window.fetch = async (url, how) => { if (how?.method === 'POST') await held; return send(url, how); };
    """))
    if late == "the first answer":  # it still believes that nothing was chosen when it says what it wants
        second.evaluate("goOn()")
        expect(second.get_by_role("heading", name="Language & region", exact=True)).to_be_visible()
        second.wait_for_timeout(500)
    first = open_page(server, "settings/language")
    expect(first.get_by_label(re.compile("^介面"))).to_have_value("zh-TW")
    for _ in range(50):
        if server.api("/api/config")["ui_language"]:
            break
        first.wait_for_timeout(100)
    second.evaluate("goOn(); letGo()")
    expect(second.locator("html")).to_have_attribute("lang", "zh-TW")
    second.wait_for_timeout(300)
    saved = server.api("/api/config")
    assert (saved["ui_language"], saved["timezone"]) == ("zh-TW", "Asia/Taipei")


def test_the_parts_of_a_drawing_in_english(make_server, open_page) -> None:
    page = open_page(make_server(UI_LANGUAGE="en"), "rig/qianwen")
    part = page.frame_locator(".studio iframe").locator("#layerList select").first
    expect(part).to_be_visible()
    names = part.locator("option").all_text_contents()
    assert names and not [n for n in names if re.fullmatch(r"(\w+) \(\1\)", n, re.I)]


def test_subtitles_and_what_each_character_speaks(server, open_page) -> None:
    page = open_page(server, "settings/language")
    subtitles = page.get_by_label(re.compile("^字幕"))
    expect(subtitles).to_have_value("ui")
    expect(subtitles.locator("option")).to_have_text(["與介面相同", "不翻譯", "繁體中文", "简体中文", "English"])
    subtitles.select_option("en")
    expect(page.get_by_role("status")).to_contain_text("已儲存")
    assert server.api("/api/config")["subtitle_language"] == "en"
    page.get_by_label("哈基米").select_option("ja")
    expect(page.get_by_label("哈基米")).to_have_value("ja")
    page.wait_for_timeout(200)
    modes = {p["id"]: p["language_mode"] for p in server.api("/api/profiles")["profiles"]}
    assert modes["gemini"] == "ja" and modes["qianwen"] == "zh"
    # Changed on the character's own page or on the watch, it changes here too
    server.api("/api/profiles/gemini", {"language_mode": "zh"})
    expect(page.get_by_label("哈基米")).to_have_value("zh")


def _record(server, voice: str, language: str) -> None:
    """A recording of one's own, with what is said in it."""
    boundary, wav = "x-the-end-x", tone(6)
    head = f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\nContent-Type: audio/wav\r\n\r\n'
    request = urllib.request.Request(
        f"{server.url}/api/voice-profiles/{voice}/ref-audio?lang={language}",
        data=head.encode() + wav + f"\r\n--{boundary}--\r\n".encode(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    urllib.request.urlopen(request).close()
    server.api(f"/api/voice-profiles/{voice}", {"languages": {language: {"ref_text": "Hello there."}}})


def test_a_character_without_a_recording_in_the_language_she_speaks(server, open_page, ai) -> None:
    server.api("/api/config", {"shared_voice_provider": "omlx", "omlx_base_url": ai.url})
    _record(server, "qianwen", "zh")
    missing = "尚無英語參考音，目前使用中文錄音"

    # said at once where the language is chosen, on the chat page as well
    page = open_page(server, "chat")
    page.locator(".talk-head").get_by_role("combobox", name="語言").select_option("en")
    expect(page.locator(".toasts p")).to_have_text(missing)
    page.goto(f"{server.url}/#character/qianwen")
    expect(page.get_by_text(missing)).to_be_visible()

    page.goto(f"{server.url}/#settings/language")
    hint = page.get_by_role("link", name=missing)
    expect(hint).to_have_count(1)
    page.get_by_label("千問").select_option("zh")
    expect(hint).to_have_count(0)
    page.get_by_label("千問").select_option("en")
    hint.click()
    expect(page.locator(".main h2")).to_have_text("千問聲線")

    _record(server, "qianwen", "en")
    page.goto(f"{server.url}/#settings/language")
    expect(page.get_by_label("千問")).to_have_value("en")
    expect(hint).to_have_count(0)
    # and none where recordings are not used at all
    server.api("/api/voice-profiles/qianwen", {"languages": {"en": {"source": ""}}})
    expect(hint).to_have_count(1)
    # nor where the Chinese one is missing as well: a voice from a description is used then
    server.api("/api/voice-profiles/gemini", {"languages": {"zh": {"source": "voice_clone"}, "ja": {"source": ""}, "en": {"source": ""}}})
    page.get_by_label("哈基米").select_option("en")
    expect(page.get_by_label("哈基米")).to_have_value("en")
    page.wait_for_timeout(200)
    expect(hint).to_have_count(1)
    server.api("/api/config", {"shared_voice_provider": "none"})
    expect(hint).to_have_count(0)


@pytest.mark.parametrize("size", ["desktop", "phone"])
def test_the_english_pages_have_no_chinese_words(server, open_page, size) -> None:
    server.api("/api/config", {"ui_language": "en"})
    general = {"tiers": {n: {"guidance": "Be kind."} for n in range(1, 6)}}  # with the names of the stages that everybody gets
    for p in server.api("/api/profiles")["profiles"]:
        server.api(f"/api/profiles/{p['id']}", {"name": p["id"], "bond": general})
    for m in server.api("/api/model-profiles")["model_profiles"]:
        server.api(f"/api/model-profiles/{m['id']}", {"name": m["id"]})
    for v in server.api("/api/voice-profiles")["voice_profiles"]:
        server.api(f"/api/voice-profiles/{v['id']}", {"name": v["id"]})
    server.api("/api/config", {"search_service": "tavily"})
    page = open_page(server, "home", size, allow=("Failed to load resource",))
    for where in ("home", "chat", "memory", "memory/settings", "tools", "character/qianwen", "settings", "settings/model/deepseek", "settings/search", "settings/voice",
                  "settings/voices/qianwen", "settings/network", "settings/language", "settings/look", "settings/about"):
        page.goto(f"{server.url}/#{where}")
        if where == "memory/settings":  # it has no address of its own
            page.get_by_role("button", name="Memory settings").click()
        page.wait_for_timeout(400)
        page.evaluate("document.querySelectorAll('details').forEach((d) => { d.open = true; })")
        assert page.evaluate(CHINESE) == [], where
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), where
    page.goto(f"{server.url}/#rig")
    studio = page.frame_locator(".studio iframe")
    expect(studio.locator(".who-now")).to_be_visible()
    expect(studio.get_by_role("button", name="Happy")).to_be_visible()
    # The drawing and its layers have names of their own, such as "side hair (胸前麻花辮與側髮)"
    left = [re.sub(r"千問|\([^)]*\)", "", text) for text in page.frames[-1].evaluate(CHINESE)]
    assert [text for text in left if re.search("[\u3400-\u9fff]", text)] == []


def test_no_language_lacks_a_word(server, open_page) -> None:
    page = open_page(server, "settings")
    names = page.evaluate("""async () => {
        const names = (o, at = "") => Object.entries(o).flatMap(([k, v]) => (v && typeof v === "object" && !Array.isArray(v) ? names(v, `${at}${k}.`) : [`${at}${k}`]));
        return Promise.all(["zh-TW", "en", "zh-CN"].map(async (l) => { const m = await import(`/static/console/lang/${l}.js`); return names(m.default ?? Object.values(m)[0]).sort(); }));
    }""")
    assert len(names[0]) > 500
    assert set(names[0]) ^ set(names[1]) == set() == set(names[0]) ^ set(names[2])


def test_the_time_zone_of_the_first_browser(make_server, open_page) -> None:
    server = make_server(TIMEZONE="")
    page = open_page(server, "settings/language", zone="America/New_York")
    zone = page.get_by_label(re.compile("^時區"))
    expect(zone).to_have_value("America/New_York")
    expect(zone.locator("option:checked")).to_have_text(re.compile(r"^New York（UTC-[45]）$"))
    expect(zone.locator("optgroup").first).to_have_attribute("label", "此瀏覽器的時區")
    expect(zone.locator("optgroup[label=亞洲] option", has_text="Taipei")).to_have_text("Taipei（UTC+8）")
    here = page.evaluate("new Intl.DateTimeFormat('zh-TW', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format()")
    expect(page.locator(".row", has_text="時區")).to_contain_text("目前時間 " + here[:3])
    assert server.api("/api/config")["timezone"] == "America/New_York"

    # Another browser elsewhere changes nothing by itself
    other = open_page(server, "settings/language", "phone", zone="Asia/Kolkata")
    zone = other.get_by_label(re.compile("^時區"))
    expect(zone).to_have_value("America/New_York")
    here = other.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")  # Chrome still says Calcutta
    zone.select_option(here)
    expect(zone.locator("option:checked")).to_have_text(re.compile(r"（UTC\+5:30）$"))
    expect(other.get_by_role("status")).to_contain_text("已儲存")
    assert server.api("/api/config")["timezone"] == here
    assert other.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("size", ["desktop", "phone"])
def test_what_she_is_called_in_the_language_she_speaks(server, open_page, size) -> None:
    server.api("/api/profiles/gemini", {"called": {"ja": "ハジミ", "en": ""}})
    page = open_page(server, "character/gemini", size)
    sent: list[dict] = []
    page.on("request", lambda r: r.method == "POST" and r.url.endswith("/api/profiles/gemini") and sent.append(r.post_data_json))

    # There is always one, for the language she speaks now, whichever that is
    called = page.get_by_label(re.compile("稱呼"))
    expect(called).to_have_count(1)
    expect(page.locator(".row", has=called)).to_contain_text("中文稱呼")
    expect(called).to_have_attribute("placeholder", "哈基米")
    expect(called).to_have_value("")
    called.fill("小光")
    language = page.locator("select:enabled").and_(page.get_by_label(re.compile("^語言")))
    language.select_option("ja")
    expect(page.locator(".row", has=called)).to_contain_text("日語稱呼")
    expect(called).to_have_value("ハジミ")
    language.select_option("en")
    expect(page.locator(".row", has=called)).to_contain_text("英語稱呼")
    expect(called).to_have_value("")
    called.fill("Hajimi")
    page.get_by_label("名稱", exact=True).fill("小哈")
    expect(called).to_have_attribute("placeholder", "小哈")
    sent.clear()
    page.locator(".savebar").get_by_role("button", name="儲存").click()
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == [{"name": "小哈", "called": {"zh": "小光", "en": "Hajimi"}}]  # only what was typed; the one in Japanese stays
    now = next(p for p in server.api("/api/profiles")["profiles"] if p["id"] == "gemini")
    assert now["called"] == {"zh": "小光", "ja": "ハジミ", "en": "Hajimi"}
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_a_new_english_gateway(make_server, open_page) -> None:
    server = make_server(nobody=True, UI_LANGUAGE="", TIMEZONE="")
    page = open_page(server, "character", locale="en-GB", zone="Europe/London")
    page.locator(".blank").get_by_role("button", name="Add character").click()  # at once: the Gateway has only just heard which language it is
    page.get_by_role("dialog").get_by_role("button", name="Qianwen").click()
    page.get_by_role("dialog").get_by_role("button", name="Create", exact=True).click()
    expect(page.locator(".side .pick").first).to_contain_text("Qianwen")
    qianwen = server.api("/api/profiles")["profiles"][0]
    assert (qianwen["language_mode"], qianwen["called"]["zh"]) == ("en", "千問")
    expect(page.get_by_label(re.compile("^Name in English"))).to_be_visible()
    page.locator(".side").get_by_role("button", name=re.compile("Add character")).click()
    page.get_by_role("dialog").get_by_label("Name", exact=True).fill("Luna")
    page.get_by_role("dialog").get_by_role("button", name="Create").click()
    expect(page.locator(".main h2")).to_contain_text("Luna")
    luna = next(p for p in server.api("/api/profiles")["profiles"] if p["name"] == "Luna")
    assert (luna["language_mode"], luna["called"]) == ("en", {})
    # A voice begins with English, and Chinese uses that one
    page.goto(f"{server.url}/#settings/voices")
    page.locator(".side").get_by_role("button", name=re.compile("Add voice")).click()
    page.get_by_role("dialog").get_by_label("Name", exact=True).fill("Calm")
    page.get_by_role("dialog").get_by_role("button", name="Create").click()
    expect(page.locator(".main h2")).to_have_text("Calm")
    expect(page.get_by_role("radiogroup", name="Source for English")).to_be_visible()
    calm = next(v for v in server.api("/api/voice-profiles")["voice_profiles"] if v["name"] == "Calm")
    assert {k: g["source"] for k, g in calm["languages"].items()} == {"zh": "", "ja": "", "en": "voice_design"}
    page.get_by_label("Language", exact=True).select_option("zh")
    expect(page.get_by_text("No voice has been set up in any language.")).to_be_visible()
    server.api(f"/api/voice-profiles/{calm['id']}", {"languages": {"en": {"instruct": "calm"}}})
    expect(page.get_by_text("Uses the source for English (Text description).")).to_be_visible()


# How far the name reaches under the button beside it, how many lines it and the words below it take, and how wide the buttons are
HEAD = """() => { const head = document.querySelector('.talk-head'), name = head.querySelector('h2'), words = document.createRange(); words.selectNodeContents(name);
    const box = (e) => e.getBoundingClientRect();
    return { under: box(words).right - box(head.querySelector('.language')).left, lines: Math.round(box(name).height / 31), below: Math.round(box(head.querySelector('.sub')).height / 21),
        buttons: [...head.querySelectorAll('.btn')].map((b) => Math.round(box(b).width)) } }"""


def test_the_english_buttons_leave_room_for_the_name(server, open_page) -> None:
    """C-47: they are longer than the Chinese ones, and covered the name between 1081 and 1318 px."""
    server.api("/api/config", {"ui_language": "en"})
    server.api("/api/profiles/qianwen", {"name": "Shimotsuki"})
    page = open_page(server, "chat", locale="en-US")
    expect(page.locator(".talk-head h2")).to_have_text("Shimotsuki")
    for width in (1081, 1100, 1200, 1280, 1366, 1400, 1401, 1536):
        page.set_viewport_size({"width": width, "height": 800})
        head = page.evaluate(HEAD)
        assert head["under"] <= 0 and head["lines"] == head["below"] == 1, (width, head)
    page.set_viewport_size({"width": 1280, "height": 800})
    for name in ("Stage mode", "Clear conversation"):  # only icons are left, which still say what they do
        expect(page.locator(".talk-head").get_by_role("button", name=name)).to_have_attribute("title", name)


@pytest.mark.parametrize("name", ["ShimotsukiKamihime", "住在星星上面的千問小姐與她的貓"])
def test_a_long_name_goes_on_in_the_next_line(server, open_page, name) -> None:
    server.api("/api/profiles/qianwen", {"name": name})
    page = open_page(server, "chat")
    expect(page.locator(".talk-head h2")).to_have_text(name)
    for width in (1081, 1200, 1280):
        page.set_viewport_size({"width": width, "height": 800})
        head = page.evaluate(HEAD)
        assert head["under"] <= 0 and (head["lines"] > 1 or width > 1081), (width, head)  # how wide a letter is depends on the computer
        assert min(head["buttons"]) > 60, (width, head)  # in Chinese there is room for the words
