"""Talking in the new console (C-13 stage 2, C-14): messages, voice, the portrait and the stage."""
from __future__ import annotations

import hashlib
import io
import json
import re
import wave

import pytest
from PIL import Image, ImageChops
from websockets.sync.client import connect

from .conftest import SIZES
from .fake_ai import tone

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect
SOUND = "async () => { const { mouth, voice } = await import('/static/console/sound.js'); window.voice = voice; window.mouth = () => mouth(performance.now() / 1000); }"


@pytest.fixture
def server(make_server, ai):
    s = make_server(OMLX_BASE_URL=ai.url)
    s.api("/api/config", {"memory_embedding_provider": "none", "memory_auto_extract": False})
    return s


@pytest.fixture
def chat(server, open_page):
    """Opens the conversation and waits for the portrait."""

    def go(size: str = "desktop", drawn: bool = True, **options):
        page = open_page(server, "chat", size, **options)
        if drawn:
            page.wait_for_function("[...document.querySelectorAll('.portrait.is-shown canvas')].some((c) => getComputedStyle(c).opacity === '1')")
        page.evaluate(SOUND)
        return page

    return go


def say(page, text: str) -> None:
    field = page.get_by_role("textbox", name="輸入訊息")
    field.fill(text)
    field.press("Enter")
    expect(field).to_have_value("")


def answered(page, times: int = 1) -> None:
    """Waits for finished answers: only they have a time below, unlike the dots and an answer that is still growing."""
    expect(page.locator(".line:not(.is-mine) > .sub")).to_have_count(times)


def picture(page) -> str:
    """A fingerprint: when two long pictures differ, pytest would spend minutes on listing every difference."""
    return hashlib.sha256(page.locator(".art").screenshot()).hexdigest()


def photo(page) -> Image.Image:
    return Image.open(io.BytesIO(page.locator(".art").screenshot())).convert("RGB")


def difference(before: Image.Image, now: Image.Image, folder) -> str:
    """"" when nobody could see one. A graphics card may round a colour differently the next time, but not by much."""
    if before.size == now.size:
        apart = ImageChops.difference(before, now)
        most = max(high for _, high in apart.getextrema())
        if most <= 3:
            return ""
        where = apart.convert("L").point(lambda v: 255 if v > 1 else 0)
        what = f"up to {most} of 255, in {where.getbbox()} of {now.size}, {sum(where.histogram()[1:])} points"
    else:
        what = f"the size: {before.size}, then {now.size}"
    before.save(folder / "before.png")
    now.save(folder / "now.png")
    return f"{what}. Both pictures are in {folder}"


def mouth_is_open(page) -> bool:
    """Whether the dark inside of the mouth of 千問 can be seen."""
    img = Image.open(io.BytesIO(page.locator(".art").screenshot())).convert("RGB")
    w, h = img.size
    mouth = img.crop((int(w * 0.45), int(h * 0.52), int(w * 0.55), int(h * 0.6)))
    return sum(n for n, (_, green, _) in mouth.getcolors(w * h) if green < 120) > 10  # closed: none


def mouth_opens(page, sound: str) -> bool:
    """Whether it opens at least once while `sound` goes on. On a busy computer without a graphics card there are only a few pictures a second."""
    while page.evaluate(sound):
        if mouth_is_open(page):
            return True
    return False


def test_a_sentence_is_answered_and_spoken(server, ai, chat) -> None:
    ai.speech = tone(6)
    page = chat(moving=True)
    bubbles, state = page.locator(".bubble"), page.locator(".talk-head .sub")
    expect(page.get_by_text("開始對話")).to_be_visible()
    score = int(page.locator(".meter").get_attribute("aria-valuenow"))
    assert not mouth_is_open(page)
    ai.ready.clear()
    say(page, "你在做什麼")
    expect(bubbles.first).to_have_text("你在做什麼")
    expect(page.locator(".dots")).to_be_visible()
    expect(state).to_have_text("正在思考…")
    ai.ready.set()
    expect(bubbles.last).to_have_text(ai.answer)
    expect(state).to_have_text("正在說話")
    page.wait_for_function("voice.here && mouth() > 0.2")
    assert mouth_opens(page, "voice.here")
    expect(page.locator(".gain")).to_have_text("+1")
    expect(page.locator(".meter")).to_have_attribute("aria-valuenow", str(score + 1))
    expect(state).to_have_text("手錶未連線", timeout=15000)
    assert page.evaluate("[voice.here, mouth()]") == [False, 0]
    page.wait_for_timeout(300)
    assert not mouth_is_open(page)
    expect(bubbles).to_have_count(2)
    expect(page.locator(".line.is-mine")).to_contain_text("來自網頁")
    expect(page.locator(".pick[aria-current]")).to_contain_text(ai.answer)

    page.reload()
    expect(bubbles).to_have_text(["你在做什麼", ai.answer])


def test_a_message_that_is_there_already_is_not_added_again(server, ai, chat) -> None:
    """A page that connects while it is being stored gets it with the history, and then once more."""
    page = chat(drawn=False)
    say(page, "聽得到嗎")
    answered(page)
    page.evaluate("""async () => { const { apply } = await import('/static/console/store.js'), { talk } = await import('/static/console/talk.js');
      for (const message of [...talk.messages]) apply({ type: 'chat_message', message: { ...message } }); }""")
    page.wait_for_timeout(200)
    assert page.locator(".bubble").all_text_contents() == ["聽得到嗎", ai.answer]


def test_what_looks_like_html_is_only_text(server, ai, chat) -> None:
    mine, ai.answer = "<b>粗體</b><img src=x onerror='window.ran = 1'>", "你看 <img src=x onerror='window.ran = 1'> 這個。"
    page = chat(drawn=False)
    say(page, mine)
    expect(page.locator(".bubble")).to_have_text([mine, ai.answer])
    answered(page)
    page.reload()
    expect(page.locator(".bubble")).to_have_text([mine, ai.answer])
    assert page.locator(".feed img, .feed b, .side-list img[src=x]").count() == 0 and page.evaluate("window.ran") is None


def test_an_error_is_shown_and_the_next_sentence_works(server, ai, chat) -> None:
    page = chat()
    ai.broken = True
    say(page, "第一句")
    expect(page.locator(".toasts .bad")).to_be_visible(timeout=20000)
    expect(page.locator(".dots")).to_have_count(0)
    ai.broken = False
    say(page, "第二句")
    expect(page.locator(".bubble").last).to_have_text(ai.answer, timeout=20000)


def test_the_backup_voice_takes_over_and_says_so_once(server, ai, chat) -> None:
    nobody, services = "http://127.0.0.1:9/v1", ("shared_voice", "backup_voice")
    for name, url in zip(services, (nobody, ai.url)):
        server.api("/api/config", {f"{name}_provider": "openai_audio", f"{name}_asr_base_url": url, f"{name}_tts_base_url": url})
    page = chat()
    say(page, "聽得到你嗎")
    page.wait_for_function("voice.here")
    expect(page.locator(".toasts p")).to_have_text("語音服務沒有回應，已切換至備用服務")
    button = page.get_by_role("button", name=re.compile("^(語音輸入|結束)$"))
    button.click()  # now speech recognition finds out as well, but that is no news
    expect(page.locator(".mic.is-on")).to_be_visible()
    page.wait_for_timeout(700)
    button.click()
    expect(page.locator(".bubble")).to_have_text(["聽得到你嗎", ai.answer, ai.heard, ai.answer], timeout=15000)
    expect(page.locator(".toasts p")).to_have_count(0, timeout=8000)


def test_a_model_without_tools_is_mentioned_once_and_not_as_an_error(server, ai, chat) -> None:
    server.api("/api/config", {"searxng_base_url": "http://127.0.0.1:9"})
    ai.takes_tools = False
    page = chat(drawn=False)
    said = page.locator(".toasts p")
    say(page, "今天有什麼新聞")
    expect(said).to_have_text("目前的模型不支援工具，無法搜尋網路或使用外部工具")
    assert page.locator(".toasts .bad").count() == 0
    answered(page)
    page.wait_for_timeout(4000)  # it takes a while to read, and it is said only once
    expect(said).to_be_visible(timeout=1)
    expect(said).to_have_count(0, timeout=9000)
    say(page, "那明天呢")
    answered(page, 2)
    assert said.count() == 0


