from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.config import GatewaySettings
from app.engines.anthropic_engine import AnthropicEngine
from app.engines.base import EngineCallbacks
from app.engines.hybrid_engine import HybridEngine
from app.engines.muse_engine import MuseBridgeEngine
from app.engines.omlx_engine import OmlxEngine
from app.engines.openai_compat_engine import OpenAICompatEngine
from app.engines.reply_pipeline import ReplyPipeline
from app.languages import Speech
from app.mcp_manager import ResolvedMcpTool
from app.model_profiles import ModelProfileCreate, ModelProfileManager, ModelProfileUpdate
from app.profiles import ProfileManager

TOOL_NOT_RUN = "回答已達長度上限，工具沒有執行"
TOO_LONG_TO_FINISH, TOO_LONG = "回答已達長度上限，內容不完整", "回答已達長度上限，沒有完整的內容。請提高回答長度上限。"


def _make_recorder() -> tuple[EngineCallbacks, list[tuple[str, Any]]]:
    events: list[tuple[str, Any]] = []

    async def on_status(st: str) -> None:
        events.append(("status", st))

    async def on_user_transcript(txt: str, final: bool) -> None:
        events.append(("user_transcript", (txt, final)))

    async def on_subtitle(txt: str, append: bool, final: bool) -> None:
        events.append(("subtitle", (txt, append, final)))

    async def on_emotion(emo: str) -> None:
        events.append(("emotion", emo))

    async def on_audio_start(sr: int) -> None:
        events.append(("audio_start", sr))

    async def on_audio_chunk(chunk: bytes) -> None:
        events.append(("audio_chunk", len(chunk)))

    async def on_audio_end() -> None:
        events.append(("audio_end", None))

    async def on_clear_audio() -> None:
        events.append(("clear_audio", None))

    async def on_error(msg: str) -> None:
        events.append(("error", msg))

    async def on_audio_cue(cue: str) -> None:
        events.append(("audio_cue", cue))

    async def on_watch_fallback_subtitle(txt: str) -> None:
        events.append(("watch_fallback_subtitle", txt))

    async def on_usage(u: dict[str, Any]) -> None:
        events.append(("usage", u))

    cbs = EngineCallbacks(
        on_status=on_status,
        on_user_transcript=on_user_transcript,
        on_subtitle=on_subtitle,
        on_emotion=on_emotion,
        on_audio_start=on_audio_start,
        on_audio_chunk=on_audio_chunk,
        on_audio_end=on_audio_end,
        on_clear_audio=on_clear_audio,
        on_error=on_error,
        on_audio_cue=on_audio_cue,
        on_watch_fallback_subtitle=on_watch_fallback_subtitle,
        on_usage=on_usage,
    )
    return cbs, events


class _FakeOmlxTTS:
    def __init__(self, *, pcm: bytes = b"\x01\x02" * 400, fail_exc: Exception | None = None) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self._pcm = pcm
        self._fail_exc = fail_exc

    async def synthesize_sentence(self, text: str, profile=None, language_override=None) -> bytes:
        self.calls.append((text, language_override))
        if self._fail_exc is not None:
            raise self._fail_exc
        return self._pcm


