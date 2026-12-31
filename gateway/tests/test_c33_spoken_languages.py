"""C-33, second part: characters that speak English, and subtitles in a language of one's own choice."""
from __future__ import annotations

import asyncio
import io
import json
import wave
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import ConfigManager, GatewaySettings, RuntimeConfigUpdate
from app.engines.base import BilingualLineChunker, SentenceChunker, StreamingRepetitionGuard
from app.engines.history import for_model
from app.engines.muse_engine import MuseBridgeEngine
from app.engines.reply_pipeline import _split_complete_sentence_prefix
from app.language_rules import after_a_tool, before_the_rules, fitting, for_muse
from app.languages import Speech, language_of, on_screen, speech_of, spoken_language
from app.main import create_app
from app.model_profiles import ModelProfile
from app.profiles import CharacterProfile, build_effective_system_prompt, default_profiles
from app.spoken import for_pages
from app.voice_providers.base import VoiceServiceConfig
from app.web_search import LOCAL_WEB_SEARCH_HINT
from tests.test_reply_pipeline import _make_recorder, _run_engine_scenario

ENGINES = ["omlx", "openai_compat", "anthropic", "hybrid"]
EN, EN_ZH, ZH_EN, JA_EN = Speech("en", "en"), Speech("en", "zh-TW"), Speech("zh", "en"), Speech("ja", "en")


def _character(language: str) -> CharacterProfile:
    return default_profiles()["qianwen"].model_copy(update={"language_mode": language})


# ---------------- which languages ----------------


@pytest.mark.parametrize(
    ("say", "subtitles", "interface", "expected"),
    [
        ("zh", "ui", "", ("zh-TW", "zh-TW", False)),
        ("zh", "ui", "zh-CN", ("zh-CN", "zh-CN", False)),
        ("zh", "ui", "en", ("en", "zh-TW", True)),
        ("ja", "ui", "", ("zh-TW", "zh-TW", True)),
        ("ja", "ui", "en", ("en", "zh-TW", True)),
        ("en", "ui", "zh-CN", ("zh-CN", "zh-CN", True)),
        ("en", "ui", "en", ("en", "zh-TW", False)),
        ("zh", "original", "en", ("zh-TW", "zh-TW", False)),
        ("zh", "original", "zh-CN", ("zh-CN", "zh-CN", False)),
        ("ja", "original", "en", ("ja", "zh-TW", False)),
        ("en", "zh-TW", "en", ("zh-TW", "zh-TW", True)),
        ("zh", "zh-CN", "en", ("zh-CN", "zh-CN", False)),
        ("zh", "zh-TW", "zh-CN", ("zh-TW", "zh-TW", False)),
    ],
)
def test_what_is_spoken_and_what_is_shown(say: str, subtitles: str, interface: str, expected: tuple[str, str, bool]) -> None:
    speech = speech_of(_character(say), GatewaySettings(subtitle_language=subtitles, ui_language=interface))
    assert (speech.show, speech.script, speech.translated) == expected
    assert speech.say == say


def test_the_language_of_a_line() -> None:
    lines = {"Good morning!": "en", "早安，主人！": "zh", "おはよう": "ja", "你的 iPhone 充好電了": "zh", "Hi, I am 霜月.": "en", "3.5 … 100%": ""}
    assert {line: language_of(line) for line in lines} == lines
    assert [spoken_language(x) for x in ("ja-JP", "EN", "zh-TW", "", None, "fr")] == ["ja", "en", "zh", "zh", "zh", "zh"]


def test_the_old_setting_is_taken_over_and_the_old_console_still_works(isolate_gateway_data_dir: Path) -> None:
    stored = isolate_gateway_data_dir / "runtime_config.json"
    stored.write_text(json.dumps({"ja_subtitle_mode": "ja"}), encoding="utf-8")
    assert ConfigManager().settings.subtitle_language == "original"
    stored.write_text(json.dumps({"ja_subtitle_mode": "zh_tw"}), encoding="utf-8")
    manager = ConfigManager()
    assert (manager.settings.subtitle_language, manager.public_dict()["ja_subtitle_mode"]) == ("ui", "zh_tw")

    manager.update(RuntimeConfigUpdate(ja_subtitle_mode="ja"))
    assert (manager.settings.subtitle_language, manager.public_dict()["ja_subtitle_mode"]) == ("original", "ja")
    manager.update(RuntimeConfigUpdate(subtitle_language="en"))
    assert ConfigManager().settings.subtitle_language == "en"  # the old key in the file has no say any more
    with TestClient(create_app()) as client:
        assert client.post("/api/config", json={"subtitle_language": "zh-CN"}).json()["subtitle_language"] == "zh-CN"
        assert client.post("/api/config", json={"subtitle_language": "fr"}).status_code == 422


