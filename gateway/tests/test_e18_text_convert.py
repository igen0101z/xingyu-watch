"""E-18: what a character says, and what the user said, keep their words. Simplified Chinese still becomes Traditional."""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewaySettings
from app.engines.anthropic_engine import AnthropicEngine
from app.engines.base import EngineCallbacks
from app.engines.gemini_live_engine import GeminiLiveSession
from app.engines.hybrid_engine import HybridEngine
from app.engines.muse_engine import MuseBridgeEngine
from app.engines.omlx_engine import OmlxEngine
from app.engines.openai_compat_engine import OpenAICompatEngine
from app.engines.reply_pipeline import ReplyPipeline
from app.languages import Speech
from app.main import create_app
from app.model_profiles import ModelProfileCreate
from app.protocol import pcm16_to_wav_bytes
from app.text_convert import converter

FAKE_WAV_24K = pcm16_to_wav_bytes(b"\x04\x00" * 4800, sample_rate=24000)


@pytest.mark.parametrize(
    "sentence",
    [
        "我會一直支持你的", "先把窗戶打開", "把文件交給老師", "陽台上的花開了",
        # 床, 群, 秘, 峰 and 粽 count as Simplified in OpenCC's tables, and so do 霉, 雇 and 晒
        "起床後先把窗戶打開", "把文件傳到群組裡", "這是我們的秘密，我會支持你", "他登上山峰，我們支持他", "一起包粽子，把冰箱打開",
        "麵包發霉了，把窗戶打開", "老闆雇用了新人，把文件交給他", "棉被拿出去晒，窗戶打開", "你好痴情喔，我支持你",
        # nothing here shows which script it is
        "你好", "一群人支持他", "台北", "臺北市政府", "了解", "周末", "皇后", "只要你支持我", "河水污染",
    ],
)
def test_traditional_text_is_left_alone(sentence: str) -> None:
    assert converter.available
    assert converter.to_tw_display(sentence) == sentence


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        ("这是我們的約定，把窗戶打開", "這是我們的約定，把窗戶打開"),
        ("他看着窗外，把燈打開", "他看著窗外，把燈打開"),
        ("爲什麼房間裏面這麼熱", "為什麼房間裡面這麼熱"),
    ],
)
def test_only_a_stray_character_is_replaced(written: str, shown: str) -> None:
    assert converter.to_tw_display(written) == shown


def test_simplified_becomes_what_taiwan_writes() -> None:
    assert converter.to_tw_display("软件更新好了") == "軟體更新好了"
    assert converter.to_tw_display("我以后在家里等你回来") == "我以後在家裡等你回來"
    assert converter.to_tw_display("我们在台湾的阳台上") == "我們在台灣的陽台上"
    # a piece on its own does not show the script; the reply around it does
    assert converter.to_tw_display("以后") == "以后"
    assert converter.to_tw_display("以后", "这个以后") == "以後"


@pytest.mark.parametrize(
    ("recognised", "shown"),
    [
        ("我会一直支持你的", "我會一直支持你的"), ("帮我把窗户打开", "幫我把窗戶打開"), ("把文件交给老师", "把文件交給老師"),
        ("菜单上有什么", "菜單上有什麼"), ("这个软体好难用", "這個軟體好難用"), ("晚上想吃面", "晚上想吃麵"), ("阳台上的花开了", "陽台上的花開了"), ("你在干嘛", "你在幹嘛"),
        ("把文件交給老師", "把文件交給老師"), ("陽台上的花開了", "陽台上的花開了"), ("おはよう", "おはよう"),
    ],
)
def test_what_the_user_said_keeps_its_words(recognised: str, shown: str) -> None:
    assert converter.to_tw_heard(recognised) == shown


def test_speech_still_gets_simplified() -> None:
    assert converter.to_simplified("我會一直支持你的，先把窗戶打開") == "我会一直支持你的，先把窗户打开"


def _callbacks(seen: dict[str, list[Any]]) -> EngineCallbacks:
    def keep(name: str):
        async def take(*args: Any) -> None:
            seen.setdefault(name, []).append(args)
        return take

    return EngineCallbacks(**{
        name: keep(name)
        for name in ("on_status", "on_user_transcript", "on_subtitle", "on_emotion", "on_audio_start", "on_audio_chunk",
                     "on_audio_end", "on_clear_audio", "on_error", "on_audio_cue")
    })


