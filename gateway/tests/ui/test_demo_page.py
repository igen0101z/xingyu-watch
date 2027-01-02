"""The demo page (C-85) in a real browser: put together by `demo/build.py`, and opened without any server."""
from __future__ import annotations

import mimetypes
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from art_source import put_drawing

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

DEMO = Path(__file__).resolve().parents[3] / "demo"
if not DEMO.is_dir():
    pytest.skip("without the demo page", allow_module_level=True)
sys.path.insert(0, str(DEMO))
import build as demo_build  # noqa: E402

HOME = "http://demo.test/xingyu-watch/"
TYPES = {".js": "text/javascript", ".webp": "image/webp", ".woff2": "font/woff2"}


@pytest.fixture(scope="module")
def site(tmp_path_factory) -> Path:
    folder = tmp_path_factory.mktemp("demo")
    drawings = folder / "drawings"
    for who in demo_build.characters():
        put_drawing(drawings, who, who)
    for name in demo_build.TEXTS:
        (drawings / name).write_text(name)
    demo_build.build(folder / "site", demo_build.from_folder(drawings))
    return folder / "site"


@pytest.fixture
def visit(browser, site):
    """Opens the page. The test fails if it reports an error, or asks anybody else for anything."""
    contexts, problems = [], []

    def go(query: str = "", *, width: int = 1280, height: int = 760, locale: str = "zh-TW", first=lambda page: None, allow: str = "GL Driver Message", **options):
        context = browser.new_context(viewport={"width": width, "height": height}, locale=locale, **options)
        context.set_default_timeout(8000)
        contexts.append(context)
        page = context.new_page()
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.on("console", lambda m: m.type in ("error", "warning") and "GL Driver Message" not in m.text and allow not in m.text and problems.append(m.text))

        def answer(route) -> None:
            url = urlsplit(route.request.url)
            file = site / (unquote(url.path).removeprefix("/xingyu-watch/") or "index.html")
            if url.netloc != "demo.test" or not file.is_file():
                problems.append(f"asked for {route.request.url}")
                route.abort()
                return
            route.fulfill(body=file.read_bytes(), content_type=TYPES.get(file.suffix) or mimetypes.guess_type(file.name)[0])

        page.route("**/*", answer)
        first(page)
        page.goto(HOME + query)
        return page

    yield go
    for context in contexts:
        context.close()
    assert problems == []


def says(page):
    return page.locator(".subtitle")


def test_a_question_is_answered_one_sentence_at_a_time(visit) -> None:
    page = visit()
    dial = page.locator(".dial")
    expect(says(page)).to_have_text("主人，今天也辛苦了。")
    page.get_by_role("button", name="明天早上有什麼行程？").click()
    expect(says(page)).to_have_text("")
    expect(dial).to_have_attribute("data-state", "listen")
    expect(dial).to_have_attribute("data-state", "think")
    expect(says(page)).to_have_text("早上十點有一場會議。")
    expect(dial).to_have_attribute("data-state", "speak")
    expect(says(page)).to_have_text("今晚早點休息吧。")
    expect(dial).to_have_attribute("data-state", "")
    expect(says(page)).to_have_text("")  # and then it is quiet again


def test_the_button_of_the_watch_asks_the_next_question_and_stops_her(visit) -> None:
    page = visit()
    expect(says(page)).not_to_have_text("")
    page.get_by_role("button", name="你今天好可愛").click()
    expect(page.locator(".badge")).to_have_text("好感度 +1")
    page.get_by_role("button", name="停止").click()
    expect(page.locator(".badge")).to_be_hidden()
    page.wait_for_timeout(2500)
    assert says(page).text_content() == "" and page.locator(".dial").get_attribute("data-state") == ""
    page.get_by_role("button", name="說話", exact=True).click()  # after the last one comes the first one
    expect(page.locator(".questions .is-now")).to_have_text("明天早上有什麼行程？")


def test_of_characters_chosen_quickly_only_the_last_one_speaks(visit) -> None:
    page = visit()
    expect(says(page)).not_to_have_text("")
    page.evaluate("""() => { window.told = []; new MutationObserver(() => told.push(document.querySelector('.message').textContent))
        .observe(document.querySelector('.message'), { childList: true, characterData: true, subtree: true }); }""")
    waiting = []
    for id in ("gemini", "gpt"):  # they arrive after the last one was chosen, however busy the computer is
        page.route(f"**/art/{id}/rig.json*", lambda route: waiting.append(route))
    for name in ("哈基米", "霜月", "格蘿絲"):
        page.get_by_role("button", name=name).click()
    expect(page.locator(".message")).to_have_text("已切換至格蘿絲")
    for route in waiting:
        route.fallback()
    expect(says(page)).to_have_text("哼，終於想起本小姐了？")
    page.wait_for_timeout(700)
    assert [t for t in page.evaluate("told") if t] == ["已切換至格蘿絲"]
    assert page.locator('.faces [aria-pressed="true"]').get_attribute("aria-label") == "格蘿絲"


