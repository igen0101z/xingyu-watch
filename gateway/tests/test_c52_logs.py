"""C-52: logs are kept by Docker and systemd, and people paste them into bug reports. What was said does not belong there."""
from __future__ import annotations

import asyncio
import json
import logging
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from threading import Thread

import pytest
from fastapi.testclient import TestClient
from test_e19_memory_extraction import _build_extractor, _make_history

from app.main import create_app  # it sets up what is written down
from app.memory_store import MemoryStore
from app.model_profiles import LLMHTTPError
from app.web_search import searxng_search


@pytest.mark.parametrize("name, bad", [
    ("mcp_servers.json", {"servers": [{"id": "mail", "name": "Mail", "transport": "http", "url": "http://x/mcp", "headers": "Bearer my-private-key"}]}),
    ("model_profiles.json", {"model_profiles": {"qwen": {"name": "Qwen", "llm_api_key": ["my-private-key"]}}}),
    ("runtime_config.json", {"omlx_api_key": ["my-private-key"]}),
])
def test_a_key_in_a_damaged_file_is_not_written_down(caplog: pytest.LogCaptureFixture, isolate_gateway_data_dir, name: str, bad: dict) -> None:
    (isolate_gateway_data_dir / name).write_text(json.dumps(bad), encoding="utf-8")
    with caplog.at_level(logging.INFO), TestClient(create_app()):
        pass
    assert "my-private-key" not in caplog.text and any(r.levelno >= logging.WARNING for r in caplog.records)


@pytest.mark.parametrize("status", [200, 500])
def test_a_web_search_is_not_written_down(caplog: pytest.LogCaptureFixture, status: int) -> None:
    asked = []

    class Search(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(status, "cannot look for my-private-question" if status == 500 else None)
            self.end_headers()
            self.wfile.write(b'{"results": []}')

        def log_message(self, *_: object) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Search) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        with caplog.at_level(logging.INFO):
            answer = asyncio.run(searxng_search(f"http://127.0.0.1:{server.server_port}", "my-private-question"))
        server.shutdown()
    assert answer["ok"] is (status == 200) and "my-private-question" in asked[0]
    assert "my-private-question" not in caplog.text
    assert ("SearXNG query failed" in caplog.text) is (status == 500)  # what went wrong still is


# ---- conversations: what was said, what a service says about it, what is remembered ----

SECRET, HERS = "我的秘密是藍色大象", "她說了綠色企鵝"
UNSAID = (SECRET, HERS, "绿色企鹅")  # as it is sent to the speech service


@pytest.fixture
def service():
    """A model and speech service. `answer` says what it does with a question; like many real ones, it repeats what was
    sent to it when it reports an error."""
    does: dict[str, object] = {"chat": lambda sent: (200, "")}

    class Service(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            does.setdefault("searches", []).append(self.path)
            self.give(200, '{"results": [], "data": [{"id": "m"}]}', "application/json")

        def do_POST(self) -> None:
            sent = json.loads(self.rfile.read(int(self.headers["content-length"])))
            if "speech" in self.path:
                self.give(400, json.dumps({"error": {"message": f"cannot say {sent.get('input')}"}}, ensure_ascii=False), "application/json")
                return
            status, body = does["chat"](sent)
            self.give(status, body, "text/event-stream" if status == 200 and body.startswith("data") else "application/json")

        def give(self, status: int, body: str, ctype: str) -> None:
            self.send_response(status)
            self.send_header("content-type", ctype)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Service)
    Thread(target=server.serve_forever, daemon=True).start()
    yield does, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def stream(*events: object) -> str:
    return "".join(f"data: {e if isinstance(e, str) else json.dumps(e, ensure_ascii=False)}\n\n" for e in events)


def words(text: str, ends: str | None = None) -> dict:
    return {"choices": [{"delta": {"content": text}, "finish_reason": ends}]}


def asked(sent: dict) -> str:
    return json.dumps(sent["messages"][-1]["content"], ensure_ascii=False)


def refuses(status: int):
    return lambda sent: (status, json.dumps({"error": {"message": f"cannot read {asked(sent)}"}}, ensure_ascii=False))