@pytest.mark.parametrize("way", ["press twice", "hold", "keyboard", "leave the page"])
def test_speaking_into_the_microphone(server, ai, chat, way) -> None:
    page = chat()
    button = page.get_by_role("button", name=re.compile("^(語音輸入|結束)$"))
    if way in ("press twice", "leave the page"):
        button.click()
        expect(button).to_have_attribute("aria-pressed", "true")
        page.wait_for_timeout(1000)
        if way == "press twice":
            button.click()
        else:  # no other page shows that the microphone is on
            page.goto(f"{server.url}/#memory")
            expect(page.get_by_text("尚無記憶。")).to_be_visible()
            page.goto(f"{server.url}/#chat")
    elif way == "hold":
        button.hover()
        page.mouse.down()
        expect(button).to_have_attribute("aria-pressed", "true")
        page.wait_for_timeout(1000)
        page.mouse.up()
    else:
        button.focus()
        page.keyboard.press("Enter")
        expect(button).to_have_attribute("aria-pressed", "true")
        page.wait_for_timeout(1000)
        page.keyboard.press("Space")
    expect(button).to_have_attribute("aria-pressed", "false")
    expect(page.locator(".bubble")).to_have_text([ai.heard, ai.answer], timeout=15000)
    assert len(ai.recordings) == 1
    with wave.open(io.BytesIO(ai.recordings[0])) as sound:
        assert (sound.getframerate(), sound.getnchannels(), sound.getsampwidth()) == (16000, 1, 2)
        assert 0.7 < sound.getnframes() / 16000 < 3
        assert max(sound.readframes(sound.getnframes())) > 0  # the beep, not silence


@pytest.mark.parametrize("resume", ["", "resume() { return new Promise(() => {}); }", "resume() { return Promise.reject(new Error('not now')); }"])
def test_a_microphone_that_begins_asleep(server, ai, chat, resume: str) -> None:
    """Safari can do that the first time, because the click is long over when the microphone has been allowed. Nothing was
    recorded then. Here it is only imitated. And where waking it says nothing or fails, the button works as before."""
    asleep = "" if resume else "this.suspend();"
    page = chat(first=lambda page: page.add_init_script(f"""
      const Real = window.AudioContext, Mic = class extends Real {{ constructor() {{ super(); {asleep} }} {resume} }};
      window.AudioContext = function (how) {{ return how ? new Real(how) : new Mic(); }};"""))
    button = page.get_by_role("button", name=re.compile("^(語音輸入|結束)$"))
    button.click()
    expect(button).to_have_attribute("aria-pressed", "true", timeout=3000)
    page.wait_for_timeout(1000)
    button.click()
    expect(page.locator(".bubble")).to_have_text([ai.heard, ai.answer], timeout=15000)
    with wave.open(io.BytesIO(ai.recordings[0])) as sound:
        assert 0.7 < sound.getnframes() / 16000 < 3
        assert max(sound.readframes(sound.getnframes())) > 0


@pytest.mark.parametrize("what, why", [("a short one", "錄音太短，請再說一次"), ("let go before it was ready", "錄音太短，請再說一次"), ("no words", "無法辨識語音內容，請再說一次"), ("no answer", "模型沒有回答，請再試一次")])
def test_the_page_says_why_nothing_happens(server, ai, chat, what: str, why: str) -> None:
    """Before, the page was as if nobody had done anything (C-87)."""
    page = chat()
    button = page.get_by_role("button", name=re.compile("^(語音輸入|結束)$"))
    heard, answer = ai.heard, ai.answer
    if what == "no answer":
        ai.answer = ""
        say(page, "在嗎")
    elif what == "let go before it was ready":
        page.evaluate("""() => { const ask = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
          navigator.mediaDevices.getUserMedia = async (o) => { await new Promise((go) => setTimeout(go, 1500)); return ask(o); }; }""")
        button.hover()
        page.mouse.down()
        page.wait_for_timeout(600)
        page.mouse.up()
    else:
        ai.heard = ""
        button.click()
        expect(button).to_have_attribute("aria-pressed", "true")
        page.wait_for_timeout(1000 if what == "no words" else 100)
        button.click()
    expect(page.locator(".toasts p")).to_have_text(why)
    expect(page.locator(".bubble")).to_have_text(["在嗎"] if what == "no answer" else [])
    expect(button).to_have_attribute("aria-pressed", "false")
    ai.heard, ai.answer = heard, answer  # and then it goes on as usual
    say(page, "再一次")
    expect(page.locator(".bubble").last).to_have_text(answer)


@pytest.mark.parametrize("way", ["press", "hold"])
def test_the_microphone_closes_when_the_recording_is_long_enough(server, ai, chat, way: str) -> None:
    page, other = chat(), chat()
    button = page.get_by_role("button", name=re.compile("^(語音輸入|結束)$"))
    button.hover()
    page.mouse.down()
    if way == "press":
        page.mouse.up()
    expect(button).to_have_attribute("aria-pressed", "true")
    page.wait_for_timeout(1100)  # it beeps once a second
    ai.ready.clear()
    page.evaluate("import('/static/console/link.js').then(({ sendSound }) => { for (let i = 0; i < 300; i++) sendSound(new ArrayBuffer(32000)); })")  # a second each
    expect(page.locator(".toasts p")).to_have_text("錄音已達 5 分鐘上限，已自動送出")
    expect(button).to_have_attribute("aria-pressed", "false")
    page.mouse.up()
    if way == "press":  # to finish, by somebody who has not noticed it. A new recording would end the answer
        button.click()
        button.press("Enter")
        page.wait_for_timeout(500)
        expect(button).to_have_attribute("aria-pressed", "false")
    ai.ready.set()
    expect(page.locator(".bubble")).to_have_text([ai.heard, ai.answer], timeout=15000)
    assert other.locator(".toasts p").count() == 0
    expect(page.locator(".toasts p")).to_have_count(0, timeout=8000)
    button.click()  # the next one is a new one
    expect(button).to_have_attribute("aria-pressed", "true")
    page.wait_for_timeout(1100)
    button.click()
    expect(page.locator(".bubble")).to_have_text([ai.heard, ai.answer] * 2, timeout=15000)
    assert [len(sound) > 9_000_000 for sound in ai.recordings] == [True, False]


@pytest.mark.parametrize("what", ["the browser asks first", "leave the page"])
def test_nobody_is_told_that_it_was_too_short_before_it_could_begin(server, ai, chat, what: str) -> None:
    page = chat()
    page.evaluate("""(asks) => { const ask = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
      navigator.mediaDevices.getUserMedia = async (o) => { await new Promise((go) => setTimeout(go, 1500)); return ask(o); };
      navigator.permissions.query = async () => ({ state: asks ? "prompt" : "granted" }); }""", what == "the browser asks first")
    button = page.get_by_role("button", name=re.compile("^(語音輸入|結束)$"))
    button.hover()
    page.mouse.down()
    page.wait_for_timeout(600)
    if what == "leave the page":
        page.evaluate("location.hash = 'memory'")
        expect(page.get_by_text("尚無記憶。")).to_be_visible()
    page.mouse.up()  # to press "Allow"
    page.wait_for_timeout(500)
    assert page.locator(".toasts p").count() == 0
    page.wait_for_timeout(1000)  # it would be on by now
    page.evaluate("location.hash = 'chat'")
    expect(button).to_have_attribute("aria-pressed", "false")


@pytest.mark.parametrize("way", ["another character", "a fresh start"])
def test_the_microphone_closes_with_the_conversation(server, ai, chat, way) -> None:
    page = chat()
    button = page.get_by_role("button", name=re.compile("^(語音輸入|結束)$"))
    button.click()
    expect(button).to_have_attribute("aria-pressed", "true")
    page.wait_for_timeout(800)
    server.api("/api/profiles/gemini/activate" if way == "another character" else "/api/history/clear", {})  # by the watch, or in another window
    expect(button).to_have_attribute("aria-pressed", "false")
    page.wait_for_timeout(600)
    expect(page.locator(".bubble")).to_have_count(0)
    assert ai.recordings == []