# ---------------- what a model is told ----------------


def test_the_rules_for_every_pair_of_languages() -> None:
    def prompt(speech: Speech, **more: Any) -> str:
        return build_effective_system_prompt(_character(speech.say), speech, memory_block="【關於主人的長期記憶】\n- 住在台中", **more)

    english = prompt(EN)
    assert "目前為英語語音模式" in english and "||" not in english
    assert "全程嚴格使用台灣繁體中文" not in english and "例如：[happy] 主人辛苦了" not in english  # would pull her back to Chinese
    assert "溫柔端莊" in english and "住在台中" in english

    for speech, form in ((EN_ZH, "純英語||台灣繁體中文"), (ZH_EN, "台灣繁體中文||英文"), (JA_EN, "純日語||英文")):
        text = prompt(speech)
        assert "【雙語同步字幕格式" in text
        assert text.index("【關於主人的長期記憶】") < text.index("【雙語同步字幕格式") < text.index("【目前即時時間】")
        assert ("目前為英語語音模式" in text, "目前為日本語語音模式" in text) == (speech.say == "en", speech.say == "ja")
        assert form in fitting(LOCAL_WEB_SEARCH_HINT, speech) and "日文||繁中" not in fitting(LOCAL_WEB_SEARCH_HINT, speech)
        assert "||" in after_a_tool("24 度", speech) and form in for_muse(speech)
    assert "全程嚴格使用台灣繁體中文" in prompt(ZH_EN)  # she still speaks it

    # A hint about searching goes in front of the rules for the language: what comes last counts most
    with_hint = before_the_rules(english, "【聯網】")
    assert with_hint.index("【聯網】") < with_hint.index("【重要：目前為英語語音模式")
    live = prompt(EN, for_live_audio=True)
    assert "natural spoken English" in live and "[happy]" not in live


def test_simplified_subtitles_change_nothing_for_the_model() -> None:
    for say in ("zh", "ja", "en"):
        assert build_effective_system_prompt(_character(say), Speech(say, "zh-CN", "zh-CN")) == build_effective_system_prompt(_character(say), Speech(say, "zh-TW"))


SAID = {
    "zh": "主人早安！今天也要加油喔。",
    "ja_zh": "おはようございます！\n（早安，主人！）",
    "en": "Good morning, Master! Let’s do our best today.",
    "en_zh": "Good morning, Master!\n（早安，主人！）",
    "zh_en": "早安，主人！\n（Good morning, Master!）",
    "ja_en": "おはようございます！\n（Good morning!）",
    "ja_kanji_en": "本当？\n（Really?）",
    "zh_short_en": "早安！\n（Good morning!）",
    "en_short": "Good morning, Master!",
}


