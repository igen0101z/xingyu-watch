"""What was spoken and what was shown are two parts of one message (C-26)."""
from __future__ import annotations

import asyncio
import json
from dataclasses import fields
from pathlib import Path

import pytest

from app.engines.base import normalize_bilingual_history_for_llm, normalize_chinese_history_for_llm
from app.session_store import MAX_HISTORY_ITEMS, ChatMessage, SessionHub
from app.spoken import Reply, for_pages, from_text

LINES = [("おかえりなさい。", "歡迎回來。"), ("了解！", "了解！"), ("今日は寒かったですね。", "今天很冷吧。")]
TEXT = "おかえりなさい。\n（歡迎回來。）\n了解！\n今日は寒かったですね。\n（今天很冷吧。）"
PARTS = {"lines": [{"say": say, "show": show} for say, show in LINES], "say_lang": "ja", "show_lang": "zh-TW"}


def add(hub: SessionHub, role: str, text: str, pid: str = "moon") -> dict:
    return hub.for_pages(asyncio.run(hub.add_message(role, text, profile_id=pid)))


def extra(message: dict) -> dict:
    return {k: v for k, v in message.items() if k not in {f.name for f in fields(ChatMessage)}}


def test_the_text_keeps_the_form_that_the_model_and_older_versions_read(isolate_gateway_data_dir: Path) -> None:
    hub, reply = SessionHub(), Reply.in_two(LINES, "ja", "zh-TW")
    assert reply == TEXT and for_pages(reply) == PARTS
    add(hub, "user", "我回來了")
    shown = add(hub, "assistant", reply)
    assert shown["text"] == TEXT and extra(shown) == PARTS
    written = json.loads((isolate_gateway_data_dir / "history_moon.json").read_text(encoding="utf-8"))
    assert [set(m) for m in written] == [{f.name for f in fields(ChatMessage)}] * 2  # an older version can still read all of it
    said = hub.get_openai_messages("", profile_id="moon")
    assert normalize_bilingual_history_for_llm(said)[-1]["content"] == "おかえりなさい。||歡迎回來。\n了解！\n今日は寒かったですね。||今天很冷吧。"
    assert normalize_chinese_history_for_llm(said)[-1]["content"] == "歡迎回來。\n了解！\n今天很冷吧。"

    again = SessionHub()  # after a restart
    assert [extra(m) for m in again.history_for_pages("moon")] == [{}, PARTS]
    assert extra(again.last_messages(["moon"])["moon"]) == PARTS
    assert all(set(m) == {f.name for f in fields(ChatMessage)} for m in again.get_history("moon"))


def test_it_goes_with_the_conversation(isolate_gateway_data_dir: Path) -> None:
    hub, path = SessionHub(), isolate_gateway_data_dir / "spoken_moon.json"
    for _ in range(MAX_HISTORY_ITEMS + 5):
        hub._histories.setdefault("moon", []).append(ChatMessage(role="assistant", text="…", profile_id="moon"))
    first = add(hub, "assistant", Reply.in_two(LINES, "ja", "zh-TW"))
    for _ in range(3):
        add(hub, "assistant", Reply.in_two(LINES[:1], "ja", "zh-TW"))
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 4
    hub._histories["moon"] = hub._histories["moon"][-3:]
    add(hub, "assistant", Reply.in_two(LINES[:1], "ja", "zh-TW"))
    left = json.loads(path.read_text(encoding="utf-8"))
    assert len(left) == 4 and first["id"] not in left
    asyncio.run(hub.clear_history("moon"))
    assert not path.exists() and hub.history_for_pages("moon") == []
    add(hub, "assistant", Reply.in_two(LINES, "ja", "zh-TW"))
    with hub.forgetting("moon"):
        pass
    assert not path.exists()


@pytest.mark.parametrize("broken", ["{", "[1, 2]", '{"x": 3}'])
def test_a_damaged_file_costs_nothing(isolate_gateway_data_dir: Path, broken: str) -> None:
    add(SessionHub(), "assistant", Reply.in_two(LINES, "ja", "zh-TW"))
    (isolate_gateway_data_dir / "spoken_moon.json").write_text(broken, encoding="utf-8")
    hub = SessionHub()
    assert extra(hub.history_for_pages("moon")[0]) == PARTS  # read from the text
    add(hub, "assistant", Reply.in_two(LINES, "ja", "zh-TW"))
    assert [extra(m) for m in SessionHub().history_for_pages("moon")] == [PARTS, PARTS]


