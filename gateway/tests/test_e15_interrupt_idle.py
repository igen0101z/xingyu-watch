from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def _recv_until(ws, stop_pred, *, max_events: int = 40) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for _ in range(max_events):
        msg = ws.receive()
        if msg.get("bytes") is not None:
            ev: dict[str, Any] = {"_binary": len(msg["bytes"])}
        elif msg.get("text") is not None:
            ev = json.loads(msg["text"])
        else:
            break
        events.append(ev)
        if stop_pred(ev):
            break
    return events


def _sig(ev: dict[str, Any]) -> str:
    if "_binary" in ev:
        return f"bytes:{ev['_binary']}"
    t = ev.get("type", "")
    if t == "status":
        return f"status:{ev.get('state')}"
    if t == "emotion":
        return f"emotion:{ev.get('emotion')}"
    if t == "profile_changed":
        return f"profile_changed:{ev.get('profile_id') or ev.get('active_id')}"
    if t == "audio_cue":
        return f"audio_cue:{ev.get('text')}"
    return t


def _setup_fake_app(monkeypatch: pytest.MonkeyPatch):
    """Create a real FastAPI app with fake slow/fast text & ASR engines for E-15 WS tests."""
    app = create_app()
    state: dict[str, Any] = {
        "slow_llm": False,
        "slow_asr": False,
        "cleanup_delay": 0.01,
        "asr_begun": threading.Event(),
        "cancelled_done": threading.Event(),
        "reply_seq": 0,
    }

    async def _fake_text_turn(user_text: str, history_messages, callbacks):
        slow = state["slow_llm"]  # before "thinking" is sent: the test goes on at that moment and switches it off for the next question
        if not slow:
            await callbacks.on_status("thinking")
        else:
            state["cancelled_done"].clear()
            try:
                await callbacks.on_status("thinking")
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                # Simulate ReplyPipeline.__aexit__ awaiting TTS worker cancellation
                if state["cleanup_delay"] > 0:
                    await asyncio.sleep(state["cleanup_delay"])
                raise
            finally:
                state["cancelled_done"].set()
        state["reply_seq"] += 1
        reply = f"回覆{state['reply_seq']}"
        await callbacks.on_emotion("happy")
        await callbacks.on_subtitle(reply, False, True)
        await callbacks.on_audio_start(24000)
        await callbacks.on_audio_cue(reply)
        await callbacks.on_audio_chunk(b"\x01\x00" * 400)
        await callbacks.on_audio_end()
        await callbacks.on_status("idle")
        return reply, "happy"

    async def _fake_transcribe(pcm_bytes: bytes, *, convert_display: bool = True, profile=None):
        if state["slow_asr"]:
            state["cancelled_done"].clear()
            state["asr_begun"].set()
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                if state["cleanup_delay"] > 0:
                    await asyncio.sleep(state["cleanup_delay"])
                raise
            finally:
                state["cancelled_done"].set()
        return "語音輸入測試"

    monkeypatch.setattr(app.state.omlx_engine, "handle_text_turn", _fake_text_turn)
    monkeypatch.setattr(app.state.voice_service, "transcribe", _fake_transcribe)
    return app, state


def _init_profiles(client: TestClient) -> None:
    assert client.post("/api/config", json={"memory_embedding_provider": "none", "memory_auto_extract": False}).status_code == 200
    assert client.post("/api/profiles", json={"id": "e15_a", "name": "甲角", "model_profile_id": "qwen"}).status_code == 200
    assert client.post("/api/profiles", json={"id": "e15_b", "name": "乙角", "model_profile_id": "qwen"}).status_code == 200
    assert client.post("/api/profiles/e15_a/activate").status_code == 200


def _drain_with_ping(ws) -> list[dict[str, Any]]:
    time.sleep(0.02)
    ws.send_json({"type": "ping"})
    return _recv_until(ws, lambda e: e.get("type") == "pong")