@pytest.mark.parametrize(
    ("speech", "before", "seen", "reminded"),
    [
        (EN, "en", SAID["en"], ""),
        (EN, "zh", SAID["zh"], "只用自然英語"),
        (EN, "zh_en", "Good morning, Master!", "只用自然英語"),
        (EN_ZH, "en_zh", "Good morning, Master!||早安，主人！", ""),
        (EN_ZH, "zh_en", "Good morning, Master!", "純英語||台灣繁體中文"),
        (ZH_EN, "zh_en", "早安，主人！||Good morning, Master!", ""),
        (ZH_EN, "ja_zh", "早安，主人！", "台灣繁體中文||英文"),
        (JA_EN, "ja_en", "おはようございます！||Good morning!", ""),
        (JA_EN, "ja_zh", "おはようございます！", "純日語||英文"),
        (JA_EN, "ja_kanji_en", "本当？||Really?", ""),  # Japanese in kanji alone
        (JA_EN, "zh_en", "Good morning, Master!", "純日語||英文"),  # but Chinese never stands where Japanese has to
        (JA_EN, "zh_short_en", "Good morning!", "純日語||英文"),
        (Speech("zh"), "en_short", SAID["en_short"], "切換回純台灣繁體中文"),
        (Speech("ja", "ja"), "en_short", SAID["en_short"], "只用自然日語"),
        (Speech("zh"), "en_zh", "早安，主人！", "切換回純台灣繁體中文"),
        (Speech("zh"), "en", SAID["en"], "切換回純台灣繁體中文"),
        (Speech("ja"), "ja_en", "おはようございます！", ""),
        (Speech("ja", "ja"), "zh_en", "早安，主人！", "只用自然日語"),
    ],
)
def test_after_the_language_was_changed(speech: Speech, before: str, seen: str, reminded: str) -> None:
    """Models go on in the form they see, so what was said in another form is cut down, and the newest message says it again."""
    talk = [{"role": "user", "content": "早安"}, {"role": "assistant", "content": SAID[before]}, {"role": "user", "content": "幾點了"}]
    kept = json.dumps(talk)
    _, answer, newest = for_model(talk, speech)
    assert answer["content"] == seen
    assert newest["content"] == "幾點了" if not reminded else reminded in newest["content"]
    assert json.dumps(talk) == kept


@pytest.mark.parametrize("word", ["OK！", "OK!", "Google Calendar"])
def test_a_foreign_word_in_chinese_is_no_change_of_language(word: str) -> None:
    talk = [{"role": "user", "content": "好嗎"}, {"role": "assistant", "content": word}, {"role": "user", "content": "晚安"}]
    assert for_model(talk, Speech("zh")) == talk


# ---------------- from what a model writes to what is heard and seen ----------------


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(
    ("say", "subtitles", "written", "spoken", "cues", "lines"),
    [
        (
            "en", "en",
            ["[happy] ", "Good morning, Master! It is 3.", "5 degrees out", "side, so wear a coat. Dr. Lin called at 9 a.m. today."],
            ["Good morning, Master!", "It is 3.5 degrees outside, so wear a coat.", "Dr. Lin called at 9 a.m. today."],
            None, None,
        ),
        (
            "en", "zh-TW",
            ["[happy] Good morning, Master!||早安，主人！\n", "It is 3.5 degrees outside.||外面", "只有 3.5 度喔。"],
            ["Good morning, Master!", "It is 3.5 degrees outside."],
            ["早安，主人！", "外面只有 3.5 度喔。"], ("en", "zh-TW"),
        ),
        (
            "zh", "en",
            ["[happy] 早安呀，我的主人！||Good morning, my Master!\n", "外面只有 3.5 度喔。||It is only 3.5 degrees outside."],
            ["早安呀，我的主人！", "外面只有 3.5 度喔。"],
            ["Good morning, my Master!", "It is only 3.5 degrees outside."], ("zh-TW", "en"),
        ),
        (
            "ja", "en",
            ["[happy] おはようございます！||Good morning!\n", "今日は寒いですね。||It is cold today."],
            ["おはようございます！", "今日は寒いですね。"],
            ["Good morning!", "It is cold today."], ("ja", "en"),
        ),
    ],
)
def test_every_engine(engine: str, say: str, subtitles: str, written: list[str], spoken: list[str], cues: list[str] | None, lines: Any) -> None:
    text, emotion, events, calls = asyncio.run(_run_engine_scenario(engine, written, language_mode=say, subtitle_language=subtitles))
    assert emotion == "happy"
    assert calls == [(sentence, say) for sentence in spoken]
    assert [cue for kind, cue in events if kind == "audio_cue"] == (cues or spoken)
    final = [words for kind, words in events if kind == "subtitle"][-1]
    assert final == (" ".join(cues or spoken), False, True)
    if lines is None:
        assert text == " ".join(spoken) and for_pages(text) == {"show_lang": "en"}
    else:
        assert for_pages(text) == {"lines": [{"say": a, "show": b} for a, b in zip(spoken, cues)], "say_lang": lines[0], "show_lang": lines[1]}


