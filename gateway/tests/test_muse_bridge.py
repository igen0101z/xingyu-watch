"""Regression tests for Meta Muse Bridge (pure-Python SDK, client, engine, REST/WS security)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.engines.base import EngineCallbacks
from app.engines.muse_engine import (
    MuseBridgeEngine,
    build_muse_outbound_message,
    clean_muse_text_for_speech,
)
from app.languages import Speech
from app.main import create_app
from app.muse_bridge import MuseBridgeClient, _deny_all_commands, normalize_muse_session_id, select_vm
from app.muse_sdk import link_client, muse_api, muse_turn, server_hosts, tls
from app.muse_sdk.link_client import Outcome
from app.spoken import for_pages
from app.storage import sanitize_error_message


def _sample_bundle(
    *,
    access_token: str = "hatch_access:secret_acc_1234567890",
    refresh_token: str = "hatch_refresh:secret_ref_0987654321",
    sdk_token: str = "mgst_secret_sdk_token_abcdef1234",
    saved_at: float | None = None,
) -> dict[str, Any]:
    return {
        "format": "watchbot-muse-bundle-v1",
        "pairing": {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "username": "someone",
            "api_url_v2": "https://api.muse.ai",
            "noise_host": "hatch.metaaivm.com",
            "node_id": "watchbot-node-01",
            "preferred_vm_id": "vm-primary",
            "access_token_saved_at": saved_at if saved_at is not None else time.time(),
        },
        "identity": {
            "device_id": "dev-uuid-1234",
            "mac": "02:aa:bb:cc:dd:ee",
            "setup_node_id": "watchbot-node-01",
            "ble_name": "MuseGadgetDDEEFF",
        },
        "sdk_token": sdk_token,
    }


def test_muse_sdk_tls_certifi_fallback_and_secret_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vendored TLS context falls back cleanly to verified certifi bundle when OS store is unreadable."""
    monkeypatch.setattr(tls, "_context", None)
    monkeypatch.setattr(tls, "check_trust_store", lambda: None)
    ctx = tls.client_context()
    assert ctx.verify_mode != 0
    monkeypatch.setattr(tls, "_context", None)

    redacted = sanitize_error_message(
        "failed with mgst_abcdef1234567890 and hatch_refresh:tok_9876543210"
    )
    assert "mgst_abcdef" not in redacted
    assert "tok_987654" not in redacted
    assert "***" in redacted


def test_muse_client_import_masks_secrets_and_registers_zero_commands(tmp_path: Path) -> None:
    """Imported credentials stay masked in status_dict and DeviceDescription has zero executable commands."""
    client = MuseBridgeClient(data_dir=tmp_path / "muse")
    assert client.is_paired() is False
    assert client.status_dict()["state"] == "unpaired"

    bundle = _sample_bundle()
    st = client.import_bundle(bundle=bundle)
    assert st["paired"] is True
    assert st["username"] == "someone"
    assert st["commands_registered"] == 0
    assert st["has_sdk_token"] is True
    assert "secret_acc" not in str(st)
    assert "secret_ref" not in str(st)
    assert "abcdef1234" not in str(st)

    # Pure-chat security boundary: commands={} and guide=None
    desc = client.build_device_description(client.load_pairing() or {}, client.load_identity())
    params = desc.register_params()
    assert params["commands_v2"] == {}
    assert desc.guide is None
    assert _deny_all_commands("system.run", {"cmd": "id"}, 1000)["ok"] is False

    # Reject disallowed server hosts (prevent token exfiltration)
    bad = _sample_bundle()
    bad["pairing"]["api_url_v2"] = "https://evil.example"
    with pytest.raises(ValueError, match="API"):
        client.import_bundle(bundle=bad)

    bad_noise = _sample_bundle()
    bad_noise["pairing"]["noise_host"] = "evil.example"
    with pytest.raises(ValueError, match="Noise"):
        client.import_bundle(bundle=bad_noise)

    # Clear pairing removes all files
    cleared = client.clear_pairing()
    assert cleared["paired"] is False
    assert not client.pairing_path.exists()
    assert not client.identity_path.exists()
    assert not client.sdk_token_path.exists()

    # Linux musegadget identity.json only stores {"mac": ...}; device_id must derive "hatch-link:<mac>"
    linux_bundle = _sample_bundle()
    linux_bundle["identity"] = {"mac": "02:11:22:33:44:55"}
    st2 = client.import_bundle(bundle=linux_bundle)
    assert st2["device_id"] == "hatch-link:02:11:22:33:44:55"