def test_what_happens_on_the_watch_appears_here(server, ai, chat) -> None:
    ai.speech = tone(6)
    server.api("/api/config", {"telemetry_enabled": True})
    page = chat(moving=True)
    with connect(f"ws://127.0.0.1:{server.port}/ws/watch", max_size=None, close_timeout=1) as watch:
        state = page.locator(".talk-head .sub")
        expect(state).to_have_text("手錶已連線")
        watch.send(json.dumps({"type": "telemetry", "heart_rate": 72, "steps": 5000, "battery": 80}))
        expect(page.locator(".rail-watch")).to_contain_text("72")
        watch.send(json.dumps({"type": "text", "text": "我心跳多少"}))
        expect(page.locator(".bubble")).to_have_text(["我心跳多少", ai.answer], timeout=15000)
        expect(page.locator(".line.is-mine")).to_contain_text("來自手錶")
        expect(page.locator(".seen:visible")).to_have_text("72 bpm")
        # the sound goes to the watch alone; the mouth moves here for as long as it is played there
        page.wait_for_function("voice.there && mouth() > 0.2")
        assert mouth_opens(page, "voice.there")
        assert page.evaluate("voice.here") is False
        page.wait_for_function("!voice.there", timeout=20000)
        expect(state).to_contain_text("手錶已連線")

        before = picture(page)
        watch.send(json.dumps({"type": "pet", "x": 0.5, "y": 0.3}))
        page.wait_for_timeout(300)
        assert picture(page) != before
    expect(state).to_contain_text("手錶未連線")


def test_changing_the_partner(server, ai, chat) -> None:
    ai.speech = tone(8)
    page = chat()
    say(page, "只跟千問說的")
    answered(page)
    server.api("/api/profiles/gemini", {"model_profile_id": server.api("/api/profiles")["profiles"][0]["model_profile_id"]})
    other = page.locator(".pick").filter(has_text="哈基米")
    expect(other).to_contain_text("尚無對話")
    late = {"id": "late", "role": "assistant", "text": "哈基米說的", "profile_id": "gemini", "timestamp": 1, "source": "watch", "emotion": "neutral"}
    page.evaluate("(m) => import('/static/console/store.js').then((s) => s.apply({ type: 'chat_message', message: m }))", late)
    expect(other).to_contain_text("哈基米說的")
    expect(page.locator(".bubble")).to_have_count(2)  # but not among the messages of 千問
    other.click()
    expect(page.locator(".talk-head h2")).to_have_text("哈基米")
    expect(page.locator(".toasts p")).to_have_text("目前角色：哈基米")
    expect(page.locator(".bubble")).to_have_count(0)
    page.wait_for_function("!voice.here", timeout=1500)  # 千問 does not go on speaking
    # 哈基米 has no drawing in this test: her face instead, and no stage
    expect(page.locator(".portrait .face")).to_be_visible()
    expect(page.get_by_role("button", name="舞台模式")).to_have_count(0)
    page.get_by_role("button", name="摸頭").click()
    expect(page.locator(".toasts p").last).to_have_text("摸頭")

    page.locator(".pick").filter(has_text="千問").click()
    expect(page.locator(".bubble").first).to_have_text("只跟千問說的")
    expect(page.locator(".portrait.is-shown")).to_be_visible()


def test_a_new_character_does_not_begin_with_the_words_of_a_deleted_one(server, ai, chat) -> None:
    server.api("/api/profiles", {"id": "moon", "name": "小月", "model_profile_id": "qwen"})
    server.api("/api/profiles/moon/activate", {})
    page = chat(drawn=False)
    say(page, "小月的秘密")
    answered(page)
    expect(page.locator(".person-row").first).to_contain_text("小月")
    expect(page.locator(".person-row").first).not_to_contain_text("尚無對話")
    server.api("/api/profiles/moon", method="DELETE")
    expect(page.locator(".talk-head")).to_contain_text("千問")
    server.api("/api/profiles", {"id": "moon", "name": "小星", "model_profile_id": "qwen"})
    expect(page.locator(".person-row").last).to_contain_text("小星")
    expect(page.locator(".person-row").last).to_contain_text("尚無對話")


def test_who_was_talked_with_last_comes_first(server, ai, chat) -> None:
    for who, name in (("moon", "小月"), ("star", "小星")):
        server.api("/api/profiles", {"id": who, "name": name, "model_profile_id": "qwen"})
    page = chat()
    names = page.locator(".person-row b")
    expect(names).to_have_text(["千問", "哈基米", "小月", "小星"])
    for times, name in enumerate(("小星", "小月"), 1):
        page.locator(".person-row").filter(has_text=name).click()
        expect(page.locator(".talk-head h2")).to_have_text(name)
        expect(names).to_have_text(["千問", "哈基米", "小月", "小星"] if times == 1 else ["小星", "千問", "哈基米", "小月"])  # looking at somebody moves nobody
        say(page, "早安")
        answered(page)
        expect(names.first).to_have_text(name)
    order = ["小月", "小星", "千問", "哈基米"]  # whoever was never talked with stays in her place
    expect(names).to_have_text(order)
    page.reload()
    expect(names).to_have_text(order)
    page.locator(".person-row").filter(has_text="千問").click()
    page.get_by_role("button", name="舞台模式").click()
    expect(page.locator(".st-crew button").first).to_have_attribute("title", "小月")
    page.goto(f"{server.url}/#character")  # everywhere else each has a place of her own
    expect(page.locator(".list .pick b").first).to_have_text("千問")


@pytest.mark.parametrize("size", ["desktop", "phone"])
def test_starting_over_asks_first(server, ai, chat, size) -> None:
    page = chat(size)
    clear = page.get_by_role("button", name="清空對話")
    if size == "desktop":
        expect(clear).to_be_disabled()  # nothing was said yet
        expect(page.get_by_role("button", name="更多")).to_have_count(0)  # what else is in that menu stands beside the conversation
    else:
        page.get_by_role("button", name="更多").click()
        expect(clear).to_be_disabled()
        page.keyboard.press("Escape")
    say(page, "這句等一下要清掉")
    answered(page)
    for answer, left in (("取消", 2), ("清空", 0)):
        if size == "phone":
            page.get_by_role("button", name="更多").click()
        clear.click()
        page.get_by_role("dialog").get_by_role("button", name=answer, exact=True).click()
        expect(page.get_by_role("dialog")).to_have_count(0)
        expect(page.locator(".bubble")).to_have_count(left)
    expect(page.get_by_text("開始對話")).to_be_visible()
    page.reload()
    expect(page.get_by_text("開始對話")).to_be_visible()


def test_nothing_moves_for_who_does_not_want_it(server, open_page) -> None:
    """The backdrop and the parts of a menu are no elements, and `*` does not reach them."""
    page = open_page(server, "character/qianwen")
    expect(page.locator("#c-voice")).to_be_visible()
    moving = """() => {
      const pop = document.body.appendChild(document.createElement('dialog'));
      pop.className = 'pop';
      pop.showModal();
      const select = document.querySelector('#c-voice');
      const found = [['pop', getComputedStyle(pop)], ['backdrop', getComputedStyle(pop, '::backdrop')], ['page', getComputedStyle(document.querySelector('.main-in'))]];
      if (CSS.supports('appearance', 'base-select')) found.push(['arrow', getComputedStyle(select, '::picker-icon')], ['menu', getComputedStyle(select, '::picker(select)')]);
      const names = found.filter(([, s]) => s.animationName !== 'none' || s.transitionDuration.split(', ').some((t) => t !== '0s')).map(([name]) => name);
      pop.remove();
      return names;
    }"""
    assert {"pop", "backdrop", "page"} <= set(page.evaluate(moving))
    page.emulate_media(reduced_motion="reduce")
    assert page.evaluate(moving) == []


def test_older_messages_can_be_read_in_peace(server, ai, chat) -> None:
    ai.answer = "先推開窗戶，讓外面的風吹進來，再泡一杯熱茶，把昨天沒看完的書拿到院子裡慢慢看。看累了就澆花、摸摸鄰居家的貓，等太陽下山再想晚餐要吃什麼。如果還有力氣，晚上我們一起散步到河邊，數一數路燈有幾盞。"
    page = chat()
    for n in range(4):
        say(page, f"第 {n} 句")
        answered(page, n + 1)
    below = "() => { const f = document.querySelector('.feed'); return Math.round(f.scrollHeight - f.scrollTop - f.clientHeight); }"
    page.wait_for_function(f"({below})() < 2")
    page.evaluate("document.querySelector('.feed').scrollTop = 40")
    newest = page.get_by_role("button", name="回到最新訊息")
    expect(newest).to_be_visible()
    server.api("/api/send-text", {"text": "從別的地方說的"})
    answered(page, 5)
    page.goto(f"{server.url}/#memory")
    expect(page.get_by_text("尚無記憶。")).to_be_visible()
    page.goto(f"{server.url}/#chat")
    expect(newest).to_be_visible()
    assert page.evaluate("document.querySelector('.feed').scrollTop") == 40
    newest.click()
    page.wait_for_function(f"({below})() < 2")
    expect(newest).to_be_hidden()

    page.evaluate("document.querySelector('.feed').scrollTop = 40")
    expect(newest).to_be_visible()
    server.api("/api/profiles/qianwen", {"tagline": "別的視窗存了她的設定"})
    page.wait_for_timeout(400)
    assert page.evaluate("document.querySelector('.feed').scrollTop") == 40
    say(page, "自己說話就回到最下面")
    page.wait_for_function(f"({below})() < 2")