@pytest.mark.parametrize("engine", ENGINES)
def test_simplified_subtitles(engine: str) -> None:
    """Only the characters change, not the words: the subtitles say what is heard."""
    text, _, events, calls = asyncio.run(_run_engine_scenario(engine, ["[happy] 主人，影片錄好囉！"], subtitle_language="zh-CN"))
    assert text == "主人，影片录好啰！"
    assert for_pages(text) == {"show_lang": "zh-CN"}
    text, _, _, calls = asyncio.run(
        _run_engine_scenario(engine, ["[happy] おはようございます！||早安，影片錄好囉！"], language_mode="ja", subtitle_language="zh-CN")
    )
    assert for_pages(text)["lines"] == [{"say": "おはようございます！", "show": "早安，影片录好啰！"}]
    assert calls == [("おはようございます！", "ja")]


@pytest.mark.parametrize("engine", ENGINES)
def test_an_english_answer_that_was_cut_off(engine: str) -> None:
    cut = {"omlx": "length", "openai_compat": "length", "anthropic": "max_tokens", "hybrid": "incomplete"}[engine]
    _, _, _, calls = asyncio.run(_run_engine_scenario(engine, ["[happy] Good morning, Master! I was thin"], language_mode="en", subtitle_language="en", stop_reason=cut))
    assert calls == [("Good morning, Master!", "en")]
    # a line that was cut off before its translation goes, however complete its first sentence is
    _, _, _, calls = asyncio.run(_run_engine_scenario(engine, ["[happy] Hello there!||你好呀！\nI saw a cat. It was"], language_mode="en", subtitle_language="zh-TW", stop_reason=cut))
    assert calls == [("Hello there!", "en")]
    text, _, _, calls = asyncio.run(_run_engine_scenario(engine, ["[happy] I was thin"], language_mode="en", subtitle_language="zh-TW", stop_reason=cut))
    assert "Could you say that again?" in calls[0][0] and "再說一次" in for_pages(text)["lines"][0]["show"]


@pytest.mark.parametrize(
    ("text", "complete"),
    [
        ("Hello everyone! I met Dr. Smi", "Hello everyone!"),
        ("Good morning! It is 9 a.m. and we", "Good morning!"),
        ("See you at 5 p.m. Bye! And", "See you at 5 p.m. Bye!"),
        ("He said “Stop.” Then we", "He said “Stop.”"),
        ("It is 3.5 deg", ""),
    ],
)
def test_the_part_of_an_english_answer_that_is_complete(text: str, complete: str) -> None:
    assert _split_complete_sentence_prefix(text) == (complete, text[len(complete):].strip())


@pytest.mark.parametrize(
    ("line", "pairs"),
    [
        ("你好呀，主人！||Hello there, Master!", [("Hello there, Master!", "你好呀，主人！")]),  # the wrong way round
        ("Hello there, Master!（你好呀，主人！）", [("Hello there, Master!", "你好呀，主人！")]),
        ("Hello there!||你好呀！ How are you?||你好嗎？", [("Hello there!", "你好呀！"), ("How are you?", "你好嗎？")]),
        ("Hello there!\n你好呀！", [("Hello there!", "你好呀！")]),
        ("Hello there! Dr. Lin called.||你好呀！林醫師打來過。", [("Hello there!", "你好呀！"), ("Dr. Lin called.", "林醫師打來過。")]),
        ("Open oMLX Pro now.||開 oMLX Pro Max", [("Open oMLX Pro now.", "開 oMLX Pro Max")]),  # a translation with many English names
        ("Hi! Open it.||嗨！開 oMLX Pro Max。", [("Hi!", "嗨！"), ("Open it.", "開 oMLX Pro Max。")]),
        ("Hello.||你好。My name is Luna.||我叫小月。", [("Hello.", "你好。"), ("My name is Luna.", "我叫小月。")]),
        # names that stand on both sides say nothing about the language
        ("Open Mac Studio oMLX Pro Max now.||開 Mac Studio oMLX Pro Max。", [("Open Mac Studio oMLX Pro Max now.", "開 Mac Studio oMLX Pro Max。")]),
        ("開 oMLX Pro Max。||Open oMLX Pro now.", [("Open oMLX Pro now.", "開 oMLX Pro Max。")]),
        ('He said "Wait!" yesterday.||他昨天說「等等！」', [('He said "Wait!" yesterday.', "他昨天說「等等！」")]),
        ('"It\'s fine."||「沒關係。」', [("It's fine.", "沒關係。")]),
    ],
)
def test_lines_that_models_write_in_other_ways(line: str, pairs: list[tuple[str, str]]) -> None:
    for size in (1, 5, len(line)):
        chunker = BilingualLineChunker(speech=EN_ZH)
        got = [pair for i in range(0, len(line), size) for pair in chunker.feed(line[i : i + size])]
        assert got + chunker.flush() == pairs