def _openai_sse_bytes(
    tokens: list[str],
    *,
    in_tok: int = 20,
    out_tok: int = 15,
    finish_reason: str = "stop",
) -> bytes:
    lines: list[str] = []
    for tok in tokens:
        chunk = {"choices": [{"delta": {"content": tok}, "finish_reason": None}]}
        lines.append(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n")
    finish_chunk = {"choices": [{"delta": {}, "finish_reason": finish_reason}]}
    lines.append(f"data: {json.dumps(finish_chunk, ensure_ascii=False)}\n\n")
    usage_chunk = {"choices": [], "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok}}
    lines.append(f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n")
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def _anthropic_sse_bytes(
    tokens: list[str],
    *,
    in_tok: int = 20,
    out_tok: int = 15,
    stop_reason: str = "end_turn",
) -> bytes:
    events: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {"usage": {"input_tokens": in_tok, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}},
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    ]
    for tok in tokens:
        events.append({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": tok}})
    events.append({"type": "message_delta", "delta": {"stop_reason": stop_reason}, "usage": {"output_tokens": out_tok}})
    events.append({"type": "message_stop"})
    return "".join(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in events).encode("utf-8")


class _FakeGeminiStream:
    def __init__(
        self,
        tokens: list[str],
        *,
        include_thought: bool = False,
        in_tok: int = 20,
        out_tok: int = 15,
        status: str = "completed",
    ) -> None:
        self._events: list[Any] = []
        if include_thought:
            self._events.append(
                SimpleNamespace(event_type="step.start", index=0, step=SimpleNamespace(type="thought"))
            )
            self._events.append(
                SimpleNamespace(
                    event_type="step.delta",
                    index=0,
                    delta=SimpleNamespace(type="thought_signature", signature="sig_1"),
                )
            )
        for tok in tokens:
            self._events.append(
                SimpleNamespace(
                    event_type="step.delta",
                    index=1,
                    delta=SimpleNamespace(type="text", text=tok),
                )
            )
        self._events.append(
            SimpleNamespace(
                event_type="interaction.complete",
                interaction=SimpleNamespace(
                    status=status,
                    usage=SimpleNamespace(total_input_tokens=in_tok, total_output_tokens=out_tok),
                    steps=[],
                ),
            )
        )

    def __aiter__(self):
        self._idx = 0
        return self

    async def __anext__(self):
        if self._idx >= len(self._events):
            raise StopAsyncIteration
        ev = self._events[self._idx]
        self._idx += 1
        return ev


class _FakeGeminiClient:
    def __init__(self, stream_factory) -> None:
        async def _create(**kwargs):
            return stream_factory(kwargs)

        self.aio = SimpleNamespace(interactions=SimpleNamespace(create=_create))


@pytest.mark.parametrize("ends", ["complete", "nothing", "error", "failed"])
def test_a_gemini_answer_counts_only_when_it_is_complete(monkeypatch: pytest.MonkeyPatch, ends: str) -> None:
    stream = _FakeGeminiStream(["[happy] 我覺得", "今天很好。"], status="failed" if ends == "failed" else "completed")
    if ends in ("nothing", "error"):
        stream._events.pop()
        stream._events.append(SimpleNamespace(event_type="interaction.status_update", status="in_progress"))
    if ends == "error":
        stream._events.append(SimpleNamespace(event_type="error", error=SimpleNamespace(code="503", message="overloaded")))
    monkeypatch.setattr(sys.modules[__name__], "_FakeGeminiStream", lambda *_a, **_kw: stream)
    if ends == "complete":
        raw, *_ = asyncio.run(_run_engine_scenario("hybrid", []))
        assert "今天很好" in raw
    else:
        with pytest.raises(Exception, match="overloaded|模型的回答中斷"):
            asyncio.run(_run_engine_scenario("hybrid", []))


async def _run_engine_scenario(
    engine_kind: str,
    tokens: list[str],
    *,
    language_mode: str = "zh",
    subtitle_language: str = "ui",
    tts_fail: Exception | None = None,
    include_gemini_thought: bool = False,
    stop_reason: str | None = None,
) -> tuple[str, str, list[tuple[str, Any]], list[tuple[str, str | None]]]:
    settings = GatewaySettings(
        dual_track_opencc=False,
        subtitle_language=subtitle_language,
        omlx_tts_min_chunk_chars=8,
        gemini_api_key="AIza-test-key",
        searxng_base_url="",
    )
    prof_mgr = ProfileManager()
    model_mgr = ModelProfileManager(settings, prof_mgr)
    fake_tts = _FakeOmlxTTS(fail_exc=tts_fail)
    cbs, events = _make_recorder()
    msgs = [{"role": "system", "content": "你是星語"}, {"role": "user", "content": "你好"}]

    if engine_kind == "omlx":
        model_mgr.update("qwen", ModelProfileUpdate(llm_search_mode="off", llm_enable_search=False))
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={"model_profile_id": "qwen", "engine": "omlx", "language_mode": language_mode}
        )
        engine = OmlxEngine(lambda: settings, profile_mgr=prof_mgr, model_mgr=model_mgr)
        engine.synthesize_sentence = fake_tts.synthesize_sentence  # type: ignore[method-assign]
        body = _openai_sse_bytes(tokens, finish_reason=stop_reason or "stop")
        engine._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
            )
        )
        engine._http_loop = asyncio.get_running_loop()
        try:
            text, emo = await engine._stream_llm_and_tts(msgs, cbs)
            return text, emo, events, fake_tts.calls
        finally:
            await engine._http_client.aclose()

    if engine_kind == "openai_compat":
        mp = model_mgr.create(
            ModelProfileCreate(
                id="oai_e8",
                name="OAI E8",
                llm_provider="openai_compat",
                llm_preset="custom",
                llm_base_url="https://api.example.test/v1",
                llm_api_key="sk-test-e8",
                llm_model="test-chat",
                llm_search_mode="off",
                llm_enable_search=False,
            )
        )
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={"model_profile_id": mp.id, "engine": "openai_compat", "language_mode": language_mode}
        )
        engine = OpenAICompatEngine(lambda: settings, fake_tts, profile_mgr=prof_mgr, model_mgr=model_mgr)  # type: ignore[arg-type]
        body = _openai_sse_bytes(tokens, finish_reason=stop_reason or "stop")
        engine._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
            )
        )
        engine._http_loop = asyncio.get_running_loop()
        try:
            text, emo = await engine._stream_llm_and_tts(msgs, cbs)
            return text, emo, events, fake_tts.calls
        finally:
            await engine._http_client.aclose()

    if engine_kind == "anthropic":
        mp = model_mgr.create(
            ModelProfileCreate(
                id="ant_e8",
                name="Ant E8",
                llm_provider="anthropic",
                llm_api_key="sk-ant-test-e8",
                llm_model="claude-haiku-4-5",
                llm_search_mode="off",
                llm_enable_search=False,
            )
        )
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={"model_profile_id": mp.id, "engine": "anthropic", "language_mode": language_mode}
        )
        engine = AnthropicEngine(lambda: settings, fake_tts, profile_mgr=prof_mgr, model_mgr=model_mgr)  # type: ignore[arg-type]
        body = _anthropic_sse_bytes(tokens, stop_reason=stop_reason or "end_turn")
        engine._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
            )
        )
        engine._http_loop = asyncio.get_running_loop()
        try:
            text, emo = await engine._stream_llm_and_tts(msgs, cbs)
            return text, emo, events, fake_tts.calls
        finally:
            await engine._http_client.aclose()

    if engine_kind == "hybrid":
        model_mgr.update(
            "gemini",
            ModelProfileUpdate(llm_model="gemini-test", llm_search_mode="off", llm_enable_search=False, voice_pipeline="shared_omlx"),
        )
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={"model_profile_id": "gemini", "engine": "hybrid", "language_mode": language_mode}
        )
        engine = HybridEngine(lambda: settings, fake_tts, profile_mgr=prof_mgr, model_mgr=model_mgr)  # type: ignore[arg-type]
        engine._cached_client = _FakeGeminiClient(
            lambda _kw: _FakeGeminiStream(
                tokens,
                include_thought=include_gemini_thought,
                status=stop_reason or "completed",
            )
        )
        engine._cached_api_key = "AIza-test-key"
        text, emo = await engine._run_gemini_interaction_with_qwen_tts("你好", msgs[:-1], cbs)
        return text, emo, events, fake_tts.calls

    raise ValueError(f"Unknown engine kind: {engine_kind}")


@pytest.mark.parametrize("engine_kind", ["omlx", "openai_compat", "anthropic", "hybrid"])
def test_e8_baseline_zh_stream_think_emotion_rp_and_tts_order(engine_kind: str):
    """E-8 baseline: all 4 engines strip think/RP tags, emit emotion, chunk sentences to TTS, and fire callbacks in order."""
    if engine_kind == "hybrid":
        tokens = ["[happy] ", "[yawn] ", "早安呀，今天天氣真不錯！", "我們一起出門散步吧。"]
    else:
        tokens = ["<thi", "nk>秘密推理過程</think>", "[happy] ", "[yawn] ", "早安呀，今天天氣真不錯！", "我們一起出門散步吧。"]

    text, emo, events, tts_calls = asyncio.run(
        _run_engine_scenario(engine_kind, tokens, include_gemini_thought=(engine_kind == "hybrid"))
    )

    assert text == "早安呀，今天天氣真不錯！我們一起出門散步吧。"
    assert emo == "happy"
    assert "秘密推理" not in text
    assert "yawn" not in text

    # TTS received two clean sentences in Chinese mode
    assert tts_calls == [
        ("早安呀，今天天氣真不錯！", "zh"),
        ("我們一起出門散步吧。", "zh"),
    ]

    # Emotions emitted once, matching happy
    emos = [v for k, v in events if k == "emotion"]
    assert emos == ["happy"]

    # Audio cues match TTS sentences in exact order
    cues = [v for k, v in events if k == "audio_cue"]
    assert cues == ["早安呀，今天天氣真不錯！", "我們一起出門散步吧。"]

    # Subtitles include streaming partials and exact final subtitle
    subs = [v for k, v in events if k == "subtitle"]
    assert subs[-1] == ("早安呀，今天天氣真不錯！我們一起出門散步吧。", False, True)
    assert all("秘密推理" not in s[0] and "yawn" not in s[0] for s in subs)

    # Lifecycle ordering: thinking -> speaking -> audio_start -> audio_cue -> audio_chunk -> audio_end -> idle. The usage does
    # not wait for the speech, which the next question can end (C-61)
    statuses = [v for k, v in events if k == "status"]
    assert statuses == ["thinking", "speaking", "idle"]
    keys = [k for k, _ in events]
    assert keys[0] == "status"
    assert keys.index("audio_start") < keys.index("audio_cue") < keys.index("audio_chunk") < keys.index("audio_end")
    assert keys.index("usage") < keys.index("audio_end")
    assert events[-1] == ("status", "idle")
    assert not any(k == "watch_fallback_subtitle" for k, _ in events)
    assert not any(k == "error" for k, _ in events)

    usage_events = [v for k, v in events if k == "usage"]
    assert len(usage_events) == 1
    expected_provider = "gemini" if engine_kind == "hybrid" else engine_kind
    assert usage_events[0]["provider"] == expected_provider
    assert usage_events[0]["input_tokens"] == 20
    assert usage_events[0]["output_tokens"] == 15