@pytest.mark.parametrize(
    ("pieces", "sentences"),
    [
        # models that write Simplified send 以后 and 里面 on their own, which could be Traditional as well
        (["这个", "周末", "吃面", "吧。", "以后", "住", "在", "家里", "面。"], ["這個週末吃麵吧。", "以後住在家裡面。"]),
        # 文档 is 文件 here; converting that a second time would make it 檔案
        (["这份", "文档", "写好", "了。"], ["這份文件寫好了。"]),
        (["起", "床", "後", "先", "把", "窗戶", "打開", "。", "我", "支持", "你", "一", "輩子", "。"], ["起床後先把窗戶打開。", "我支持你一輩子。"]),
    ],
)
def test_a_reply_that_arrives_in_pieces_is_judged_as_a_whole(pieces: list[str], sentences: list[str]) -> None:
    seen: dict[str, list[Any]] = {}
    spoken: list[str] = []

    async def speak(text: str, **_: Any) -> bytes:
        spoken.append(text)
        return b"\x01\x00" * 240

    async def run() -> str:
        async with ReplyPipeline(
            callbacks=_callbacks(seen), synthesize_sentence=speak, profile=None, speech=Speech(),
            to_display=converter.to_tw_display, min_chunk_chars=4,
        ) as pipe:
            for piece in pieces:
                await pipe.feed(piece)
            return (await pipe.finish(stop_reason="stop")).full_text

    assert asyncio.run(run()) == "".join(sentences)
    assert spoken == sentences
    assert [args[0] for args in seen["on_audio_cue"]] == sentences
    assert seen["on_subtitle"][-1] == ("".join(sentences), False, True)


@pytest.mark.parametrize("engine", [AnthropicEngine, HybridEngine, OmlxEngine, OpenAICompatEngine])
def test_every_engine_looks_at_the_whole_reply(engine: type) -> None:
    one = engine.__new__(engine)
    settings = GatewaySettings()
    one._get_settings = lambda: settings
    assert one._to_display("以后", "这个以后") == "以後"
    settings.dual_track_opencc = False
    assert one._to_display("这个以后", "这个以后") == "这个以后"


def test_muse_looks_at_the_whole_reply() -> None:
    class Muse:
        def status_dict(self) -> dict[str, str]:
            return {"muse_name": "Muse"}

        async def stream_chat_turn(self, _text: str, *, on_delta: Any, **_: Any) -> str:
            for piece in ("这个", "周末", "吃面", "吧，", "好不好？", "以后", "住", "在", "家里。"):
                await on_delta(piece)
            return ""

    class Voice:
        async def synthesize_sentence(self, text: str, **_: Any) -> bytes:
            spoken.append(text)
            return b"\x01\x00" * 240

    spoken: list[str] = []
    seen: dict[str, list[Any]] = {}
    settings = GatewaySettings(omlx_tts_min_chunk_chars=4)
    engine = MuseBridgeEngine(lambda: settings, Voice(), Muse())
    asyncio.run(engine.handle_text_turn("嗨", [], _callbacks(seen)))
    assert "".join(spoken) == "".join(args[0] for args in seen["on_audio_cue"]) == "這個週末吃麵吧，好不好？以後住在家裡。"
    assert seen["on_subtitle"][-1][0] == "這個週末吃麵吧，好不好？以後住在家裡。"


def test_gemini_live_keeps_the_words_of_both_sides(caplog: pytest.LogCaptureFixture) -> None:
    def said(**part: str) -> SimpleNamespace:
        words = {name: SimpleNamespace(text=text) for name, text in part.items()}
        return SimpleNamespace(server_content=SimpleNamespace(**words))

    class Google:
        async def receive(self):
            for event in (said(input_transcription="帮我把"), said(input_transcription="窗户打开"),
                          said(output_transcription="好的，这就"), said(output_transcription="打开。"), said(output_transcription="以后也"), said(output_transcription="叫我。")):
                yield event
            session._closed = True
            yield None

    seen: dict[str, list[Any]] = {}
    turns: list[tuple[str, ...]] = []

    async def finished(*turn: str) -> None:
        turns.append(turn)

    settings = GatewaySettings(gemini_live_model="gemini-live")
    session = GeminiLiveSession(lambda: settings, None, _callbacks(seen), finished)
    session._session = Google()

    async def run() -> None:
        await session._receive_loop()
        await session._finalize_turn()

    with caplog.at_level("INFO"):
        asyncio.run(run())
    assert "turn finished" in caplog.text and "窗" not in caplog.text and "叫我" not in caplog.text  # logs are kept, so not the words
    assert seen["on_user_transcript"][-1] == ("幫我把窗戶打開", True)
    assert "".join(args[0] for args in seen["on_subtitle"][:-1]) == seen["on_subtitle"][-1][0] == turns[0][1]
    assert turns[0][1].endswith("以後也叫我。")


