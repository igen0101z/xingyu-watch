"""Tests for E-19: sequential batched memory extraction in long conversations."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from fastapi.testclient import TestClient

from app.config import GatewaySettings
from app.main import create_app
from app.memory_store import MemoryExtractor, MemoryStore
from app.model_profiles import LLMHTTPError
from app.voice_service import format_service_error


def _make_history(pairs: list[tuple[str, str]], *, start_id: int = 1) -> list[dict]:
    msgs: list[dict] = []
    idx = start_id
    for user_text, bot_text in pairs:
        msgs.append({"id": f"m{idx}", "role": "user", "text": user_text})
        idx += 1
        msgs.append({"id": f"m{idx}", "role": "assistant", "text": bot_text})
        idx += 1
    return msgs


def _build_extractor(
    tmp_path: Path,
    history_ref: list[dict],
    call_fn,
    *,
    notifications: list | None = None,
) -> tuple[MemoryStore, MemoryExtractor]:
    store = MemoryStore(db_path=tmp_path / "memory.db")
    settings = GatewaySettings(memory_enabled=True, memory_auto_extract=True, dual_track_opencc=False)
    prof = SimpleNamespace(id="testbot", name="測試角色", engine="omlx")

    def _on_added(items, stats):
        if notifications is not None:
            notifications.append((list(items), dict(stats)))

    extractor = MemoryExtractor(
        store=store,
        get_settings=lambda: settings,
        get_profile=lambda pid: prof,
        get_history=lambda pid: list(history_ref),
        on_memories_added=_on_added,
    )
    extractor._call_omlx_json = call_fn  # type: ignore[method-assign]
    return store, extractor


def test_e19_long_conversation_16_msgs_processes_all_batches_with_context(tmp_path: Path) -> None:
    """16 unseen messages are split into two 8-message batches; every user line is seen and batch 2 gets 2-msg context."""
    pairs = [
        ("我對花生過敏，吃到會很不舒服", "好的，我記住了！"),
        ("我平常住在新竹，每天搭高鐵上班", "辛苦了！"),
        ("週末想去爬象山看夜景", "聽起來很棒"),
        ("對了，你還記得剛剛聊的嗎？", "你對什麼過敏？"),
        ("花生", "了解，一定會幫你避開花生！"),
        ("我最喜歡喝無糖四季春", "清爽又解渴"),
        ("下個月要去東京旅遊五天", "好期待喔"),
        ("我養了一隻叫做麻糬的橘貓", "好可愛的名字！"),
    ]
    history = _make_history(pairs)
    seen_prompts: list[str] = []

    async def _fake_llm(prompt: str, mp=None) -> str:
        seen_prompts.append(prompt)
        if len(seen_prompts) == 1:
            return json.dumps(
                [{"scope": "shared", "kind": "core", "content": "主人對花生過敏且住在新竹", "importance": 5}],
                ensure_ascii=False,
            )
        return json.dumps(
            [{"scope": "shared", "kind": "note", "content": "主人養了一隻叫麻糬的橘貓", "importance": 4}],
            ensure_ascii=False,
        )

    store, extractor = _build_extractor(tmp_path, history, _fake_llm)
    res = asyncio.run(extractor.extract_recent("testbot", force=False))

    assert res["ok"] is True
    assert len(seen_prompts) == 2
    assert len(res["added"]) == 2
    assert store.count_visible("testbot") == 2

    # Every single user utterance must appear in the prompts sent to the model
    combined = "\n".join(seen_prompts)
    for user_text, _ in pairs:
        assert user_text in combined

    # Batch 1 has no prior context block; Batch 2 includes the preceding 2 messages labeled 前文，只供理解
    assert "前文，只供理解" not in seen_prompts[0]
    assert "前文，只供理解" in seen_prompts[1]
    ctx_part, latest_part = seen_prompts[1].split("【最新對話", 1)
    assert "你對什麼過敏？" in ctx_part
    assert "主人：花生" in latest_part
    # Batch 2 also sees the memory saved in Batch 1 inside 現有記憶
    assert "主人對花生過敏且住在新竹" in seen_prompts[1]


def test_e19_batch2_failure_resumes_from_batch2_without_redoing_batch1(tmp_path: Path) -> None:
    """When batch 2 fails, batch 1 stays saved and watermarked; the next run starts directly at batch 2."""
    pairs = [(f"第{i}輪的重要事實內容測試", f"第{i}輪收到") for i in range(1, 9)]
    history = _make_history(pairs)
    seen_prompts: list[str] = []
    fail_second = True

    async def _flaky_llm(prompt: str, mp=None) -> str:
        nonlocal fail_second
        seen_prompts.append(prompt)
        if len(seen_prompts) == 2 and fail_second:
            fail_second = False
            raise RuntimeError("oMLX offline")
        if "第1輪" in prompt:
            return json.dumps(
                [{"scope": "shared", "kind": "note", "content": "記下第一輪的重要事實", "importance": 3}],
                ensure_ascii=False,
            )
        return json.dumps(
            [{"scope": "shared", "kind": "note", "content": "記下第八輪的重要事實", "importance": 3}],
            ensure_ascii=False,
        )

    notices: list = []
    store, extractor = _build_extractor(tmp_path, history, _flaky_llm, notifications=notices)

    res1 = asyncio.run(extractor.extract_recent("testbot", force=False))
    assert res1["ok"] is False
    assert len(res1["added"]) == 1
    assert len(seen_prompts) == 2
    assert len(notices) == 1
    assert extractor._last_extracted_msg_id["testbot"] == "m8"

    # Retry: must resume from batch 2 (m9..m16), NOT redo batch 1 (m1..m8)
    res2 = asyncio.run(extractor.extract_recent("testbot", force=False))
    assert res2["ok"] is True
    assert len(seen_prompts) == 3
    assert len(res2["added"]) == 1
    assert store.count_visible("testbot") == 2
    assert "第1輪的重要事實內容測試" not in seen_prompts[2]
    assert "第5輪的重要事實內容測試" in seen_prompts[2]
    assert "第8輪的重要事實內容測試" in seen_prompts[2]
    assert "前文，只供理解" in seen_prompts[2]
    assert extractor._last_extracted_msg_id["testbot"] == "m16"


def test_e19_interrupted_mid_extraction_by_new_chat_resumes_from_remaining_batches(tmp_path: Path) -> None:
    """If the user starts chatting again while batch 1 is running, stop after batch 1 and resume later."""
    pairs = [(f"話題{i}：我喜歡研究咖啡豆", f"原來你喜歡話題{i}") for i in range(1, 9)]
    history = _make_history(pairs)
    seen_prompts: list[str] = []

    store, extractor = _build_extractor(tmp_path, history, None)

    async def _llm_with_mid_chat(prompt: str, mp=None) -> str:
        seen_prompts.append(prompt)
        if len(seen_prompts) == 1:
            # Simulate user starting a new turn while batch 1 is still awaiting the LLM
            history.append({"id": "m17", "role": "user", "text": "對了，我下週要去台南玩"})
            history.append({"id": "m18", "role": "assistant", "text": "台南美食很多喔！"})
            extractor.schedule("testbot")
            # Cancel scheduled background timer immediately so test drives the second run deterministically
            extractor.cancel_all()
        return "[]"

    extractor._call_omlx_json = _llm_with_mid_chat  # type: ignore[method-assign]

    res1 = asyncio.run(extractor.extract_recent("testbot", force=False))
    assert res1["ok"] is True
    assert res1.get("interrupted") is True
    assert len(seen_prompts) == 1
    assert extractor._last_extracted_msg_id["testbot"] == "m8"

    # Next extraction resumes at batch 2 (m9..m16) and batch 3 (m17..m18) without redoing m1..m8
    res2 = asyncio.run(extractor.extract_recent("testbot", force=False))
    assert res2["ok"] is True
    assert len(seen_prompts) == 3  # +2 batches: m9..m16 and m17..m18
    assert "話題1：" not in seen_prompts[1]
    assert "話題5：" in seen_prompts[1]
    assert "我下週要去台南玩" in seen_prompts[2]
    assert extractor._last_extracted_msg_id["testbot"] == "m18"


def test_e19_normal_single_turn_calls_llm_once_and_manual_force_handles_both_cases(tmp_path: Path) -> None:
    """Single Q&A calls the model once; force=True batches unseen msgs and falls back to last 8 when none unseen."""
    history = _make_history([("我平常都喝美式咖啡", "美式很提神呢")])
    seen_prompts: list[str] = []

    async def _fake_llm(prompt: str, mp=None) -> str:
        seen_prompts.append(prompt)
        return "[]"

    _, extractor = _build_extractor(tmp_path, history, _fake_llm)

    # Normal single turn -> exactly 1 LLM call
    res = asyncio.run(extractor.extract_recent("testbot", force=False))
    assert res["ok"] is True
    assert len(seen_prompts) == 1
    assert "我平常都喝美式咖啡" in seen_prompts[0]

    # No new messages: background skips, manual force=True reviews last 8 messages (1 call)
    res_idle = asyncio.run(extractor.extract_recent("testbot", force=False))
    assert res_idle["reason"] == "無新對話"
    assert len(seen_prompts) == 1

    res_force = asyncio.run(extractor.extract_recent("testbot", force=True))
    assert res_force["ok"] is True
    assert len(seen_prompts) == 2
    assert "我平常都喝美式咖啡" in seen_prompts[1]

    # Add 16 unseen messages and run manual force=True -> processes all 16 in 2 batches
    history.extend(_make_history([(f"手動測試第{i}句內容", f"收到第{i}句") for i in range(1, 9)], start_id=3))
    res_force_many = asyncio.run(extractor.extract_recent("testbot", force=True))
    assert res_force_many["ok"] is True
    assert len(seen_prompts) == 4
    combined_manual = seen_prompts[2] + "\n" + seen_prompts[3]
    for i in range(1, 9):
        assert f"手動測試第{i}句內容" in combined_manual


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://model.test/v1/chat/completions")
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=httpx.Response(status, request=request))


def test_e19_after_a_restart_reading_goes_on_where_it_stopped(tmp_path: Path) -> None:
    """The place is kept in memory.db: an old conversation is not read (and paid for) again after every restart."""
    history = _make_history([(f"重開前的第{i}句話", f"收到{i}") for i in range(1, 21)])
    seen_prompts: list[str] = []

    async def _fake_llm(prompt: str, mp=None) -> str:
        seen_prompts.append(prompt)
        return "[]"

    _, extractor = _build_extractor(tmp_path, history, _fake_llm)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    assert len(seen_prompts) == 5  # 40 messages

    _, extractor = _build_extractor(tmp_path, history, _fake_llm)  # restart: same file, nothing in memory
    assert asyncio.run(extractor.extract_recent("testbot"))["reason"] == "無新對話"
    history.extend(_make_history([("重開後才說的話", "收到")], start_id=41))
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    assert len(seen_prompts) == 6
    latest = seen_prompts[5].split("【最新對話", 1)[1]
    assert "重開後才說的話" in latest and "重開前" not in latest


def test_e19_without_a_record_only_this_run_is_read(tmp_path: Path) -> None:
    """Right after the update there is no record yet: old messages stay as they are, everything said since is read."""
    long_ago, now = time.time() - 86400, time.time() + 60
    history = [{**m, "timestamp": long_ago} for m in _make_history([(f"昨天的第{i}句", "好") for i in range(1, 51)])]
    history += [{**m, "timestamp": now} for m in _make_history([("今天的第1句話", "好")], start_id=101)]
    seen_prompts: list[str] = []

    async def _fake_llm(prompt: str, mp=None) -> str:
        seen_prompts.append(prompt)
        return "[]"

    _, extractor = _build_extractor(tmp_path / "a", history, _fake_llm)
    asyncio.run(extractor.extract_recent("testbot"))
    assert len(seen_prompts) == 1  # the last 8, as before
    assert "昨天的第48句" in seen_prompts[0] and "昨天的第46句" not in seen_prompts[0]

    seen_prompts.clear()
    history += [{**m, "timestamp": now} for m in _make_history([(f"今天的第{i}句話", "好") for i in range(2, 11)], start_id=103)]
    _, extractor = _build_extractor(tmp_path / "b", history, _fake_llm)
    asyncio.run(extractor.extract_recent("testbot"))
    assert len(seen_prompts) == 3  # 20 messages in one go: nothing said today is missed
    assert "今天的第1句話" in seen_prompts[0]
    assert "昨天" not in "".join(p.split("【最新對話", 1)[1] for p in seen_prompts)


def test_e19_a_text_the_model_refuses_does_not_block_what_comes_after(tmp_path: Path) -> None:
    """Content rules answer HTTP 400 for the same text every time; everything said later must still be read."""
    history = _make_history([(f"第{i}句" + ("（被拒絕的話）" if i == 2 else ""), "好") for i in range(1, 9)])
    seen_prompts: list[str] = []

    async def _picky_llm(prompt: str, mp=None) -> str:
        seen_prompts.append(prompt)
        if "被拒絕的話" in prompt:
            raise _status_error(400)
        return "[]"

    _, extractor = _build_extractor(tmp_path, history, _picky_llm)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    assert len(seen_prompts) == 2
    assert "前文，只供理解" not in seen_prompts[1]  # not even as context: it would be refused again
    assert asyncio.run(extractor.extract_recent("testbot"))["reason"] == "無新對話"


@pytest.mark.parametrize("error, calls", [(_status_error(400), 2), (_status_error(401), 1), (httpx.ConnectError("offline"), 1)])
def test_e19_nothing_is_skipped_when_the_model_itself_is_the_problem(tmp_path: Path, error: Exception, calls: int) -> None:
    """Wrong settings, a wrong key or a model that is switched off: every message is still there for the next time."""
    history = _make_history([(f"第{i}句重要的話", "好") for i in range(1, 9)])
    seen_prompts: list[str] = []
    broken = True

    async def _llm(prompt: str, mp=None) -> str:
        seen_prompts.append(prompt)
        if broken:
            raise error
        return "[]"

    _, extractor = _build_extractor(tmp_path, history, _llm)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is False
    assert len(seen_prompts) == calls
    seen_prompts.clear()
    broken = False
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    assert all(any(f"第{i}句重要的話" in p for p in seen_prompts) for i in range(1, 9))


def test_e19_a_short_answer_is_read_with_the_next_message(tmp_path: Path) -> None:
    """「花生」 alone is too short to ask the model about, but it must not count as read."""
    history = _make_history([("晚餐想吃點特別的東西", "你對什麼過敏？")])
    seen_prompts: list[str] = []

    async def _fake_llm(prompt: str, mp=None) -> str:
        seen_prompts.append(prompt)
        return "[]"

    _, extractor = _build_extractor(tmp_path, history, _fake_llm)
    asyncio.run(extractor.extract_recent("testbot"))
    history.extend(_make_history([("花生", "記住了")], start_id=3))
    assert asyncio.run(extractor.extract_recent("testbot"))["reason"] == "內容過短略過"
    history.extend(_make_history([("那就吃泰式料理好了", "好啊")], start_id=5))
    asyncio.run(extractor.extract_recent("testbot"))
    assert len(seen_prompts) == 2
    context, latest = seen_prompts[1].split("【最新對話", 1)
    assert "你對什麼過敏？" in context and "主人：花生" in latest


def test_e19_stopped_while_telling_the_console_does_not_read_twice(tmp_path: Path) -> None:
    history = _make_history([("我養了一隻叫麻糬的貓", "好可愛")])
    seen_prompts: list[str] = []

    async def _fake_llm(prompt: str, mp=None) -> str:
        seen_prompts.append(prompt)
        return json.dumps([{"scope": "shared", "kind": "note", "content": "主人養了一隻叫麻糬的貓", "importance": 4}], ensure_ascii=False)

    async def _new_message_arrives(_items, _stats) -> None:
        raise asyncio.CancelledError

    _, extractor = _build_extractor(tmp_path, history, _fake_llm)
    extractor._on_memories_added = _new_message_arrives
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(extractor.extract_recent("testbot"))
    assert asyncio.run(extractor.extract_recent("testbot"))["reason"] == "無新對話"
    assert len(seen_prompts) == 1


# ---------------- When it last ran (C-30) ----------------


def test_the_last_run_is_kept_and_so_is_what_went_wrong(tmp_path: Path) -> None:
    history = _make_history([("我養了一隻橘貓", "好可愛")])
    down = True

    async def _llm(prompt: str, mp=None) -> str:
        if down:
            raise RuntimeError("無法連線到對話模型")
        return "[]"

    store, extractor = _build_extractor(tmp_path, history, _llm)
    told: list[int] = []
    extractor._on_run_saved = lambda: told.append(1)
    assert store.stats()["runs"] == {}

    before = time.time()
    res = asyncio.run(extractor.extract_recent("testbot"))
    run = res["stats"]["runs"]["testbot"]
    assert res["ok"] is False and run["error"] == "無法連線到對話模型"
    assert run["done_at"] == 0 and run["failed_at"] >= before and told == [1]

    down = False
    run = asyncio.run(extractor.extract_recent("testbot"))["stats"]["runs"]["testbot"]
    assert run["error"] == "" and run["done_at"] >= run["failed_at"] > 0 and told == [1, 1]

    # nothing new to read: the time stays what it was, and nobody is told
    assert asyncio.run(extractor.extract_recent("testbot"))["reason"] == "無新對話"
    assert store.stats()["runs"]["testbot"] == run and told == [1, 1]
    # it is still there after a restart, and gone with the character
    again = MemoryStore(db_path=tmp_path / "memory.db")
    assert again.stats()["runs"]["testbot"] == run
    again.forget("testbot")
    assert again.stats()["runs"] == {}


def test_a_model_that_was_never_chosen_is_a_reason_too(tmp_path: Path) -> None:
    store, extractor = _build_extractor(tmp_path, _make_history([("我養了一隻橘貓", "好可愛")]), None)
    extractor._resolve_extraction_target = lambda *_a, **_k: ("skip", None)  # type: ignore[method-assign]
    asyncio.run(extractor.extract_recent("testbot"))
    run = store.stats()["runs"]["testbot"]
    assert run["error"] == "尚未選擇整理記憶用的模型" and run["failed_at"] > run["done_at"] == 0


def test_who_was_deleted_meanwhile_leaves_no_run(tmp_path: Path) -> None:
    async def _llm(prompt: str, mp=None) -> str:
        extractor._get_profile = lambda _pid: None
        raise RuntimeError("gone")

    store, extractor = _build_extractor(tmp_path, _make_history([("我養了一隻橘貓", "好可愛")]), _llm)
    asyncio.run(extractor.extract_recent("testbot"))
    assert store.stats()["runs"] == {} and store.extract_progress("testbot") == ""


def test_nothing_is_kept_of_a_conversation_that_was_cleared_meanwhile(tmp_path: Path) -> None:
    history = _make_history([("我養了一隻橘貓", "好可愛")])
    fails = False

    async def _llm(prompt: str, mp=None) -> str:
        history.clear()  # while the model is reading
        extractor.on_cleared("testbot")
        if fails:
            raise RuntimeError("無法連線到對話模型")
        return json.dumps([{"scope": "shared", "kind": "note", "content": "主人養了一隻橘貓", "importance": 4}], ensure_ascii=False)

    store, extractor = _build_extractor(tmp_path, history, _llm)
    assert asyncio.run(extractor.extract_recent("testbot", force=True))["cleared"] is True
    assert store.stats()["total"] == 0 and store.stats()["runs"] == {}
    fails = True
    history.extend(_make_history([("我養了一隻橘貓", "好可愛")]))
    asyncio.run(extractor.extract_recent("testbot", force=True))
    assert store.stats()["runs"] == {}


def test_a_failure_goes_with_the_conversation_it_was_about(tmp_path: Path) -> None:
    store, extractor = _build_extractor(tmp_path, [], None)
    store.save_extract_run("testbot")
    done = store.stats()["runs"]["testbot"]["done_at"]
    store.save_extract_run("testbot", "無法連線到對話模型")
    store.save_extract_run("other", "無法連線到對話模型")
    extractor.on_cleared("testbot")
    runs = store.stats()["runs"]
    assert runs["testbot"] == {"done_at": done, "failed_at": 0.0, "error": ""} and runs["other"]["error"]


def test_asking_twice_asks_the_model_once(tmp_path: Path) -> None:
    asked: list[str] = []

    async def _llm(prompt: str, mp=None) -> str:
        asked.append(prompt)
        await asyncio.sleep(0.05)
        return json.dumps([{"scope": "shared", "kind": "note", "content": "主人養了一隻橘貓", "importance": 4}], ensure_ascii=False)

    history = _make_history([("我養了一隻橘貓", "好可愛")])
    _, extractor = _build_extractor(tmp_path, history, _llm)

    async def _two_pages() -> None:
        first, second = await asyncio.gather(extractor.extract_now("testbot"), extractor.extract_now("testbot"))
        assert first == second and len(first["added"]) == 1 and len(asked) == 1
        await extractor.extract_now("testbot")  # later it is a new question
        assert len(asked) == 2
        # Whoever closes the page does not stop it for the other one
        leaves, stays = (asyncio.create_task(extractor.extract_now("testbot")) for _ in range(2))
        await asyncio.sleep(0.01)
        leaves.cancel()
        assert (await stays)["ok"] is True and len(asked) == 3
        # After the conversation was cleared nobody waits for the old answer
        old = asyncio.create_task(extractor.extract_now("testbot"))
        await asyncio.sleep(0.01)
        history[:] = _make_history([("我搬到台中了", "恭喜")], start_id=50)
        extractor.on_cleared("testbot")
        await extractor.extract_now("testbot")
        assert len(asked) == 5 and (await old)["cleared"] is True

    asyncio.run(_two_pages())


@pytest.mark.parametrize("how", ["button", "/reset", "reset-prompt"])
def test_every_way_to_clear_the_conversation_forgets_the_failure(how: str) -> None:
    app = create_app()
    with TestClient(app) as client, client.websocket_connect("/ws/monitor") as page:
        app.state.memory_store.save_extract_run("qianwen", "無法連線到對話模型")
        client.post("/api/profiles/qianwen/activate")
        if how == "button":
            client.post("/api/history/clear?profile_id=qianwen")
        elif how == "/reset":
            page.send_json({"type": "text", "text": "/reset"})
        else:
            client.post("/api/profiles/qianwen/reset-prompt")
        seen = []
        while not seen or seen[-1]["type"] != "memory_updated":
            seen.append(page.receive_json())
    assert seen[-1]["stats"]["runs"]["qianwen"]["error"] == ""
    assert not [m for m in seen if "重置" in str(m.get("text") or "")]


def test_a_summary_of_a_cleared_conversation_does_not_come_back() -> None:
    app = create_app()
    hub, summarizer = app.state.hub, app.state.context_summarizer
    for n in range(12):
        asyncio.run(hub.add_message("user", f"第 {n} 句", profile_id="qianwen"))
        asyncio.run(hub.add_message("assistant", "嗯", profile_id="qianwen"))

    async def _clears(prompt: str, *, profile_id: str):
        await hub.clear_history("qianwen")
        return "主人說了十二句話", "omlx"

    summarizer._extractor.call_lightweight_llm = _clears
    assert asyncio.run(summarizer.summarize_overflow("qianwen", keep_turns=4, force=True))["updated"] is False
    assert hub.get_session_summary("qianwen")["summary"] == ""


def _long_talk(count: int, refused: tuple[int, ...] = ()) -> tuple[Any, Any, list[list[int]]]:
    """A conversation with this many messages, and the numbers of those that each request for a summary had in it."""
    app, asked = create_app(), []
    hub, summarizer = app.state.hub, app.state.context_summarizer
    for n in range(count):
        asyncio.run(hub.add_message("assistant" if n % 2 else "user", f"第{n}句。", profile_id="qianwen", refused=n in refused))

    async def _model(prompt: str, *, profile_id: str) -> tuple[str, str]:
        asked.append([n for n in range(count) if f"第{n}句。" in prompt])
        return f"大意 {len(asked)}", "omlx"

    summarizer._extractor.call_lightweight_llm = _model
    return hub, summarizer, asked


def _summarize(summarizer: Any, **how: Any) -> dict[str, Any]:
    return asyncio.run(summarizer.summarize_overflow("qianwen", **{"keep_turns": 4, **how}))


@pytest.mark.parametrize(("waiting", "force", "parts"), [
    (11, False, []),
    (12, False, [12]),
    (24, False, [24]),
    (30, False, [24]),  # the last six wait for more, as they would have without the others
    (30, True, [24, 6]),
    (40, False, [24, 16]),
    (96, False, [24, 24, 24, 24]),
])
def test_a_summary_leaves_out_nothing(waiting: int, force: bool, parts: list[int]) -> None:
    """After a while without the model for it there is more than fits into one request."""
    hub, summarizer, asked = _long_talk(waiting + 8)
    res = _summarize(summarizer, force=force)
    assert [len(part) for part in asked] == parts
    assert sum(asked, []) == list(range(sum(parts)))
    assert (res["ok"], res["updated"]) == (True, bool(parts))
    assert hub.get_session_summary("qianwen")["summarized_count"] == sum(parts)
    assert len(hub.get_overflow_for_summary("qianwen", keep_turns=4)[0]) == waiting - sum(parts)
    if parts:
        assert res["summary_state"]["summary"] == f"大意 {len(parts)}" and "reason" not in res
    assert _summarize(summarizer, force=force)["updated"] is False and len(asked) == len(parts)


def test_a_summary_goes_past_what_was_refused() -> None:
    left_out = (0, 22, 23, 24, 25, 46, 47, 48, 70, 71)  # also at the ends of the parts
    hub, summarizer, asked = _long_talk(80, refused=left_out)
    _summarize(summarizer)
    assert sum(asked, []) == [n for n in range(72) if n not in left_out] and [len(part) for part in asked] == [24, 24, 14]
    assert hub.get_session_summary("qianwen")["summarized_count"] == 62
    assert hub.get_overflow_for_summary("qianwen", keep_turns=4)[0] == []


@pytest.mark.parametrize("why", ["away", "empty", "cleared", "deleted", "switched off", "cancelled", "no model"])
def test_what_was_summarized_stays_when_the_rest_cannot_be(why: str) -> None:
    hub, summarizer, asked = _long_talk(80)
    model, get_profile, settings = summarizer._extractor.call_lightweight_llm, summarizer._get_profile, summarizer._get_settings()

    async def _second_fails(prompt: str, *, profile_id: str) -> tuple[str, str]:
        answer = await model(prompt, profile_id=profile_id)
        if len(asked) != 2:
            return answer
        if why == "away":
            raise httpx.ConnectError("refused")
        if why == "cancelled":
            raise asyncio.CancelledError
        if why == "cleared":
            await hub.clear_history("qianwen")
        if why == "deleted":
            summarizer._get_profile = lambda _id: None
        if why == "switched off":
            settings.context_summary_enabled = False
        return ("", "skip") if why == "no model" else ("", "omlx") if why == "empty" else answer

    summarizer._extractor.call_lightweight_llm = _second_fails
    if why == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            _summarize(summarizer)
    else:
        res = _summarize(summarizer)
        assert res["ok"] is (why not in ("away", "empty")) and bool(res.get("error")) is not res["ok"]
        assert res["updated"] is (why not in ("cleared", "deleted"))
    assert len(asked) == 2  # a part that failed is not asked for again at once, and nothing after it

    kept = hub.get_session_summary("qianwen")
    if why == "cleared":
        assert kept["summary"] == "" and kept["summarized_count"] == 0
        return
    assert kept["summary"] == "大意 1" and kept["summarized_count"] == 24
    summarizer._get_profile, settings.context_summary_enabled = get_profile, True
    _summarize(summarizer)
    assert sum(asked[2:], []) == list(range(24, 72)) and hub.get_session_summary("qianwen")["summarized_count"] == 72


def test_a_part_that_the_model_never_takes_does_not_stop_the_summary() -> None:
    hub, summarizer, asked = _long_talk(40)
    _refuses(summarizer, [3])
    res = _summarize(summarizer)
    assert res["ok"] is False and res["error"] and res["updated"] is False
    assert [part[0] for part in asked] == [0] and hub.get_session_summary("qianwen")["summary"] == ""  # only eight after it
    for n in range(40, 48):
        asyncio.run(hub.add_message("user", f"第{n}句", profile_id="qianwen"))
    res = _summarize(summarizer)
    assert (res["ok"], res["updated"]) == (True, True) and "error" not in res
    assert [part[:1] for part in asked] == [[0], [24]]  # the first ones are not sent again
    assert hub.get_session_summary("qianwen")["summarized_count"] == 16
    assert hub.get_overflow_for_summary("qianwen", keep_turns=4)[0] == []


BY_ITS_RULES, SOME_SETTING = '{"error": {"code": "content_filter"}}', "{}"


def _refuses(summarizer: Any, bad: Any, body: str = BY_ITS_RULES) -> None:
    """The model takes no request that has one of these numbers in it."""
    model = summarizer._extractor.call_lightweight_llm

    async def _asked(prompt: str, *, profile_id: str) -> tuple[str, str]:
        answer = await model(prompt, profile_id=profile_id)
        if any(f"第{n}句。" in prompt for n in bad):
            raise LLMHTTPError(400, body)
        return answer

    summarizer._extractor.call_lightweight_llm = _asked


def test_a_model_that_takes_nothing_is_asked_twice_at_most() -> None:
    _, summarizer, asked = _long_talk(112)
    _refuses(summarizer, range(112), SOME_SETTING)
    res = _summarize(summarizer)
    assert res["ok"] is False and res["updated"] is False and [part[0] for part in asked] == [0, 24]


def test_a_long_scene_that_is_refused_does_not_stop_the_summary() -> None:
    hub, summarizer, asked = _long_talk(120)
    _refuses(summarizer, range(30, 80))
    res = _summarize(summarizer)
    assert (res["ok"], res["updated"]) == (True, True) and [part[0] for part in asked] == [0, 24, 48, 72, 96]
    assert hub.get_session_summary("qianwen")["summarized_count"] == 24 + 16
    assert hub.get_overflow_for_summary("qianwen", keep_turns=4)[0] == []


def test_what_was_refused_at_the_end_is_not_done_yet() -> None:
    hub, summarizer, asked = _long_talk(120)
    _refuses(summarizer, range(40, 112))
    for force, parts in ((False, [0, 24, 48, 72, 96]), (False, []), (True, [24, 48, 72, 96])):  # by hand all of it is tried again
        asked.clear()
        res = _summarize(summarizer, force=force)
        assert [part[0] for part in asked] == parts and res["ok"] is (not parts)
        assert hub.get_session_summary("qianwen")["summarized_count"] == 24


def test_what_is_said_meanwhile_does_not_move_the_next_part() -> None:
    hub, summarizer, asked = _long_talk(120)  # as many as are kept
    _refuses(summarizer, [3])
    model = summarizer._extractor.call_lightweight_llm

    async def _somebody_talks(prompt: str, *, profile_id: str) -> tuple[str, str]:
        if not asked:
            for n in (120, 121, 122):
                await hub.add_message("user", f"第{n}句。", profile_id="qianwen")
        return await model(prompt, profile_id=profile_id)

    summarizer._extractor.call_lightweight_llm = _somebody_talks
    _summarize(summarizer)
    assert sum(asked[1:], []) == list(range(24, 115))


@pytest.mark.parametrize(("body", "asked_for"), [
    (BY_ITS_RULES, [(0, 11), (12, 23), (24, 35), (36, 47), (48, 59)]),
    (SOME_SETTING, [(0, 11), (0, 23), (0, 23), (24, 35), (0, 23), (24, 47), (0, 23), (24, 47)]),
])
def test_what_was_refused_is_not_sent_again_after_every_answer(body: str, asked_for: list[tuple[int, int]]) -> None:
    """Only when there is a batch of new ones. They go alone: with those that the content rules refused they would be refused as well."""
    hub, summarizer, asked = _long_talk(8)
    asked_numbers = lambda: [(part[0], part[-1]) for part in asked]  # noqa: E731
    summarizer._debounce_sec = 0
    summarizer._extractor._resolve_extraction_target = lambda *_a, **_k: ("omlx", SimpleNamespace(llm_model=using))
    using = "small"

    async def _say(first: int, last: int) -> None:
        for n in range(first, last):
            await hub.add_message("user", f"第{n}句。", profile_id="qianwen")
            summarizer.maybe_schedule("qianwen", keep_turns=4)
            if (task := summarizer._pending_tasks.get("qianwen")) is not None:
                await task

    async def _model(prompt: str, *, profile_id: str) -> tuple[str, str]:
        asked.append([n for n in range(80) if f"第{n}句。" in prompt])
        raise LLMHTTPError(400, body)

    summarizer._extractor.call_lightweight_llm = _model
    asyncio.run(_say(8, 72))
    assert asked_numbers() == asked_for
    using = "another"  # it may well take them
    asyncio.run(_say(72, 73))
    assert asked_numbers()[len(asked_for)] == (0, 23)


def test_another_model_in_the_middle_is_asked_as_well() -> None:
    """What the one before had refused was left out, although nobody had asked the new one."""
    hub, summarizer, asked = _long_talk(56)
    model, using = summarizer._extractor.call_lightweight_llm, ["small"]
    summarizer._extractor._resolve_extraction_target = lambda *_a, **_k: ("omlx", SimpleNamespace(llm_model=using[-1]))

    async def _chosen_meanwhile(prompt: str, *, profile_id: str) -> tuple[str, str]:
        answer = await model(prompt, profile_id=profile_id)
        if len(asked) == 1:
            using.append("another")
            raise LLMHTTPError(400, BY_ITS_RULES)
        return answer

    summarizer._extractor.call_lightweight_llm = _chosen_meanwhile
    _summarize(summarizer)
    assert sum(asked[1:], []) == list(range(48)) and hub.get_session_summary("qianwen")["summarized_count"] == 48


@pytest.mark.parametrize("bad", [[], [3]])
@pytest.mark.parametrize("was_on", [True, False])
def test_a_summary_by_hand_is_not_kept_when_they_are_switched_off_meanwhile(was_on: bool, bad: list[int]) -> None:
    """By hand it also works while they are off."""
    hub, summarizer, asked = _long_talk(40)
    _refuses(summarizer, bad)
    model, settings = summarizer._extractor.call_lightweight_llm, summarizer._get_settings()
    settings.context_summary_enabled = was_on

    async def _switched_off(prompt: str, *, profile_id: str) -> tuple[str, str]:
        settings.context_summary_enabled = False
        return await model(prompt, profile_id=profile_id)

    summarizer._extractor.call_lightweight_llm = _switched_off
    assert _summarize(summarizer, force=True)["updated"] is not was_on
    assert bool(hub.get_session_summary("qianwen")["summary"]) is not was_on and len(asked) == (1 if was_on else 2)


def test_a_longer_window_does_not_summarize_again() -> None:
    """Every model has its own number of turns. What was summarized with a short window is inside of a longer one."""
    hub, summarizer, asked = _long_talk(48)
    _summarize(summarizer)
    assert hub.get_session_summary("qianwen")["summarized_count"] == 40
    assert hub.get_overflow_for_summary("qianwen", keep_turns=12)[0] == []
    assert _summarize(summarizer, keep_turns=12, force=True)["updated"] is False and len(asked) == 2


def test_the_time_from_before_the_update_is_taken_over(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.db")
    store.save_extract_progress("testbot", "m4")
    with sqlite3.connect(tmp_path / "memory.db") as db:
        at = db.execute("SELECT updated_at FROM extract_progress").fetchone()[0]
        db.execute("DROP TABLE extract_runs")  # as version 2.6 left it
    assert MemoryStore(db_path=tmp_path / "memory.db").stats()["runs"] == {"testbot": {"done_at": at, "failed_at": 0.0, "error": ""}}


def test_a_failure_in_the_background_reaches_the_page_without_the_address() -> None:
    app = create_app()
    extractor = app.state.memory_extractor

    async def _away(prompt: str, mp=None) -> str:
        raise httpx.ConnectError("[Errno 111] http://10.0.0.5:8000 refused")

    extractor._call_omlx_json = _away  # type: ignore[method-assign]
    extractor._resolve_extraction_target = lambda *_a, **_k: ("omlx", None)  # type: ignore[method-assign]
    for role, text in (("user", "我養了一隻叫麻糬的橘貓"), ("assistant", "好可愛")):
        asyncio.run(app.state.hub.add_message(role, text, profile_id="qianwen"))
    with TestClient(app) as client, client.websocket_connect("/ws/monitor") as page:
        while page.receive_json()["type"] != "welcome":
            pass
        client.portal.call(extractor.extract_recent, "qianwen")
        while (msg := page.receive_json())["type"] != "memory_updated":
            pass
    assert msg["stats"]["runs"]["qianwen"]["error"] == "無法連線到對話模型"


def test_an_answer_that_is_no_json_is_said_in_words() -> None:
    with pytest.raises(json.JSONDecodeError) as no_json:
        json.loads("<html>")
    assert format_service_error(no_json.value, kind="llm") == "對話模型傳回的格式錯誤"