@pytest.mark.parametrize("engine_kind", ["omlx", "openai_compat", "anthropic", "hybrid"])
def test_e8_baseline_bilingual_ja_tts_and_zh_subtitles(engine_kind: str):
    """E-8 baseline: bilingual mode speaks Japanese via TTS while displaying Traditional Chinese cues & final subtitle."""
    tokens = [
        "[shy] ",
        "おはよう、ご主人様！||早安，主人！\n",
        "今日も一緒に頑張ろうね。||今天也一起加油吧。",
    ]
    text, emo, events, tts_calls = asyncio.run(
        _run_engine_scenario(engine_kind, tokens, language_mode="ja")
    )

    assert emo == "shy"
    assert text == "おはよう、ご主人様！\n（早安，主人！）\n今日も一緒に頑張ろうね。\n（今天也一起加油吧。）"
    assert tts_calls == [
        ("おはよう、ご主人様！", "ja"),
        ("今日も一緒に頑張ろうね。", "ja"),
    ]
    cues = [v for k, v in events if k == "audio_cue"]
    assert cues == ["早安，主人！", "今天也一起加油吧。"]

    subs = [v for k, v in events if k == "subtitle"]
    assert subs == [
        ("早安，主人！", False, False),
        ("今天也一起加油吧。", False, False),
        ("早安，主人！ 今天也一起加油吧。", False, True),
    ]
    assert [v for k, v in events if k == "emotion"] == ["shy"]
    assert events[-1] == ("status", "idle")


@pytest.mark.parametrize("engine_kind", ["omlx", "openai_compat", "anthropic", "hybrid"])
def test_e8_baseline_repetition_breaker_preserves_emitted_and_drops_loop(engine_kind: str):
    """E-8 baseline: repetition guard aborts mid-stream, keeps already-emitted clean sentence, and drops trailing junk."""
    tokens = [
        "[neutral] ",
        "先說一句正常而且完整的話吧。",
        "一直重複這段話啊",
        "一直重複這段話啊",
        "一直重複這段話啊",
        "一直重複這段話啊",
        "不該被讀到的尾巴句！",
    ]
    text, emo, events, tts_calls = asyncio.run(_run_engine_scenario(engine_kind, tokens))

    assert emo == "neutral"
    assert text == "先說一句正常而且完整的話吧。"
    assert "不該被讀到" not in text
    assert tts_calls == [("先說一句正常而且完整的話吧。", "zh")]
    cues = [v for k, v in events if k == "audio_cue"]
    assert cues == ["先說一句正常而且完整的話吧。"]
    subs = [v for k, v in events if k == "subtitle"]
    assert subs[-1] == ("先說一句正常而且完整的話吧。", False, True)


@pytest.mark.parametrize("engine_kind", ["omlx", "openai_compat", "anthropic", "hybrid"])
def test_e8_baseline_repetition_breaker_when_empty(engine_kind: str):
    """E-7/E-8: unified fallback sentences when repetition trips before any sentence emits (hybrid bilingual keeps cat-girl tone)."""
    loop_tokens = [
        "一直重複這段話啊",
        "一直重複這段話啊",
        "一直重複這段話啊",
        "一直重複這段話啊",
    ]
    # Non-bilingual Chinese mode: all 4 engines emit omlx's unified ZH fallback
    text_zh, _emo_zh, _ev_zh, tts_zh = asyncio.run(_run_engine_scenario(engine_kind, loop_tokens))
    assert text_zh == "啊、抱歉……剛才稍微分神了一下，可以再說一次嗎？"
    assert tts_zh == [("啊、抱歉……剛才稍微分神了一下，可以再說一次嗎？", "zh")]

    # Non-bilingual Japanese mode: all 4 engines emit omlx's unified JP fallback
    text_ja, _emo_ja, _ev_ja, tts_ja = asyncio.run(
        _run_engine_scenario(engine_kind, loop_tokens, language_mode="ja", subtitle_language="original")
    )
    assert text_ja == "あっ、すみません……少しぼーっとしてしまいました。"
    assert tts_ja == [("あっ、すみません……少しぼーっとしてしまいました。", "ja")]

    # Bilingual mode: hybrid keeps its cat-girl fallback; the other 3 use omlx's unified bilingual pair
    bilingual_loop = [
        "あああああ||啊啊啊啊啊||あああああ||啊啊啊啊啊||あああああ||啊啊啊啊啊",
    ]
    text_bi, _emo_bi, _ev_bi, tts_bi = asyncio.run(
        _run_engine_scenario(engine_kind, bilingual_loop, language_mode="ja")
    )
    if engine_kind == "hybrid":
        assert "ぼーっとしちゃったにゃ" in text_bi
        assert "分神了一下喵" in text_bi
        assert len(tts_bi) == 1 and tts_bi[0][1] == "ja"
    else:
        assert "ぼーっとしてしまいました" in text_bi
        assert "分神了一下，可以再說一次嗎？" in text_bi
        assert len(tts_bi) == 1 and tts_bi[0][1] == "ja"


@pytest.mark.parametrize("engine_kind", ["omlx", "openai_compat", "anthropic", "hybrid"])
def test_e8_baseline_tts_error_triggers_watch_fallback_and_error_callback(engine_kind: str):
    """E-8 baseline: when TTS raises, no audio events fire, watch fallback subtitle + error callback fire cleanly."""
    tokens = ["[happy] ", "今天心情很好喔，記得多喝水！"]
    text, emo, events, tts_calls = asyncio.run(
        _run_engine_scenario(engine_kind, tokens, tts_fail=RuntimeError("tts offline"))
    )

    assert text == "今天心情很好喔，記得多喝水！"
    assert emo == "happy"
    assert tts_calls == [("今天心情很好喔，", "zh"), ("記得多喝水！", "zh")]
    assert not any(k in ("audio_start", "audio_chunk", "audio_end", "audio_cue") for k, _ in events)

    fb = [v for k, v in events if k == "watch_fallback_subtitle"]
    assert fb == ["今天心情很好喔，記得多喝水！"]
    errs = [v for k, v in events if k == "error"]
    assert len(errs) == 1
    assert "tts offline" in errs[0]
    assert errs[0].startswith("語音合成失敗（仍已顯示字幕）")
    assert [v for k, v in events if k == "status"] == ["thinking", "idle"]


@pytest.mark.parametrize("engine_kind", ["omlx", "openai_compat", "anthropic", "hybrid"])
def test_e8_baseline_inferred_emotion_when_no_tag_emitted(engine_kind: str):
    """E-8 baseline: when stream emits no [emotion] tag, final emotion is inferred and emitted once before final subtitle."""
    tokens = ["太棒了！", "今天真是個超讚的好日子！"]
    text, emo, events, tts_calls = asyncio.run(_run_engine_scenario(engine_kind, tokens))

    assert text == "太棒了！今天真是個超讚的好日子！"
    assert emo == "excited"
    assert [v for k, v in events if k == "emotion"] == ["excited"]
    # Emotion is emitted BEFORE the final subtitle
    emo_idx = next(i for i, (k, _) in enumerate(events) if k == "emotion")
    final_sub_idx = next(i for i, (k, v) in enumerate(events) if k == "subtitle" and v[2] is True)
    assert emo_idx < final_sub_idx
    assert len(tts_calls) >= 1