def test_the_stage(server, ai, chat) -> None:
    page = chat(theme="light", moving=True)
    page.locator(".portrait").evaluate("(e) => { e.sameAsBefore = true; }")
    page.get_by_role("button", name="舞台模式").click()
    expect(page.locator(".st-line")).to_have_text("開始對話")
    assert page.locator(".portrait").evaluate("(e) => e.sameAsBefore")  # so she goes on moving
    dark = "() => document.documentElement.dataset.theme === 'dark'"
    assert page.evaluate(dark)
    ai.ready.clear()
    say(page, "晚安")
    expect(page.locator(".st-name")).to_contain_text("正在思考…")
    expect(page.locator(".st-line .dots")).to_be_visible()
    ai.ready.set()
    expect(page.locator(".st-line")).to_have_text(ai.answer)
    expect(page.locator(".st-log p")).to_have_text(["晚安"])
    menu = page.get_by_role("combobox", name="語言")
    menu.click()  # with a real click: most of the stage lets clicks through to the portrait
    page.get_by_role("option", name="日語").click()
    expect(menu).to_have_value("ja")

    # it is remembered, and the other pages keep the light theme
    page.reload()
    expect(page.locator(".st-line")).to_have_text(ai.answer)
    page.goto(f"{server.url}/#memory")
    page.wait_for_function(f"!({dark})()")
    page.goto(f"{server.url}/#chat")
    page.wait_for_function(dark)

    # someone without a drawing cannot stand on a stage
    page.get_by_role("button", name="哈基米").click()
    expect(page.locator(".talk-head h2")).to_have_text("哈基米")
    page.wait_for_function(f"!({dark})()")
    page.locator(".pick").filter(has_text="千問").click()
    page.get_by_role("button", name="一般模式").click()
    expect(page.locator(".talk-head h2")).to_have_text("千問")
    page.reload()
    expect(page.locator(".talk-head h2")).to_have_text("千問")


def test_the_portrait_moves_only_when_wanted(server, chat, tmp_path) -> None:
    page = chat(moving=True)
    before = picture(page)
    page.wait_for_function("() => new Promise((r) => setTimeout(() => r(true), 400))")
    assert picture(page) != before
    page.goto(f"{server.url}/#settings")
    page.get_by_role("switch", name="立繪動畫").click()
    page.goto(f"{server.url}/#chat")
    page.wait_for_timeout(300)
    before = photo(page)
    page.wait_for_timeout(400)
    assert difference(before, photo(page), tmp_path) == ""
    page.locator(".portrait").click(position={"x": 60, "y": 60})  # an expression is still shown
    page.wait_for_timeout(400)
    assert difference(before, photo(page), tmp_path) != ""
    # it lasts longer while the Gateway is still busy with the answer to the touch
    state = "() => import('/static/console/talk.js').then((m) => import('/static/console/sound.js').then((s) => [m.talk.emotion, m.talk.state, s.voice.here, s.voice.there].join()))"
    for _ in range(40):
        page.wait_for_timeout(300)
        if page.evaluate(state).startswith("neutral"):
            break
    assert page.evaluate(state) == "neutral,idle,false,false"
    page.wait_for_timeout(200)
    assert difference(before, photo(page), tmp_path) == "", "at rest again, but the picture is another one"  # and she does not turn to the pointer


def test_without_webgl_there_is_still_a_face(server, ai, open_page) -> None:
    page = open_page(server, "settings")
    page.add_init_script("HTMLCanvasElement.prototype.getContext = new Proxy(HTMLCanvasElement.prototype.getContext, { apply: (f, c, [kind, ...more]) => (kind.startsWith('webgl') ? null : f.call(c, kind, ...more)) })")
    page.goto(f"{server.url}/#chat")
    page.reload()
    expect(page.locator(".portrait .face")).to_be_visible()
    say(page, "看得到我嗎")
    expect(page.locator(".bubble")).to_have_text(["看得到我嗎", ai.answer])


def test_on_a_phone(server, ai, chat) -> None:
    page = chat("phone")
    page.get_by_role("button", name="更多").tap()
    menu = page.get_by_role("dialog").get_by_role("combobox", name="語言")
    menu.select_option("ja")
    expect(menu).to_have_value("ja")
    assert server.api("/api/profiles")["profiles"][0]["language_mode"] == "ja"
    page.get_by_role("button", name="關閉").tap()
    page.get_by_role("button", name="切換角色").tap()
    page.get_by_role("dialog").locator(".pick").filter(has_text="哈基米").tap()
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(page.locator(".who h2")).to_have_text("哈基米")


@pytest.mark.parametrize("what, why", [("no tools", "目前的模型不支援工具，無法搜尋網路或使用外部工具"), ("cut off", "回答已達長度上限，內容不完整")])
def test_what_is_said_about_an_answer_does_not_hide_it_on_a_phone(server, ai, chat, what: str, why: str) -> None:
    if what == "no tools":
        server.api("/api/config", {"searxng_base_url": "http://127.0.0.1:9"})
        ai.takes_tools = False
    else:
        ai.answer, ai.finish = "第一間在車站旁邊。第二間在公園對面。第三間是", "length"
    page = chat("phone", drawn=False)
    say(page, "附近有什麼咖啡廳")
    answered(page)
    said = page.locator(".toasts p")
    expect(said).to_have_text(why)
    page.wait_for_timeout(300)  # it slides in
    box = said.bounding_box()
    assert box["y"] >= 0 and box["y"] + box["height"] <= page.locator(".feed").bounding_box()["y"]


@pytest.mark.parametrize("height", [580, 400, 310])  # the first: a long phone without the bars of the browser
def test_the_menu_makes_room_for_the_keyboard(server, ai, chat, height) -> None:
    page = chat("phone")
    said = [{"id": f"m{n}", "role": ("user", "assistant")[n % 2], "text": f"第 {n} 句，" * 4, "timestamp": 1_798_000_000 + n, "source": "web"} for n in range(12)]
    page.evaluate("(said) => import('/static/console/talk.js').then((m) => { m.talk.messages = said; })", said)
    expect(page.locator(".bubble")).to_have_count(12)
    menu, field, last = page.locator(".tabs"), page.get_by_role("textbox", name="輸入訊息"), page.locator(".bubble").last
    # one piece: nothing between the line to write in and the menu
    assert page.evaluate("document.querySelector('.composer').getBoundingClientRect().bottom - document.querySelector('.tabs').getBoundingClientRect().top") == pytest.approx(0, abs=0.6)
    field.tap()
    expect(menu).to_be_visible()  # no keyboard on the screen, for example because another one is connected
    page.set_viewport_size({"width": 390, "height": height})
    expect(menu).to_be_hidden()
    expect(field).to_be_in_viewport(ratio=1)
    expect(last).to_be_in_viewport(ratio=1)
    page.set_viewport_size({"width": 390, "height": 844})
    expect(menu).to_be_visible()
    expect(last).to_be_in_viewport(ratio=1)
    assert "interactive-widget=resizes-content" in page.locator("meta[name=viewport]").get_attribute("content")


def test_a_word_that_is_still_being_composed_can_be_sent(server, ai, chat) -> None:
    """Phones compose every word, so the send button must not wait for the end of it."""
    page = chat("phone")
    page.get_by_role("textbox", name="輸入訊息").focus()
    keyboard = page.context.new_cdp_session(page)
    keyboard.send("Input.imeSetComposition", {"text": "你好", "selectionStart": 2, "selectionEnd": 2})
    page.get_by_role("button", name="送出").tap()
    expect(page.locator(".bubble")).to_have_text(["你好", ai.answer])


