"""C-89: known problems that are fixed before the Windows app."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import fields
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from test_c13_one_conversation import Line, World, world  # noqa: F401
from test_c61_kept_and_refused import SEARCHES, Talk, read, service, talk  # noqa: F401
from test_reply_pipeline import _make_recorder
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from app.config import GatewaySettings, RuntimeConfigUpdate
from app.embeddings import EmbeddingClient, unpack_embedding
from app.engines.reply_pipeline import ReplyPipeline
from app.languages import Speech
from app.main import create_app, without_keys
from app.mcp_manager import ResolvedMcpTool
from app.usage_billing import AnswerUsage, estimate_messages_tokens, estimate_tokens_for_text

# ---- the packages ----

REPO = Path(__file__).resolve().parents[2]
SYSTEMS = {  # one list for all of them. What they say of themselves:
    "Windows": {"sys_platform": "win32", "platform_system": "Windows", "os_name": "nt", "platform_machine": "AMD64"},
    "Linux": {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix", "platform_machine": "x86_64"},
    "Linux on ARM": {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix", "platform_machine": "aarch64"},
    "macOS": {"sys_platform": "darwin", "platform_system": "Darwin", "os_name": "posix", "platform_machine": "arm64"},
}
LEFT_OUT = {"uvloop": {"Windows"}, "httpx2-jsfetch": set(SYSTEMS)}  # cannot be installed there. Every other package is, everywhere


def name(one: Requirement) -> str:
    return re.sub(r"[-_.]+", "-", one.name).lower()


def packages(path: Path) -> list[Requirement]:
    return [Requirement(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]


def about(folder: str, system: str, oldest: bool) -> dict[str, str]:
    """For the Python that was tested, or the oldest one that is still used, whichever one runs the tests."""
    made_for = re.search(r"--python-version (\S+)", (REPO / folder / "requirements.txt").read_text(encoding="utf-8"))[1]
    python = made_for if oldest else re.search(r"^FROM python:(\d+\.\d+)", (REPO / folder / "Dockerfile").read_text(encoding="utf-8"), re.M)[1]
    return {**SYSTEMS[system], "python_version": python, "python_full_version": f"{python}.0", "implementation_name": "cpython", "platform_python_implementation": "CPython"}


def installed(folder: str, system: str, oldest: bool) -> dict[str, str]:
    """The packages and their versions."""
    here = [one for one in packages(REPO / folder / "requirements.txt") if one.marker is None or one.marker.evaluate(about(folder, system, oldest))]
    assert all(re.fullmatch(r"==[\w.]+", str(one.specifier)) for one in here) and len({name(one) for one in here}) == len(here)
    return {name(one): str(one.specifier)[2:] for one in here}


@pytest.mark.parametrize("folder", ["gateway", "voice-cpu"])
@pytest.mark.parametrize("system", SYSTEMS)
@pytest.mark.parametrize("oldest", [False, True], ids=["tested", "oldest"])
def test_every_package_is_installed_in_the_version_that_was_tested(folder: str, system: str, oldest: bool) -> None:
    """Each installation took the newest of that day, so nobody had what was tested."""
    exact = installed(folder, system, oldest)
    for one in packages(REPO / folder / "requirements.in"):
        assert one.specifier.contains(exact[name(one)]), one
    assert exact.keys() == {who for one in packages(REPO / folder / "requirements.txt") if system not in LEFT_OUT.get(who := name(one), ())}


@pytest.mark.parametrize("folder", ["gateway", "voice-cpu"])
@pytest.mark.parametrize("system", SYSTEMS)
@pytest.mark.parametrize("oldest", [False, True], ids=["tested", "oldest"])
def test_what_a_package_needs_is_in_the_list_too(folder: str, system: str, oldest: bool) -> None:
    """Otherwise everybody gets the newest one of that again. What a package needs is only known when it is installed here in the
    very same version: on GitHub that is every package of the Gateway."""
    exact, env = installed(folder, system, oldest), about(folder, system, oldest)
    asked = [(name(one), frozenset(one.extras)) for one in packages(REPO / folder / "requirements.in")] + [(who, frozenset()) for who in exact]
    for who, extras in asked:  # it grows
        try:
            here = metadata.distribution(who)
        except metadata.PackageNotFoundError:
            continue
        if who not in exact or here.version != exact[who]:
            continue
        assert SpecifierSet(here.metadata.get("Requires-Python") or "").contains(env["python_full_version"]), f"{who} cannot be installed with it"
        for one in map(Requirement, here.requires or []):
            if one.marker is None or any(one.marker.evaluate({**env, "extra": extra}) for extra in ("", *extras)):
                assert name(one) in exact and one.specifier.contains(exact[name(one)], prereleases=True), f"{who} needs {one}"
                if (more := (name(one), frozenset(one.extras))) not in asked:
                    asked.append(more)


# ---- the key in the log (C-59) ----


def test_a_key_in_an_address_does_not_stand_in_the_log(capsys: pytest.CaptureFixture[str]) -> None:
    """Programs of other people connect that way. The log of the Windows app is a file that is sent along with a report."""
    key = "it's-my-private-key"
    app = create_app()
    app.state.config_mgr.update(RuntimeConfigUpdate(watchbot_access_token=key))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port))  # the log as it is when nobody sets anything
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        for path in (f"ws/monitor?token={key}", f"ws/watch?device=mine&token={key}", f"ws/monitor?device=mine&to%6Ben={key}"):
            with connect(f"ws://127.0.0.1:{port}/{path}", proxy=None) as ws:
                assert json.loads(ws.recv())["type"] == "welcome"
        with pytest.raises(InvalidStatus):
            connect(f"ws://127.0.0.1:{port}/ws?token={key}", proxy=None)
        for name in ("token", "access_token", "api_key", "key", "X-WatchBot-Token"):  # it does not work here, but people try
            assert httpx.get(f"http://127.0.0.1:{port}/api/config?{name}={key}&refresh=1", trust_env=False).status_code == 401
    finally:
        server.should_exit = True
        thread.join(10)
    log = capsys.readouterr()
    lines = [line for line in (log.out + log.err).splitlines() if "127.0.0.1" in line and "?" in line]
    assert len(lines) == 9 and "private-key" not in log.out + log.err, lines
    assert all("=*** " in line or "=***&refresh=1 " in line or '=***"' in line for line in lines), lines  # everything else still stands there
    assert any("/ws/watch?device=mine&token=***" in line for line in lines)


def in_the_log(address: Any) -> Any:
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:5", "GET", address, "1.1", 200), None)
    assert without_keys(record)
    return record.args[2]


@pytest.mark.parametrize("name", [
    "token", "TOKEN", "to%6Ben", "%74%6f%6b%65%6e", "access_token", "accesstoken", "accessToken", "X-WatchBot-Token", "auth.token", "ticket", "ti%63ket",
    "key", "api_key", "api%5Fkey", "apikey", "apiKey", "APIKEY", "x-goog-api-key", "client_secret", "password", "new+password", "token%5B%5D", "token2", "mytoken", "access-key", "secretKey",
    "a_name_that_is_much_longer_than_twenty_letters_token",
])  # fmt: skip
def test_a_name_that_stands_for_a_secret_is_known(name: str) -> None:
    assert in_the_log(f"/x?{name}=it's-mine") == f"/x?{name}=***"
    assert in_the_log(f"/x?v=1&{name}=it's-mine&{name}=mine?too&refresh=1") == f"/x?v=1&{name}=***&{name}=***&refresh=1"
    assert in_the_log(f"/x?next=/y?{name}=it's-mine&v=1") == f"/x?next=/y?{name}=***&v=1"


@pytest.mark.parametrize("address", [
    "/x?monkey=1&hotkey=2&keyboard=3&turkey=4", "/x?tokens_used=5&keyword=6&secretary=7&passwords_shown=8", "/x?mon%6Bey=1", "/api/rigs/token=/key?v=1",
    "/x?token", "/x?token=&v=1", "/x?=1&&==&?", "/x?%=1&%zz=2&%ff%fe=3", "/", "", None, 5, b"/x?token=1",
])  # fmt: skip
def test_everything_else_in_an_address_stays(address: Any) -> None:
    assert in_the_log(address) == address


def test_a_long_address_does_not_stop_anything() -> None:
    """It is looked at with every request, and anybody can send one."""
    began = time.perf_counter()
    for part in ("?", "&", "=", "%", "?a", "?a=", "&key", "key=", "?key=", "token", "1", "%74", "?token=a?"):
        in_the_log("/x?" + part * (64_000 // len(part)))
    assert time.perf_counter() - began < 2


# ---- two places where she is heard ----


@pytest.mark.parametrize("asked", ["at a page that is closed", "by HTTP"])
@pytest.mark.parametrize("then", ["text", "aloud", "pat"])
def test_the_last_answer_ends_at_every_page_that_plays_it(world: World, asked: str, then: str) -> None:  # noqa: F811
    world.client.post("/api/config", json={"affection_pet_voice_enabled": True})
    world.turns["seconds"] = 20.0
    with world.line() as stays:
        if asked == "by HTTP":
            world.client.post("/api/send-text", json={"text": "第一題"})
        else:
            with world.line() as closed:
                closed.send("text", text="第一題")
                closed.until("chat_message:回答")
                closed.now()
        stays.until("sound")
        assert world.wait_until_said(2) == ["第一題", "回答"]
        assert "clear_audio" not in stays.now()
        world.turns["seconds"] = 0.02
        if then == "pat":  # she is still speaking, so she says nothing to it
            stays.send("pet")
            assert not {"audio_start", "clear_audio"} & set(stays.now()) and len(world.turns["asked"]) == 1
            return
        if then == "aloud":
            stays.speak()
        else:
            stays.send("text", text="第二題")
        assert "audio_start" not in stays.until("clear_audio")
        assert len(world.wait_until_said(4)) == 4


def test_a_pat_in_the_page_does_not_stop_the_watch(world: World) -> None:  # noqa: F811
    world.client.post("/api/config", json={"affection_pet_voice_enabled": True})
    with world.line("watch") as watch, world.line() as page:  # the page shows what the watch says, and does not play it
        world.turns["seconds"] = 20.0
        watch.send("text", text="第一題")
        watch.until("sound")
        assert world.wait_until_said(2) == ["第一題", "回答"]
        world.turns["seconds"] = 0.02
        watch.now()
        page.send("pet")
        page.until("audio_start")
        assert "pet" in (told := watch.now()) and "clear_audio" not in told


@pytest.mark.parametrize("speaker", ["watch", "monitor"])
def test_what_was_answered_during_a_recording_ends_when_that_is_answered(world: World, speaker: str) -> None:  # noqa: F811
    with world.line(speaker) as speaks, world.line() as writes:
        speaks.send("audio_start", sample_rate=16000)
        speaks.ws.send_bytes(b"\x00\x20" * 8000)
        speaks.until("status:listening")
        world.turns["seconds"] = 20.0
        writes.send("text", text="寫的")
        writes.until("sound")
        assert world.wait_until_said(2) == ["寫的", "回答"]
        writes.now()
        world.turns["seconds"] = 0.02
        speaks.send("audio_end")
        assert "audio_start" not in writes.until("clear_audio")
        assert "clear_audio" not in writes.until("audio_start")  # told once, however many play it
        assert world.wait_until_said(4) == ["寫的", "回答", "說的話", "回答"]


def test_clearing_another_conversation_does_not_stop_her(world: World) -> None:  # noqa: F811
    """A page that plays an answer may have talked with somebody else itself."""
    with world.line() as one, world.line() as two:
        two.send("text", text="問甲")
        two.until("chat_message:回答")
        two.send("set_profile", profile_id="b")
        two.until("status:idle")
        world.turns["seconds"] = 20.0
        one.send("text", text="問乙")
        two.until("sound")
        two.until("status:idle")
        one.until("chat_message:回答")
        one.now()
        world.client.post("/api/history/clear?profile_id=a")
        assert "clear_audio" not in two.now() + one.now()


@pytest.mark.parametrize("what", ["a recording", "what she says to a shake", "what she would say to it"])
def test_what_is_stopped_at_the_watch_goes_on_at_the_page(world: World, what: str) -> None:  # noqa: F811
    """Only the watch sends `interrupt`: for what it plays or records itself. What a page still says was asked for after the
    recording had begun, and a shake lets it go on."""
    with world.line("watch") as watch, world.line() as page:
        if what == "a recording":
            watch.send("audio_start", sample_rate=16000)
            page.until("status:listening")
        world.turns["seconds"] = 20.0
        page.send("text", text="問題")
        page.until("sound")
        assert world.wait_until_said(2) == ["問題", "回答"]
        if what != "a recording":
            world.turns["think"] = 4.0 if "would" in what else 0.0
            watch.send("shake", voice_reply=True)
            watch.until("status:thinking" if "would" in what else "sound")
        watch.now()
        page.now()
        watch.send("interrupt")
        assert "clear_audio" in watch.until("status:idle")
        told = page.now()
        assert "clear_audio" not in told and told[-2:] == ["audio_end", "status:idle"]  # her mouth may have moved for the watch there
        world.turns.update(seconds=0.02, think=0.0)
        page.send("text", text="下一題")
        assert "audio_start" not in page.until("clear_audio")  # she was still speaking


@pytest.mark.parametrize("what", ["a question", "a recording", "a program", "another character", "a fresh start"])
def test_a_watch_that_was_still_playing_hears_that_it_is_over(world: World, what: str) -> None:  # noqa: F811
    """It puts `idle` aside while it plays and forgets it with `clear_audio`. So it stayed at "speaking", kept the screen on,
    and took the next press for "stop"."""
    world.turns["seconds"] = 20.0
    with world.line("watch") as watch, world.line() as page:
        watch.send("text", text="問題")
        watch.until("sound")
        assert world.wait_until_said(2) == ["問題", "回答"]
        watch.now()
        world.turns["seconds"] = 0.02
        if what == "a question":
            page.send("text", text="下一題")
        elif what == "a recording":
            page.send("audio_start", sample_rate=16000)
        elif what == "a program":
            world.client.post("/api/send-text", json={"text": "下一題", "source": "web"})
        elif what == "another character":
            page.send("set_profile", profile_id="b")
        else:
            world.client.post("/api/history/clear")
        told = watch.until("status:idle")
        assert told[-2:] == ["clear_audio", "status:idle"] and "status:listening" not in told


def test_a_watch_that_asks_again_is_not_told_that_it_is_over(world: World) -> None:  # noqa: F811
    world.turns["seconds"] = 20.0
    with world.line("watch") as watch:
        watch.send("text", text="問題")
        watch.until("sound")
        assert world.wait_until_said(2) == ["問題", "回答"]
        watch.now()
        watch.send("audio_start", sample_rate=16000)
        assert "status:idle" not in watch.until("status:listening")


@pytest.mark.parametrize("speaker", ["watch", "monitor"])
def test_the_last_character_has_finished_where_the_next_one_was_chosen(world: World, speaker: str) -> None:  # noqa: F811
    """It falls silent by itself there, but what was still on its way came after that. And the next one did not answer when
    she was stroked, as if she were the one who still speaks."""
    world.client.post("/api/config", json={"affection_pet_voice_enabled": True})
    world.turns["seconds"] = 20.0
    with world.line(speaker) as here:
        here.send("text", text="問甲")
        here.until("sound")
        assert world.wait_until_said(2) == ["問甲", "回答"]
        here.now()
        here.send("set_profile", profile_id="b")
        assert "clear_audio" in here.until("profile_changed")
        here.until("status:idle")
        here.send("pet")
        assert "sound" in here.until("status:idle")


def test_the_pages_do_not_wait_for_a_slow_watch(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """They heard that the last answer is over when the next one was already playing, and stopped that."""
    from app import context

    hub, send = world.client.app.state.hub, context.send_in_time

    async def slow(ws: Any, payload: Any, hub_: Any = None) -> bool:
        if hub.has_watch(ws) and isinstance(payload, dict) and payload["type"] == "clear_audio":
            await asyncio.sleep(1.5)
        return await send(ws, payload, hub_)

    monkeypatch.setattr(context, "send_in_time", slow)
    world.turns["until_stopped"] = ("第一題",)
    with world.line("watch") as watch, world.line() as page:
        watch.send("text", text="第一題")
        page.until("status:thinking")
        page.send("text", text="第二題")
        seen = page.until("audio_start")
        assert "clear_audio" in seen
        page.until("chat_message:回答")
        time.sleep(1)
        assert "clear_audio" not in page.now()


# ---- an embedding service that leaves something out ----


@pytest.mark.parametrize("provider", ["omlx", "openai_compat", "gemini"])
@pytest.mark.parametrize("gives", [[0, 1, 2], [2, 0, 1], [1, 2], [0], [0, 1, 2, 3]])
def test_a_meaning_is_never_kept_with_another_text(provider: str, gives: list[int]) -> None:
    def answer(_request: httpx.Request) -> httpx.Response:
        data = [{"index": i, "embedding": [float(i == n) for n in range(4)]} for i in gives]
        return httpx.Response(200, json={"data": data, "embeddings": [{"values": d["embedding"]} for d in data]})

    async def run() -> tuple[list[Any], list[Exception]]:
        settings = GatewaySettings(memory_embedding_provider=provider, memory_embedding_base_url="http://10.0.0.5:11434", memory_embedding_model="m", gemini_api_key="test")
        client, failures = EmbeddingClient(lambda: settings), []
        client._http_client, client._http_loop = httpx.AsyncClient(transport=httpx.MockTransport(answer)), asyncio.get_running_loop()
        blobs, _ = await client.embed_batch(["甲", "", "乙", "丙"], failures=failures)
        return [blob and unpack_embedding(blob).index(1.0) for blob in blobs], failures

    kept, failures = asyncio.run(run())
    if len(gives) == 3:
        in_order = gives if provider == "gemini" else sorted(gives)  # Gemini has no numbers, only the order
        assert kept == [in_order[0], None, *in_order[1:]] and not failures
    else:
        assert kept == [None] * 4 and str(failures[0]) == "語意比對服務傳回的結果數量錯誤"


@pytest.mark.parametrize("provider", ["omlx", "openai_compat"])
@pytest.mark.parametrize("numbers, right", [
    ([0, 2, 2], False), ([0, 0, 1], False), ([1, 2, 3], False), ([0, 1, -1], False), ([0, 1, 3], False),
    ([0, 0, 0], True), (["", "", ""], True), ([2, 1, 0], True), (["1", "0", "2"], True),
    (["", 1, 2], True),  # a service can leave out what is zero
    (["", 1, 1], False),
])  # fmt: skip
def test_the_numbers_of_the_meanings_have_to_be_right(provider: str, numbers: list[Any], right: bool) -> None:
    """As many as there are texts, and still one of them was kept with another text. Without numbers the order counts."""
    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"embedding": [float(n == at) for n in range(3)]} | ({} if i == "" else {"index": i}) for at, i in enumerate(numbers)]})

    async def run() -> tuple[list[Any], list[Exception]]:
        settings = GatewaySettings(memory_embedding_provider=provider, memory_embedding_base_url="http://10.0.0.5:11434", memory_embedding_model="m")
        client, failures = EmbeddingClient(lambda: settings), []
        client._http_client, client._http_loop = httpx.AsyncClient(transport=httpx.MockTransport(answer)), asyncio.get_running_loop()
        blobs, _ = await client.embed_batch(["甲", "乙", "丙"], failures=failures)
        return [blob and unpack_embedding(blob).index(1.0) for blob in blobs], failures

    kept, failures = asyncio.run(run())
    if right:
        of = [int(i or 0) for i in numbers]  # "": it has no number
        assert kept == ([0, 1, 2] if of == [0, 0, 0] else [of.index(n) for n in range(3)]) and not failures
    else:
        assert kept == [None] * 3 and str(failures[0]) == "語意比對服務傳回的結果數量錯誤"


# ---- an answer that is stopped has used something as well ----

WORDS = "第一句說完了。第二句"
OUT = estimate_tokens_for_text(WORDS)


def piece(provider: str) -> list[dict[str, Any]]:
    if provider == "anthropic":
        return [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": WORDS}}]
    return [{"type": "response.output_text.delta", "delta": WORDS}] if provider == "xai" else [{"choices": [{"delta": {"content": WORDS}}]}]


def tokens(went_in: int, came_out: int) -> dict[str, Any]:
    return {"usage": {"prompt_tokens": went_in, "completion_tokens": came_out}}


def claude_begins(went_in: int) -> dict[str, Any]:
    return {"type": "message_start", "message": {"usage": {"input_tokens": went_in, "cache_read_input_tokens": 20, "output_tokens": 1}}}


# what has come when it is stopped, and what is known then: (input, output), None: estimated
STOPPED: dict[str, tuple[str, list[Any], tuple[int | None, int | None]]] = {
    "OpenAI": ("openai_compat", piece("openai_compat"), (None, None)),
    "OpenAI, said with every piece": ("openai_compat", [{**piece("openai_compat")[0], **tokens(100, 7)}], (100, 7)),
    "OpenAI, only the question said": ("openai_compat", [{"choices": [{"delta": {"role": "assistant"}}], **tokens(100, 0)}, *piece("openai_compat")], (100, None)),
    "oMLX": ("omlx", piece("omlx"), (None, None)),
    "oMLX, only the question said": ("omlx", [{"choices": [{"delta": {"role": "assistant"}}], **tokens(100, 0)}, *piece("omlx")], (100, None)),
    "oMLX, said with every piece": ("omlx", [{**piece("omlx")[0], **tokens(100, 7)}], (100, 7)),
    "Claude": ("anthropic", [claude_begins(100), *piece("anthropic")], (120, None)),
    "Claude, somewhere else": ("anthropic", piece("anthropic"), (None, None)),
    "xAI": ("xai", piece("xai"), (None, None)),
    "Gemini": ("gemini", [], (None, None)),
    "Meta Muse": ("muse_bridge", [], (None, None)),
}


@pytest.fixture
def used(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    counted: list[dict[str, Any]] = []
    monkeypatch.setattr("app.usage_billing.BillingBalanceService.record_usage", lambda _s, mp_id, **kw: counted.append({"model": mp_id, **kw}) or {})
    return counted


def count(used: list[dict[str, Any]], wanted: int) -> list[dict[str, Any]]:
    """Waits for as many, and then whether there are more."""
    for _ in range(200):
        if len(used) >= wanted:
            break
        time.sleep(0.02)
    time.sleep(0.15)
    assert len(used) == wanted, used
    return used


def choose(talk: Talk, provider: str, **more: Any) -> str:
    """Gives the id of the model that is used from then on."""
    if provider == "xai":
        provider, more = "openai_compat", {"llm_preset": "xai", "llm_search_mode": "native", "llm_enable_search": True}
        talk.monkeypatch.setattr("app.engines.openai_compat_engine.is_xai_endpoint", lambda *_a: True)
        talk.monkeypatch.setattr("app.model_profiles.supports_native_search", lambda *_a: True)
    talk.choose(provider, **more)
    return talk.client.app.state.profile_mgr.get("qianwen").model_profile_id


def gemini(monkeypatch: pytest.MonkeyPatch, rounds: list[list[Any]]) -> None:
    """In place of the service. Every round gives its events, and waits at "wait"."""
    from google import genai

    async def create(**_sent: Any) -> Any:
        async def events(now: list[Any]) -> Any:
            for event in now:
                if event == "wait":
                    await asyncio.sleep(10)
                yield event

        return events(rounds.pop(0))

    monkeypatch.setattr(genai, "Client", lambda **_kw: SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=create))))


GEMINI_WORDS = SimpleNamespace(event_type="step.delta", index=0, delta=SimpleNamespace(type="text", text=WORDS))


def gemini_ends(status: str, went_in: int = 0, came_out: int = 0) -> Any:
    said = SimpleNamespace(total_input_tokens=went_in, total_output_tokens=came_out) if went_in else None
    return SimpleNamespace(event_type="interaction.completed", interaction=SimpleNamespace(status=status, usage=said, steps=[]))


def until_begun(page: Line) -> None:
    read(page, lambda ev: ev["type"] == "subtitle" and "第一句" in ev["text"])
    time.sleep(0.1)


@pytest.mark.parametrize("name", STOPPED)
@pytest.mark.parametrize("ends", ["stop", "speaking", "clear", "delete the character", "close the page", "asked by HTTP"])
def test_an_answer_that_is_stopped_is_counted_once(talk: Talk, monkeypatch: pytest.MonkeyPatch, used: list[dict[str, Any]], name: str, ends: str) -> None:  # noqa: F811
    provider, came, (went_in, came_out) = STOPPED[name]
    talk.service.says = lambda q: (200, [*came, "wait"])
    gemini(monkeypatch, [[GEMINI_WORDS, "wait"], ["wait"]])

    async def muse(_self: Any, text: str, *, on_delta: Any, **_kw: Any) -> str:
        await on_delta(WORDS if text == "第一題" else "")
        await asyncio.sleep(10)
        return WORDS

    monkeypatch.setattr(type(talk.client.app.state.muse_client), "stream_chat_turn", muse)
    model = choose(talk, provider)
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        asking = threading.Thread(target=lambda: talk.client.post("/api/send-text", json={"text": "第一題"}), daemon=True)
        if ends == "asked by HTTP":
            asking.start()
        else:
            page.send("text", text="第一題")
        until_begun(page)
        assert used == []
        if ends == "stop":
            page.send("interrupt")
        elif ends in ("speaking", "asked by HTTP"):
            page.send("audio_start", sample_rate=16000)
        elif ends == "clear":
            assert talk.client.post("/api/history/clear?profile_id=qianwen").status_code == 200
        elif ends == "delete the character":
            assert talk.client.delete("/api/profiles/qianwen").status_code == 200
        if ends != "close the page":
            count(used, 1)
    once = count(used, 1)[0]
    assert once["model"] == model and once["requests"] == 1 and once["estimated"] is (came_out is None)
    assert once["output_tokens"] == (OUT if came_out is None else came_out)
    # who she is stands at another place of the request for Claude and Gemini, and is nearly all of it
    assert once["input_tokens"] == went_in if went_in else once["input_tokens"] > (0 if provider == "muse_bridge" else 300)


def test_everything_that_was_sent_and_written_is_estimated() -> None:
    used, words = AnswerUsage(), "一二三四五六七八"
    used.taken([{"role": "user", "content": words}], besides=120)
    assert used.when_stopped() == (120 + estimate_messages_tokens([{"content": words}]), 0, True)
    used.reported(50, 0)
    assert used.when_stopped() == (50, 0, True)  # one of the two numbers is not enough
    used.reported(0, 7)
    assert used.when_stopped() == (50, 7, False)
    used.wrote(words, None, [{"function": {"name": "web_search", "arguments": words}}])
    assert used.when_stopped() == (50, 7 + estimate_tokens_for_text(words * 2), True)
    for sent in (  # every service has another place for it
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "function": {"name": "a", "arguments": words}}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "a", "input": {"q": words}}]},
        {"type": "function_call", "name": "a", "arguments": {"q": words}},
        {"type": "function_call_output", "output": words},
        {"type": "function_result", "result": [{"type": "text", "text": words}]},
    ):
        later = AnswerUsage()
        later.taken([sent])
        assert later.when_stopped()[0] >= estimate_messages_tokens([{"content": words}]), sent


MORE = "後來又說了一些別的。"
THOUGHT = "先想一想要怎麼回答才好"


def says(words: str, **usage: Any) -> dict[str, Any]:
    return {"choices": [{"delta": {"content": words}}], **usage}


def claude_says(**delta: str) -> dict[str, Any]:
    return {"type": "content_block_delta", "delta": delta}


AT_ONCE = {"choices": [{"delta": {"role": "assistant"}}], **tokens(100, 1)}
ARGUMENTS = {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "look", "arguments": MORE}}]}}]}
# The same, when something was written since the service said how much it is: (input, output, whether that is estimated)
SINCE_THEN: dict[str, tuple[str, list[Any], tuple[int, int, bool]]] = {
    "at once": ("chat", [AT_ONCE, says(WORDS), says(MORE)], (100, 1 + estimate_tokens_for_text(WORDS + MORE), True)),
    "at once, and always the same": ("chat", [AT_ONCE, says(WORDS, **tokens(100, 1)), says(MORE, **tokens(100, 1))], (100, 1 + estimate_tokens_for_text(WORDS + MORE), True)),
    "with the first words": ("chat", [says(WORDS, **tokens(100, 7)), says(MORE)], (100, 7 + estimate_tokens_for_text(MORE), True)),
    "at once, and again later": ("chat", [AT_ONCE, says(WORDS), says(MORE, **tokens(100, 30))], (100, 30, False)),
    "at once, and it thinks": ("chat", [AT_ONCE, says(WORDS), {"choices": [{"delta": {"reasoning_content": THOUGHT, "reasoning": THOUGHT}}]}], (100, 1 + estimate_tokens_for_text(WORDS + THOUGHT), True)),
    "at once, and it asks a tool": ("chat", [AT_ONCE, says(WORDS), ARGUMENTS], (100, 1 + estimate_tokens_for_text(WORDS + MORE), True)),
    "Claude": ("anthropic", [claude_begins(100), claude_says(type="thinking_delta", thinking=THOUGHT), claude_says(type="text_delta", text=WORDS)], (120, estimate_tokens_for_text(THOUGHT + WORDS), True)),
    "Claude, to the end": ("anthropic", [claude_begins(100), claude_says(type="text_delta", text=WORDS), {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 30}}], (120, 30, False)),
    "xAI": ("xai", [{"type": "response.reasoning_summary_text.delta", "delta": THOUGHT}, {"type": "response.output_text.delta", "delta": WORDS}], (0, estimate_tokens_for_text(THOUGHT + WORDS), True)),
}  # fmt: skip


@pytest.mark.parametrize("name, provider", [(name, at) for name, (kind, *_) in SINCE_THEN.items() for at in (("openai_compat", "omlx") if kind == "chat" else (kind,))])
def test_what_was_written_since_the_service_said_how_much_it_is(talk: Talk, used: list[dict[str, Any]], name: str, provider: str) -> None:  # noqa: F811
    """Some say it at once and never again. Then a long answer that was stopped had used a single token."""
    _, came, (went_in, came_out, estimated) = SINCE_THEN[name]
    talk.service.says = lambda _q: (200, [*came, "wait"])
    choose(talk, provider)
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="第一題")
        until_begun(page)
        time.sleep(0.2)
        page.send("interrupt")
        once = count(used, 1)[0]
    assert (once["output_tokens"], once["estimated"]) == (came_out, estimated)
    assert once["input_tokens"] == went_in if went_in else once["input_tokens"] > 0


def test_an_answer_that_is_stopped_stands_in_the_database(talk: Talk) -> None:  # noqa: F811
    """The other tests only look at what is given to `record_usage`."""
    def kept() -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(talk.client.app.state.billing_svc.usage_store.db_path)) as conn:
            return conn.execute("SELECT model_profile_id, requests, input_tokens, output_tokens, search_calls, estimated_only FROM usage_daily").fetchall()

    model = choose(talk, "openai_compat")
    answers = [[says(WORDS, **tokens(100, 7)), says(MORE), "wait"], [says(WORDS, **tokens(100, 7)), "wait"]]
    talk.service.says = lambda _q: (200, answers.pop(0))
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        more = estimate_tokens_for_text(MORE)
        for requests, went_in, came_out, estimated in ((1, 100, 7 + more, True), (2, 200, 14 + more, False)):
            page.send("text", text="第一題")
            until_begun(page)
            time.sleep(0.2)
            page.send("interrupt")
            told = read(page, lambda ev: ev["type"] == "usage_updated")[-1]
            assert kept() == [(model, requests, went_in, came_out, 0, int(estimated))]
            assert (told["model_profile_id"], told["usage"]["today"]["output_tokens"], told["usage"]["today"]["estimated"]) == (model, came_out, estimated)


CALL = {"name": "look", "arguments": "{}"}
WANTS_A_TOOL: dict[str, list[Any]] = {
    "openai_compat": [{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": CALL}]}, "finish_reason": "tool_calls"}]}, {"choices": [], **tokens(100, 10)}, "[DONE]"],
    "anthropic": [
        claude_begins(80), {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "c1", "name": "look", "input": {}}},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 10}}, {"type": "message_stop"},
    ],
    "xai": [
        {"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "c1", **CALL}},
        {"type": "response.completed", "response": {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 10, "cost_in_usd_ticks": 5e9}}},
    ],
}  # fmt: skip


@pytest.mark.parametrize("provider", ["openai_compat", "omlx", "anthropic", "xai", "gemini"])
@pytest.mark.parametrize("where", ["while the tool runs", "in the answer after that"])
def test_what_was_said_before_a_tool_is_not_all_of_it(talk: Talk, monkeypatch: pytest.MonkeyPatch, used: list[dict[str, Any]], provider: str, where: str) -> None:  # noqa: F811
    running = threading.Event()

    async def call_tool(*_a: Any, **_kw: Any) -> tuple[str, str]:
        running.set()
        await asyncio.sleep(10 if where == "while the tool runs" else 0)
        return "日曆", "明天十點"

    tool = ResolvedMcpTool(full_name="look", server_id="s", server_name="日曆", server_badge="", original_name="look", description="", input_schema={"type": "object"}, read_only=False, est_tokens=1)
    monkeypatch.setattr("app.mcp_manager.McpManager.get_tools_for_profile", lambda *_a, **_kw: [tool])
    monkeypatch.setattr("app.mcp_manager.McpManager.call_tool", call_tool)
    wants = SimpleNamespace(event_type="step.start", index=0, step=SimpleNamespace(type="function_call", id="c1", name="look", arguments={}))
    gemini(monkeypatch, [[wants, gemini_ends("requires_action", 100, 10)], [GEMINI_WORDS, "wait"]])
    rounds = [WANTS_A_TOOL.get(provider, WANTS_A_TOOL["openai_compat"]), [*([claude_begins(130)] if provider == "anthropic" else []), *piece(provider), "wait"]]
    talk.service.says = lambda _q: (200, rounds.pop(0))
    choose(talk, provider)
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="第一題")
        if where == "while the tool runs":
            assert running.wait(5)
        else:
            until_begun(page)
        page.send("interrupt")
        once = count(used, 1)[0]
    if where == "while the tool runs":
        assert (once["input_tokens"], once["output_tokens"], once["estimated"]) == (100, 10, False)
    else:
        assert (once["output_tokens"], once["estimated"]) == (10 + OUT, True)
        assert once["input_tokens"] == 250 if provider == "anthropic" else once["input_tokens"] > 100
    assert once["cost_usd"] == 0.5 if provider == "xai" else (once["cost_usd"] > 0) == (provider == "anthropic")


LONG = "明天十點在會議室開會。" * 200


@pytest.mark.parametrize("says_it", [True, False])
@pytest.mark.parametrize("provider", ["openai_compat", "omlx", "anthropic", "xai", "gemini"])
def test_what_a_tool_found_was_sent_as_well(talk: Talk, monkeypatch: pytest.MonkeyPatch, used: list[dict[str, Any]], provider: str, says_it: bool) -> None:  # noqa: F811
    """The round after it was estimated by the question alone, and a round before it that said nothing was left out."""
    running, seconds = threading.Event(), [10, 0]

    async def call_tool(*_a: Any, **_kw: Any) -> tuple[str, str]:
        running.set()
        await asyncio.sleep(seconds.pop(0))
        return "日曆", LONG

    def without_usage(event: Any) -> Any:
        if says_it or not isinstance(event, dict):
            return event
        inner = {key: without_usage(event[key]) for key in ("message", "response") if key in event}
        return {key: value for key, value in event.items() if key != "usage"} | inner

    tool = ResolvedMcpTool(full_name="look", server_id="s", server_name="日曆", server_badge="", original_name="look", description="", input_schema={"type": "object"}, read_only=False, est_tokens=1)
    monkeypatch.setattr("app.mcp_manager.McpManager.get_tools_for_profile", lambda *_a, **_kw: [tool])
    monkeypatch.setattr("app.mcp_manager.McpManager.call_tool", call_tool)
    wants = SimpleNamespace(event_type="step.start", index=0, step=SimpleNamespace(type="function_call", id="c1", name="look", arguments={}))
    ends = gemini_ends("requires_action", *((100, 10) if says_it else ()))
    gemini(monkeypatch, [[wants, ends], [wants, ends], [GEMINI_WORDS, "wait"]])
    first = [without_usage(event) for event in WANTS_A_TOOL.get(provider, WANTS_A_TOOL["openai_compat"])]
    rounds = [first, first, [*piece(provider), "wait"]]
    talk.service.says = lambda _q: (200, rounds.pop(0))
    choose(talk, provider)
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="第一題")
        assert running.wait(5)
        page.send("interrupt")
        count(used, 1)
        talk.client.post("/api/history/clear?profile_id=qianwen")
        page.send("text", text="第一題")
        until_begun(page)
        page.send("interrupt")
        question, all_of_it = count(used, 2)
    assert question["estimated"] is not says_it and all_of_it["estimated"] is True
    found = estimate_tokens_for_text(LONG)
    second = all_of_it["input_tokens"] - question["input_tokens"]
    assert found < second < found + 1000
    assert question["input_tokens"] == 100 if says_it else second > found + question["input_tokens"] - 50
    assert all_of_it["output_tokens"] - question["output_tokens"] == OUT
    if provider == "anthropic":  # what was estimated costs something as well
        assert all_of_it["cost_usd"] - question["cost_usd"] > found * 1e-6


@pytest.mark.parametrize("provider", ["openai_compat", "omlx", "anthropic", "gemini"])
def test_a_search_that_was_stopped_while_it_ran_counts(talk: Talk, monkeypatch: pytest.MonkeyPatch, used: list[dict[str, Any]], provider: str) -> None:  # noqa: F811
    """The service was asked already, and Tavily counts that."""
    running = threading.Event()

    async def search(*_a: Any, **_kw: Any) -> dict[str, Any]:
        running.set()
        await asyncio.sleep(10)
        return {"ok": True}

    monkeypatch.setattr("app.web_search.WebSearch.search", search)
    wants = SimpleNamespace(event_type="step.start", index=0, step=SimpleNamespace(type="function_call", id="c1", name="web_search", arguments={"query": "新聞"}))
    gemini(monkeypatch, [[wants, gemini_ends("requires_action", 100, 10)]])
    talk.service.says = lambda _q: (200, SEARCHES.get(provider, SEARCHES["openai_compat"]))
    talk.client.post("/api/config", json={"search_service": "searxng", "searxng_base_url": "http://192.168.1.5:8080"})
    choose(talk, provider, llm_search_mode="searxng", llm_enable_search=True)
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="有什麼新聞")
        assert running.wait(5)
        page.send("interrupt")
        assert count(used, 1)[0]["search_calls"] == 1


@pytest.mark.parametrize("provider", ["openai_compat", "omlx", "anthropic", "gemini"])
def test_a_search_before_it_was_stopped_counts(talk: Talk, monkeypatch: pytest.MonkeyPatch, used: list[dict[str, Any]], provider: str) -> None:  # noqa: F811
    async def search(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"ok": True, "results": [{"title": "新聞", "url": "https://a.example", "snippet": "今天放晴"}]}

    monkeypatch.setattr("app.web_search.WebSearch.search", search)
    wants = SimpleNamespace(event_type="step.start", index=0, step=SimpleNamespace(type="function_call", id="c1", name="web_search", arguments={"query": "新聞"}))
    gemini(monkeypatch, [[wants, gemini_ends("requires_action", 100, 10)], [GEMINI_WORDS, "wait"]])
    rounds = [SEARCHES.get(provider, SEARCHES["openai_compat"]), [*piece(provider), "wait"]]
    talk.service.says = lambda _q: (200, rounds.pop(0))
    talk.client.post("/api/config", json={"search_service": "searxng", "searxng_base_url": "http://192.168.1.5:8080"})
    choose(talk, provider, llm_search_mode="searxng", llm_enable_search=True)
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="有什麼新聞")
        until_begun(page)
        page.send("interrupt")
        assert count(used, 1)[0]["search_calls"] == 1


@pytest.mark.parametrize("said", [WORDS, ""])
def test_meta_muse_with_subtitles_is_counted_once_it_has_said_something(talk: Talk, monkeypatch: pytest.MonkeyPatch, used: list[dict[str, Any]], said: str) -> None:  # noqa: F811
    begun = threading.Event()

    async def muse(_self: Any, _text: str, *, on_delta: Any, **_kw: Any) -> str:
        await on_delta(said)
        begun.set()
        await asyncio.sleep(10)
        return said

    monkeypatch.setattr(type(talk.client.app.state.muse_client), "stream_chat_turn", muse)
    choose(talk, "muse_bridge")
    assert talk.client.post("/api/profiles/qianwen", json={"language_mode": "ja", "subtitle_language": "ui"}).status_code == 200
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="第一題")
        assert begun.wait(5)
        page.send("interrupt")
        page.until("status:idle")
        assert [u["estimated"] for u in count(used, 1 if said else 0)] == ([True] if said else [])


@pytest.mark.parametrize("provider", ["omlx", "muse_bridge"])
def test_an_answer_that_was_counted_is_not_counted_again_while_it_is_spoken(talk: Talk, monkeypatch: pytest.MonkeyPatch, used: list[dict[str, Any]], provider: str) -> None:  # noqa: F811
    async def muse(_self: Any, _text: str, *, on_delta: Any, **_kw: Any) -> str:
        await on_delta(WORDS)
        return WORDS

    monkeypatch.setattr(type(talk.client.app.state.muse_client), "stream_chat_turn", muse)
    talk.service.says = lambda _q: (200, [*piece(provider), {"choices": [{"delta": {}, "finish_reason": "stop"}]}, "[DONE]"])
    talk.speaking = 10
    choose(talk, provider)
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="第一題")
        count(used, 1)
        page.send("interrupt")
        read(page, lambda ev: ev["type"] == "status" and ev["state"] == "idle")
        count(used, 1)


@pytest.mark.parametrize("provider", ["openai_compat", "omlx", "anthropic", "xai"])
def test_nothing_is_counted_before_the_service_has_taken_the_question(talk: Talk, used: list[dict[str, Any]], provider: str) -> None:  # noqa: F811
    def busy(_q: str) -> tuple[int, Any]:
        talk.service.go_on.wait(5)
        return 500, {"error": {"message": "busy"}}

    talk.service.says = busy
    choose(talk, provider)
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="第一題")
        for _ in range(200):
            if talk.service.asked:
                break
            time.sleep(0.02)
        page.send("interrupt")
        page.until("status:idle")
        count(used, 0)


@pytest.mark.parametrize("refused", [False, True])
def test_it_does_not_matter_where_an_answer_is_stopped(refused: bool) -> None:
    """At every place where something is told, one after the other. Nothing is counted for what was refused at once."""

    async def stopped_at(step: int) -> tuple[bool, list[tuple[str, bool]]]:
        callbacks, _ = _make_recorder()
        counted: list[tuple[str, bool]] = []
        told = 0

        def stops(name: str) -> Any:
            async def tell(*args: Any) -> None:
                nonlocal told
                if name == "on_usage":
                    counted.append(args[0])
                if name != "on_audio_chunk":
                    told += 1
                if told == step + 1:
                    told += 1
                    asyncio.get_running_loop().call_soon(turn.cancel)
                    await asyncio.sleep(1)

            return tell

        for name in [f.name for f in fields(callbacks) if f.name.startswith("on_")]:
            setattr(callbacks, name, stops(name))

        def used(text: str, *, stopped: bool = False) -> Any:
            return text, stopped

        async def speak(_text: str, **_kw: Any) -> bytes:
            return b"\1\0" * 100

        async def answer() -> None:
            async with ReplyPipeline(callbacks=callbacks, synthesize_sentence=speak, profile=None, speech=Speech("zh", "zh"), to_display=lambda text, _so_far: text) as pipeline:
                pipeline.usage_builder = used
                if not refused:
                    await pipeline.feed(f"[happy] {WORDS}")
                await pipeline.finish(stop_reason="stop", usage_builder=None if refused else used)

        turn = asyncio.create_task(answer())
        await asyncio.wait({turn})
        await asyncio.sleep(0)
        return turn.cancelled(), counted

    for step in range(40):
        cancelled, counted = asyncio.run(stopped_at(step))
        assert len(counted) == (0 if refused else 1), step
        assert refused or step == 0 or counted[0][0].startswith("第一句說完了。"), step
        if not cancelled:
            break
    assert not cancelled and step > (1 if refused else 8)