def test_e8_baseline_anthropic_pre_search_reset_discards_preamble():
    """E-8 baseline: Anthropic server_tool_use clears pre-search text/audio buffers so only post-search answer survives."""

    async def _run() -> None:
        settings = GatewaySettings(dual_track_opencc=False, omlx_tts_min_chunk_chars=8)
        prof_mgr = ProfileManager()
        model_mgr = ModelProfileManager(settings, prof_mgr)
        mp = model_mgr.create(
            ModelProfileCreate(
                id="ant_search_e8",
                name="Ant Search E8",
                llm_provider="anthropic",
                llm_api_key="sk-ant-test-e8",
                llm_model="claude-haiku-4-5",
                llm_search_mode="native",
                llm_enable_search=True,
            )
        )
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={"model_profile_id": mp.id, "engine": "anthropic", "language_mode": "zh"}
        )
        fake_tts = _FakeOmlxTTS()
        cbs, events = _make_recorder()
        sse_events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 30}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "[thinking] 讓我先幫你查一下天氣喔！"}},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "server_tool_use", "name": "web_search"}},
            {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "[happy] 台北今天晴時多雲二十五度！"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 18}},
            {"type": "message_stop"},
        ]
        body = "".join(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in sse_events).encode("utf-8")
        engine = AnthropicEngine(lambda: settings, fake_tts, profile_mgr=prof_mgr, model_mgr=model_mgr)  # type: ignore[arg-type]
        engine._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
            )
        )
        engine._http_loop = asyncio.get_running_loop()
        try:
            text, emo = await engine._stream_llm_and_tts(
                [{"role": "system", "content": "你是小克"}, {"role": "user", "content": "台北天氣"}],
                cbs,
            )
            assert text == "台北今天晴時多雲二十五度！"
            assert "讓我先幫你查" not in text
            assert emo == "happy"
            final_subs = [v for k, v in events if k == "subtitle" and v[2] is True]
            assert final_subs == [("台北今天晴時多雲二十五度！", False, True)]
            assert any("正在聯網搜尋" in v[0] for k, v in events if k == "subtitle")
            assert ("台北今天晴時多雲二十五度！", "zh") in fake_tts.calls
        finally:
            await engine._http_client.aclose()

    asyncio.run(_run())


def test_e8_reply_pipeline_direct_reset_and_cancel_cleanup():
    """E-8 unit test: ReplyPipeline clears audio on tool reset and cancels TTS worker cleanly on error/cancel."""
    from app.engines.reply_pipeline import ReplyPipeline

    async def _run() -> None:
        fake_tts = _FakeOmlxTTS()
        cbs, events = _make_recorder()

        # 1) Tool round reset after audio started triggers on_clear_audio and resets subtitle/emotion state
        async with ReplyPipeline(
            callbacks=cbs,
            synthesize_sentence=fake_tts.synthesize_sentence,
            profile=None,
            speech=Speech(),
            to_display=lambda text, so_far: text,
            min_chunk_chars=8,
            engine_label="unit",
        ) as pipe:
            await cbs.on_status("thinking")
            assert await pipe.feed("[thinking] 讓我先幫你查一下喔！") is True
            # Yield briefly so background TTS worker starts audio on the preamble sentence
            await asyncio.sleep(0.02)
            assert pipe.audio_started is True
            await pipe.reset_for_tool_round(clear_buffers=True)
            assert pipe.audio_started is False
            assert ("clear_audio", None) in events

            assert await pipe.feed("[happy] 查到了，今天晴朗無雲！") is True
            res = await pipe.finish(stop_reason="end_turn")
            assert res.full_text == "查到了，今天晴朗無雲！"
            assert res.final_emotion == "happy"
            assert res.stop_reason == "end_turn"
            assert res.audio_started is True
            assert events[-1] == ("status", "idle")

        # 2) Exception mid-stream cancels background TTS worker cleanly without hanging
        cbs2, _ev2 = _make_recorder()
        with pytest.raises(RuntimeError, match="boom"):
            async with ReplyPipeline(
                callbacks=cbs2,
                synthesize_sentence=fake_tts.synthesize_sentence,
                profile=None,
                speech=Speech(),
                to_display=lambda text, so_far: text,
                engine_label="unit",
            ) as pipe2:
                await pipe2.feed("測試錯誤清理。")
                raise RuntimeError("boom")
        assert pipe2._worker_task is not None
        await asyncio.sleep(0)
        assert pipe2._worker_task.done()

    asyncio.run(_run())


@pytest.mark.parametrize("language_mode", ["zh", "ja"])
@pytest.mark.parametrize("engine_kind", ["omlx", "openai_compat"])
def test_what_was_said_before_a_tool_does_not_stay_with_the_answer(engine_kind: str, language_mode: str) -> None:
    before, after = {"zh": ("現在大約是三點左右喔。", "查到了，是四點喔。"), "ja": ("今は三時くらいですよ。||現在大約三點。", "四時ですよ。||是四點喔。")}[language_mode]
    said = {"zh": "查到了，是四點喔。", "ja": "四時ですよ。"}[language_mode]

    async def _run() -> None:
        settings = GatewaySettings(dual_track_opencc=False, omlx_tts_min_chunk_chars=8, searxng_base_url="")
        prof_mgr = ProfileManager()
        model_mgr = ModelProfileManager(settings, prof_mgr)
        about = {"llm_base_url": "http://192.168.1.9:8000/v1", "llm_model": "m", "llm_search_mode": "off", "llm_enable_search": False}
        mp = model_mgr.create(ModelProfileCreate(id="m1", name="M", llm_provider=engine_kind, llm_api_key="sk-test", **about))
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={"model_profile_id": mp.id, "engine": engine_kind, "language_mode": language_mode}
        )
        fake_tts = _FakeOmlxTTS()
        cbs, events = _make_recorder()
        clock = ResolvedMcpTool(
            full_name="mcp__home__time", server_id="home", server_name="時鐘", server_badge="", original_name="time", description="現在幾點",
            input_schema={"type": "object", "properties": {}}, read_only=True, est_tokens=10,
        )

        async def call_tool(*_a: Any, **_kw: Any) -> tuple[str, str]:
            assert ("clear_audio", None) in events  # it is quiet again before the tool is asked, and not only after it
            return "時鐘", "16:00"

        kw = {"profile_mgr": prof_mgr, "model_mgr": model_mgr, "mcp_mgr": SimpleNamespace(get_tools_for_profile=lambda *_a, **_k: [clock], call_tool=call_tool)}
        if engine_kind == "omlx":
            engine: Any = OmlxEngine(lambda: settings, **kw)
            engine.synthesize_sentence = fake_tts.synthesize_sentence
        else:
            engine = OpenAICompatEngine(lambda: settings, fake_tts, **kw)
        call = {"index": 0, "id": "c1", "type": "function", "function": {"name": clock.full_name, "arguments": "{}"}}
        sent: list[dict[str, Any]] = []

        async def first_round():
            yield f"data: {json.dumps({'choices': [{'delta': {'content': before + chr(10)}}]})}\n\n".encode()
            while not any(name == "audio_chunk" for name, _ in events):  # she has begun to say it
                await asyncio.sleep(0.005)
            yield f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [call]}, 'finish_reason': 'tool_calls'}]})}\n\ndata: [DONE]\n\n".encode()

        def answer(req: httpx.Request) -> httpx.Response:
            sent.append(json.loads(req.content))
            return httpx.Response(200, content=first_round() if len(sent) == 1 else _openai_sse_bytes([after]))

        engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        engine._http_loop = asyncio.get_running_loop()
        try:
            text, _ = await asyncio.wait_for(engine._stream_llm_and_tts([{"role": "user", "content": "幾點了"}], cbs), 10)
        finally:
            await engine._http_client.aclose()
        assert "三" not in text and said in text
        assert "三" not in next(v[0] for k, v in events if k == "subtitle" and v[2])
        cleared = events.index(("clear_audio", None))
        assert [v for k, v in events[cleared:] if k == "audio_cue"] and not [v for k, v in events[cleared:] if k == "audio_cue" and "三" in v]
        assert before.strip() in sent[1]["messages"][-2]["content"]  # the model still knows what it said

    asyncio.run(_run())