@pytest.mark.parametrize(
    ("speech", "line", "pairs"),
    [
        (JA_EN, "Really?||本当？", [("本当？", "Really?")]),
        (JA_EN, "本当？（Really?）", [("本当？", "Really?")]),
        (JA_EN, "本当？||Really?", [("本当？", "Really?")]),
        (ZH_EN, "你好，小雪！||Hello, 小雪!", [("你好，小雪！", "Hello, 小雪!")]),  # a name that has none in English
    ],
)
def test_the_same_beside_other_languages(speech: Speech, line: str, pairs: list[tuple[str, str]]) -> None:
    chunker = BilingualLineChunker(speech=speech)
    assert chunker.feed(line) + chunker.flush() == pairs


@pytest.mark.parametrize(
    ("line", "pairs"),
    [
        ("彼は「待って！」||他說「等等！」", [("彼は「待って！」", "他說「等等！」")]),
        ("「待って！」||「等等！」", [("待って！", "等等！")]),
        ("「待って！||等等！」", [("待って！", "等等！")]),  # only one half of them
        ("「はい」と「いいえ」||「是」和「不是」", [("「はい」と「いいえ」", "「是」和「不是」")]),
        ("「待って！」と言った。もう行くね。||她說「等等！」我要走了。", [("「待って！」", "她說「等等！」"), ("と言った。もう行くね。", "我要走了。")]),
    ],
)
def test_quotes_inside_a_line_stay(line: str, pairs: list[tuple[str, str]]) -> None:
    chunker = BilingualLineChunker()
    got = chunker.feed(line) + chunker.flush()
    assert "".join(a for a, _ in got) == "".join(a for a, _ in pairs) and "".join(b for _, b in got) == "".join(b for _, b in pairs)
    assert not any(part[0] in "」" or part.count("「") != part.count("」") for pair in got for part in pair)


@pytest.mark.parametrize(
    ("text", "sentences"),
    [
        ("Our group is meeting in No. 5 hall today. See you there!", ["Our group is meeting in No. 5 hall today.", "See you there!"]),
        ("Last summer we climbed Mt. Fuji together. Remember?", ["Last summer we climbed Mt. Fuji together.", "Remember?"]),
        ("Did you ask her about it? No. I forgot to.", ["Did you ask her about it?", "No. I forgot to."]),
        ("Our meeting starts at 9:30 a.m. tomorrow morning. See you there!", ["Our meeting starts at 9:30 a.m. tomorrow morning.", "See you there!"]),
        ("The total cost is $1,000,000 for this new project. Amazing!", ["The total cost is $1,000,000 for this new project.", "Amazing!"]),
        ('He shouted "Stop right there!" and ran down the hall.', ['He shouted "Stop right there!"', "and ran down the hall."]),
        ("She asked, “Really?!” and then she laughed out loud.", ["She asked, “Really?!”", "and then she laughed out loud."]),
        ("Well, that is what I think: it works.", ["Well, that is what I think:", "it works."]),
    ],
)
def test_where_an_english_sentence_is_cut(text: str, sentences: list[str]) -> None:
    for size in (1, 3, len(text)):
        chunker = SentenceChunker(8, 16, english=True)
        got = [s for i in range(0, len(text), size) for s in chunker.feed(text[i : i + size])]
        assert [*got, chunker.flush()] == sentences