def test_typed_text_stays_with_its_character(server, ai, chat) -> None:
    """Somebody can change the character at the watch or in another window meanwhile. The text went to the next one."""
    page = chat()
    field, name = page.get_by_role("textbox", name="輸入訊息"), page.locator("main h2")

    def change(who: str, to: str) -> None:
        server.api(f"/api/profiles/{who}/activate", {})
        expect(name).to_have_text(to)

    field.click()
    page.keyboard.type("只給千問")
    page.wait_for_timeout(2100)
    change("gemini", "哈基米")
    expect(field).to_have_value("")
    expect(field).to_be_focused()  # nobody was typing any more
    page.keyboard.press("Enter")
    page.keyboard.type("只給哈基米")
    change("qianwen", "千問")
    expect(field).to_have_value("只給千問")
    page.get_by_role("button", name="舞台模式").click()
    expect(page.locator(".st")).to_be_visible()
    expect(field).to_have_value("只給千問")
    server.api("/api/profiles/gemini/activate", {})  # without a drawing she has no stage
    expect(field).to_have_value("只給哈基米")
    server.api("/api/profiles/qianwen/activate", {})
    expect(field).to_have_value("只給千問")
    field.press("Enter")
    expect(field).to_have_value("")
    page.get_by_role("button", name="一般模式").click()
    answered(page)
    assert [m["text"] for m in server.api("/api/history?profile_id=qianwen")["messages"]] == ["只給千問", ai.answer]
    assert server.api("/api/history?profile_id=gemini")["messages"] == []
    page.goto(f"{server.url}/#settings/language")  # something is still waiting for 哈基米, and a change of language loads the page again
    page.get_by_label(re.compile("^介面")).select_option("en")
    expect(page.get_by_role("dialog")).to_contain_text("有未儲存的變更")
    page.get_by_role("dialog").get_by_role("button", name="取消").click()
    page.goto(f"{server.url}/#chat")
    change("gemini", "哈基米")
    expect(field).to_have_value("只給哈基米")


def test_the_rest_of_a_sentence_does_not_go_to_the_next_character(server, ai, chat) -> None:
    page = chat(drawn=False)
    field, name = page.get_by_role("textbox", name="輸入訊息"), page.locator("main h2")
    field.click()
    page.keyboard.type("明天早上")
    server.api("/api/profiles/gemini/activate", {})
    expect(name).to_have_text("哈基米")
    page.keyboard.type("remind me")  # real keys: what Playwright does with Chinese words also gets into a field without the focus
    page.keyboard.press("Enter")
    expect(field).not_to_be_focused()
    expect(field).to_have_value("")
    server.api("/api/profiles/qianwen/activate", {})
    expect(field).to_have_value("明天早上")
    assert server.api("/api/history?profile_id=gemini")["messages"] == []


def test_what_is_typed_right_after_choosing_a_character_is_for_her(server, ai, open_page) -> None:
    """The page knows of the change only when the Gateway has answered. Until then it was kept for the one before, and vanished."""
    answers: list = []

    def slowly(page) -> None:
        def line(ws) -> None:
            gateway = ws.connect_to_server()
            gateway.on_message(lambda m: answers.append(lambda: ws.send(m)) if isinstance(m, str) and '"profile_changed"' in m else ws.send(m))
        page.route_web_socket(re.compile("/ws/monitor"), line)

    def let_it_through() -> None:
        for _ in range(100):  # on a busy computer it has not come yet
            if answers:
                break
            page.wait_for_timeout(50)
        answers.pop()()

    server.api("/api/profiles/gemini", {"model_profile_id": server.api("/api/profiles")["profiles"][0]["model_profile_id"]})
    page = open_page(server, "chat", first=slowly)
    field, name = page.get_by_role("textbox", name="輸入訊息"), page.locator("main h2")
    field.fill("只給千問")
    page.locator(".pick", has_text="哈基米").click()
    expect(field).to_have_value("")
    field.click()
    page.keyboard.type("早安")
    keyboard = page.context.new_cdp_session(page)
    keyboard.send("Input.imeSetComposition", {"text": "ㄋㄧˇ", "selectionStart": 3, "selectionEnd": 3})
    expect(name).to_have_text("千問")
    let_it_through()
    expect(name).to_have_text("哈基米")
    keyboard.send("Input.insertText", {"text": "你"})
    expect(field).to_have_value("早安你")
    expect(field).to_be_focused()
    page.keyboard.press("Enter")
    answered(page)
    assert [m["text"] for m in server.api("/api/history?profile_id=gemini")["messages"]] == ["早安你", ai.answer]
    server.api("/api/profiles/qianwen/activate", {})  # from now on it is changed elsewhere
    let_it_through()
    expect(field).to_have_value("只給千問")
    page.locator(".pick", has_text="哈基米").click()
    expect(field).to_have_value("")
    page.evaluate("import('/static/console/store.js').then((m) => m.apply({ type: 'error', message: '無法儲存' }))")  # she stays the one before
    expect(field).to_have_value("只給千問")


def test_a_word_that_is_being_composed_stays_with_its_character(server, ai, chat) -> None:
    page = chat()
    field = page.get_by_role("textbox", name="輸入訊息")
    field.click()
    page.keyboard.type("早安")
    field.evaluate("(el) => { window.ended = []; el.addEventListener('compositionend', (e) => ended.push([e.data, el.value])); }")
    keyboard = page.context.new_cdp_session(page)
    keyboard.send("Input.imeSetComposition", {"text": "ㄋㄧˇ", "selectionStart": 3, "selectionEnd": 3})
    server.api("/api/profiles/gemini/activate", {})
    expect(page.locator("main h2")).to_have_text("哈基米")
    page.wait_for_timeout(200)
    expect(field).to_have_value("")
    assert page.evaluate("ended") == [["ㄋㄧˇ", "早安ㄋㄧˇ"]]  # or the keyboard would go on with it here
    expect(field).not_to_be_focused()
    field.click()
    keyboard.send("Input.imeSetComposition", {"text": "ㄏ", "selectionStart": 1, "selectionEnd": 1})
    keyboard.send("Input.insertText", {"text": "好"})
    expect(field).to_have_value("好")
    server.api("/api/profiles/qianwen/activate", {})
    expect(field).to_have_value("早安ㄋㄧˇ")


@pytest.mark.parametrize("where", ["chat", "settings"])
def test_the_text_for_a_deleted_character_is_gone(server, ai, chat, where: str) -> None:
    server.api("/api/profiles", {"id": "moon", "name": "小月"})
    server.api("/api/profiles/moon/activate", {})
    page = chat(drawn=False)
    field, name = page.get_by_role("textbox", name="輸入訊息"), page.locator("main h2")
    expect(name).to_have_text("小月")
    field.fill("只給小月")
    page.evaluate(f"location.hash = '{where}'")
    server.api("/api/profiles/moon", method="DELETE")
    server.api("/api/profiles", {"id": "moon", "name": "小星"})
    page.wait_for_timeout(300)
    assert page.evaluate("import('/static/console/draft.js').then((m) => m.anyDraft())") is False  # nothing to ask about before the page is loaded again
    page.evaluate("location.hash = 'chat'")
    server.api("/api/profiles/moon/activate", {})
    expect(name).to_have_text("小星")
    expect(field).to_have_value("")


def test_new_memories_are_announced_on_every_page(server, open_page) -> None:
    page = open_page(server, "settings")
    page.evaluate("import('/static/console/store.js').then((m) => m.apply({ type: 'memory_updated', added: [{ source: 'auto' }] }))")
    expect(page.locator(".toasts p")).to_have_text("已自動新增 1 筆記憶")


def test_the_menu_of_languages_shows_what_is_in_use(server, chat) -> None:
    page = chat()
    menu = page.locator(".talk-head").get_by_role("combobox", name="語言")
    expect(menu).to_have_value("zh")
    # not answered yet: it does not say what is only wished for
    page.evaluate("() => { const s = WebSocket.prototype.send; window.sent = []; WebSocket.prototype.send = function (m) { window.sent.push(String(m)); if (!String(m).includes('set_language')) s.call(this, m); }; }")
    menu.select_option("ja")
    page.wait_for_timeout(150)
    expect(menu).to_have_value("zh")
    assert [json.loads(m) for m in page.evaluate("window.sent") if "set_language" in m] == [{"type": "set_language", "language": "ja"}]
    # chosen on the watch
    server.api("/api/profiles/qianwen", {"language_mode": "ja"})
    expect(menu).to_have_value("ja")