BEFORE, AFTER = "好的，我幫你記下明天十點看牙醫", "已經幫你記下來了喔。"


@pytest.mark.parametrize(
    ("rounds", "ends", "answer", "emotion", "says"),
    [
        (["[happy]" + BEFORE, ""], "stop", BEFORE, "happy", []),
        (["[happy]" + BEFORE, "[shy]"], "stop", BEFORE, "shy", []),
        ([BEFORE, "*smile* \u3000"], "stop", BEFORE, "neutral", []),
        ([BEFORE, "<think>嗯</think>"], "stop", BEFORE, "neutral", []),
        ([BEFORE, "<think>嗯"], "length", BEFORE, "neutral", [TOO_LONG_TO_FINISH]),
        (["[happy]" + BEFORE, "[shy]", ""], "stop", BEFORE, "happy", []),
        (["現在先看看行事曆。", "[happy]" + BEFORE, ""], "stop", BEFORE, "happy", []),  # the last thing that was said
        (["[happy]" + BEFORE, AFTER], "stop", AFTER, "neutral", []),
        (["[happy]" + BEFORE, "然後有一天"], "length", BEFORE, "happy", [TOO_LONG_TO_FINISH]),
        (["[happy]" + BEFORE, ""], "content_filter", "", "neutral", ["因內容限制，模型沒有回答"]),
        (["[happy]" + BEFORE, "喵嗚汪嗚咩嗚" * 9], "stop", "啊、抱歉……剛才稍微分神了一下，可以再說一次嗎？", "neutral", []),  # words, but only the same ones
        (["[shy]", ""], "stop", "", "neutral", ["模型沒有回答，請再試一次"]),
    ],
)
@pytest.mark.parametrize("asked", [True, False])  # or she was only touched
@pytest.mark.parametrize("translated", [False, True])
def test_what_was_said_before_a_tool_is_the_answer_when_nothing_follows(translated: bool, asked: bool, rounds: list[str], ends: str, answer: str, emotion: str, says: list[str]) -> None:
    callbacks, events = _make_recorder()
    callbacks = replace(callbacks, asked=asked)
    spoken: list[str] = []
    in_two = {BEFORE: "はい、明日の十時に歯医者さんですね。", AFTER: "もう書いておきましたよ。", "現在先看看行事曆。": "先に予定を見てみますね。", "啊、抱歉……剛才稍微分神了一下，可以再說一次嗎？": "あっ、すみません……少しぼーっとしてしまいました。"}

    async def voice(text: str, **_: Any) -> bytes:
        spoken.append(text)
        return b"\x01\x00" * 240

    async def go() -> Any:
        async with ReplyPipeline(callbacks=callbacks, profile=None, speech=Speech("ja", "zh") if translated else Speech("zh", "zh"), synthesize_sentence=voice, to_display=lambda text, *_: text) as reply:
            for n, text in enumerate(rounds):
                if n:
                    await asyncio.sleep(0.02)  # she has begun to say it
                    await reply.reset_for_tool_round()
                    spoken.clear()
                    events.append(("tool", None))
                for zh, ja in in_two.items() if translated else ():
                    text = text.replace(zh, f"{ja}||{zh}")
                for at in range(0, len(text), 5):
                    if not await reply.feed(text[at : at + 5]):
                        break
            return await reply.finish(stop_reason=ends)

    result = asyncio.run(go())
    last = events[len(events) - events[::-1].index(("tool", None)) :]
    assert result.full_text == (f"{in_two[answer]}\n（{answer}）" if translated and answer else answer) and result.final_emotion == emotion
    assert "".join(spoken) == (in_two[answer] if translated and answer else answer)
    assert "".join(v for k, v in last if k == "audio_cue") == answer
    assert [v for k, v in last if k == "subtitle" and v[2]] == [(answer, False, True)]
    assert [v for k, v in last if k == "error"] == (says if asked or ends == "content_filter" else [])
    shown = [v for k, v in last if k == "subtitle"]
    assert not answer or BEFORE not in answer or [v for v in shown if answer in v[0]][0] == (answer, False, False)
    assert ([v for k, v in events if k == "emotion"] or [None])[-1] == emotion
    sound = [k for k, _ in last if k in ("audio_start", "audio_end", "clear_audio")]
    assert sound == (["audio_start", "audio_end"] if answer else [])


@pytest.mark.parametrize("engine_kind", ["omlx", "openai_compat", "anthropic", "hybrid"])
def test_e8_interrupting_a_streaming_reply_stops_the_voice_worker(engine_kind: str, monkeypatch):
    """Interrupting while text is still streaming must stop background TTS too.

    Before E-8 the hybrid engine left it running, so leftover audio kept going to the watch.
    """

    async def _run() -> None:
        speaking = asyncio.Event()
        never = asyncio.Event()

        async def _tts_in_progress(self, text: str, profile=None, language_override=None) -> bytes:
            speaking.set()
            await never.wait()
            return self._pcm

        cbs, events = _make_recorder()

        async def _on_subtitle_stuck_on_second_token(txt: str, append: bool, final: bool) -> None:
            if any(kind == "subtitle" for kind, _ in events):
                await never.wait()
            events.append(("subtitle", (txt, append, final)))

        stuck = replace(cbs, on_subtitle=_on_subtitle_stuck_on_second_token)
        monkeypatch.setattr(_FakeOmlxTTS, "synthesize_sentence", _tts_in_progress)
        monkeypatch.setitem(globals(), "_make_recorder", lambda: (stuck, events))

        before = asyncio.all_tasks()
        turn = asyncio.create_task(
            _run_engine_scenario(engine_kind, ["[happy] ", "早安呀，今天天氣真不錯！", "我們一起出門散步吧。"])
        )
        await asyncio.wait_for(speaking.wait(), timeout=5)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        for _ in range(5):
            await asyncio.sleep(0)
        assert not (asyncio.all_tasks() - before), "voice worker is still running after the interruption"

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("engine_kind", "trunc_reason"),
    [
        ("anthropic", "max_tokens"),
        ("openai_compat", "length"),
        ("omlx", "length"),
        ("hybrid", "incomplete"),
        ("anthropic", "model_context_window_exceeded"),
        ("openai_compat", "model_length"),  # Mistral
    ],
)
def test_e7_truncated_reply_drops_unfinished_tail_across_all_engines(
    engine_kind: str,
    trunc_reason: str,
    caplog,
):
    """E-7: When output hits token limit, drop trailing unfinished fragment without punctuation and log a warning."""
    import logging

    tokens = ["[happy] ", "今天台北天氣很晴朗適合散步喔！", "不過下午可能會有點"]
    with caplog.at_level(logging.WARNING):
        text, emo, events, tts_calls = asyncio.run(
            _run_engine_scenario(engine_kind, tokens, stop_reason=trunc_reason)
        )

    assert text == "今天台北天氣很晴朗適合散步喔！"
    assert "不過下午" not in text
    assert emo == "happy"
    assert tts_calls == [("今天台北天氣很晴朗適合散步喔！", "zh")]
    final_subs = [v for k, v in events if k == "subtitle" and v[2] is True]
    assert final_subs == [("今天台北天氣很晴朗適合散步喔！", False, True)]
    assert any("Reply truncated" in rec.message for rec in caplog.records)
    assert [v for k, v in events if k == "error"] == [TOO_LONG_TO_FINISH]