def test_e15_mid_text_turn_interrupted_by_audio_start_text_and_shake_never_sends_stale_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E-15: Interrupting `_run_text` with audio_start, new text, or shake emits clear_audio but NO stale idle."""
    app, state = _setup_fake_app(monkeypatch)
    with TestClient(app) as client:
        _init_profiles(client)
        with client.websocket_connect("/ws/monitor") as mon_ws:
            assert mon_ws.receive_json()["type"] == "welcome"
            with client.websocket_connect("/ws/watch") as watch_ws:
                assert watch_ws.receive_json()["type"] == "welcome"
                assert mon_ws.receive_json()["type"] == "watch_status"

                # 1) Mid `_run_text` -> `audio_start` (press speak while she is thinking/replying)
                state["slow_llm"] = True
                watch_ws.send_json({"type": "text", "text": "講一個長故事"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")

                watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
                assert state["cancelled_done"].wait(timeout=2.0), "old text task was not cancelled"
                # Yield a bit via ping/pong after old task finished its CancelledError handler
                w_evs = _drain_with_ping(watch_ws)
                m_evs = _drain_with_ping(mon_ws)
                w_sigs = [_sig(e) for e in w_evs]
                m_sigs = [_sig(e) for e in m_evs]
                assert "status:listening" in w_sigs
                assert w_sigs.count("clear_audio") >= 2  # audio_start + cancelled turn
                assert "status:idle" not in w_sigs, f"Watch received stale idle after audio_start: {w_sigs}"
                assert "status:listening" in m_sigs
                assert "status:idle" not in m_sigs, f"Monitor received stale idle after audio_start: {m_sigs}"

                # End recording cleanly (short clip -> idle) before next scenario
                watch_ws.send_json({"type": "audio_end"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")

                # 2) Mid `_run_text` -> new `text` message
                state["slow_llm"] = True
                watch_ws.send_json({"type": "text", "text": "第一句慢慢想"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")

                state["slow_llm"] = False
                watch_ws.send_json({"type": "text", "text": "改問這個"})
                assert state["cancelled_done"].wait(timeout=2.0)
                w_evs = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                m_evs = _recv_until(mon_ws, lambda e: e.get("type") == "affection_updated")
                w_sigs = [_sig(e) for e in w_evs]
                m_sigs = [_sig(e) for e in m_evs]
                assert "clear_audio" in w_sigs
                assert w_sigs.count("status:idle") == 1, f"Unexpected idle count on watch: {w_sigs}"
                assert w_sigs.index("audio_end") < w_sigs.index("status:idle")
                assert m_sigs.count("status:idle") == 1, f"Unexpected idle count on monitor: {m_sigs}"
                assert m_sigs.index("audio_end") < m_sigs.index("status:idle")

                # 3) Mid `_run_text` -> `shake`
                state["slow_llm"] = True
                watch_ws.send_json({"type": "text", "text": "又一句慢慢想"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")

                state["slow_llm"] = False
                watch_ws.send_json({"type": "shake", "voice_reply": True})
                assert state["cancelled_done"].wait(timeout=2.0)
                w_evs = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                w_evs.extend(_drain_with_ping(watch_ws))
                m_evs = _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                m_evs.extend(_drain_with_ping(mon_ws))
                w_sigs = [_sig(e) for e in w_evs]
                m_sigs = [_sig(e) for e in m_evs]
                assert "clear_audio" in w_sigs
                assert "audio_end" in w_sigs
                assert w_sigs.count("status:idle") == 1, f"Unexpected idle count on shake: {w_sigs}"
                assert w_sigs.index("audio_end") < w_sigs.index("status:idle")
                assert m_sigs.count("status:idle") == 1, f"Unexpected monitor idle count on shake: {m_sigs}"
                assert m_sigs.index("audio_end") < m_sigs.index("status:idle")


def test_e15_mid_batch_audio_turn_interrupted_by_audio_start_and_new_text_never_sends_stale_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E-15: Interrupting `_run_batch_audio` (both during ASR and during LLM) suppresses stale idle."""
    app, state = _setup_fake_app(monkeypatch)
    audible_pcm = b"\x00\x08" * 8000

    with TestClient(app) as client:
        _init_profiles(client)
        with client.websocket_connect("/ws/watch") as watch_ws:
            assert watch_ws.receive_json()["type"] == "welcome"

            # 1) Interrupt `_run_batch_audio` during ASR with `audio_start`
            state["slow_asr"] = True
            watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
            _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
            watch_ws.send_bytes(audible_pcm)
            watch_ws.send_json({"type": "audio_end"})
            _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")

            assert state["asr_begun"].wait(timeout=2.0)  # "thinking" comes before that
            watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
            assert state["cancelled_done"].wait(timeout=2.0), "old batch audio ASR task was not cancelled"
            w_evs = _drain_with_ping(watch_ws)
            w_sigs = [_sig(e) for e in w_evs]
            assert "status:listening" in w_sigs
            assert w_sigs.count("clear_audio") >= 2
            assert "status:idle" not in w_sigs, f"Stale idle from cancelled batch audio (ASR): {w_sigs}"

            watch_ws.send_json({"type": "audio_end"})
            _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")

            # 2) Interrupt `_run_batch_audio` during LLM generation with new `text`
            state["slow_asr"] = False
            state["slow_llm"] = True
            watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
            _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
            watch_ws.send_bytes(audible_pcm)
            watch_ws.send_json({"type": "audio_end"})
            _recv_until(watch_ws, lambda e: e.get("type") == "user_transcript")
            _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")

            state["slow_llm"] = False
            watch_ws.send_json({"type": "text", "text": "直接改打字"})
            assert state["cancelled_done"].wait(timeout=2.0), "old batch audio LLM task was not cancelled"
            w_evs = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
            w_sigs = [_sig(e) for e in w_evs]
            assert "clear_audio" in w_sigs
            assert w_sigs.count("status:idle") == 1, f"Stale idle from cancelled batch audio (LLM): {w_sigs}"
            assert w_sigs.index("audio_end") < w_sigs.index("status:idle")