def test_what_is_remembered_and_when_that_was(server, ai, chat) -> None:
    server.api("/api/memories", {"content": "喜歡無糖綠茶", "scope": "shared"})
    page = chat()
    block = page.locator(".about .remembered")
    expect(block.get_by_role("listitem")).to_have_text(["喜歡無糖綠茶"])
    expect(block.get_by_role("link")).to_have_text("查看全部（1）")
    expect(block.get_by_role("status")).to_have_text("已停用自動整理")
    server.api("/api/config", {"memory_auto_extract": True})
    expect(block.get_by_role("status")).to_have_text("尚未整理")

    say(page, "我養了一隻叫麻糬的貓")
    answered(page)
    ai.answer = '[{"scope": "shared", "kind": "core", "content": "養了一隻叫麻糬的橘貓", "importance": 5}]'
    block.get_by_role("button", name="立即整理").click()
    expect(page.locator(".toasts p")).to_have_text(["已新增 1 筆記憶"])  # and not a second time as something automatic
    expect(block.get_by_role("status")).to_have_text("剛剛整理")
    expect(block.get_by_role("listitem")).to_have_text(["養了一隻叫麻糬的橘貓", "喜歡無糖綠茶"])

    # a later failure says why, and the time is about this character only
    page.evaluate("import('/static/console/store.js').then(({ store }) => { const at = Date.now() / 1000; store.memoryStats = { ...store.memoryStats, runs: { qianwen: { done_at: at - 7300, failed_at: at, error: '無法連線到對話模型' }, gemini: { done_at: at - 7300, failed_at: 0, error: '' } } }; })")
    expect(block.get_by_role("status")).to_have_text("整理失敗無法連線到對話模型")
    page.locator(".person-row").filter(has_text="哈基米").click()
    expect(block.get_by_role("status")).to_have_text(re.compile("^(2 小時前|昨天)整理$"))  # soon after midnight it was yesterday


def test_going_through_the_conversation_is_about_one_character(server, ai, chat) -> None:
    page = chat()
    block = page.locator(".about .remembered")
    button, now = block.get_by_role("button", name="立即整理"), block.get_by_role("status")
    say(page, "我養了一隻叫麻糬的貓")
    answered(page)
    asked = []
    page.on("request", lambda r: asked.append(r.url) if r.url.endswith("/extract-now") else None)
    ai.answer = '[{"scope": "shared", "kind": "core", "content": "養了一隻叫麻糬的橘貓", "importance": 5}]'
    ai.ready.clear()
    button.evaluate("(b) => { b.click(); b.click(); }")
    expect(now).to_have_text("正在整理…")
    expect(button).to_be_disabled()
    page.locator(".person-row").filter(has_text="哈基米").click()
    expect(now).to_have_text("已停用自動整理")
    expect(button).to_be_enabled()  # hers is another conversation
    expect(page.locator(".toasts p")).to_have_count(0, timeout=9000)
    ai.ready.set()
    expect(page.locator(".toasts p")).to_have_text(["千問：已新增 1 筆記憶"])
    assert len(asked) == 1

    # cleared while it is being read: nothing is kept, and nothing waits any longer
    page.locator(".person-row").filter(has_text="千問").click()
    expect(now).to_have_text("剛剛整理")
    ai.answer = '[{"scope": "shared", "kind": "core", "content": "不該留下來的記憶", "importance": 5}]'
    ai.ready.clear()
    button.click()
    expect(now).to_have_text("正在整理…")
    server.api("/api/history/clear?profile_id=qianwen", {})
    expect(now).to_have_text("剛剛整理")
    ai.ready.set()
    page.wait_for_timeout(600)
    expect(block.get_by_role("listitem")).to_have_text(["養了一隻叫麻糬的橘貓"])


def test_without_a_model_going_through_it_is_an_error(server, ai, chat) -> None:
    page = chat()
    say(page, "我養了一隻叫麻糬的貓")
    answered(page)
    page.route("**/extract-now", lambda route: route.fulfill(json={"ok": True, "added": [], "skipped": True, "reason": "尚未選擇整理記憶用的模型"}))
    page.locator(".about .remembered").get_by_role("button", name="立即整理").click()
    expect(page.locator(".toasts p.bad")).to_have_text("操作失敗：尚未選擇整理記憶用的模型")


def test_what_is_remembered_is_in_the_menu_of_a_phone(server, chat) -> None:
    server.api("/api/memories", {"content": "喜歡無糖綠茶", "scope": "shared"})
    page = chat("phone")
    page.get_by_role("button", name="更多").tap()
    block = page.get_by_role("dialog").locator(".remembered")
    expect(block).to_be_visible()
    expect(block.get_by_role("listitem")).to_have_text(["喜歡無糖綠茶"])
    block.get_by_role("link").tap()
    expect(page.locator(".memories li")).to_have_count(1)


def test_typed_text_waits_for_the_gateway(server, ai, chat) -> None:
    page = chat(allow=("WebSocket", "Failed to load resource"))
    server.stop()
    expect(page.get_by_text("連線中斷").first).to_be_visible()
    field = page.get_by_role("textbox", name="輸入訊息")
    field.fill("打到一半")
    field.press("Enter")
    expect(field).to_have_value("打到一半")
    server.start()
    expect(page.locator(".bar")).to_have_count(0, timeout=12000)
    field.press("Enter")
    expect(page.locator(".bubble")).to_have_text(["打到一半", ai.answer])


@pytest.mark.parametrize("size", SIZES)
def test_the_stage_fits(server, ai, chat, size) -> None:
    ai.answer = "先推開窗戶，讓外面的風吹進來，再泡一杯熱茶，把昨天沒看完的書拿到院子裡慢慢看。看累了就澆花、摸摸鄰居家的貓，等太陽下山再想晚餐要吃什麼。"
    page = chat(size)
    page.get_by_role("button", name="舞台模式").click()
    say(page, "你今天想做什麼？我都可以，看你的意思。")
    expect(page.locator(".st-line")).to_have_text(ai.answer)
    outside = """() => [...document.querySelectorAll('.st button, .st input, .st-line, .st-name *')].filter((e) => {
        const r = e.getBoundingClientRect();
        return r.width && (r.right > innerWidth + 1 || r.left < -1 || r.bottom > innerHeight + 1 || r.top < -1);
    }).map((e) => `${e.tagName}.${e.className}`)"""
    assert page.evaluate(outside) == []
    head, box = page.locator(".portrait").bounding_box(), page.locator(".st-frame").bounding_box()
    eyes = head["y"] + head["height"] * float(page.locator(".portrait").evaluate("(e) => getComputedStyle(e).getPropertyValue('--face')").split()[1])
    assert eyes + 40 < box["y"], "the box covers her face"


# ---------------- found by the review of stages 1 and 2 ----------------
def console(page, message: str) -> None:
    """As if this message had come from the gateway."""
    page.evaluate(f"import('/static/console/store.js').then((s) => s.apply({message}))")


def test_the_stage_without_affection_shows_what_she_looked_at(server, ai, chat) -> None:
    server.api("/api/config", {"affection_enabled": False})
    page = chat()
    page.get_by_role("button", name="舞台模式").click()
    expect(page.locator(".st-name")).to_have_text("千問")
    console(page, "{ type: 'telemetry_badge', text: '心率 88', profile_id: 'qianwen' }")
    expect(page.locator(".st-name .seen")).to_be_visible()
    expect(page.locator(".st-name h2")).to_have_text("千問")
    expect(page.locator(".gems")).to_have_count(0)


def test_nothing_is_heard_or_seen_behind_the_door(make_server, ai, open_page) -> None:
    server = make_server(OMLX_BASE_URL=ai.url, WATCHBOT_ACCESS_TOKEN="secret")
    ai.speech = tone(8)
    page = open_page(server, "chat", allow=("401", "Failed to load resource"))
    page.get_by_label("存取金鑰").fill("secret")
    page.get_by_role("button", name="登入").click()
    page.evaluate(SOUND)
    say(page, "說長一點")
    page.wait_for_function("voice.here")
    page.context.clear_cookies()
    page.goto(f"{server.url}/#memory")
    expect(page.locator(".door")).to_be_visible()
    page.wait_for_function("!voice.here", timeout=1500)
    page.context.request.post(f"{server.url}/api/profiles/gemini/activate", headers={"Authorization": "Bearer secret"})
    page.wait_for_timeout(500)
    expect(page.locator(".toasts p").filter(has_text="哈基米")).to_have_count(0)
    page.get_by_label("存取金鑰").fill("secret")
    page.get_by_role("button", name="登入").click()
    page.goto(f"{server.url}/#chat")
    expect(page.locator(".talk-head h2")).to_have_text("哈基米")