@pytest.mark.parametrize(
    ("engine_kind", "trunc_reason"),
    [
        ("anthropic", "max_tokens"),
        ("openai_compat", "length"),
        ("omlx", "length"),
        ("hybrid", "incomplete"),
    ],
)
def test_e7_truncated_before_any_sentence_says_so_and_keeps_short_complete_prefix(
    engine_kind: str,
    trunc_reason: str,
):
    """E-7: Preserves short complete sentence prefix before unfinished tail; says why there is no answer if zero complete sentences remain."""

    def nothing_but(events: list[tuple[str, Any]]) -> None:
        """No sound, no words, and one reason. Like any other question without an answer."""
        assert [v for k, v in events if k == "error"] == [TOO_LONG]
        assert [v for k, v in events if k == "subtitle" and v[2] is True] == [("", False, True)]
        assert not any(k.startswith(("audio", "watch")) for k, _ in events)
        assert [k for k, _ in events].count("usage") == 1 and events[-1] == ("status", "idle")

    # 1) Short complete sentence (< 8 chars) glued before an unfinished tail -> keeps "早安！", drops tail
    text_p, _emo_p, _ev_p, tts_p = asyncio.run(
        _run_engine_scenario(engine_kind, ["[happy] ", "早安！不過下午可能"], stop_reason=trunc_reason)
    )
    assert text_p == "早安！"
    assert tts_p == [("早安！", "zh")]

    # 2) Zero complete sentences before truncation -> she does not apologize for it
    text_e, _emo_e, ev_e, tts_e = asyncio.run(
        _run_engine_scenario(engine_kind, ["今天台北的天氣其實還蠻"], stop_reason=trunc_reason)
    )
    assert text_e == "" and tts_e == []
    nothing_but(ev_e)

    # 3) Bilingual truncation: keeps complete first line, drops half-cut second line
    bi_tokens = [
        "[happy] ",
        "おはよう、ご主人様！||早安，主人！\n",
        "今日はとてもいい||今天天氣非常",
    ]
    text_bi, _emo_bi, ev_bi, tts_bi = asyncio.run(
        _run_engine_scenario(
            engine_kind,
            bi_tokens,
            language_mode="ja",
            stop_reason=trunc_reason,
        )
    )
    assert text_bi == "おはよう、ご主人様！\n（早安，主人！）"
    assert tts_bi == [("おはよう、ご主人様！", "ja")]
    assert [v for k, v in ev_bi if k == "error"] == [TOO_LONG_TO_FINISH]

    # 4) Bilingual truncated before any complete line
    text_bi_e, _emo_bi_e, ev_bi_e, tts_bi_e = asyncio.run(
        _run_engine_scenario(
            engine_kind,
            ["今日はとてもいい||今天天氣非常"],
            language_mode="ja",
            stop_reason=trunc_reason,
        )
    )
    assert text_bi_e == "" and tts_bi_e == []
    nothing_but(ev_bi_e)


@pytest.mark.parametrize(
    ("language_mode", "tokens", "kept", "says"),
    [
        ("zh", ["今天台北天氣很晴朗適合散步喔！"], "今天台北天氣很晴朗適合散步喔！", None),  # the limit was just enough
        ("zh", ["從前有一隻貓。", "牠每天都在屋頂上曬太陽，"], "從前有一隻貓。牠每天都在屋頂上曬太陽，", TOO_LONG_TO_FINISH),
        ("zh", ["從前有一隻貓。", "牠每天都在屋頂上曬太陽，", "然後有一天"], "從前有一隻貓。牠每天都在屋頂上曬太陽，", TOO_LONG_TO_FINISH),
        ("zh", ["[happy]", "*smile* "], "", TOO_LONG),
        ("zh", [""], "", TOO_LONG),
        ("ja", ["こんにちは。||你好。\n"], "こんにちは。\n（你好。）", None),
        ("ja", ["こんにちは。||你好。\n", "今日は、"], "こんにちは。\n（你好。）", TOO_LONG_TO_FINISH),
        ("ja", ["[happy]"], "", TOO_LONG),
    ],
)
def test_it_is_said_that_an_answer_was_too_long_only_when_something_is_missing(language_mode: str, tokens: list[str], kept: str, says: str | None) -> None:
    text, _, events, calls = asyncio.run(_run_engine_scenario("openai_compat", tokens, language_mode=language_mode, stop_reason="length"))
    assert text == kept and bool(calls) is bool(kept)
    assert [v for k, v in events if k == "error"] == ([says] if says else [])


@pytest.mark.parametrize(
    ("say", "text", "kept", "spoken"),
    [
        ("zh", "推薦三個地方：\n1. 台北101\n2. 故宮博物院\n3. 士林夜", "推薦三個地方：\n1. 台北101\n2. 故宮博物院", ["推薦三個地方：", "1. 台北101", "2. 故宮博物院"]),
        ("zh", "第一段已經說完了。\n\n第二段也已經說完了。然後第三", "第一段已經說完了。\n\n第二段也已經說完了。", ["第一段已經說完了。", "第二段也已經說完了。"]),
        ("zh", "這是程式碼：\n```python\nprint('hi')\nfor i in ra", "這是程式碼：\n```python\nprint('hi')", ["這是程式碼：", "```python", "print('hi')"]),
        ("zh", "好呀，聽我說。[happy]\n今天二十五度。[[1]](https://example.com/a)\n後天", "好呀，聽我說。\n今天二十五度。", ["好呀，聽我說。", "今天二十五度。"]),
        ("en", "Here are three places:\n- Taipei 101\n- The museum\n- The night", "Here are three places:\n- Taipei 101\n- The museum", ["Here are three places:", "- Taipei 101", "- The museum"]),
        ("ja", "おすすめは三つです。||推薦三個。\n一つ目は台北です。||第一個是台北。\n二つ目は||第二", "おすすめは三つです。\n（推薦三個。）\n一つ目は台北です。\n（第一個是台北。）", ["おすすめは三つです。", "一つ目は台北です。"]),
        # the gesture was cut in two for the voice, so the end is not found in the whole
        ("zh", "今天天氣很好喔，你說 *smile\nsoftly* 後天", "今天天氣很好喔，你說 *smile", ["今天天氣很好喔，", "你說 *smile"]),
    ],
)
def test_the_lines_stay_when_the_unfinished_end_is_dropped(say: str, text: str, kept: str, spoken: list[str]) -> None:
    """「台北101」 and 「2.」 became 「1012.」, on the page and for the model with the next question."""
    callbacks, events = _make_recorder()
    tts = _FakeOmlxTTS()

    async def go() -> Any:
        async with ReplyPipeline(callbacks=callbacks, profile=None, speech=Speech(say, "zh" if say == "ja" else say), synthesize_sentence=tts.synthesize_sentence, to_display=lambda text, *_: text) as reply:
            for at in range(0, len(text), 3):
                await reply.feed(text[at : at + 3])
            return await reply.finish(stop_reason="length")

    assert asyncio.run(go()).full_text == kept
    assert [said for said, _ in tts.calls] == spoken
    assert [v for k, v in events if k == "error"] == [TOO_LONG_TO_FINISH]