def test_a_question_waits_for_the_character_that_was_chosen(visit) -> None:
    page = visit()
    expect(says(page)).not_to_have_text("")
    waiting = []
    page.route("**/art/gpt/rig.json*", lambda route: waiting.append(route))
    page.get_by_role("button", name="霜月").click()
    page.get_by_role("button", name="我今天走了幾步？").click()
    page.wait_for_timeout(2500)
    expect(page.locator(".dial")).to_have_attribute("data-state", "think")
    waiting[0].fallback()
    expect(says(page)).to_have_text("六千步。")


def test_a_character_that_does_not_arrive_leaves_the_one_before(visit) -> None:
    page = visit(allow="Failed to load resource")
    expect(says(page)).not_to_have_text("")
    page.route("**/art/gpt/**", lambda route: route.abort())
    page.get_by_role("button", name="霜月").click()
    expect(page.locator(".message")).to_have_text("無法載入角色，請檢查網路連線")
    assert page.locator('.faces [aria-pressed="true"]').get_attribute("aria-label") == "千問"
    page.get_by_role("button", name="我今天走了幾步？").click()
    expect(says(page)).to_have_text("六千兩百步，主人今天走了不少呢。")


def chosen(page) -> str:
    return page.locator('.faces [aria-pressed="true"]').get_attribute("aria-label")


def hold(page, id: str) -> list:
    """Her drawing stays on the way until `[0].fallback()` or `[0].abort()`."""
    waiting: list = []
    page.route(f"**/art/{id}/rig.json*", lambda route: waiting.append(route))
    return waiting


FAILED = "無法載入角色，請檢查網路連線"


def test_a_double_click_chooses_her_once(visit) -> None:
    page = visit()
    expect(says(page)).not_to_have_text("")
    page.get_by_role("button", name="霜月").dblclick()
    expect(says(page)).to_have_text("……回來了。茶在桌上。")
    assert chosen(page) == "霜月"
    page.get_by_role("button", name="我今天走了幾步？").click()
    expect(says(page)).to_have_text("六千步。")


def test_a_character_of_whom_a_part_is_missing_is_not_shown(visit) -> None:
    page = visit(allow="Failed to load resource")
    expect(says(page)).not_to_have_text("")
    parts = []
    page.route("**/art/gpt/*.png*", lambda route: route.fallback() if parts else (parts.append(1), route.abort()))
    page.get_by_role("button", name="霜月").click()
    expect(page.locator(".message")).to_have_text(FAILED)
    assert chosen(page) == "千問"


def test_nobody_answers_for_a_character_that_did_not_arrive(visit) -> None:
    page = visit(allow="Failed to load resource")
    expect(says(page)).not_to_have_text("")
    waiting = hold(page, "claude")
    page.get_by_role("button", name="小克").click()
    page.get_by_role("button", name="我今天走了幾步？").click()
    expect(page.locator(".dial")).to_have_attribute("data-state", "think")
    waiting[0].abort()
    expect(page.locator(".message")).to_have_text(FAILED)
    assert says(page).text_content() == "" and chosen(page) == "千問"


def test_a_drawing_that_is_nearly_there_does_not_come_after_another_was_chosen(visit) -> None:
    """Two are chosen quickly. The pictures of the first one arrive while the second one is asked for, which then fails."""
    page = visit(allow="Failed to load resource", first=lambda page: page.add_init_script("""window.drawn = []; const real = WebGLRenderingContext.prototype.texImage2D;
        WebGLRenderingContext.prototype.texImage2D = function (...a) { drawn.push(a.at(-1)?.src || ""); return real.apply(this, a); };"""))
    expect(says(page)).not_to_have_text("")
    assert [src for src in page.evaluate("drawn") if "/art/qianwen/" in src]
    pictures: list = []
    page.route("**/art/gpt/*.png*", lambda route: pictures.append(route))
    waiting = hold(page, "claude")
    with page.expect_request("**/art/gpt/*.png*"):
        page.get_by_role("button", name="霜月").click()
    page.wait_for_timeout(300)  # for the rest of them
    with page.expect_request("**/art/claude/rig.json"):
        page.get_by_role("button", name="小克").click()
    for route in pictures:
        route.fallback()
    page.wait_for_timeout(600)
    waiting[0].abort()
    expect(page.locator(".message")).to_have_text(FAILED)
    assert chosen(page) == "千問"
    assert not [src for src in page.evaluate("drawn") if "/art/gpt/" in src]