def test_clearing_the_conversation_also_ends_the_voice(server, ai, chat) -> None:
    ai.speech = tone(8)
    page = chat()
    say(page, "說長一點")
    answered(page)
    page.wait_for_function("voice.here")
    page.get_by_role("button", name="清空對話").click()
    page.get_by_role("dialog").get_by_role("button", name="清空", exact=True).click()
    expect(page.locator(".bubble")).to_have_count(0)
    page.wait_for_function("!voice.here", timeout=1500)


def test_the_next_sentence_ends_the_voice_of_the_last_answer(server, ai, chat) -> None:
    ai.speech = tone(8)
    page = chat()
    say(page, "說長一點")
    answered(page)
    page.wait_for_function("voice.here")
    ai.ready.clear()
    say(page, "下一題")
    page.wait_for_function("!voice.here", timeout=1500)
    ai.ready.set()
    page.wait_for_function("voice.here")
    answered(page, 2)


def test_an_answer_that_can_be_read_stays_when_the_next_sentence_comes(server, ai, chat) -> None:
    ai.can_speak.clear()
    page = chat()
    bubbles = page.locator(".bubble")
    say(page, "第一題")
    expect(bubbles).to_have_text(["第一題", ai.answer])
    say(page, "第二題")
    expect(bubbles).to_have_text(["第一題", ai.answer, "第二題", ai.answer])
    ai.can_speak.set()
    answered(page, 2)
    expect(bubbles).to_have_text(["第一題", ai.answer, "第二題", ai.answer])
    page.reload()
    expect(bubbles).to_have_text(["第一題", ai.answer, "第二題", ai.answer])


def test_enter_while_recording_sends_the_text_and_closes_the_microphone(server, ai, chat) -> None:
    page = chat()
    page.get_by_role("button", name="語音輸入", exact=True).click()
    expect(page.get_by_role("button", name="結束")).to_be_visible()
    page.get_by_role("textbox", name="輸入訊息").fill("用打的好了")
    page.wait_for_timeout(700)
    page.get_by_role("textbox", name="輸入訊息").press("Enter")
    expect(page.locator(".bubble")).to_have_text(["用打的好了", ai.answer])
    expect(page.get_by_role("button", name="語音輸入", exact=True)).to_be_visible()
    page.wait_for_timeout(500)
    assert ai.recordings == []


@pytest.mark.parametrize("what", ["rig", "pictures"])
def test_a_portrait_that_does_not_arrive_leaves_a_face(server, ai, open_page, what) -> None:
    page = open_page(server, "settings", allow=("WebSocket", "Failed to load resource"))
    where = "**/api/rigs/qianwen" if what == "rig" else "**/api/rigs/qianwen/assets/**"
    page.route(where, lambda r: r.fulfill(status=500 if what == "rig" else 404, body="{}"))
    page.goto(f"{server.url}/#chat")
    expect(page.locator(".portrait .face")).to_be_visible()
    expect(page.locator(".portrait.is-shown")).to_have_count(0)
    expect(page.get_by_role("button", name="舞台模式")).to_have_count(0)
    say(page, "看得到我嗎")
    expect(page.locator(".bubble")).to_have_text(["看得到我嗎", ai.answer])
    page.unroute(where)
    server.stop()
    expect(page.get_by_text("連線中斷").first).to_be_visible()
    server.start()
    expect(page.locator(".portrait.is-shown")).to_be_visible(timeout=12000)  # tried again
    expect(page.locator(".portrait .face")).to_have_count(0)
    expect(page.get_by_role("button", name="舞台模式")).to_be_visible()


LONG = ("超級無敵長名字千問測試一二三四五六七八九", "ABCDEFGHIJKLMNOPQRST")


@pytest.mark.parametrize("name", LONG)
@pytest.mark.parametrize("size", SIZES)
def test_long_names_and_many_characters_leave_every_button_in_reach(server, ai, chat, size, name) -> None:
    server.api("/api/profiles/qianwen", {"name": name})
    for n in range(4):
        server.api("/api/profiles", {"id": f"more{n}", "name": f"多的{n}", "model_profile_id": "qwen"})
    page = chat(size)
    console(page, "{ type: 'watch_telemetry', telemetry: { heart_rate: 88, steps: 12345, battery: 80, connected: true } }")
    reachable = """(where) => [...document.querySelectorAll(where)].filter((e) => {
        const r = e.getBoundingClientRect();
        if (!r.width) return false;
        const at = (x, y) => { const hit = document.elementFromPoint(r.left + r.width * x, r.top + r.height * y); return e === hit || e.contains(hit); };
        return !(at(0.5, 0.5) && at(0.5, 0.12) && at(0.5, 0.88));
    }).map((e) => `${e.tagName}.${e.className} ${e.title || e.innerText}`)"""
    assert page.evaluate(reachable, ".who button, .talk-head button, .composer button") == []
    row = page.locator(".people .person-row").first
    if row.is_visible():  # nothing was said yet: no time stands beside the name
        assert row.locator("b").bounding_box()["width"] > row.locator(".top").bounding_box()["width"] - 12
    page.get_by_role("button", name="舞台模式").click()
    expect(page.locator(".st-name h2")).to_be_visible()
    page.wait_for_timeout(300)
    assert page.evaluate(reachable, ".st-crew button, .st-top button, .composer button") == []
    plate, title = page.locator(".st-name").bounding_box(), page.locator(".st-name p").bounding_box()
    assert plate["height"] < 64 and plate["x"] + plate["width"] <= SIZES[size][0] and title["x"] + title["width"] <= SIZES[size][0] + 1


def test_the_name_on_the_stage_is_whole_beside_a_long_stage_of_affection(server, ai, chat) -> None:
    """“Shimot…”: with seven characters, the English name of the stage kept its room and took that of the name (C-74)."""
    for n in range(5):
        server.api("/api/profiles", {"id": f"more{n}", "name": f"多的{n}", "model_profile_id": "qwen"})
    bond = next(p for p in server.api("/api/profiles")["profiles"] if p["id"] == "qianwen")["bond"]
    bond["tiers"]["5"]["title"] = "Moonlight on your wrist"
    server.api("/api/profiles/qianwen", {"name": "Shimotsuki", "bond": bond})
    server.api("/api/affection/qianwen", {"score": 90})
    page = chat("laptop")
    page.get_by_role("button", name="舞台模式").click()
    whole = "(e) => e.scrollWidth <= e.clientWidth"
    name, stage = page.locator(".st-name h2"), page.locator(".st-bond")
    expect(name).to_have_text("Shimotsuki")
    assert name.evaluate(whole) and stage.evaluate(whole)

    bond["tiers"]["5"]["title"] = "A very long name that somebody m"  # as long as it can be
    server.api("/api/profiles/qianwen", {"bond": bond})
    expect(stage).to_have_text(bond["tiers"]["5"]["title"])
    assert name.evaluate(whole) and page.locator(".st-score").evaluate(whole)
    crew, plate = page.locator(".st-crew button").first.bounding_box(), page.locator(".st-name").bounding_box()
    assert plate["x"] + plate["width"] <= crew["x"] + 1


# ---------------- C-21: a smaller portrait, and affection in five pieces ----------------
@pytest.mark.parametrize(("score", "pieces"), [(0, [0, 0, 0, 0, 0]), (28, [100, 40, 0, 0, 0]), (65, [100, 100, 100, 0, 0]), (100, [100] * 5)])
def test_affection_fills_one_piece_per_stage(server, ai, chat, score, pieces) -> None:
    server.api("/api/affection/qianwen", {"score": score})
    page = chat()
    about = page.locator(".about")
    expect(about.locator(".bond")).to_have_text(re.compile(f"好感度.*{score} / 100", re.S))
    expect(about.locator(".bond-name")).to_have_text(server.api("/api/profiles")["profiles"][0]["affection"]["title"])
    widths = about.locator(".meter i").evaluate_all("(all) => all.map((i) => Math.round((i.getBoundingClientRect().width / i.parentElement.getBoundingClientRect().width) * 100))")
    assert all(abs(is_ - should) <= 1 for is_, should in zip(widths, pieces, strict=True)), widths