def test_e7_xai_responses_incomplete_max_output_tokens_drops_unfinished_tail():
    """E-7: OpenAICompatEngine xAI Responses path forwards incomplete_details.reason='max_output_tokens' to ReplyPipeline."""

    async def _run() -> None:
        settings = GatewaySettings(dual_track_opencc=False, omlx_tts_min_chunk_chars=8)
        prof_mgr = ProfileManager()
        model_mgr = ModelProfileManager(settings, prof_mgr)
        mp = model_mgr.create(
            ModelProfileCreate(
                id="xai_e7",
                name="xAI E7",
                llm_provider="openai_compat",
                llm_preset="xai",
                llm_base_url="https://api.x.ai/v1",
                llm_api_key="xai-test-key",
                llm_model="grok-4-fast-non-reasoning",
                llm_search_mode="native",
                llm_enable_search=True,
            )
        )
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={"model_profile_id": mp.id, "engine": "openai_compat", "language_mode": "zh"}
        )
        fake_tts = _FakeOmlxTTS()
        cbs, events = _make_recorder()
        xai_events = [
            {"type": "response.output_text.delta", "delta": "[happy] 今天台北天氣晴朗適合出門！"},
            {"type": "response.output_text.delta", "delta": "而且晚上可能"},
            {
                "type": "response.incomplete",
                "response": {
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "usage": {"input_tokens": 12, "output_tokens": 20},
                },
            },
        ]
        body = "".join(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in xai_events).encode("utf-8")
        engine = OpenAICompatEngine(lambda: settings, fake_tts, profile_mgr=prof_mgr, model_mgr=model_mgr)  # type: ignore[arg-type]
        engine._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
            )
        )
        engine._http_loop = asyncio.get_running_loop()
        try:
            text, emo = await engine._stream_llm_and_tts(
                [{"role": "system", "content": "你是格蘿絲"}, {"role": "user", "content": "天氣"}],
                cbs,
            )
            assert text == "今天台北天氣晴朗適合出門！"
            assert "晚上可能" not in text
            assert emo == "happy"
            assert fake_tts.calls == [("今天台北天氣晴朗適合出門！", "zh")]
            assert [v for k, v in events if k == "subtitle" and v[2] is True] == [
                ("今天台北天氣晴朗適合出門！", False, True)
            ]
        finally:
            await engine._http_client.aclose()

    asyncio.run(_run())


SAID = {
    "zh": ["今天的天氣很適合出門散步。", "我們去河邊看看那隻小貓吧。", "回家的路上買一杯熱可可。", "晚上記得早點上床睡覺喔。"],
    "en": ["The weather is lovely for a walk.", "Let us look for the cat by the river.", "We can buy some cocoa on the way.", "Go to bed early tonight, please."],
    "ja": ["今日はとてもいい天気ですね。", "川のそばの猫を見に行きましょう。", "帰りにココアを買いましょうか。", "早く寝てくださいね、また明日。"],
}


def _spoken(engine: str, say: str, silent: dict[str, Exception | None], *, acts: str = "") -> tuple[list[tuple[str, Any]], list[str]]:
    """What the watch gets, and what the page is told, when these sentences make no sound."""
    callbacks, events = _make_recorder()
    told: list[str] = []

    async def on_tts_error(message: str) -> None:
        told.append(message)

    async def voice(text: str, **_: Any) -> bytes:
        why = silent.get(text.strip(), 0)
        if why:
            raise why
        return b"" if why is None or text.strip() == acts else b"\x01\x00" * 240

    callbacks = replace(callbacks, on_tts_error=on_tts_error)
    lines = [f"{s}||{zh}\n" for s, zh in zip(SAID["ja"], SAID["zh"])] if say == "ja" else [s + (" " if say == "en" else "") for s in SAID[say]]
    lines += [acts] if acts else []

    async def pipeline() -> None:
        async with ReplyPipeline(callbacks=callbacks, profile=None, speech=Speech(say, "zh" if say == "ja" else say), synthesize_sentence=voice, to_display=lambda text, *_: text) as reply:
            for line in lines:
                await reply.feed(line)
            await reply.finish()

    async def muse() -> None:
        async def stream(_text: str, *, on_delta: Any, **_: Any) -> str:
            for line in lines:
                await on_delta(line)
            return "".join(lines)

        prof = ProfileManager().active_profile.model_copy(update={"language_mode": say})
        made = MuseBridgeEngine(
            lambda: GatewaySettings(dual_track_opencc=False, subtitle_language="zh-TW" if say == "ja" else "ui"),
            SimpleNamespace(synthesize_sentence=voice),  # type: ignore[arg-type]
            SimpleNamespace(stream_chat_turn=stream, status_dict=dict),  # type: ignore[arg-type]
            profile_mgr=SimpleNamespace(active_profile=prof),  # type: ignore[arg-type]
        )
        await made.handle_text_turn("嗨", [], callbacks)

    asyncio.run({"muse": muse, "pipeline": pipeline}[engine]())
    return events, told


@pytest.mark.parametrize("engine", ["pipeline", "muse"])
@pytest.mark.parametrize("say", ["zh", "ja", "en"])
@pytest.mark.parametrize(
    ("silent", "shown"),
    [
        ([], ["0", "1", "2", "3"]),
        ([1], ["0", "1", "12", "3"]),  # its words stay while the next one is spoken
        ([0], ["01", "2", "3"]),  # with no sound before it there is nothing yet that could show it
        ([0, 1], ["012", "3"]),
        ([3], ["0", "1", "2", "3"]),
        ([1, 2], ["0", "1", "12", "123"]),
        ([0, 2], ["01", "2", "23"]),
        ([0, 1, 2, 3], []),
    ],
)
@pytest.mark.parametrize("given_up", [False, True])  # then only the first one fails, and the others are not even tried
def test_a_sentence_that_could_not_be_spoken_is_shown(engine: str, say: str, silent: list[int], shown: list[str], given_up: bool) -> None:
    away = httpx.ConnectError("")
    events, told = _spoken(engine, say, {SAID[say][n]: None if given_up and n != silent[0] else away for n in silent})
    words, between = SAID["zh" if say == "ja" else say], "" if say == "zh" else " "
    assert [v.strip() for k, v in events if k == "audio_cue"] == [between.join(words[int(n)] for n in cue) for cue in shown]
    sound = [k for k, _ in events if k.startswith("audio")]
    fallback = [v for k, v in events if k == "watch_fallback_subtitle"]
    if shown:
        assert (sound[0], sound[-1]) == ("audio_start", "audio_end") and not fallback
        assert told == (["部分內容沒有播放語音：無法連線到語音服務"] if silent else [])
    else:
        assert not sound and len(fallback) == 1 and told == ["語音合成失敗（仍已顯示字幕）：無法連線到語音服務"]
    assert not [v for k, v in events if k == "error"] and events[-1] == ("status", "idle")


