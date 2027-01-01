"""C-36: no language and no place is taken for granted: what a character is called, whose voice speaks, what time it is."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import clock, mcp_ical_server, mcp_manager
from app.languages import Speech
from app.main import create_app
from app.mcp_manager import McpServerConfig, _StdioMcpSession, _try_compact_calendar_json
from app.profiles import CharacterProfile, CharacterProfileUpdate, ProfileManager, annotate_user_message_with_time, build_effective_system_prompt, default_profiles
from app.usage_billing import _today
from app.voice_profiles import VoiceLanguageConfig, VoiceProfile

NOON = datetime(2026, 12, 26, 4, 0, tzinfo=timezone.utc)  # in Taipei; 23:00 the day before in New York


# ---------------- names ----------------


def test_one_name_and_what_she_is_called_in_each_language() -> None:
    with TestClient(create_app()) as client:
        made = client.post("/api/profiles", json={"id": "luna", "name": "Luna", "language_mode": "zh", "called": {"zh": " 露娜 ", "ja": "", "fr": "Lune"}}).json()["profile"]
        assert (made["name"], made["called"]) == ("Luna", {"zh": "露娜"})
        # only what changes is sent, and nothing at all takes one away
        assert client.post("/api/profiles/luna", json={"called": {"ja": "ルナ"}}).json()["called"] == {"zh": "露娜", "ja": "ルナ"}
        assert client.post("/api/profiles/luna", json={"called": {"zh": ""}}).json()["called"] == {"ja": "ルナ"}
        assert client.post("/api/profiles/luna", json={"called": {"fr": "Lune"}}).status_code == 422
        # the original console knows the one in Japanese
        now = client.post("/api/profiles/luna", json={"ja_name_kana": "ルーナ"}).json()
        assert (now["called"], now["ja_name_kana"]) == ({"ja": "ルーナ"}, "ルーナ")
        assert client.post("/api/profiles/luna", json={"called": {"en": "L" * 40}}).json()["called"]["en"] == "L" * 24


def test_a_file_from_before(isolate_gateway_data_dir: Path) -> None:
    path = isolate_gateway_data_dir / "profiles.json"
    ProfileManager()
    old = json.loads(path.read_text(encoding="utf-8"))
    for profile in old["profiles"].values():
        del profile["called"]
    base = old["profiles"]["qianwen"]
    old["profiles"]["qianwen"] = {**base, "ja_name_kana": "センモン"}  # her own reading stays
    old["profiles"]["gemini"] = {**old["profiles"]["gemini"], "name": "小光", "ja_name_kana": "ヒカリ"}  # is somebody else by now
    old["profiles"]["gpt"] = {**base, "id": "gpt", "name": "霜月", "ja_name_kana": ""}
    path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")

    manager = ProfileManager()
    called = {p.id: p.called for p in manager.all()}
    assert called == {"qianwen": {"ja": "センモン", "en": "Qianwen"}, "gemini": {"ja": "ヒカリ"}, "gpt": {"en": "Shimotsuki"}}
    manager.update("gpt", CharacterProfileUpdate(called={"en": ""}))
    assert ProfileManager().get("gpt").called == {}  # taken away once, it does not come back
    stored = json.loads(path.read_text(encoding="utf-8"))["profiles"]
    assert stored["qianwen"]["ja_name_kana"] == "センモン"  # an older version still finds it


def test_what_a_model_is_told_about_the_name() -> None:
    frost = default_profiles()["qianwen"].model_copy(update={"name": "霜月", "ja_persona": "", "called": {"ja": "シモツキ", "en": "Shimotsuki"}})

    def prompt(profile: CharacterProfile, say: str) -> str:
        return build_effective_system_prompt(profile.model_copy(update={"language_mode": say}), Speech(say, say))

    assert "Your name is “Shimotsuki”" in prompt(frost, "en") and "シモツキ" not in prompt(frost, "en")
    assert "「シモツキ」" in prompt(frost, "ja")
    nameless = frost.model_copy(update={"called": {}})
    assert "your own as well" in prompt(nameless, "en")
    assert prompt(frost, "zh") == prompt(nameless, "zh")  # nothing is said when there is nothing to say
    luna = frost.model_copy(update={"name": "Luna", "called": {"zh": "露娜"}})
    assert "你的名字是「露娜」" in prompt(luna, "zh") and "露娜" not in prompt(luna, "en")


def test_the_name_is_read_the_way_it_is_said() -> None:
    app = create_app()
    voice = app.state.voice_service

    def read(text: str, language: str, name: str, called: dict[str, str]) -> str:
        profile = app.state.profile_mgr.active_profile.model_copy(update={"name": name, "called": called})
        return voice._build_synthesis_context(text, profile=profile, language_override=language).tts_text

    assert read("I am 霜月, your companion.", "en", "霜月", {"en": "Shimotsuki"}) == "I am Shimotsuki, your companion."
    assert read("Luna likes Lunar Park.", "en", "Luna", {"en": "Loona"}) == "Loona likes Lunar Park."
    assert read("我是Luna喔！", "zh", "Luna", {"zh": "露娜"}) == "我是露娜喔！"
    assert read("霜月です。", "ja", "霜月", {"ja": "シモツキ"}) == "シモツキです。"
    assert read("千問です。", "ja", "千問", {"ja": "センモン"}) == "センモンです。"  # chosen by the user, before ours
    assert read("霜月在這裡。", "zh", "霜月", {"en": "Shimotsuki"}) == "霜月在这里。"


# ---------------- a new Gateway in another language ----------------


@pytest.mark.parametrize(
    ("language", "names", "speaks", "voice"),
    [("en", ["Qianwen", "Hajimi"], "en", "Qianwen’s voice"), ("zh-CN", ["千问", "哈基米"], "zh", "千问声线"), ("zh-TW", ["千問", "哈基米"], "zh", "千問聲線")],
)
@pytest.mark.new_installation
def test_the_first_console_decides_how_everybody_begins(language: str, names: list[str], speaks: str, voice: str) -> None:
    app = create_app()
    with TestClient(app) as client:
        client.post("/api/config", json={"ui_language": language, "timezone": "Europe/Berlin"})
        for t in client.get("/api/templates").json()["templates"][:2]:
            client.post("/api/profiles", json={"template": t["id"], "name": t["name"], "model_profile_id": "qwen"})
        listed = client.get("/api/profiles").json()
        assert [p["name"] for p in listed["profiles"]] == names
        assert {p["language_mode"] for p in listed["profiles"]} == {speaks}
        assert next(v["name"] for v in listed["voice_profiles"] if v["id"] == listed["profiles"][0]["voice_profile_id"]) == voice
        assert client.post("/api/profiles", json={"id": "new", "name": "New"}).json()["profile"]["language_mode"] == speaks
        if language == "en":
            assert listed["profiles"][0]["called"]["zh"] == "千問"
        # Later it is only the language of the pages
        client.post("/api/config", json={"ui_language": "zh-TW" if language == "en" else "en"})
        assert [p["name"] for p in client.get("/api/profiles").json()["profiles"][:2]] == names


def test_nobody_is_renamed_who_has_been_talked_to() -> None:
    app = create_app()
    asyncio.run(app.state.hub.add_message("user", "哈囉", profile_id="qianwen"))
    with TestClient(app) as client:
        client.post("/api/config", json={"ui_language": "en"})
        assert client.get("/api/profiles").json()["profiles"][0]["name"] == "千問"


# ---------------- voices ----------------


def test_the_voice_there_is_speaks_the_languages_without_one() -> None:
    voices = create_app().state.voice_mgr
    design = lambda text: VoiceLanguageConfig(source="voice_design", instruct=text)
    used = lambda language, **groups: voices.resolve_for_language(VoiceProfile(id="v", name="v", languages=groups), language, global_default_instruct="general")

    english_only = {"zh": VoiceLanguageConfig(source=""), "ja": VoiceLanguageConfig(source=""), "en": design("calm")}
    assert [(r.used_lang, r.instruct) for r in (used(lang, **english_only) for lang in ("zh", "ja", "en"))] == [("en", "calm")] * 3
    # a new voice begins with an empty description in Chinese, which is no voice either
    assert used("ja", zh=design(""), en=design("calm")).used_lang == "en"
    # Chinese still comes first, and without any there is the general description
    assert used("ja", zh=design("清冷"), en=design("calm")).used_lang == "zh"
    assert used("en", zh=design("")).instruct == "general"


def test_so_does_the_voice_of_a_standard_service() -> None:
    app = create_app()

    def used(**groups: tuple[str, str]) -> list[str]:
        voice = VoiceProfile(id="v", name="v", languages={lang: VoiceLanguageConfig(source=source, instruct="calm", openai_voice=name) for lang, (source, name) in groups.items()})
        return [app.state.voice_mgr.resolve_for_language(voice, lang).openai_voice for lang in ("zh", "ja", "en")]

    own, none = "voice_design", ""
    assert used(zh=(none, ""), ja=(none, ""), en=(own, "nova")) == ["nova"] * 3
    assert used(zh=(own, "alloy"), ja=(none, ""), en=(own, "nova")) == ["alloy", "alloy", "nova"]
    # Chinese has a voice of its own here, and the name was left to the service
    assert used(zh=(own, ""), ja=(own, "shimmer"), en=(none, "")) == ["", "shimmer", ""]
    # the warning before changing the service says the same
    with TestClient(app) as client:
        voice = client.get("/api/profiles").json()["profiles"][0]["voice_profile_id"]
        client.post(f"/api/voice-profiles/{voice}", json={"languages": {"zh": {"source": "", "openai_voice": ""}, "ja": {"source": "", "openai_voice": ""}, "en": {"source": "voice_design", "instruct": "calm", "openai_voice": "nova"}}})
        affected = client.get("/api/voice-service/switch-impact", params={"target_provider": "openai_audio"}).json()["affected_characters"]
        assert "qianwen" not in {character["profile_id"] for character in affected}


def test_chinese_can_be_left_out() -> None:
    with TestClient(create_app()) as client:
        client.post("/api/voice-profiles", json={"id": "v", "name": "v", "languages": {"zh": {"source": ""}, "en": {"source": "voice_design", "instruct": "calm"}}})
        voice = next(v for v in client.get("/api/voice-profiles").json()["voice_profiles"] if v["id"] == "v")
        assert (voice["languages"]["zh"]["source"], voice["tts_mode"]) == ("", "voice_design")
    stored = create_app().state.voice_mgr.get("v")
    assert stored.languages["zh"].source == ""


# ---------------- the time ----------------


def test_the_time_where_the_user_is() -> None:
    profile = default_profiles()["qianwen"]
    in_taipei = build_effective_system_prompt(profile, now=NOON)
    assert "2026年12月26日（週六）12:00 中午（台北時間 UTC+8）" in in_taipei
    clock.use("America/New_York")
    assert "2026年12月25日（週五）23:00 深夜（New York 時間 UTC-5）" in build_effective_system_prompt(profile, now=NOON)
    assert "（現在時間：12/25 週五 23:00）" in annotate_user_message_with_time("嗨", now=NOON)
    assert clock.day(NOON.timestamp()) == "2026-12-25"
    assert _today() == clock.day()
    clock.use("Asia/Kolkata")
    assert clock.place(NOON) == "Kolkata 時間 UTC+5:30"
    clock.use("Mars/Olympus")
    assert clock.zone_name() == "Asia/Taipei"


def test_the_setting(isolate_gateway_data_dir: Path) -> None:
    with TestClient(create_app()) as client:
        assert client.get("/api/config").json()["timezone"] == ""
        wrong = client.post("/api/config", json={"timezone": "Mars/Olympus"})
        assert (wrong.status_code, wrong.json()["detail"]) == (400, "不支援的時區：Mars/Olympus")
        assert client.post("/api/config", json={"timezone": "America/New_York"}).json()["timezone"] == "America/New_York"
        assert clock.zone_name() == "America/New_York"
    clock.use("")
    create_app()
    assert clock.zone_name() == "America/New_York"  # after a restart too


def test_calendars_are_in_the_time_of_the_user(monkeypatch: pytest.MonkeyPatch) -> None:
    google = json.dumps({"events": [{"summary": "Dinner", "start": {"dateTime": "2026-12-26T00:30:00Z"}, "end": {"dateTime": "2026-12-26T02:00:00Z"}}]})
    assert "2026-12-26（今天・本週六）08:30–10:00｜Dinner" in _try_compact_calendar_json(google, now=NOON)
    clock.use("America/New_York")
    assert "2026-12-25（今天・本週五）19:30–21:00｜Dinner" in _try_compact_calendar_json(google, now=NOON)

    feed = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:1\r\nSUMMARY:Dinner\r\nDTSTART:20261226T003000Z\r\nDTEND:20261226T020000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    monkeypatch.setattr(mcp_ical_server, "_load_all_events", lambda: mcp_ical_server.parse_ics_events(feed))
    listed = mcp_ical_server._handle_list_events({"start_date": "2026-12-25", "end_date": "2026-12-25"})
    assert "New York 時間 UTC-5" in listed and "2026-12-25（週五）19:30–21:00｜Dinner" in listed
    # summer time begins at two o'clock that night
    march = feed.replace("20261226T00", "20260308T18").replace("20261226T02", "20260308T19")
    monkeypatch.setattr(mcp_ical_server, "_load_all_events", lambda: mcp_ical_server.parse_ics_events(march))
    listed = mcp_ical_server._handle_list_events({"start_date": "2026-03-08", "end_date": "2026-03-08"})
    assert "New York 時間 UTC-4" in listed and "14:30–15:00｜Dinner" in listed


IN_THE_MIDDLE = datetime(2026, 12, 31, 4, 0, tzinfo=timezone.utc)
TAIPEI, NEW_YORK = "Asia/Taipei", "America/New_York"


def listed_by_google(start: dict[str, str], end: dict[str, str] | None) -> str:
    event = {"summary": "旅行", "start": start, **({"end": end} if end else {})}
    return _try_compact_calendar_json(json.dumps({"events": [event]}), now=IN_THE_MIDDLE).splitlines()[-1]


def listed_by_ours(monkeypatch: pytest.MonkeyPatch, start: str, end: str | None, *more: str, day: str = "2026-12-31", until: str = "") -> list[str]:
    lines = ["BEGIN:VEVENT", "SUMMARY:旅行", f"DTSTART{start}", *([f"DTEND{end}"] if end else []), *more, "END:VEVENT"]
    monkeypatch.setattr(mcp_ical_server, "_load_all_events", lambda: mcp_ical_server.parse_ics_events("\r\n".join(lines)))
    listed = mcp_ical_server._handle_list_events({"start_date": day, "end_date": until or day}).splitlines()
    return listed[1:]


@pytest.mark.parametrize(
    "zone, start, end, expected",
    [
        (TAIPEI, {"date": "2026-12-29"}, {"date": "2027-01-03"}, "2026-12-29（本週二）～2027-01-02（後天・本週六）全天"),  # the end is the day after
        (TAIPEI, {"date": "2026-12-31"}, {"date": "2027-01-02"}, "2026-12-31（今天・本週四）～2027-01-01（明天・本週五）全天"),
        (TAIPEI, {"dateTime": "2026-12-29T09:00:00+08:00"}, {"dateTime": "2027-01-02T18:00:00+08:00"}, "2026-12-29（本週二）09:00～2027-01-02（後天・本週六）18:00"),
        (TAIPEI, {"dateTime": "2026-12-29T09:00:00+08:00"}, {"dateTime": "2026-12-31T00:00:00+08:00"}, "2026-12-29（本週二）09:00～2026-12-31（今天・本週四）00:00"),
        (NEW_YORK, {"dateTime": "2026-12-29T01:00:00Z"}, {"dateTime": "2027-01-02T03:00:00Z"}, "2026-12-28（本週一）20:00～2027-01-01（後天・本週五）22:00"),
        (NEW_YORK, {"date": "2026-12-29"}, {"date": "2027-01-03"}, "2026-12-29（昨天・本週二）～2027-01-02（本週六）全天"),
        # one day, as before
        (TAIPEI, {"date": "2026-12-31"}, {"date": "2027-01-01"}, "2026-12-31（今天・本週四）全天"),
        (TAIPEI, {"date": "2026-12-31"}, {"date": "2026-12-31"}, "2026-12-31（今天・本週四）全天"),
        (TAIPEI, {"date": "2026-12-31"}, {"date": "2026-12-30"}, "2026-12-31（今天・本週四）全天"),
        (TAIPEI, {"date": "2026-12-31"}, None, "2026-12-31（今天・本週四）全天"),
        (TAIPEI, {"date": "2026-12-31"}, {"date": "0001-01-01"}, "2026-12-31（今天・本週四）全天"),  # how some programs write that there is none
        (TAIPEI, {"dateTime": "2026-12-31T09:00:00+08:00"}, {"dateTime": "2026-12-31T18:00:00+08:00"}, "2026-12-31（今天・本週四）09:00–18:00"),
        (TAIPEI, {"dateTime": "2026-12-31T09:00:00+08:00"}, None, "2026-12-31（今天・本週四）09:00"),
        (TAIPEI, {"dateTime": "2026-12-31T20:00:00+08:00"}, {"dateTime": "2027-01-01T00:00:00+08:00"}, "2026-12-31 20:00（今天・本週四）～01/01 00:00"),
        (TAIPEI, {"dateTime": "2026-12-31T09:00:00+08:00"}, {"dateTime": "2026-12-31T08:00:00+08:00"}, "2026-12-31（今天・本週四）09:00–08:00"),
        (TAIPEI, {"dateTime": "2026-12-31T09:00:00+08:00"}, {"dateTime": "2026-12-30T08:00:00+08:00"}, "2026-12-31 09:00（今天・本週四）～12/30 08:00"),
    ],
)
def test_the_last_day_of_something_in_google_calendar(zone: str, start: dict[str, str], end: dict[str, str] | None, expected: str) -> None:
    clock.use(zone)
    assert listed_by_google(start, end) == f"- {expected}｜旅行"


@pytest.mark.parametrize(
    "zone, start, end, expected",
    [
        (TAIPEI, ";VALUE=DATE:20261229", ";VALUE=DATE:20270103", "2026-12-29（週二）～2027-01-02（週六）全天"),  # the end is the day after
        (TAIPEI, ";TZID=Asia/Taipei:20261229T090000", ";TZID=Asia/Taipei:20270102T180000", "2026-12-29（週二）09:00～2027-01-02（週六）18:00"),
        (TAIPEI, ":20261229T010000Z", ";TZID=Asia/Tokyo:20270102T190000", "2026-12-29（週二）09:00～2027-01-02（週六）18:00"),
        (TAIPEI, ";TZID=Asia/Taipei:20261230T220000", ";TZID=Asia/Taipei:20261231T020000", "2026-12-30（週三）22:00～2026-12-31（週四）02:00"),
        (NEW_YORK, ":20261229T010000Z", ":20270102T030000Z", "2026-12-28（週一）20:00～2027-01-01（週五）22:00"),
        (NEW_YORK, ";VALUE=DATE:20261229", ";VALUE=DATE:20270103", "2026-12-29（週二）～2027-01-02（週六）全天"),
        # one day, as before
        (TAIPEI, ";VALUE=DATE:20261231", ";VALUE=DATE:20270101", "2026-12-31（週四）全天"),
        (TAIPEI, ";VALUE=DATE:20261231", None, "2026-12-31（週四）全天"),
        (TAIPEI, ";TZID=Asia/Taipei:20261231T090000", ";TZID=Asia/Taipei:20261231T180000", "2026-12-31（週四）09:00–18:00"),
        (TAIPEI, ";TZID=Asia/Taipei:20261231T090000", None, "2026-12-31（週四）09:00–10:00"),
        (TAIPEI, ";TZID=Asia/Taipei:20261231T200000", ";TZID=Asia/Taipei:20270101T000000", "2026-12-31（週四）20:00–00:00"),
        (TAIPEI, ";TZID=Asia/Taipei:20261231T090000", ";TZID=Asia/Taipei:20261231T080000", "2026-12-31（週四）09:00–08:00"),
    ],
)
def test_the_last_day_of_something_in_our_own_calendar(monkeypatch: pytest.MonkeyPatch, zone: str, start: str, end: str | None, expected: str) -> None:
    clock.use(zone)
    assert listed_by_ours(monkeypatch, start, end) == [f"- {expected}｜旅行"]


def test_what_goes_on_is_found_on_each_of_its_days(monkeypatch: pytest.MonkeyPatch) -> None:
    trip = (";VALUE=DATE:20261229", ";VALUE=DATE:20270103")
    found = ["- 2026-12-29（週二）～2027-01-02（週六）全天｜旅行"]
    for day, expected in (("2026-12-28", []), ("2026-12-29", found), ("2026-12-31", found), ("2027-01-02", found), ("2027-01-03", [])):
        assert listed_by_ours(monkeypatch, *trip, day=day) == expected
        # every year, and this is the second time
        again = (trip[0].replace("2026", "2025"), trip[1].replace("2027", "2026"))
        assert listed_by_ours(monkeypatch, *again, "RRULE:FREQ=YEARLY", day=day) == expected


def test_our_calendar_server_starts_again_in_another_zone() -> None:
    async def run() -> list[Any]:
        session = _StdioMcpSession(McpServerConfig(id="cal", name="cal", transport="stdio", command="python", args=["-m", "app.mcp_ical_server"]))
        try:
            await session._ensure_started()
            first = session._proc.pid
            await session._ensure_started()
            same = session._proc.pid
            clock.use("Europe/Berlin")
            await session._ensure_started()
            return [first == same, first == session._proc.pid]
        finally:
            await session.close()

    assert mcp_manager.clock is clock
    assert asyncio.run(run()) == [True, False]


def test_our_calendar_server_talks_in_utf8_on_any_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    """C-67. Python on Windows in Chinese writes cp950 to a pipe, and the Gateway waited for an answer it could read until it gave up."""
    monkeypatch.setenv("PYTHONIOENCODING", "cp950")

    async def run() -> tuple[list[dict[str, Any]], str]:
        session = _StdioMcpSession(McpServerConfig(id="cal", name="cal", transport="stdio", command="python", args=["-m", "app.mcp_ical_server"]))
        try:
            await session._ensure_started()
            tools = await session._rpc_unlocked("tools/list", {}, timeout=5)
            answer = await session._rpc_unlocked("tools/call", {"name": "看牙醫", "arguments": {}}, timeout=5)
            return tools["tools"], answer["content"][0]["text"]
        finally:
            await session.close()

    tools, answer = asyncio.run(run())
    assert "行程" in tools[0]["description"] and "看牙醫" in answer