def test_a_conversation_survives_a_field_that_is_not_known_here(isolate_gateway_data_dir: Path) -> None:
    (isolate_gateway_data_dir / "history_moon.json").write_text(
        json.dumps([{"id": "1", "role": "user", "text": "嗨", "from_the_future": 1}, "?", {"id": "2", "role": "assistant", "text": "嗨嗨"}]), encoding="utf-8")
    assert [(m["id"], m["text"], m["profile_id"]) for m in SessionHub().get_history("moon")] == [("1", "嗨", "moon"), ("2", "嗨嗨", "moon")]


@pytest.mark.parametrize(("text", "wanted"), [
    (TEXT, PARTS),
    ("おはようございます！", {"show_lang": "ja"}),
    ("「ただいま！」\n（「我回來了！」）", {"lines": [{"say": "「ただいま！」", "show": "「我回來了！」"}], "say_lang": "ja", "show_lang": "zh-TW"}),
    ("コーヒー好き？(笑)\n(喜歡咖啡嗎？)", {"lines": [{"say": "コーヒー好き？(笑)", "show": "喜歡咖啡嗎？"}], "say_lang": "ja", "show_lang": "zh-TW"}),
    ("好的（笑）", {}),
    ("我把門關上了\n（輕輕地）", {}),
    ("「おはよう」是早安的意思。", {}),
    ("", {}),
])
def test_older_messages_are_read_from_their_text(text: str, wanted: dict) -> None:
    assert for_pages(from_text(text)) == wanted


@pytest.mark.parametrize(("text", "wanted"), [
    ("本当？\n（真的嗎？）\nよかったね！\n（太好了！）", [("本当？", "真的嗎？"), ("よかったね！", "太好了！")]),
    ("オーケー！\n（OK!）", [("オーケー！", "OK!")]),
    ("おはようって言って！\n（說おはよう吧！）", [("おはようって言って！", "說おはよう吧！")]),
    ("明日は午後から雨の予報です。\n（明天下午開始會下雨。）", [("明日は午後から雨の予報です。", "明天下午開始會下雨。")]),
])
def test_older_messages_in_two_languages_that_are_hard_to_tell(text: str, wanted: list) -> None:
    assert [(line["say"], line["show"]) for line in for_pages(from_text(text))["lines"]] == wanted


@pytest.mark.parametrize("text", ["おはようございます！\n（笑）", "こんにちは！\n（笑）你好（點頭）", "ありがとう。\n（ちょっと恥ずかしい）"])
def test_a_remark_in_brackets_is_no_subtitle(text: str) -> None:
    assert "lines" not in for_pages(from_text(text))


CHINESE = ["我買了無印良品の筆記本\n（還順便買了一枝筆）", "早安的日文是おはよう喔！\n（唸起來很可愛吧）", "早安的日文是 おはようございます！"]


@pytest.mark.parametrize("text", CHINESE)
def test_an_answer_in_chinese_is_never_taken_apart(isolate_gateway_data_dir: Path, text: str) -> None:
    assert for_pages(from_text(text)) == {}  # one from before C-26, of which only the text is known
    # ありがとう。（謝謝你）: as if she had been asked how to write it. Nobody has to guess that this was Chinese.
    for answer in (text, "ありがとう。\n（謝謝你）"):
        assert extra(add(SessionHub(), "assistant", Reply(answer, say_lang="zh-TW"))) == {}
        assert extra(SessionHub().history_for_pages("moon")[-1]) == {}


def test_what_was_not_read_aloud_is_not_shown_as_spoken() -> None:
    reply = Reply.in_two([("一つ目。", "第一句。"), ("二つ目。", "第二句。"), ("三つ目。", "第三句。")], "ja", "zh-TW", said=2)
    assert reply.endswith("三つ目。\n（第三句。）")  # the model still reads all of it
    assert [line["say"] for line in for_pages(reply)["lines"]] == ["一つ目。", "二つ目。", ""]
    assert [line["show"] for line in for_pages(reply)["lines"]] == ["第一句。", "第二句。", "第三句。"]


def test_what_the_person_wrote_is_never_taken_apart(isolate_gateway_data_dir: Path) -> None:
    assert extra(add(SessionHub(), "user", TEXT)) == {}


def test_another_pair_of_languages_needs_nothing_new() -> None:
    reply = Reply.in_two([("Welcome back.", "歡迎回來。"), ("Cold today?", "今天很冷吧？")], "en", "zh-TW")
    assert for_pages(reply)["say_lang"] == "en" and [line["say"] for line in for_pages(reply)["lines"]] == ["Welcome back.", "Cold today?"]
    assert for_pages(Reply("Hello", say_lang="en")) == {"show_lang": "en"}
    assert for_pages(Reply.in_two([("好", "好")], "ja", "zh-TW")) == {}  # she was to speak Japanese and answered in Chinese