LONG = {
    "zh": ["今天下午三點左右會開始下雨所以出門的時候記得帶一把傘不然回來會淋濕喔。", "晚上的氣溫大概只有十五度所以外套也要記得穿上別像上次一樣又感冒了呀。", "如果要去夜市的話我會建議你搭捷運去因為停車場一到晚上就常常客滿了喔。", "明天早上就會放晴了到時候我們再一起去河邊散步順便看看那隻小貓好不好。"],
    "en": ["It will start to rain at about three so please take an umbrella with you.", "Tonight it will be only fifteen degrees so wear a warm jacket or a scarf.", "Take the subway to the night market because the car park is always full.", "Tomorrow it will be sunny again and then we can walk along the river."],
}


@pytest.mark.parametrize("engine", ["pipeline", "muse"])
@pytest.mark.parametrize("say", ["zh", "ja", "en"])
@pytest.mark.parametrize(
    ("silent", "shown"),
    [
        ([1], ["0", "1", "12", "3"]),  # there is room for two
        ([1, 2], ["0", "1", "12", "3"]),
        ([0, 1], ["2", "3"]),
        ([1, 2, 3], ["0", "1", "12", "23"]),
    ],
)
def test_the_sentence_that_is_spoken_is_shown_before_any_other(monkeypatch: pytest.MonkeyPatch, engine: str, say: str, silent: list[int], shown: list[str]) -> None:
    """The watch cuts off the end of what it has no room for, and that is where it stood."""
    monkeypatch.setitem(SAID, "zh", LONG["zh"])
    monkeypatch.setitem(SAID, "en", LONG["en"])
    events, told = _spoken(engine, say, {SAID[say][n]: httpx.ConnectError("") for n in silent})
    words, between = SAID["zh" if say == "ja" else say], "" if say == "zh" else " "
    assert [v.strip() for k, v in events if k == "audio_cue"] == [between.join(words[int(n)] for n in cue) for cue in shown]
    assert told == ["部分內容沒有播放語音：無法連線到語音服務"]


@pytest.mark.parametrize("engine", ["pipeline", "muse"])
def test_an_action_does_not_take_the_place_of_words_without_sound(engine: str) -> None:
    acts, words = "（揮揮手）", SAID["zh"]
    events, _ = _spoken(engine, "zh", {words[3]: httpx.ConnectError("")}, acts=acts)
    assert [v for k, v in events if k == "audio_cue"] == [*words, words[3] + acts]
    events, _ = _spoken(engine, "zh", {words[2]: httpx.ConnectError("")}, acts=acts)
    assert [v for k, v in events if k == "audio_cue"] == [words[0], words[1], words[2], words[2] + words[3], acts]


def test_what_was_said_before_a_search_is_not_missed() -> None:
    callbacks, events = _make_recorder()

    async def voice(text: str, **_: Any) -> bytes:
        if text == SAID["zh"][1]:
            raise httpx.ConnectError("")
        return b"\x01\x00" * 240

    async def go() -> None:
        async with ReplyPipeline(callbacks=callbacks, profile=None, speech=Speech("zh", "zh"), synthesize_sentence=voice, to_display=lambda text, *_: text) as reply:
            for line in SAID["zh"][:2]:
                await reply.feed(line)
            await asyncio.sleep(0.05)
            await reply.reset_for_tool_round()
            await reply.feed(SAID["zh"][2])
            await reply.finish()

    asyncio.run(go())
    assert [v for k, v in events if k == "audio_cue"] == SAID["zh"][:3]
    assert not [v for k, v in events if k == "error"]


@pytest.mark.parametrize("at", ["status", "audio_start", "audio_cue", "audio_chunk"])
@pytest.mark.parametrize("heard", [True, False])  # whether the answer after the tool can be spoken
def test_after_clear_audio_nothing_more_of_that_sentence_is_sent(at: str, heard: bool) -> None:
    """It would still be heard, and without an end the watch would stay as it is while she speaks."""
    callbacks, events = _make_recorder()
    guess, answer = SAID["zh"][:2]
    tell = getattr(callbacks, f"on_{at}")

    async def voice(text: str, **_: Any) -> bytes:
        if text == answer and not heard:
            raise httpx.ConnectError("")
        return b"\x01\x00" * 24000

    async def go() -> None:
        sending = asyncio.Event()

        async def slow(what: Any) -> None:
            await tell(what)
            if not sending.is_set():
                sending.set()
                await asyncio.sleep(0.02)

        async with ReplyPipeline(callbacks=replace(callbacks, **{f"on_{at}": slow}), profile=None, speech=Speech("zh", "zh"), synthesize_sentence=voice, to_display=lambda text, *_: text) as reply:
            await reply.feed(guess)
            await asyncio.wait_for(sending.wait(), 5)
            await reply.reset_for_tool_round()
            await asyncio.sleep(0.05)
            events.append(("tool", None))
            await reply.feed(answer)
            await reply.finish()

    asyncio.run(go())
    sound = [k for k, _ in events if k.startswith(("audio", "clear")) or k in ("tool", "watch_fallback_subtitle")]
    first = ["audio_start", "audio_cue", "audio_chunk"]
    assert sound[: sound.index("tool")] == [*first[: first.index(at) + 1 if at in first else 0], "clear_audio"]
    after = [k for k in sound[sound.index("tool") + 1 :] if k != "audio_chunk"]
    assert after == (["audio_start", "audio_cue", "audio_end"] if heard else ["watch_fallback_subtitle"])


def test_a_sentence_from_before_the_tool_can_fail_late() -> None:
    """Nothing is missing from what is heard, so nobody is told that something was."""
    callbacks, events = _make_recorder()
    guess, answer = SAID["zh"][:2]

    async def go() -> None:
        asked, failing = asyncio.Event(), asyncio.Event()

        async def voice(text: str, **_: Any) -> bytes:
            if text == guess:
                asked.set()
                await failing.wait()
                raise httpx.ConnectError("")
            return b"\x01\x00" * 24000

        async with ReplyPipeline(callbacks=callbacks, profile=None, speech=Speech("zh", "zh"), synthesize_sentence=voice, to_display=lambda text, *_: text) as reply:
            await reply.feed(guess)
            await asyncio.wait_for(asked.wait(), 5)
            await reply.reset_for_tool_round()
            failing.set()
            await reply.feed(answer)
            await reply.finish()

    asyncio.run(go())
    assert [v for k, v in events if k == "audio_cue"] == [answer]
    assert not [v for k, v in events if k == "error"]