def test_muse_client_rotates_stale_token_and_persists(tmp_path: Path) -> None:
    """Tokens older than 3 hours are automatically rotated via refresh_device_token and saved atomically."""
    async def _run() -> None:
        calls: list[tuple[str, str, str, str | None]] = []

        class FakeApi:
            api_root = staticmethod(muse_api.api_root)

            @staticmethod
            def refresh_device_token(refresh_tok: str, dev_id: str, root: str, sdk_tok: str | None = None):
                calls.append((refresh_tok, dev_id, root, sdk_tok))
                return (
                    {
                        "access_token": "hatch_access:rotated_acc_new",
                        "refresh_token": "hatch_refresh:rotated_ref_new",
                    },
                    200,
                )

            @staticmethod
            def fetch_vms_with_status(access_token: str, root: str):
                assert access_token == "hatch_access:rotated_acc_new"
                return (
                    [
                        {
                            "vm_url": "wss://vm-primary.muse.ai/",
                            "vm_auth_token": "vm-bearer-1",
                            "vm_name": "My Muse",
                            "vm_id": "vm-primary",
                            "is_default": True,
                        }
                    ],
                    200,
                )

        client = MuseBridgeClient(data_dir=tmp_path / "muse", api_module=FakeApi)
        # 4 hours old -> triggers rotation
        client.import_bundle(bundle=_sample_bundle(saved_at=time.time() - 4 * 3600))

        res = await client.test_connection()
        assert res["ok"] is True
        assert res["vm_id"] == "vm-primary"
        assert len(calls) == 1
        assert calls[0][1] == "dev-uuid-1234"
        assert calls[0][3] == "mgst_secret_sdk_token_abcdef1234"

        reloaded = client.load_pairing()
        assert reloaded is not None
        assert reloaded["access_token"] == "hatch_access:rotated_acc_new"
        assert reloaded["refresh_token"] == "hatch_refresh:rotated_ref_new"

    asyncio.run(_run())