def test_after_stop_it_is_still_said_that_she_did_not_arrive(visit) -> None:
    page = visit(allow="Failed to load resource")
    expect(says(page)).not_to_have_text("")
    waiting = hold(page, "claude")
    page.get_by_role("button", name="小克").click()
    page.get_by_role("button", name="我今天走了幾步？").click()
    page.get_by_role("button", name="停止").click()
    waiting[0].abort()
    expect(page.locator(".message")).to_have_text(FAILED)
    assert chosen(page) == "千問"


def test_a_message_keeps_its_lines_when_the_watch_grows(visit) -> None:
    page = visit("?lang=en", width=1280, height=640, allow="Failed to load resource")
    expect(says(page)).not_to_have_text("")
    page.route("**/art/gpt/**", lambda route: route.abort())
    page.get_by_role("button", name="Shimotsuki").click()
    message = page.locator(".message")
    expect(message).to_have_text("Can’t load the character. Check your connection")
    part = "box => box.offsetHeight / box.closest('.watch').clientWidth"
    before = message.evaluate(part)
    page.set_viewport_size({"width": 1280, "height": 1000})
    assert message.evaluate(part) == pytest.approx(before, abs=0.01)


def test_a_question_tries_again_when_nobody_is_there(visit) -> None:
    page = visit(allow="Failed to load resource", first=lambda page: page.route("**/art/**", lambda route: route.abort()))
    expect(page.locator(".message")).to_have_text(FAILED)
    page.get_by_label("語言").select_option("en")
    expect(page.locator(".message")).to_have_text("Can’t load the character. Check your connection")
    page.unroute("**/art/**")
    with page.expect_request("**/art/qianwen/rig.json"):
        page.get_by_role("button", name="How many steps today?").click()
    expect(says(page)).to_have_text("Six thousand two hundred steps.")


def test_whoever_is_on_the_way_greets_in_the_language_that_was_chosen(visit) -> None:
    waiting: list = []
    page = visit(first=lambda page: waiting.append(hold(page, "qianwen")))
    page.get_by_label("語言").select_option("en")
    waiting[0][0].fallback()
    expect(says(page)).to_have_text("Welcome back, Master.")
    rose = hold(page, "grok")
    page.get_by_role("button", name="Rose").click()
    page.get_by_label("Language").select_option("zh-TW")
    page.wait_for_timeout(500)
    assert says(page).text_content() == ""  # not her words from the one who is still there
    rose[0].fallback()
    expect(says(page)).to_have_text("哼，終於想起本小姐了？")


COUNT_HEARTS = """window.hearts = 0; const real = CanvasRenderingContext2D.prototype.fillText;
  CanvasRenderingContext2D.prototype.fillText = function (...a) { window.hearts += 1; return real.apply(this, a); };"""


def test_a_press_on_stop_counts_although_its_picture_changes_meanwhile(visit) -> None:
    page = visit(first=lambda page: page.add_init_script(COUNT_HEARTS))
    expect(says(page)).not_to_have_text("")
    page.get_by_role("button", name="我今天走了幾步？").click()
    box = page.locator(".mic").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    expect(page.locator(".dial")).to_have_attribute("data-state", "think")
    page.mouse.up()
    expect(page.locator(".dial")).to_have_attribute("data-state", "")
    assert page.evaluate("([x, y]) => document.elementFromPoint(x, y).className", [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2]) == "mic"
    page.wait_for_timeout(1200)  # when she would have begun to speak
    assert says(page).text_content() == "" and page.locator(".dial").get_attribute("data-state") == ""
    assert page.evaluate("hearts") == 0  # it does not pat her
    page.locator(".dial").click(position={"x": 200, "y": 150})
    page.wait_for_function("hearts > 0")