def _start_fake_voice(seen_tts: list[str], asr_replies: list[str]) -> tuple[ThreadingHTTPServer, int]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.endswith("/audio/speech"):
                body = json.loads(raw)
                seen_tts.append(str(body.get("input") or ""))
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(FAKE_WAV_24K)))
                self.end_headers()
                self.wfile.write(FAKE_WAV_24K)
                return
            reply = asr_replies.pop(0) if asr_replies else ""
            out = json.dumps({"text": reply}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def _sse_reply(text: str) -> bytes:
    lines = [
        f"data: {json.dumps({'choices': [{'delta': {'content': piece}, 'finish_reason': None}]}, ensure_ascii=False)}\n\n"
        for piece in ("[happy] ", *text)  # one character at a time
    ]
    lines += [f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]})}\n\n", "data: [DONE]\n\n"]
    return "".join(lines).encode("utf-8")


def test_subtitle_speech_history_and_recognition_keep_the_words(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole way through a real gateway: subtitle, what is sent to be spoken, history, and speech recognition."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    seen_tts: list[str] = []
    asr_queue = ["把文件交給老師", "帮我把窗户打开"]
    srv, port = _start_fake_voice(seen_tts, asr_queue)

    replies = {
        "我會一直支持你的！": "我會一直支持你的！",
        "起床後先把窗戶打開。": "起床後先把窗戶打開。",
        "把文件交給老師。": "把文件交給老師。",
        "陽台上的花開了。": "陽台上的花開了。",
        "软件更新好了。": "軟體更新好了。",
    }
    reply_iter = iter(replies)

    app = create_app()
    app.state.openai_compat_engine._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, content=_sse_reply(next(reply_iter)), headers={"content-type": "text/event-stream"})
        )
    )

    try:
        with TestClient(app) as client:
            assert client.post(
                "/api/config",
                json={
                    "dual_track_opencc": True,
                    "shared_voice_provider": "openai_audio",
                    "shared_voice_asr_base_url": f"http://127.0.0.1:{port}/v1",
                    "shared_voice_tts_base_url": f"http://127.0.0.1:{port}/v1",
                    "memory_embedding_provider": "none",
                    "memory_auto_extract": False,
                },
            ).status_code == 200
            mp = app.state.model_mgr.create(
                ModelProfileCreate(
                    id="e18_m",
                    name="E18M",
                    llm_provider="openai_compat",
                    llm_base_url="https://api.example.test/v1",
                    llm_api_key="sk-e18",
                    llm_model="e18-chat",
                    llm_search_mode="off",
                    llm_enable_search=False,
                    voice_pipeline="shared_omlx",
                )
            )
            assert client.post("/api/profiles", json={"id": "e18_c", "name": "測試角", "model_profile_id": mp.id}).status_code == 200
            assert client.post("/api/profiles/e18_c/activate").status_code == 200

            with client.websocket_connect("/ws/monitor") as mon_ws:
                _ = mon_ws.receive_json()  # welcome
                for idx, shown in enumerate(replies.values()):
                    res = client.post("/api/send-text", json={"text": f"測試 {idx}"}).json()
                    assert (res["ok"], res["reply"]) == (True, shown)
                    final_sub = ""
                    for _ in range(60):
                        msg = mon_ws.receive()
                        if msg.get("text"):
                            ev = json.loads(msg["text"])
                            if ev.get("type") == "subtitle" and ev.get("final") is True:
                                final_sub = ev["text"]
                            if ev.get("type") == "affection_updated":
                                break
                    assert final_sub == shown

            # Qwen3-TTS gets Simplified, but the same words
            assert [t.rstrip("！。!.") for t in seen_tts] == ["我会一直支持你的", "起床后先把窗户打开", "把文件交给老师", "阳台上的花开了", "软体更新好了"]
            history = client.get("/api/history?profile_id=e18_c").json()["messages"]
            assert [m["text"] for m in history if m["role"] == "assistant"] == list(replies.values())

            pcm = b"\x00\x08" * 8000
            assert asyncio.run(app.state.voice_service.transcribe(pcm)) == "把文件交給老師"
            assert asyncio.run(app.state.voice_service.transcribe(pcm)) == "幫我把窗戶打開"
    finally:
        srv.shutdown()
        srv.server_close()
