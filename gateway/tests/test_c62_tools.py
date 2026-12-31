"""C-62: tools do what was asked once, tell the model nothing private, and never keep a conversation waiting."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app import mcp_manager as mcp
from app.mcp_manager import McpManager, McpServerCreate, McpServerUpdate, McpToolConfig, classify_tool_read_only

# A server on this computer. It counts in a file how often it was asked to do something.
SERVER = '''
import json, sys, time
what, count = sys.argv[1], sys.argv[2]
for raw in sys.stdin:
    msg = json.loads(raw)
    if msg.get("id") is None:
        continue
    if msg["method"] == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "t", "version": "1"}}
    elif msg["method"] == "tools/list":
        if what == "dies while looking" and not open(count, "a+").tell():
            open(count, "a").write("x")
            sys.exit(1)
        res = {"tools": [{"name": "add_event", "inputSchema": {"type": "object", "required": ["title"]}}]}
    else:
        open(count, "a").write("x")
        if what == "dies":
            sys.stderr.write("cannot open D:/somebody/diary.txt")
            sys.stderr.flush()
            sys.exit(1)
        if what == "says no":
            print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32602, "message": "the date is missing"}}), flush=True)
            continue
        if what == "silent":
            time.sleep(30)
        res = {"content": [{"type": "text", "text": "done" if what != "long" else "a" * 70000 + "end"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}), flush=True)
'''


@pytest.fixture
def tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable:
    """Calls the tool of a server that behaves like `what`: what the model hears, and how often it was asked."""
    script, count = tmp_path / "server.py", tmp_path / "count"
    script.write_text(SERVER, encoding="utf-8")
    monkeypatch.setattr(mcp, "MCP_SERVERS_PATH", tmp_path / "mcp_servers.json")

    def call(what: str, args: object = '{"title": "x"}', timeout: float = 8.0) -> tuple[str, int]:
        async def go() -> str:
            mgr = McpManager()
            srv = mgr.create(McpServerCreate(id="cal", name="Calendar", command="python", args=[str(script), what, str(count)]))
            await mgr.discover_tools(srv.id)
            await mgr.update("cal", McpServerUpdate(tool_states={"add_event": True}))
            name = mgr.get_tools_for_profile("qianwen")[0].full_name
            try:
                return (await mgr.call_tool(name, args, profile_id="qianwen", timeout=timeout))[1]
            finally:
                await mgr.close_all()

        said = asyncio.run(go())
        return said, len(count.read_text()) if count.exists() else 0

    return call


@pytest.mark.parametrize("what", ["dies", "silent"])
def test_a_tool_is_never_asked_twice(tool: Callable, what: str) -> None:
    said, asked = tool(what, timeout=1.5)
    assert asked == 1
    assert "不確定" in said  # it may have been done


def test_a_long_answer_arrives(tool: Callable) -> None:
    said, asked = tool("long")
    assert asked == 1 and said.startswith("aaaa")


def test_looking_for_tools_is_tried_again(tool: Callable) -> None:
    assert tool("dies while looking") == ("done", 2)  # once for the look that failed, once for the tool


def test_the_model_does_not_hear_what_a_program_wrote_when_it_stopped(tool: Callable) -> None:
    said, _ = tool("dies")
    assert "somebody" not in said and "diary" not in said


def test_the_model_hears_why_a_tool_refused(tool: Callable) -> None:
    assert "the date is missing" in tool("says no")[0]


@pytest.mark.parametrize("args", ['{"title":', '["title"]', "title", '{"when": "today"}', {}, ""])
def test_a_tool_is_not_used_with_half_of_what_was_asked(tool: Callable, args: object) -> None:
    said, asked = tool("works", args)
    assert asked == 0 and "沒有執行" in said


@pytest.mark.parametrize(
    "name, description, reads",
    [
        ("get_next_ticket", "Creates a reservation and returns its number", False),
        ("get_next_ticket", "建立預約並回傳號碼", False),
        ("get_events", "Get the events of a day. Does not change anything", True),
        ("list_updates", "Lists what was updated and created", True),
        ("search_mail", "搜尋郵件", True),
    ],
)
def test_what_only_reads(name: str, description: str, reads: bool) -> None:
    assert classify_tool_read_only(name, description) is reads


# ---- while the tools of a server are being looked for ----


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> McpManager:
    monkeypatch.setattr(mcp, "MCP_SERVERS_PATH", tmp_path / "mcp_servers.json")
    mgr = McpManager()
    mgr.create(McpServerCreate(id="home", name="Home", transport="http", url="http://192.168.1.10/mcp"))
    mgr._servers["home"].tools.extend([McpToolConfig(name="open_door", enabled=True), McpToolConfig(name="light", enabled=True)])
    return mgr


def look(hub: McpManager, meanwhile: Callable, works: bool = True) -> None:
    async def slow(*_a, **_kw):
        await meanwhile()
        if not works:
            raise RuntimeError("nobody answers")
        return {"tools": [{"name": "open_door"}, {"name": "light"}, {"name": "new"}]}

    hub._rpc = slow
    try:
        asyncio.run(hub.discover_tools("home"))
    except KeyError:
        pass


@pytest.mark.parametrize("works", [True, False])
def test_a_server_that_was_deleted_stays_deleted(hub: McpManager, works: bool) -> None:
    look(hub, lambda: hub.delete("home"), works)
    assert "home" not in hub._servers and "home" not in McpManager()._servers


@pytest.mark.parametrize("works", [True, False])
def test_what_was_switched_off_stays_off(hub: McpManager, works: bool) -> None:
    look(hub, lambda: hub.update("home", McpServerUpdate(enabled=False, allowed_profiles=["qianwen"], tool_states={"open_door": False})), works)
    now = McpManager()._servers["home"]
    assert not now.enabled and now.allowed_profiles == ["qianwen"]
    assert {t.name: t.enabled for t in now.tools if t.name != "new"} == {"open_door": False, "light": True}
    assert ("new" in {t.name for t in now.tools}) is works


def test_the_tools_of_another_address_are_not_kept(hub: McpManager) -> None:
    look(hub, lambda: hub.update("home", McpServerUpdate(url="http://192.168.1.11/mcp")))
    assert "new" not in {t.name for t in hub._servers["home"].tools}


# ---- over the network ----


@contextmanager
def website(answer: Callable[[BaseHTTPRequestHandler, dict], None]) -> Iterator[tuple[str, list]]:
    seen: list[tuple[str, dict, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a) -> None:
            pass

        def do_GET(self) -> None:
            seen.append((self.path, dict(self.headers), {}))
            answer(self, {})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
            seen.append((self.path, dict(self.headers), body))
            answer(self, body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()


def send(h: BaseHTTPRequestHandler, body: object, kind: str = "application/json") -> None:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    h.send_response(200)
    h.send_header("Content-Type", kind)
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    h.wfile.write(data)


def reply(n: object, text: str) -> dict:
    return {"jsonrpc": "2.0", "id": n, "result": {"content": [{"type": "text", "text": text}]}}


def ask(url: str, timeout: float = 5.0) -> object:
    cfg = mcp.McpServerConfig(id="x", name="x", transport="http", url=url, headers={"X-Api-Key": "secret"})
    return asyncio.run(mcp._http_mcp_request(cfg, "tools/call", {"name": "t", "arguments": {}}, timeout=timeout))


@pytest.mark.parametrize("kind", ["application/json", "text/event-stream"])
def test_the_answer_to_something_else_is_not_taken(kind: str) -> None:
    def answer(h: BaseHTTPRequestHandler, body: dict) -> None:
        said = reply(5 if body.get("id") == 2 else body.get("id"), "for somebody else")
        send(h, said if kind == "application/json" else f"data: {json.dumps(said)}\n\n".encode(), kind)

    with website(answer) as (url, _), pytest.raises(RuntimeError):
        ask(url)


def test_an_answer_counts_although_the_connection_stays_open() -> None:
    def answer(h: BaseHTTPRequestHandler, body: dict) -> None:
        if body.get("id") != 2:
            return send(h, reply(body.get("id"), ""))
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.end_headers()
        try:
            h.wfile.write(b'data: {"jsonrpc": "2.0", "method": "notifications/progress"}\n\n')
            h.wfile.write(f"data: {json.dumps(reply(2, 'done'))}\n\n".encode())
            for _ in range(100):
                h.wfile.write(b": still here\n\n")
                h.wfile.flush()
                time.sleep(0.1)
        except OSError:
            pass

    with website(answer) as (url, _):
        began = time.monotonic()
        assert ask(url)["content"][0]["text"] == "done" and time.monotonic() - began < 3


def test_nobody_waits_for_ever(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp, "HTTP_EXTRA_SEC", 0.5)

    def answer(h: BaseHTTPRequestHandler, body: dict) -> None:
        if body.get("id") != 2:
            return send(h, reply(body.get("id"), ""))
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.end_headers()
        try:
            for _ in range(80):
                h.wfile.write(b": still here\n\n")
                h.wfile.flush()
                time.sleep(0.1)
        except OSError:
            pass

    with website(answer) as (url, _):
        began = time.monotonic()
        with pytest.raises(mcp.McpNoAnswerError) as told:
            ask(url, timeout=1.0)
        assert "stdio" not in str(told.value)  # that is another kind of server
        assert time.monotonic() - began < 4


def moved_to(url: str) -> Callable:
    def answer(h: BaseHTTPRequestHandler, _body: dict) -> None:
        h.send_response(307)
        h.send_header("Location", url)
        h.send_header("Content-Length", "0")
        h.end_headers()

    return answer


def elsewhere(url: str) -> Callable:
    def answer(h: BaseHTTPRequestHandler, _body: dict) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.end_headers()
        h.wfile.write(f"event: endpoint\ndata: {url}/messages\n\n".encode())
        h.wfile.flush()
        time.sleep(1)

    return answer


@pytest.mark.parametrize("sends, path", [(moved_to, "/mcp"), (elsewhere, "/sse")])
def test_a_key_does_not_go_to_another_address(sends: Callable, path: str) -> None:
    with website(lambda h, body: send(h, reply(body.get("id"), "x"))) as (other, seen), website(sends(other)) as (url, first):
        try:
            ask(url + path, timeout=1.0)
        except Exception:
            pass
        assert first[0][1].get("X-Api-Key") == "secret"
        assert seen and all("X-Api-Key" not in {k.title() for k in headers} for _, headers, _ in seen)