def test_she_is_not_stretched_and_stays_while_the_window_changes(visit) -> None:
    page = visit(width=960, height=1000)  # half of a screen: 300 px, which is how wide a canvas is by itself
    expect(says(page)).not_to_have_text("")
    assert page.evaluate("[...document.querySelectorAll('canvas')].map((c) => [c.width, c.height])") == [[300, 300]] * 2
    page.set_viewport_size({"width": 1280, "height": 760})
    page.evaluate("""() => { window.empty = []; const look = new OffscreenCanvas(40, 40).getContext('2d', { willReadFrequently: true });
      new ResizeObserver(() => { look.clearRect(0, 0, 40, 40); look.drawImage(document.querySelector('canvas'), 0, 0, 40, 40);
        empty.push(look.getImageData(0, 0, 40, 40).data.every((v) => v === 0)); }).observe(document.querySelector('.dial')); }""")
    for height in (740, 720, 700):
        page.set_viewport_size({"width": 1280, "height": height})
        page.wait_for_timeout(120)
    assert len(page.evaluate("empty")) > 2 and not any(page.evaluate("empty"))


def test_the_tab_key_goes_down_the_page(visit) -> None:
    page = visit(width=390, height=844)
    expect(says(page)).not_to_have_text("")
    page.get_by_label("語言").focus()
    tops = []
    for _ in range(16):
        page.keyboard.press("Tab")
        tops.append(page.evaluate("scrollY + document.activeElement.getBoundingClientRect().top"))
    assert tops == sorted(tops) and len(set(tops)) > 6


def test_with_less_motion_it_is_still_seen_that_she_is_coming(visit) -> None:
    page = visit(reduced_motion="reduce")
    expect(says(page)).not_to_have_text("")
    waiting = hold(page, "gpt")
    page.get_by_role("button", name="霜月").click()
    page.wait_for_timeout(300)
    assert page.evaluate("getComputedStyle(document.querySelector('.is-coming'), '::after').opacity") == "1"
    waiting[0].fallback()
    expect(page.locator(".is-coming")).to_have_count(0)


def test_the_language_is_the_one_of_the_browser_until_one_is_chosen(visit) -> None:
    page = visit(locale="en-US")
    expect(page.locator("h1")).to_have_text("Check the time, stay for a chat")
    assert page.locator("html").get_attribute("lang") == "en" and page.locator("#install").get_attribute("href").endswith("/INSTALL.md")
    page.get_by_label("Language").select_option("zh-CN")
    expect(says(page)).to_have_text("主人，今天也辛苦了。")
    expect(page.get_by_role("button", name="明天早上有什么行程？")).to_be_visible()
    page.reload()
    expect(page.locator("html")).to_have_attribute("lang", "zh-CN")
    page.goto(f"{HOME}?lang=zh-TW")
    expect(page.locator("html")).to_have_attribute("lang", "zh-TW")
    assert visit(locale="ja-JP").locator("html").get_attribute("lang") == "en"


@pytest.mark.parametrize("width, height", [(320, 568), (390, 844), (844, 390), (820, 1180), (1161, 640), (1161, 700), (1280, 640), (1920, 1080)])
@pytest.mark.parametrize("language", ["zh-TW", "zh-CN", "en"])
def test_everything_fits(visit, language: str, width: int, height: int) -> None:
    page = visit(f"?lang={language}", width=width, height=height, has_touch=width < 900)
    expect(says(page)).not_to_have_text("")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    wrong = page.evaluate("""async (language) => {
        await document.fonts.ready;
        const words = (await import(`./lang/${language}.js`)).default, wrong = [];
        const { makeWatch } = await import("./watch.js");
        const box = document.createElement("div");
        document.querySelector(".stage").append(box);
        const watch = makeWatch(box), size = watch.dial.clientWidth, subtitle = box.querySelector(".subtitle"), message = box.querySelector(".message");
        for (const { name, lines } of Object.values(words.says)) {
            for (const line of lines) for (const sentence of line.match(/[^。！？.!?]+(?:[。！？.!?]+|$)/g)) {
                watch.say(sentence.trim());
                if (subtitle.offsetHeight > size * 0.24 || subtitle.scrollWidth > subtitle.clientWidth) wrong.push(sentence);
            }
            watch.message(words.switched.replace("{name}", name));
            if (message.offsetHeight > size * 0.1 || message.offsetWidth > size * 0.82) wrong.push(name); // on one line
        }
        watch.message(words.failed);
        if (message.offsetHeight > size * 0.2 || message.offsetWidth > size * 0.83) wrong.push(words.failed);
        box.remove();
        // nothing on top of anything else
        const parts = [".logo", ".language", "h1", ".text p", ".buttons", ".faces", ".case", ".talk h2", ".questions", ".talk .small", "footer"];
        const at = parts.map((part) => document.querySelector(part).getBoundingClientRect());
        parts.forEach((a, i) => parts.slice(i + 1).forEach((b, j) => {
            const p = at[i], q = at[i + 1 + j], round = a === ".case" || b === ".case" ? innerHeight * 0.05 + 40 : 0; // its corners are empty
            const over = [Math.min(p.right, q.right) - Math.max(p.left, q.left), Math.min(p.bottom, q.bottom) - Math.max(p.top, q.top)];
            if (over[0] > 1 + round && over[1] > 1) wrong.push(`${a} and ${b}`);
        }));
        return wrong;
    }""", language)
    assert wrong == []