def test_a_character_on_meta_muse_shows_no_affection(server, ai, chat) -> None:
    server.api("/api/model-profiles", {"id": "muse", "name": "Meta Muse", "llm_provider": "muse_bridge"})
    own = server.api("/api/profiles")["profiles"][0]["model_profile_id"]
    server.api("/api/affection/qianwen", {"score": 77})
    page = chat()
    row = page.locator(".person-row[aria-current=true]")
    expect(page.locator(".about .bond")).to_contain_text("77 / 100")
    assert "77" in row.get_attribute("title")
    server.api("/api/profiles/qianwen", {"model_profile_id": "muse"})
    expect(page.locator(".about .bond")).to_have_count(0)
    assert "77" not in row.get_attribute("title")
    page.get_by_role("button", name="舞台模式").click()
    expect(page.locator(".st-name")).to_contain_text("千問")
    expect(page.locator(".st-name")).not_to_contain_text("77")
    server.api("/api/profiles/qianwen", {"model_profile_id": own})
    expect(page.locator(".st-name")).to_contain_text("77")
    page.get_by_role("button", name="一般模式").click()
    expect(page.locator(".about .bond")).to_contain_text("77 / 100")


def test_a_gain_does_not_outlive_the_change_to_meta_muse(server, ai, chat) -> None:
    server.api("/api/model-profiles", {"id": "muse", "name": "Meta Muse", "llm_provider": "muse_bridge"})
    page = chat()
    page.get_by_role("button", name="舞台模式").click()
    expect(page.locator(".st-name .gems")).to_be_visible()
    console(page, "{ type: 'telemetry_badge', text: '心率 88' }")
    console(page, "{ type: 'affection_updated', profile_id: 'qianwen', delta: 3, affection: { score: 53, level: 3, title: '熟客' } }")
    expect(page.locator(".st-name .gain")).to_have_text("+3")
    server.api("/api/profiles/qianwen", {"model_profile_id": "muse"})
    expect(page.locator(".st-name .gems")).to_have_count(0)
    assert page.locator(".st-name .gain").count() == 0


def test_thin_lines_stand_only_between_the_parts(server, ai, chat) -> None:
    page = chat()
    lines = "() => [...document.querySelectorAll('.about section')].map((s) => parseFloat(getComputedStyle(s).borderTopWidth))"
    page.wait_for_function("document.querySelectorAll('.about section').length === 3")
    assert page.evaluate(lines) == [0, 1, 1]
    server.api("/api/config", {"affection_enabled": False})
    expect(page.locator(".about .bond")).to_have_count(0)
    page.wait_for_function("document.querySelectorAll('.about section').length === 2")
    assert page.evaluate(lines) == [0, 1]


@pytest.mark.parametrize("size", ["desktop", "laptop"])
def test_the_portrait_leaves_more_than_half_of_the_column_to_the_rest(server, ai, chat, size) -> None:
    page = chat(size)
    art, about = page.locator(".art").bounding_box(), page.locator(".about").bounding_box()
    assert about["height"] > art["height"] >= 280
    assert art["width"] <= 312


# ---------------- C-26: what she says and what is shown ----------------
def in_japanese(server, ai, subtitles: str = "zh_tw") -> None:
    ai.answer = "おかえりなさい、ご主人様。||歡迎回來，主人。\n今日は寒かったですね。||今天很冷吧。"
    server.api("/api/config", {"ja_subtitle_mode": subtitles})
    server.api("/api/profiles/qianwen", {"language_mode": "ja"})


def test_the_subtitle_stands_above_what_she_says(server, ai, chat) -> None:
    in_japanese(server, ai)
    page = chat()
    say(page, "我回來了")
    answered(page)
    shown, spoken = page.locator(".line:not(.is-mine) .bubble > p").all()
    expect(shown).to_have_text("歡迎回來，主人。今天很冷吧。")
    expect(spoken).to_have_text("おかえりなさい、ご主人様。今日は寒かったですね。")
    assert [p.get_attribute("lang") for p in (shown, spoken)] == ["zh-TW", "ja"]
    assert spoken.bounding_box()["y"] > shown.bounding_box()["y"]
    expect(page.locator(".line.is-mine .bubble > p")).to_have_count(1)
    row = page.locator(".person-row[aria-current=true]")
    expect(row).to_contain_text("歡迎回來，主人。今天很冷吧。")
    expect(row).not_to_contain_text("おかえり")

    page.reload()  # the same from the history
    expect(page.locator(".bubble > .spoken")).to_have_text("おかえりなさい、ご主人様。今日は寒かったですね。")
    page.get_by_role("button", name="舞台模式").click()
    expect(page.locator(".st-line")).to_have_text("歡迎回來，主人。\n今天很冷吧。")
    expect(page.locator(".st-spoken")).to_have_text("おかえりなさい、ご主人様。今日は寒かったですね。")
    ai.answer = "はい！||好！"
    say(page, "謝謝")
    expect(page.locator(".st-line")).to_have_text("好！")
    expect(page.locator(".st-spoken")).to_have_text("はい！")
    expect(page.locator(".st-log p").first).to_have_text("我回來了")
    expect(page.locator(".st-log")).not_to_contain_text("おかえり")


def test_one_layer_when_both_are_the_same(server, ai, chat) -> None:
    in_japanese(server, ai, "ja")
    ai.answer = "おかえりなさい、ご主人様。"
    page = chat()
    say(page, "我回來了")
    answered(page)
    only = page.locator(".line:not(.is-mine) .bubble > p")
    expect(only).to_have_text(["おかえりなさい、ご主人様。"])
    assert only.get_attribute("lang") == "ja"  # so that the Kanji are drawn the Japanese way
    server.api("/api/profiles/qianwen", {"language_mode": "zh"})
    ai.answer = "歡迎回來（笑）\n（開門）"
    say(page, "換中文")
    answered(page, 2)
    expect(only).to_have_text(["おかえりなさい、ご主人様。", "歡迎回來（笑）\n（開門）"])
    ai.answer = "我買了無印良品の筆記本\n（還順便買了一枝筆）"  # Chinese that writes の for 的
    say(page, "你買了什麼")
    answered(page, 3)
    page.reload()
    expect(only.last).to_have_text("我買了無印良品の筆記本\n（還順便買了一枝筆）")
    assert only.last.get_attribute("lang") is None
    expect(page.locator(".bubble > .spoken")).to_have_count(0)


def test_other_languages_need_nothing_new_on_the_page(server, ai, chat) -> None:
    page = chat()
    page.evaluate("""async () => {
        const { talk } = await import('/static/console/talk.js');
        talk.messages.push({ id: 'en', role: 'assistant', text: '?', timestamp: Date.now() / 1000, profile_id: 'qianwen', say_lang: 'en', show_lang: 'zh-TW',
            lines: [{ say: 'Welcome back.', show: '歡迎回來。' }, { say: 'It was cold today.', show: '今天很冷吧。' }] });
    }""")
    expect(page.locator(".bubble > p")).to_have_text(["歡迎回來。今天很冷吧。", "Welcome back. It was cold today."])
    assert page.locator(".bubble > .spoken").get_attribute("lang") == "en"


@pytest.mark.parametrize("size", SIZES)
def test_both_layers_fit(server, ai, chat, size) -> None:
    in_japanese(server, ai)
    ai.answer = "\n".join(["今日は本当に寒かったですね、温かいお茶を淹れておきましたよ。||今天真的很冷，我先幫你泡好熱茶了喔。"] * 8)
    page = chat(size)
    say(page, "我回來了")
    answered(page)
    fits = "els => els.every((e) => e.scrollWidth <= e.clientWidth + 1 && e.getBoundingClientRect().right <= innerWidth)"
    assert page.locator(".bubble, .bubble p, .spoken span").evaluate_all(fits)
    stage = page.get_by_role("button", name="舞台模式")
    if stage.count() and stage.first.is_visible():
        stage.first.click()
        expect(page.locator(".st-spoken")).to_be_visible()
        assert page.locator(".st-box .composer").evaluate("e => e.getBoundingClientRect().bottom <= innerHeight")
        assert page.locator(".st-name").evaluate("e => e.getBoundingClientRect().top >= 0")
        page.evaluate("""async () => {
            const { talk } = await import('/static/console/talk.js');
            const word = 'Supercalifragilisticexpialidocious'.repeat(4);
            talk.messages.push({ id: 'long', role: 'assistant', text: word, timestamp: Date.now() / 1000, profile_id: 'qianwen', say_lang: 'en', show_lang: 'zh-TW', lines: [{ say: word, show: '很長的字' }] });
        }""")
        expect(page.locator(".st-line")).to_have_text("很長的字")
        assert page.locator(".st-spoken").evaluate("e => e.scrollWidth <= e.clientWidth + 1")