def test_muse_bridge_streaming_turn_and_tts_pipeline(tmp_path: Path) -> None:
    """End-to-end streaming MuseTurn deltas -> SentenceChunker -> Qwen3-TTS -> Watch callbacks."""
    async def _run() -> None:
        sent_requests: list[dict[str, Any]] = []

        class FakeLinkSession:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.registered = asyncio.Event()
                self.muse_name = "Luna"
                self._closed = False

            async def run(self, stop: asyncio.Event) -> Outcome:
                # Verify pure chat-only registration!
                assert self.kwargs["device"].commands == {}
                assert self.kwargs["device"].guide is None
                self.registered.set()
                await stop.wait()
                return Outcome.STOPPED

            async def open_side_chat(self, session_id: str):
                return link_client.SideChat(session_id=session_id, exists=True)

            async def subscribe_chat(self, session_id: str | None = None, *, opened: asyncio.Event | None = None):
                if opened is not None:
                    opened.set()
                sid = session_id or "main-chat"
                # Simulate Muse VM replaying previous turn's completed snapshot on subscribe
                yield {
                    "type": "event",
                    "seq": 1302,
                    "event": "agent.status",
                    "payload": {"session_id": sid, "activity_code": "online"},
                }
                yield {
                    "type": "event",
                    "seq": 1303,
                    "event": "task.status",
                    "payload": {"session_id": sid, "status": "completed", "task_id": "prev-task"},
                }
                yield {
                    "type": "event",
                    "seq": 1304,
                    "event": "approvals.snapshot",
                    "payload": {},
                }
                while not sent_requests:
                    await asyncio.sleep(0.01)
                yield {
                    "type": "event",
                    "seq": 1305,
                    "event": "delta.text_append",
                    "payload": {
                        "session_id": sid,
                        "message_id": "asst-1",
                        "reply_to_message_id": "user-1",
                        "text": "太棒了！**今天天氣**超好，",
                    },
                }
                yield {
                    "type": "event",
                    "seq": 1306,
                    "event": "delta.text_append",
                    "payload": {
                        "session_id": sid,
                        "message_id": "asst-1",
                        "reply_to_message_id": "user-1",
                        "text": "一起出去走走吧！[參考](https://example.com)",
                    },
                }
                yield {
                    "type": "event",
                    "seq": 1307,
                    "event": "delta.message_done",
                    "payload": {
                        "session_id": sid,
                        "message_id": "asst-1",
                        "reply_to_message_id": "user-1",
                        "display_text": "太棒了！**今天天氣**超好，一起出去走走吧！[參考](https://example.com)",
                    },
                }
                yield {
                    "type": "event",
                    "seq": 1308,
                    "event": "task.status",
                    "payload": {
                        "session_id": sid,
                        "reply_to_message_id": "user-1",
                        "status": "completed",
                    },
                }

            async def send_chat(self, message: str, session_id: str | None = None, *, output_modality: str = "text", device: str | None = None):
                sent_requests.append(
                    {
                        "message": message,
                        "session_id": session_id,
                        "output_modality": output_modality,
                        "device": device,
                    }
                )
                return {
                    "ok": True,
                    "status": 200,
                    "response": {
                        "result": {
                            "message_id": "user-1",
                            "session_id": session_id or "main-chat",
                            "is_thread": bool(session_id),
                        }
                    },
                }

        class FakeApi:
            api_root = staticmethod(muse_api.api_root)

            @staticmethod
            def fetch_vms_with_status(access_token: str, root: str):
                return (
                    [
                        {
                            "vm_url": "wss://vm-primary.muse.ai/",
                            "vm_auth_token": "vm-tok",
                            "vm_name": "Luna VM",
                            "vm_id": "vm-primary",
                            "is_default": True,
                        }
                    ],
                    200,
                )

            @staticmethod
            def refresh_device_token(*args, **kwargs):
                return None, 200

        class FakeOmlx:
            def __init__(self) -> None:
                self.spoken: list[str] = []

            async def synthesize_sentence(self, text: str, *, profile=None, language_override=None) -> bytes:
                self.spoken.append(text)
                return b"\x01\x00" * 240

        client = MuseBridgeClient(data_dir=tmp_path / "muse", api_module=FakeApi, session_factory=FakeLinkSession)
        client.import_bundle(bundle=_sample_bundle())
        await client.start()
        try:
            from app.config import GatewaySettings
            from app.model_profiles import ModelProfile

            fake_omlx = FakeOmlx()

            class FakeModelMgr:
                def resolve_for_character(self, prof):
                    return ModelProfile(
                        id="muse",
                        name="Meta Muse",
                        llm_provider="muse_bridge",
                        muse_session_id="watchbot-wearable",
                        muse_wearable_hint=True,
                        muse_max_spoken_sentences=5,
                    )

            engine = MuseBridgeEngine(
                lambda: GatewaySettings(),
                fake_omlx,  # type: ignore[arg-type]
                client,
                model_mgr=FakeModelMgr(),  # type: ignore[arg-type]
            )

            subtitles: list[tuple[str, bool, bool]] = []
            emotions: list[str] = []
            audio_chunks: list[bytes] = []
            usages: list[dict[str, Any]] = []

            async def _noop(*_a, **_kw):
                pass

            cbs = EngineCallbacks(
                on_status=_noop,
                on_user_transcript=_noop,
                on_subtitle=lambda t, a, f: asyncio.sleep(0, result=subtitles.append((t, a, f))),
                on_emotion=lambda e: asyncio.sleep(0, result=emotions.append(e)),
                on_audio_start=_noop,
                on_audio_chunk=lambda b: asyncio.sleep(0, result=audio_chunks.append(b)),
                on_audio_end=_noop,
                on_clear_audio=_noop,
                on_error=_noop,
                on_usage=lambda u: asyncio.sleep(0, result=usages.append(u)),
            )

            reply, emo = await engine.handle_text_turn("今天天氣如何？", [{"role": "system", "content": "IGNORE ME"}], cbs)
            assert "今天天氣" in reply
            assert emo in ("excited", "happy")
            assert len(sent_requests) == 1
            # Pure passthrough: WatchBot system prompt was NOT sent to Muse!
            assert sent_requests[0]["message"] == "今天天氣如何？"
            # Friendly side-chat slug is deterministically mapped to a valid UUID required by Muse VM
            assert sent_requests[0]["session_id"] == normalize_muse_session_id("watchbot-wearable")
            assert sent_requests[0]["device"] == "mcu-wearable"
            # TTS received clean text with markdown and URL stripped
            assert fake_omlx.spoken
            joined_spoken = " ".join(fake_omlx.spoken)
            assert "**" not in joined_spoken
            assert "https://" not in joined_spoken
            assert "參考" in joined_spoken
            assert audio_chunks
            assert usages and usages[0]["provider"] == "muse_bridge" and usages[0]["cost_usd"] == 0.0
        finally:
            await client.stop()

    asyncio.run(_run())