def test_english_sentences_do_not_depend_on_how_they_arrive() -> None:
    text = "Mr. Lin left at 9 p.m. today, and it was 3.5 degrees. “Sleep well,” he said... Then he smiled. Good night!"
    results = set()
    for size in (1, 2, 7, len(text)):
        chunker = SentenceChunker(8, 16, english=True)
        got = [s for i in range(0, len(text), size) for s in chunker.feed(text[i : i + size])]
        results.add((*got, chunker.flush() or ""))
    assert len(results) == 1
    assert all(" ".join(r).strip() == text for r in results)
    assert not [s for r in results for s in r if s.endswith(("Mr.", "3.", "p.m."))]


def test_an_english_word_said_a_few_times_is_no_loop() -> None:
    playful = "Really, really, really, really? Ha ha ha ha ha ha! No, no, no, no, no."
    assert not StreamingRepetitionGuard.for_speech(EN).feed(playful)
    assert StreamingRepetitionGuard.for_speech(EN).feed("I am so happy to see you today. " * 8)


# ---------------- the voice ----------------


def _wav(seconds: float = 1.5) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as f:
        f.setnchannels(1), f.setsampwidth(2), f.setframerate(24000)
        f.writeframes(b"\x10\x00" * int(24000 * seconds))
    return out.getvalue()


def test_an_english_voice_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    voice, voices = app.state.voice_service, app.state.voice_mgr

    async def heard(_pcm: bytes, **_: Any) -> str:
        return "The world is a wide place."

    monkeypatch.setattr(voice, "transcribe", heard)
    with TestClient(app) as client:
        vid = client.post("/api/voice-profiles", json={"id": "frost", "name": "霜", "languages": {"zh": {"source": "voice_design", "instruct": "清冷"}}}).json()["voice_profile"]["id"]

        def sent(text: str) -> Any:
            return voice._build_synthesis_context(text, language_override="en", voice_profile=voices.get(vid))

        # without one it is the Chinese voice that speaks English
        before = sent("Good morning, Master!")
        assert (before.speaks, before.language, before.tts_mode, before.instruct) == ("en", "English", "voice_design", "清冷")

        r = client.post(f"/api/voice-profiles/{vid}/ref-audio?lang=en", files={"file": ("a.wav", _wav(), "audio/wav")}).json()
        group = r["voice_profile"]["languages"]["en"]
        assert (r["lang"], group["source"], group["ref_text"]) == ("en", "voice_clone", "The world is a wide place.")
        assert r["voice_profile"]["languages"]["zh"]["source"] == "voice_design"
        after = sent("Good morning, Master!")
        assert (after.tts_mode, after.ref_text, after.ref_audio_filename) == ("voice_clone", "The world is a wide place.", "frost_ref_en.wav")

        # what slips back into Chinese is read in Chinese, with the Chinese voice
        slip = sent("好的，我知道了。")
        assert (slip.speaks, slip.language, slip.tts_mode) == ("zh", "Chinese", "voice_design")

        assert client.get(f"/api/voice-profiles/{vid}/ref-audio?lang=en").content == _wav()
        client.request("DELETE", f"/api/voice-profiles/{vid}/ref-audio?lang=en")
        assert sent("Good morning!").tts_mode == "voice_design"


def test_services_that_know_voices_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    voice, voices = app.state.voice_service, app.state.voice_mgr
    asked: list[tuple[dict[str, str], Any]] = []

    class Service:
        async def post(self, url: str, headers: dict[str, str] | None = None, json: Any = None, **_: Any) -> Any:
            asked.append((headers or {}, json))
            raise RuntimeError("enough")

    monkeypatch.setattr(voice, "_get_http_client", lambda: Service())
    service = VoiceServiceConfig(provider="openai_audio", tts_base_url="http://192.168.1.20:18766/v1", tts_voice="zf_001")
    with TestClient(app) as client:
        slots = {"zh": {"openai_voice": "zf_002", "backup_voice": "zf_003"}, "en": {"openai_voice": "af_heart", "backup_voice": "bf_emma"}}
        client.post("/api/voice-profiles", json={"id": "named", "name": "名稱", "languages": slots})
        for backup in (False, True):
            with pytest.raises(RuntimeError):
                asyncio.run(voice.synthesize_sentence("Good morning!", language_override="en", voice_profile=voices.get("named"), service_config=service, allow_backup=False, for_backup=backup))
    assert [(headers.get("X-Voice-Language"), body["voice"]) for headers, body in asked] == [("en", "af_heart"), ("en", "bf_emma")]


