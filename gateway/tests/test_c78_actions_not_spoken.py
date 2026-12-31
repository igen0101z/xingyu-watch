"""（鼓起腮幫子）, (smiles softly) and *wags her tail* are shown, and not read aloud as if she said them (C-78)."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

import app.main  # noqa: F401  first, or the other imports go in a circle

from app.engines.base import EngineCallbacks, SentenceChunker
from app.engines.reply_pipeline import ReplyPipeline
from app.languages import Speech
from app.voice_service import _clean_for_tts


@pytest.mark.parametrize(
    "written, spoken",
    [
        ("（開心地跳了一下鯨魚尾鰭）主人接下來有什麼想做的事嗎？", "主人接下來有什麼想做的事嗎？"),
        ("主人又熬夜了。（鼓起腮幫子）快去睡！", "主人又熬夜了。快去睡！"),
        ("主人晚安🌙（揮揮手）", "主人晚安"),
        ("好喔～ (歪頭，想了一下) 那就這樣吧。", "好喔～  那就這樣吧。"),
        ("*開心地搖尾巴* 主人回來啦。", "主人回來啦。"),
        ("（嘆氣）（拍拍主人的頭）沒事的。", "沒事的。"),
        ("（にっこり笑って）お帰りなさい、ご主人様。", "お帰りなさい、ご主人様。"),
        ("(smiles softly) Welcome back, Master.", "Welcome back, Master."),
        ("Good night! *waves, then yawns behind her paw* See you tomorrow.", "Good night!  See you tomorrow."),
        ("（笑）", ""),
        ("(sighs...)", ""),
    ],
)
def test_an_action_is_not_spoken(written: str, spoken: str) -> None:
    assert _clean_for_tts(written) == spoken


@pytest.mark.parametrize(
    "written",
    [
        "我們去台北（Taipei）吧。",
        "星語（WatchBot）已經更新了。",
        "Taipei (the capital of Taiwan) is rainy.",
        "（我剛剛不小心睡著了。）主人有叫我嗎？",
        "（一）先洗手。（二）再吃飯。",
        "今天的行程：\n（下午三點）看牙醫\n（週三）開會",
        "（3 分鐘）很快就好。",
        "地點：（中山站）二號出口。",
        "（株）星語の新製品です。",
        "2 * 3 * 4 等於 24。",
        "這個*真的*很好吃。",
        "主人（我沒有寫完",
    ],
)
def test_what_belongs_to_the_sentence_is_spoken(written: str) -> None:
    assert _clean_for_tts(written) == written.replace("\n", " ")


def cut(text: str, step: int, english: bool = False) -> list[str]:
    chunker, parts = SentenceChunker(8, 16, english=english), []
    for i in range(0, len(text), step):
        parts += chunker.feed(text[i : i + step])
    rest = chunker.flush()
    return parts + ([rest] if rest else [])


@pytest.mark.parametrize("step", [1, 3, 200])
@pytest.mark.parametrize(
    "text, english, parts",
    [
        # Cut at a comma, the second half would have been spoken
        ("（開心地跳了一下，尾巴搖呀搖）主人接下來有什麼想做的事嗎？", False, ["（開心地跳了一下，尾巴搖呀搖）主人接下來有什麼想做的事嗎？"]),
        ("*歪著頭想了一下，尾巴搖呀搖* 主人接下來有什麼想做的事嗎？", False, ["*歪著頭想了一下，尾巴搖呀搖* 主人接下來有什麼想做的事嗎？"]),
        ("(tilts her head, thinking about it. Slowly) What would you like to do next? Tell me.", True, ["(tilts her head, thinking about it. Slowly) What would you like to do next?", "Tell me."]),
        # On a line of its own it waits for what is said after it: the watch shows words together with their sound
        ("（鼓起腮幫子）\n主人又熬夜了，快去睡。", False, ["（鼓起腮幫子）\n主人又熬夜了，快去睡。"]),
        # Two letters are too short for a copied voice, however long the action before them is
        ("（開心地跳了一下鯨魚尾鰭）主人，今天辛苦了。", False, ["（開心地跳了一下鯨魚尾鰭）主人，今天辛苦了。"]),
    ],
)
def test_an_action_stays_in_one_piece(text: str, english: bool, parts: list[str], step: int) -> None:
    assert [p.strip() for p in cut(text, step, english)] == parts


@pytest.mark.parametrize("step", [1, 200])
def test_a_bracket_that_never_closes_does_not_hold_up_the_voice(step: int) -> None:
    assert len(cut("今天好累 :( 主人陪我聊聊天好不好？我想聽你說話。", step)) == 2
    assert len(cut("（" + "主人今天過得好不好呢？" * 12, step)) > 2


def test_the_watch_shows_the_action_and_nobody_says_it() -> None:
    sent: list[tuple[str, Any]] = []

    async def note(kind: str, *what: Any) -> None:
        sent.append((kind, what[0] if what else None))

    async def voice(text: str, **_: Any) -> bytes:
        said = _clean_for_tts(text)
        if said:
            sent.append(("said", said))
        return b"\x01\x00" * 240 if said else b""

    def on(kind: str):
        return lambda *what: note(kind, *what)

    async def go() -> Any:
        calls = EngineCallbacks(**{f"on_{k}": on(k) for k in ("status", "user_transcript", "subtitle", "emotion", "audio_start", "audio_chunk", "audio_end", "clear_audio", "error", "audio_cue", "watch_fallback_subtitle")})
        async with ReplyPipeline(callbacks=calls, profile=None, speech=Speech("zh", "zh"), synthesize_sentence=voice, to_display=lambda text, *_: text) as reply:
            for ch in "[happy]（鼓起腮幫子）\n主人又熬夜了，快去睡。\n（揮揮手）":
                await reply.feed(ch)
            return await reply.finish()

    result = asyncio.run(go())
    assert [w for k, w in sent if k == "said"] == ["主人又熬夜了，快去睡。"]
    assert [w.strip() for k, w in sent if k == "audio_cue"] == ["（鼓起腮幫子）\n主人又熬夜了，快去睡。", "（揮揮手）"]
    assert result.full_text == "（鼓起腮幫子）\n主人又熬夜了，快去睡。\n（揮揮手）"  # and it stays in the conversation