@pytest.mark.parametrize("calm", ["no-preference", "reduce"])
def test_on_a_phone_held_sideways_the_answer_is_seen(visit, calm: str) -> None:
    page = visit(width=844, height=390, has_touch=True, reduced_motion=calm)
    expect(says(page)).not_to_have_text("")
    page.get_by_role("button", name="你今天好可愛").click()  # the watch is above the screen where this is pressed
    expect(says(page)).to_have_text("突、突然說什麼呢……！")
    expect(page.locator(".dial")).to_be_in_viewport(ratio=0.99)


@pytest.mark.parametrize("question, answer", [(0, "早上十點有一場會議。"), (2, "突、突然說什麼呢……！")])
def test_a_second_tap_is_not_for_what_has_moved_there(visit, question: int, answer: str) -> None:
    """The page moves to the watch under the finger. The microphone ended the question, and a face chose somebody else."""
    page = visit(width=844, height=390, has_touch=True)
    expect(says(page)).not_to_have_text("")
    page.evaluate("document.querySelector('.questions').scrollIntoView({ block: 'end' })")
    page.wait_for_timeout(150)
    box = page.locator(".questions button").nth(question).bounding_box()
    at = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    finger, first = page.context.new_cdp_session(page), time.time()

    def tap(when: float) -> None:
        """What counts is when the finger was there, however long the computer takes to tell the page."""
        for kind, points in (("touchStart", [{"x": at[0], "y": at[1]}]), ("touchEnd", [])):
            finger.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points, "timestamp": when})

    tap(first)
    page.wait_for_function("""(at) => {
        const before = window.scrolled;
        window.scrolled = scrollY;
        return before === scrollY && document.elementFromPoint(...at).closest(".mic, .faces button");
    }""", arg=at)
    tap(first + 0.3)
    expect(says(page)).to_have_text(answer)
    assert chosen(page) == "千問"
    page.touchscreen.tap(*at)  # by now it is for what is there, and both of them end the question
    expect(page.locator(".questions .is-now")).to_have_count(0, timeout=1000)


@pytest.mark.parametrize("width, height", [(390, 664), (390, 844), (820, 1180), (1280, 640), (1920, 1080)])
def test_a_question_does_not_move_the_page_where_the_watch_is_seen(visit, width: int, height: int) -> None:
    page = visit(width=width, height=height, has_touch=width < 900)
    expect(says(page)).not_to_have_text("")
    question = page.get_by_role("button", name="你今天好可愛")
    question.scroll_into_view_if_needed()
    page.wait_for_timeout(100)
    page.evaluate("() => { window.moved = 0; addEventListener('scroll', () => { moved += 1; }); }")
    question.click()
    expect(page.locator(".dial")).to_have_attribute("data-state", "think")
    assert page.evaluate("moved") == 0


def test_without_a_graphics_card_she_is_still_there(visit) -> None:
    page = visit(first=lambda page: page.add_init_script("""
        const real = HTMLCanvasElement.prototype.getContext;
        HTMLCanvasElement.prototype.getContext = function (kind, ...rest) { return kind.startsWith("webgl") ? null : real.call(this, kind, ...rest); };"""))
    page.get_by_role("button", name="霜月").click()
    expect(says(page)).to_have_text("……回來了。茶在桌上。")
    assert "faces/gpt.webp" in page.evaluate("getComputedStyle(document.querySelector('.dial'), '::before').backgroundImage")


def test_with_less_motion_it_still_answers(visit) -> None:
    page = visit(reduced_motion="reduce")
    page.locator(".dial").click(position={"x": 200, "y": 120})
    page.get_by_role("button", name="我今天走了幾步？").click()
    expect(says(page)).to_have_text("六千兩百步，主人今天走了不少呢。")


def test_it_can_be_used_with_the_keyboard(visit) -> None:
    page = visit()
    expect(says(page)).not_to_have_text("")
    page.get_by_role("button", name="小克").focus()
    page.keyboard.press("Enter")
    expect(says(page)).to_have_text("先坐下吧，茶剛泡好。")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.ariaLabel") == "狐子"