# ---------------- the rest ----------------


def test_the_watch_and_the_pages_can_choose_english() -> None:
    app = create_app()
    with TestClient(app) as client, client.websocket_connect("/ws/watch") as watch:
        while watch.receive_json()["type"] != "welcome":
            pass
        watch.send_json({"type": "set_language", "language": "en"})
        while (told := watch.receive_json()).get("language_mode") != "en":
            assert told["type"] != "error"
        assert app.state.profile_mgr.active_profile.language_mode == "en"
        watch.send_json({"type": "set_language", "language": "fr"})
        pid = app.state.profile_mgr.active_id
        assert client.post(f"/api/profiles/{pid}", json={"language_mode": "fr"}).status_code == 422
        assert client.post(f"/api/profiles/{pid}", json={"language_mode": "en"}).json()["language_mode"] == "en"


def test_meta_muse_in_english() -> None:
    sent: list[str] = []
    spoken: list[tuple[str, str | None]] = []
    settings = GatewaySettings(subtitle_language="ui", ui_language="en")
    character = CharacterProfile(id="muse", name="小雪", engine="muse_bridge", language_mode="en")

    class Muse:
        def status_dict(self) -> dict[str, str]:
            return {}

        async def stream_chat_turn(self, text: str, *, on_delta: Any = None, **_: Any) -> str:
            sent.append(text)
            answer = "Good morning, my dear Master! It is 3.5 degrees outside today." if len(sent) == 1 else "早安呀，我的主人！"
            await on_delta(answer)
            return answer

    class Voice:
        async def synthesize_sentence(self, text: str, *, language_override: str | None = None, **_: Any) -> bytes:
            spoken.append((text, language_override))
            return b"\x01\x00" * 160

    class One:
        active_profile = character

        def resolve_for_character(self, _: Any) -> ModelProfile:
            return ModelProfile(id="muse", name="Meta Muse", llm_provider="muse_bridge")

    engine = MuseBridgeEngine(lambda: settings, Voice(), Muse(), profile_mgr=One(), model_mgr=One())  # type: ignore[arg-type]
    callbacks, _ = _make_recorder()
    answer, _ = asyncio.run(engine.handle_text_turn("早安", [], callbacks))
    assert "英語" in sent[0] and for_pages(answer) == {"show_lang": "en"}
    assert " ".join(text for text, _ in spoken) == str(answer) and {language for _, language in spoken} == {"en"}

    character.language_mode = "zh"
    settings.subtitle_language = "original"
    asyncio.run(engine.handle_text_turn("說中文", [], callbacks))
    assert "切回純繁體中文" in sent[1] and "不需要英語" in sent[1]


def test_memories_are_written_in_the_language_of_the_pages() -> None:
    app = create_app()
    extractor, settings = app.state.memory_extractor, app.state.config_mgr.settings
    asked = {}
    for language in ("", "zh-TW", "zh-CN", "en"):
        settings.ui_language = language
        asked[language] = extractor._build_extraction_prompt("qianwen", "千問", [{"role": "user", "text": "我對蝦過敏"}], [])
    assert asked[""] == asked["zh-TW"] and "精簡台灣繁體中文單句" in asked[""]
    assert "精簡簡體中文單句" in asked["zh-CN"] and "one concise sentence in English" in asked["en"]


def test_simplified_changes_characters_and_no_words() -> None:
    simplified = GatewaySettings(subtitle_language="zh-CN")
    assert on_screen(simplified, "這段影片的品質很好") == "这段影片的品质很好"
    assert on_screen(GatewaySettings(), "这段影片") == "這段影片"


def test_an_english_memory_may_take_more_letters() -> None:
    from app.memory_store import parse_extracted_memories

    english = "The user is allergic to shrimp and crab, so whenever a restaurant or a recipe is suggested it should be free of any kind of shellfish at all."
    kept = parse_extracted_memories(json.dumps([{"content": english}, {"content": "這" * 141}]), "qianwen")
    assert [item["content"] for item in kept] == [english]