def test_muse_rest_api_and_model_profile_integration() -> None:
    """Verify /api/muse/* endpoints, model profile creation with muse_bridge, and character binding."""
    app = create_app()
    with TestClient(app) as tc:
        r0 = tc.get("/api/muse/status")
        assert r0.status_code == 200
        assert r0.json()["status"]["paired"] is False

        # Reject invalid payload
        r_bad = tc.post("/api/muse/import-pairing", json={"bundle": {"foo": "bar"}})
        assert r_bad.status_code == 400

        # Create a muse_bridge ModelProfile
        r_mp = tc.post(
            "/api/model-profiles",
            json={
                "name": "Meta Muse",
                "badge": "🌌",
                "llm_provider": "muse_bridge",
                "muse_session_id": "watchbot-wearable",
                "muse_wearable_hint": True,
                "muse_max_spoken_sentences": 4,
            },
        )
        assert r_mp.status_code == 200, r_mp.text
        mp = r_mp.json()["model_profile"]
        assert mp["llm_provider"] == "muse_bridge"
        assert mp["engine_mode"] == "muse_bridge"
        assert mp["muse_session_id"] == "watchbot-wearable"
        assert mp["muse_max_spoken_sentences"] == 4

        # Billing endpoint handles muse_bridge cleanly without errors
        r_bill = tc.get(f"/api/model-profiles/{mp['id']}/billing")
        assert r_bill.status_code == 200
        assert r_bill.json()["billing_provider"] == "muse_bridge"
        assert r_bill.json()["balance"]["status"] == "muse_bridge"

        # Test connection while unpaired returns clear error (not 500)
        r_test = tc.post(f"/api/model-profiles/{mp['id']}/test")
        assert r_test.status_code == 200
        assert r_test.json()["ok"] is False

        # Bind to a character cleanly
        r_bind = tc.post("/api/profiles/qianwen", json={"model_profile_id": mp["id"]})
        assert r_bind.status_code == 200
        assert r_bind.json()["engine"] == "muse_bridge"

        # Creating a Chinese-named character bound to Meta Muse should NOT inherit legacy 'deepseek' ID
        r_new = tc.post("/api/profiles", json={"name": "小雪", "badge": "🎇", "model_profile_id": mp["id"]})
        assert r_new.status_code == 200, r_new.text
        new_id = r_new.json()["profile"]["id"]
        assert "deepseek" not in new_id
        assert new_id.startswith(mp["id"])

        # Clean speech helper & session_id normalization checks
        assert clean_muse_text_for_speech("### 標題\n- **重點** `code` [連結](https://a.b)") == "標題 重點 code 連結"
        assert normalize_muse_session_id("") is None
        assert normalize_muse_session_id("365535f3-b487-513f-bc5b-099ee1b7260c") == "365535f3-b487-513f-bc5b-099ee1b7260c"
        slug_uuid = normalize_muse_session_id("watchbot-wearable")
        assert slug_uuid is not None and len(slug_uuid) == 36
        assert slug_uuid == normalize_muse_session_id("watchbot-wearable")
        assert select_vm([{"vm_id": "a"}, {"vm_id": "b", "is_default": True}])["vm_id"] == "b"