def breaks_off(sent: dict) -> tuple[int, str]:
    if "system" in sent:  # Anthropic
        return 200, stream({"type": "error", "error": {"message": f"cannot read {asked(sent)}"}})
    return 200, stream(words("好"), {"error": {"message": f"cannot read {asked(sent)}", "code": 503}})


def is_cut(_sent: dict) -> tuple[int, str]:
    return 200, stream(words(f"[happy] 好。{HERS}的時候", "length"), "[DONE]")


def says_why(sent: dict) -> tuple[int, str]:
    return 200, stream(words("[happy] 好。", f"enough of {asked(sent)}"), "[DONE]")


def answers(_sent: dict) -> tuple[int, str]:
    return 200, stream(words(f"[happy] {HERS}。", "stop"), "[DONE]")


def searches(sent: dict) -> tuple[int, str]:
    if sent["messages"][-1]["role"] == "tool":
        return answers(sent)
    call = {"index": 0, "id": "1", "function": {"name": "web_search", "arguments": json.dumps({"query": SECRET})}}
    return 200, stream({"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}, "[DONE]")


CASES = [(p, c) for p in ("omlx", "openai_compat") for c in (refuses(400), refuses(500), breaks_off, is_cut, says_why, answers, searches)]
CASES += [("anthropic", refuses(400)), ("anthropic", breaks_off)]


@pytest.mark.parametrize("provider, does_what", CASES, ids=lambda v: getattr(v, "__qualname__", v).split(".")[0])
def test_a_conversation_is_not_written_down(caplog: pytest.LogCaptureFixture, service, provider: str, does_what) -> None:
    does, url = service
    does["chat"] = does_what
    with TestClient(create_app()) as client:
        client.post("/api/config", json={
            "memory_embedding_provider": "none", "memory_auto_extract": False, "searxng_base_url": url,
            "shared_voice_provider": "openai_audio", "shared_voice_tts_base_url": f"{url}/v1", "shared_voice_asr_base_url": f"{url}/v1",
        })
        made = client.post("/api/model-profiles", json={
            "name": "m", "llm_provider": provider, "llm_base_url": f"{url}/v1", "llm_model": "m", "llm_api_key": "test", "llm_search_mode": "searxng",
        }).json()
        client.post("/api/profiles/qianwen", json={"model_profile_id": made["model_profile"]["id"]})
        caplog.clear()
        caplog.set_level(logging.DEBUG, logger="watchbot")
        answer = client.post("/api/send-text", json={"text": SECRET}).json()
        with client.websocket_connect("/ws/monitor") as ws:
            ws.send_json({"type": "text", "text": SECRET})
            while (msg := ws.receive_json()).get("state") != "idle" or msg.get("type") != "status":
                pass
    assert answer["ok"] is (does_what in (is_cut, says_why, answers, searches)), answer
    if does_what is searches:
        assert "searches" in does, "nothing was searched"
    assert not any(words in caplog.text for words in UNSAID), [r.getMessage()[:200] for r in caplog.records]
    if not answer["ok"]:
        assert any(r.levelno >= logging.WARNING for r in caplog.records)  # that it went wrong still is


@pytest.mark.parametrize("status", [400, 500])
def test_what_is_remembered_is_not_written_down(caplog: pytest.LogCaptureFixture, tmp_path, status: int) -> None:
    caplog.set_level(logging.DEBUG, logger="watchbot")
    store = MemoryStore(db_path=tmp_path / "memory.db")
    one = b"\0\0\x80\x3f"
    for text in (SECRET, f"{SECRET}喔", f"不是{SECRET}"):
        store.add_memory(text, embedding=one, embedding_model="m", semantic_dedup_threshold=0.9)
    assert len(store.list_memories()) == 2

    async def refused(prompt: str, mp=None) -> str:
        raise LLMHTTPError(status, f"cannot read {prompt}")

    (tmp_path / "2").mkdir()
    _, extractor = _build_extractor(tmp_path / "2", _make_history([(SECRET, HERS)]), refused)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is False
    assert SECRET not in caplog.text and HERS not in caplog.text, [r.getMessage()[:200] for r in caplog.records]