def test_e15_interrupt_set_profile_and_reset_still_return_cleanly_to_idle_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E-15: Pressing stop (`interrupt`), switching character (`set_profile`), and `/reset` return to `idle` exactly once."""
    app, state = _setup_fake_app(monkeypatch)
    audible_pcm = b"\x00\x08" * 8000

    with TestClient(app) as client:
        _init_profiles(client)
        with client.websocket_connect("/ws/monitor") as mon_ws:
            assert mon_ws.receive_json()["type"] == "welcome"
            with client.websocket_connect("/ws/watch") as watch_ws:
                assert watch_ws.receive_json()["type"] == "welcome"
                assert mon_ws.receive_json()["type"] == "watch_status"

                # 1) Mid `_run_text` -> `interrupt` (press stop)
                state["slow_llm"] = True
                watch_ws.send_json({"type": "text", "text": "先別停"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")

                watch_ws.send_json({"type": "interrupt"})
                assert state["cancelled_done"].wait(timeout=2.0)
                w_sigs = [_sig(e) for e in _drain_with_ping(watch_ws)]
                m_sigs = [_sig(e) for e in _drain_with_ping(mon_ws)]
                assert w_sigs.count("clear_audio") == 2
                assert w_sigs.count("status:idle") == 1
                assert m_sigs.count("clear_audio") == 2
                assert m_sigs.count("status:idle") == 1

                # 2) Mid `_run_batch_audio` -> `interrupt`
                state["slow_asr"] = True
                watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
                watch_ws.send_bytes(audible_pcm)
                watch_ws.send_json({"type": "audio_end"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")

                watch_ws.send_json({"type": "interrupt"})
                assert state["cancelled_done"].wait(timeout=2.0)
                w_sigs = [_sig(e) for e in _drain_with_ping(watch_ws)]
                m_sigs = [_sig(e) for e in _drain_with_ping(mon_ws)]
                assert w_sigs.count("clear_audio") == 2
                assert w_sigs.count("status:idle") == 1
                assert m_sigs.count("clear_audio") == 2
                assert m_sigs.count("status:idle") == 1
                state["slow_asr"] = False

                # 3) Mid `_run_text` -> `set_profile` (switch character)
                state["slow_llm"] = True
                watch_ws.send_json({"type": "text", "text": "切換前慢慢想"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")

                watch_ws.send_json({"type": "set_profile", "profile_id": "e15_b"})
                assert state["cancelled_done"].wait(timeout=2.0)
                w_evs = _drain_with_ping(watch_ws)
                m_evs = _drain_with_ping(mon_ws)
                w_sigs = [_sig(e) for e in w_evs]
                m_sigs = [_sig(e) for e in m_evs]
                assert "clear_audio" in w_sigs
                assert "profile_changed:e15_b" in w_sigs
                assert w_sigs.count("status:idle") == 1
                assert w_sigs.index("profile_changed:e15_b") < w_sigs.index("status:idle")
                idle_ev = next(e for e in w_evs if e.get("type") == "status" and e.get("state") == "idle")
                assert idle_ev["profile_id"] == "e15_b"
                assert "profile_changed:e15_b" in m_sigs
                assert m_sigs.count("status:idle") == 1

                # 4) Mid `_run_text` -> `/reset`
                watch_ws.send_json({"type": "text", "text": "重置前慢慢想"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")

                watch_ws.send_json({"type": "text", "text": "/reset"})
                assert state["cancelled_done"].wait(timeout=2.0)
                w_sigs = [_sig(e) for e in _drain_with_ping(watch_ws)]
                m_sigs = [_sig(e) for e in _drain_with_ping(mon_ws)]
                assert w_sigs.count("clear_audio") == 2
                assert w_sigs.count("status:idle") == 1
                assert m_sigs.count("status:idle") == 1


def test_e15_stopped_turn_clears_its_audio_before_the_next_reply_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """E-15: a turn that needs a moment to stop must not send `clear_audio` after the next reply has begun."""
    app, state = _setup_fake_app(monkeypatch)
    state["cleanup_delay"] = 0.15
    with TestClient(app) as client:
        _init_profiles(client)
        with client.websocket_connect("/ws/watch") as watch_ws:
            assert watch_ws.receive_json()["type"] == "welcome"
            for next_message in ({"type": "text", "text": "改問這個"}, {"type": "shake", "voice_reply": True}):
                state["slow_llm"] = True
                watch_ws.send_json({"type": "text", "text": "慢慢想"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")

                state["slow_llm"] = False
                watch_ws.send_json(next_message)
                evs = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                time.sleep(0.2)
                sigs = [_sig(e) for e in evs + _drain_with_ping(watch_ws)]
                assert sigs.count("clear_audio") == 1, sigs
                assert sigs.index("clear_audio") < sigs.index("status:thinking") < sigs.index("audio_start"), sigs


def test_e15_watch_leaving_mid_turn_returns_open_consoles_to_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    """E-15: when the watch drops off while she is replying or listening, the consoles must not stay stuck."""
    app, state = _setup_fake_app(monkeypatch)
    state["slow_llm"] = True
    with TestClient(app) as client:
        _init_profiles(client)
        with client.websocket_connect("/ws/monitor") as mon_ws:
            assert mon_ws.receive_json()["type"] == "welcome"
            for message, busy_state in (
                ({"type": "text", "text": "講一個長故事"}, "thinking"),
                ({"type": "audio_start", "sample_rate": 16000}, "listening"),
            ):
                with client.websocket_connect("/ws/watch") as watch_ws:
                    assert watch_ws.receive_json()["type"] == "welcome"
                    watch_ws.send_json(message)
                    _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == busy_state)
                    # Read before leaving the block: the test client cancels the server side on exit
                    watch_ws.close()
                    time.sleep(0.1)
                    sigs = [_sig(e) for e in _drain_with_ping(mon_ws)]
                assert "watch_status" in sigs
                assert [x for x in sigs if x.startswith("status:")] == ["status:idle"], sigs

            # Leaving while nothing is going on does not touch the status
            with client.websocket_connect("/ws/watch") as watch_ws:
                assert watch_ws.receive_json()["type"] == "welcome"
                watch_ws.close()
                time.sleep(0.1)
                sigs = [_sig(e) for e in _drain_with_ping(mon_ws)]
            assert "watch_status" in sigs
            assert [x for x in sigs if x.startswith("status:")] == [], sigs