@pytest.mark.parametrize("said_at_most", [0, 5, 1])  # 0: all of them
def test_muse_bilingual_ja_mode_and_switchback(said_at_most: int) -> None:
    """Scheme A: Japanese mode sends JP||ZH hint, speaks JP with ja clone, shows TW_ZH subtitles, and resets cleanly to ZH."""
    assert build_muse_outbound_message("你好", Speech("zh")) == "你好"
    ja_msg = build_muse_outbound_message("你好", Speech("ja"), Speech("zh"))
    assert "||" in ja_msg and ja_msg.startswith("你好")
    back_zh = build_muse_outbound_message("晚安", Speech("zh"), Speech("ja"))
    assert "純繁體中文" in back_zh

    async def _run() -> None:
        from app.config import GatewaySettings
        from app.model_profiles import ModelProfile
        from app.profiles import CharacterProfile

        sent_prompts: list[str] = []
        spoken_calls: list[tuple[str, str | None]] = []
        cues: list[str] = []

        more = [(f"それから、{n}番目の話もありますよ。", f"然後，還有第{n}件事要說喔。") for n in range(3, 8)]

        class FakeMuse:
            def status_dict(self):
                return {"muse_name": "小雪"}

            async def stream_chat_turn(self, user_text: str, *, on_delta=None, **_kw):
                sent_prompts.append(user_text)
                if len(sent_prompts) == 1:
                    chunks = [
                        "おはよう！今日も楽しい一日にしようね。||早安！今天也要過得開開心心喔。\n",
                        "何かあったらすぐ呼んでね！||有什麼事隨時叫我喔！\n",
                        *(f"{ja}||{zh}\n" for ja, zh in more),
                    ]
                    for ch in chunks:
                        if on_delta:
                            await on_delta(ch)
                    return "".join(chunks)
                # Turn 2 back in Chinese
                if on_delta:
                    await on_delta("好喔，我切回中文跟你聊！")
                return "好喔，我切回中文跟你聊！"

        class FakeOmlx:
            async def synthesize_sentence(self, text: str, *, profile=None, language_override=None) -> bytes:
                spoken_calls.append((text, language_override))
                return b"\x01\x00" * 160

        prof = CharacterProfile(id="xiaoxue", name="小雪", engine="muse_bridge", language_mode="ja")

        class FakeProfMgr:
            @property
            def active_profile(self):
                return prof

        class FakeModelMgr:
            def resolve_for_character(self, _p):
                return ModelProfile(id="muse", name="Meta Muse", llm_provider="muse_bridge", muse_max_spoken_sentences=said_at_most)

        engine = MuseBridgeEngine(
            lambda: GatewaySettings(),
            FakeOmlx(),  # type: ignore[arg-type]
            FakeMuse(),  # type: ignore[arg-type]
            profile_mgr=FakeProfMgr(),  # type: ignore[arg-type]
            model_mgr=FakeModelMgr(),  # type: ignore[arg-type]
        )

        async def _noop(*_a, **_kw):
            pass

        cbs = EngineCallbacks(
            on_status=_noop,
            on_user_transcript=_noop,
            on_subtitle=_noop,
            on_emotion=_noop,
            on_audio_start=_noop,
            on_audio_chunk=_noop,
            on_audio_end=_noop,
            on_clear_audio=_noop,
            on_error=_noop,
            on_audio_cue=lambda t: asyncio.sleep(0, result=cues.append(t)),
        )

        # Turn 1: JA bilingual mode
        reply1, _ = await engine.handle_text_turn("早安", [], cbs)
        assert "おはよう！" in reply1
        assert "（早安！今天也要過得開開心心喔。）" in reply1
        both = [("おはよう！ 今日も楽しい一日にしようね。", "早安！今天也要過得開開心心喔。"), ("何かあったらすぐ呼んでね！", "有什麼事隨時叫我喔！"), *more]
        said = both[: said_at_most or None]
        assert spoken_calls == [(ja, "ja") for ja, _ in said]
        assert cues == [zh for _, zh in said]
        # the console shows both sentences, but only what was read aloud as spoken
        assert [line["say"] for line in for_pages(reply1)["lines"]] == [ja if (ja, zh) in said else "" for ja, zh in both]
        assert [line["show"] for line in for_pages(reply1)["lines"]] == [zh for _, zh in both]
        assert "||" in sent_prompts[0]

        # Turn 2: Switch back to ZH -> sends one-time ZH switchback hint
        prof.language_mode = "zh"
        reply2, _ = await engine.handle_text_turn("換回中文吧", [], cbs)
        assert "切回中文" in reply2
        assert "純繁體中文" in sent_prompts[1]

        # Turn 3: Subsequent ZH turn -> 100% verbatim passthrough with zero suffix!
        await engine.handle_text_turn("今天吃什麼", [], cbs)
        assert sent_prompts[2] == "今天吃什麼"

    asyncio.run(_run())
