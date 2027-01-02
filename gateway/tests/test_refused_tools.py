"""A model that takes no tools is not told that it can look things up, and is not asked twice with every question."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.config import GatewaySettings
from app.context import AppContext
from app.engines import refused_tools
from app.engines.anthropic_engine import _WEB_SEARCH_RE, AnthropicEngine
from app.engines.omlx_engine import OmlxEngine
from app.engines.openai_compat_engine import OpenAICompatEngine
from app.engines.refused_tools import RefusedTools, about_one_tool, takes_no_search, takes_no_tools
from app.mcp_manager import ResolvedMcpTool
from app.model_profiles import LLMHTTPError, ModelProfileCreate, ModelProfileManager, ModelProfileUpdate
from app.profiles import ProfileManager
from tests.test_c13_one_conversation import Line
from tests.test_c61_kept_and_refused import Talk, read, service  # noqa: F401
from tests.test_c87_says_why import anthropic, openai
from tests.test_reply_pipeline import _anthropic_sse_bytes, _FakeOmlxTTS, _make_recorder, _openai_sse_bytes

NOTICE = "目前的模型不支援工具，無法搜尋網路或使用外部工具"
NO_SEARCH = "目前的模型服務無法搜尋網路"
ONE_TOOL = "模型服務不接受其中一個工具，無法搜尋網路或使用外部工具"
NO_TOOLS = "registry.ollama.ai/library/some-model does not support tools"
TOO_LONG = "This model's maximum context length is 8192 tokens. However, your messages resulted in 9000 tokens (8000 in the messages, 1000 in the functions). Please reduce the length of the messages or functions."
PERSONA = "你是小雪，喜歡下雪。"
ABOUT_TOOLS = ("search", "工具", "ツール", "検索", "MCP", "聯網", "日曆")


def tool(name: str) -> ResolvedMcpTool:
    return ResolvedMcpTool(
        full_name=f"mcp__cal__{name}", server_id="cal", server_name="日曆", server_badge="", original_name=name, description="列出行程",
        input_schema={"type": "object", "properties": {}}, read_only=True, est_tokens=10,
    )


WAYS = {
    "omlx": ("omlx", {"llm_search_mode": "searxng"}),
    "openai_compat": ("openai_compat", {"llm_preset": "custom", "llm_search_mode": "searxng"}),
    "only external tools": ("openai_compat", {"llm_preset": "custom", "llm_search_mode": "off"}),
    "xai": ("openai_compat", {"llm_preset": "xai", "llm_base_url": "https://api.x.ai/v1", "llm_search_mode": "native"}),
    "deepseek": ("openai_compat", {"llm_preset": "deepseek", "llm_base_url": "https://api.deepseek.com/v1", "llm_search_mode": "native"}),
    "anthropic": ("anthropic", {"llm_search_mode": "native"}),
    "anthropic, with SearXNG": ("anthropic", {"llm_search_mode": "searxng"}),
}


class Service:
    """A model at an address that answers 400 as long as it is offered tools. Everything sent to it is in `asked`."""

    def __init__(self, way: str, says: str = NO_TOOLS, language: str = "zh") -> None:
        self.way, self.says, self.asked = way, says, []
        self.tools = [tool("list")]
        self.settings = GatewaySettings(dual_track_opencc=False, searxng_base_url="http://192.168.1.5:8080")
        provider, more = WAYS[way]
        profiles = ProfileManager()
        self.models = ModelProfileManager(self.settings, profiles)
        about = {"llm_base_url": "http://192.168.1.9:11434/v1" if provider != "anthropic" else "http://192.168.1.9", **more}
        self.about = {"llm_provider": provider, "llm_api_key": "sk-test", "llm_model": "some-model", "llm_enable_search": more["llm_search_mode"] != "off", **about}
        self.profiles = profiles
        self.add("m1", engine=provider, language_mode=language)
        kw = {"profile_mgr": profiles, "model_mgr": self.models, "mcp_mgr": SimpleNamespace(get_tools_for_profile=lambda *_a, **_kw: self.tools)}
        if provider == "omlx":
            self.engine: Any = OmlxEngine(lambda: self.settings, **kw)
            self.engine.synthesize_sentence = _FakeOmlxTTS().synthesize_sentence
        else:
            self.engine = {"openai_compat": OpenAICompatEngine, "anthropic": AnthropicEngine}[provider](lambda: self.settings, _FakeOmlxTTS(), **kw)
        self.answer: Callable[[dict], httpx.Response] = self._answer

    def add(self, model_id: str, *, llm_api_key: str = "sk-test", **character: str) -> None:
        made = self.models.create(ModelProfileCreate(id=model_id, name="M", **{**self.about, "llm_api_key": llm_api_key}))
        self.choose(made.id, **character)

    def choose(self, model_id: str, **character: str) -> None:
        self.profiles._profiles[self.profiles.active_id] = self.profiles.active_profile.model_copy(update={"model_profile_id": model_id, **character})

    def _answer(self, sent: dict[str, Any]) -> httpx.Response:
        if sent.get("tools"):
            return httpx.Response(400, json={"error": {"message": self.says, "type": "invalid_request_error"}})
        if "input" in sent:
            events = [{"type": "response.output_text.delta", "delta": "你好。"}, {"type": "response.completed", "response": {"status": "completed"}}]
            return httpx.Response(200, content="".join(f"data: {json.dumps(e)}\n\n" for e in events).encode())
        said = _anthropic_sse_bytes(["你好。"], stop_reason="end_turn") if "max_tokens" in sent and WAYS[self.way][0] == "anthropic" else _openai_sse_bytes(["你好。"])
        return httpx.Response(200, content=said, headers={"content-type": "text/event-stream"})

    def ask(self, *questions: str, somebody_there: bool = True) -> tuple[list[dict[str, Any]], list[str]]:
        """What was sent for these questions, and what the user was told."""
        before, self.told = len(self.asked), (told := [])

        def answer(req: httpx.Request) -> httpx.Response:
            self.asked.append(json.loads(req.content))
            return self.answer(self.asked[-1])

        async def on_notice(text: str) -> bool:
            told.append(text)
            return somebody_there

        async def go() -> None:
            cbs, events = _make_recorder()
            cbs.on_notice = on_notice
            self.engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
            self.engine._http_loop = asyncio.get_running_loop()
            try:
                for q in questions:
                    text, _ = await self.engine.handle_text_turn(q, [{"role": "system", "content": PERSONA}], cbs)
                    assert "你好" in text
            finally:
                await self.engine._http_client.aclose()
            assert not [e for e in events if e[0] == "error"]

        asyncio.run(go())
        return self.asked[before:], told


def read_by_the_model(sent: dict[str, Any]) -> str:
    return json.dumps([sent.get("system"), sent.get("messages") or sent.get("input")], ensure_ascii=False)


@pytest.mark.parametrize("language", ["zh", "ja", "en"])
@pytest.mark.parametrize("way", WAYS)
def test_without_tools_it_does_not_hear_of_them(way: str, language: str) -> None:
    service = Service(way, language=language)
    sent, told = service.ask("今天有什麼新聞？")
    assert any(word in read_by_the_model(sent[0]) for word in ABOUT_TOOLS) and sent[0]["tools"]
    last = read_by_the_model(sent[-1])
    assert "tools" not in sent[-1] and "tool_choice" not in sent[-1]
    assert not [word for word in ABOUT_TOOLS if word in last]
    assert PERSONA in last and "今天有什麼新聞？" in last
    assert told == [NOTICE]


@pytest.mark.parametrize("way", WAYS)
def test_the_next_question_goes_without_tools_at_once(way: str) -> None:
    service = Service(way)
    first, _ = service.ask("早安")
    again, told = service.ask("早安", "早安")
    assert len(again) == 2 and told == []
    assert again[0] == again[1] == first[-1]  # what the service has taken before


@pytest.mark.parametrize("way", WAYS)
def test_other_tools_or_another_model_are_tried(way: str) -> None:
    service = Service(way)
    service.ask("早安")
    service.tools = [tool("list"), tool("add")]
    sent, told = service.ask("早安")
    assert sent[0]["tools"] and told == [NOTICE]
    service.models.update("m1", ModelProfileUpdate(llm_model="another-model"))
    sent, told = service.ask("早安")
    assert sent[0]["tools"] and told == [NOTICE]
    service.models.update("m1", ModelProfileUpdate(llm_model="some-model"))
    service.tools = [tool("list")]
    sent, told = service.ask("早安")
    assert len(sent) == 1 and told == []
    service.models.update("m1", ModelProfileUpdate(llm_search_mode="off" if WAYS[way][1]["llm_search_mode"] != "off" else "searxng"))
    sent, told = service.ask("早安")
    assert sent[0]["tools"] and told == [NOTICE]


def test_the_same_model_with_another_key_is_tried() -> None:
    service = Service("openai_compat")
    service.ask("早安")
    service.add("m2", llm_api_key="sk-other")
    service.answer = lambda sent: service._answer({**sent, "tools": None})  # this one takes them
    sent, told = service.ask("早安", "早安")
    assert all(s["tools"] for s in sent) and told == []
    service.choose("m1")
    sent, told = service.ask("早安")
    assert len(sent) == 1 and "tools" not in sent[0] and told == []  # that the other one does not is still known


def test_x_can_be_searched_with_another_key() -> None:
    service = Service("xai", says="x_search is not supported for this model")
    plain = service._answer
    service.answer = lambda sent: plain(sent if any(t["type"] == "x_search" for t in sent.get("tools", [])) else {**sent, "tools": None})
    service.ask("早安")
    service.add("m2", llm_api_key="sk-other")
    assert "x_search" in [t["type"] for t in service.ask("早安")[0][0]["tools"]]


def test_the_same_model_somewhere_else_is_tried() -> None:
    service = Service("openai_compat")
    service.ask("早安")
    service.models.update("m1", ModelProfileUpdate(llm_base_url="http://192.168.1.10:11434/v1"))
    sent, told = service.ask("早安")
    assert sent[0]["tools"] and told == [NOTICE]


@pytest.mark.parametrize("way", WAYS)
def test_another_reason_counts_only_once(way: str) -> None:
    service = Service(way, says=TOO_LONG if not way.startswith("anthropic") else "prompt is too long: 210000 tokens > 200000 maximum, of them 1000 for tools")
    for _ in range(2):
        sent, told = service.ask("早安")
        assert sent[0]["tools"] and "tools" not in sent[-1] and told == []
        assert not [word for word in ABOUT_TOOLS if word in read_by_the_model(sent[-1])]


LLAMA_CPP, OPENROUTER = "tools param requires --jinja flag", "No endpoints found that support tool use. To learn more about provider routing, visit: https://openrouter.ai/docs/provider-routing"


@pytest.mark.parametrize("status, says", [(500, LLAMA_CPP), (400, LLAMA_CPP), (404, OPENROUTER)])
@pytest.mark.parametrize("way", ["omlx", "openai_compat", "anthropic"])
def test_it_can_be_said_with_another_number(way: str, status: int, says: str) -> None:
    service = Service(way)
    plain = service._answer
    service.answer = lambda sent: httpx.Response(status, json={"error": {"code": status, "message": says}}) if sent.get("tools") else plain(sent)
    sent, told = service.ask("早安", "早安")
    assert [bool(s.get("tools")) for s in sent] == [True, False, False] and told == [NOTICE]


@pytest.mark.parametrize("status, says", [(500, "Internal server error"), (404, "The model `some-model` does not exist"), (404, "404 page not found")])
@pytest.mark.parametrize("way", ["omlx", "openai_compat", "anthropic"])
def test_another_error_with_these_numbers_is_not_asked_again(way: str, status: int, says: str) -> None:
    service = Service(way)
    service.answer = lambda _sent: httpx.Response(status, json={"error": {"code": status, "message": says}})
    with pytest.raises((LLMHTTPError, httpx.HTTPStatusError)):
        service.ask("早安")
    assert len(service.asked) == 1 and service.told == []


@pytest.mark.parametrize("said", [
    "Unknown tool: calendar", "Tool names are not allowed to be [search]", "Unknown tools: mcp__cal__list", "web_search tool not allowed",
    "Invalid schema for function 'mcp__cal__list': 'format' is not permitted.", "tools.0.custom.input_schema: JSON schema is invalid", "Unknown name \"strict\" at 'tools[0].function_declarations[0]'",
])  # fmt: skip
def test_it_says_that_it_is_about_one_of_them(said: str) -> None:
    assert about_one_tool(said, "some-model") and not about_one_tool(TOO_LONG, "some-model") and not about_one_tool("Internal server error", "some-model")


@pytest.mark.parametrize("says", ["Unknown tool: calendar", "tools.0.custom.input_schema: JSON schema is invalid"])
@pytest.mark.parametrize("way", WAYS)
def test_an_error_about_one_tool_counts_only_once(way: str, says: str) -> None:
    """The next question offers them again. That nothing is looked up until then is said once."""
    service = Service(way, says=says)
    sent, told = service.ask("早安", "早安")
    assert [bool(s.get("tools")) for s in sent[len(sent) // 2:]] == [bool(s.get("tools")) for s in sent[:len(sent) // 2]]
    assert sent[0]["tools"] and "tools" not in sent[-1] and told == [ONE_TOOL]


@pytest.mark.parametrize("goes_wrong", ["at once", "as the first event", "in the middle"])
@pytest.mark.parametrize("way", ["omlx", "openai_compat", "anthropic", "xai"])
def test_it_counts_only_when_the_service_answers_without_tools(way: str, goes_wrong: str) -> None:
    service = Service(way)
    plain = service._answer

    def answer(sent: dict[str, Any]) -> httpx.Response:
        if sent.get("tools"):
            return plain(sent)
        if goes_wrong == "at once":
            return httpx.Response(401, json={"error": {"message": "no"}})
        event = json.dumps({"type": "response.failed", "response": {"error": {"message": "busy"}}} if way == "xai" else {"type": "error", "error": {"message": "busy"}})
        return httpx.Response(200, content=plain(sent).content.partition(b"\n\n")[0] + b"\n\n" if goes_wrong == "in the middle" else f"data: {event}\n\n".encode())

    service.answer = answer
    with pytest.raises((RuntimeError, httpx.HTTPStatusError)):
        service.ask("早安")
    accepted = goes_wrong == "in the middle"
    assert service.told == ([NOTICE] if accepted else [])
    service.answer = plain
    sent, told = service.ask("早安")
    assert bool(sent[0].get("tools")) is not accepted and told == ([] if accepted else [NOTICE])


@pytest.mark.parametrize("way", ["omlx", "openai_compat", "anthropic", "xai"])
def test_nothing_is_known_when_it_is_stopped_before_that(way: str) -> None:
    async def go() -> None:
        service, waiting = Service(way), asyncio.Event()

        async def answer(req: httpx.Request) -> httpx.Response:
            sent = json.loads(req.content)
            if not sent.get("tools"):
                waiting.set()
                await asyncio.sleep(60)
            return service._answer(sent)

        service.engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        service.engine._http_loop = asyncio.get_running_loop()
        turn = asyncio.create_task(service.engine.handle_text_turn("早安", [{"role": "system", "content": PERSONA}], _make_recorder()[0]))
        await asyncio.wait_for(waiting.wait(), 10)
        turn.cancel()
        await asyncio.wait({turn})
        assert turn.cancelled() and not service.engine._refused_tools._known
        await service.engine._http_client.aclose()

    asyncio.run(go())


@pytest.mark.parametrize("way", ["omlx", "openai_compat", "anthropic", "xai"])
def test_a_refusal_after_a_tool_was_used_is_not_about_the_model(way: str) -> None:
    service = Service(way)
    plain = service._answer
    service.engine._mcp_mgr.call_tool = lambda *_a, **_kw: asyncio.sleep(0, ("日曆", "明天十點看牙醫"))
    call = [{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "mcp__cal__list", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}]
    if way == "anthropic":
        call = [
            {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "c1", "name": "mcp__cal__list", "input": {}}},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
            {"type": "message_stop"},
        ]
    elif way == "xai":
        call = [
            {"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "c1", "name": "mcp__cal__list", "arguments": "{}"}},
            {"type": "response.completed", "response": {"status": "completed"}},
        ]
    use = httpx.Response(200, content="".join(f"data: {json.dumps(e)}\n\n" for e in call).encode())
    for _ in range(2):
        service.answer = lambda sent: use if len(sent.get("messages") or sent["input"]) == first else plain(sent)
        first = 1 if way == "anthropic" else 2
        sent, told = service.ask("明天有什麼行程？")
        assert sent[0]["tools"] and told == []
        assert "牙醫" in read_by_the_model(sent[-1])


SEARCH_ONLY = [
    "The web search tool is not enabled for this organization.",
    "Web search is not enabled for this organization.",
    "'some-model' does not support tool types: web_search_20250305.",
]


@pytest.mark.parametrize("escaped", [True, False])
@pytest.mark.parametrize("way", ["omlx", "openai_compat", "anthropic, with SearXNG"])
def test_a_refusal_in_chinese_is_one_too(way: str, escaped: bool) -> None:
    service = Service(way)
    plain, said = service._answer, json.dumps({"error": {"message": "该模型不支持函数调用"}}, ensure_ascii=escaped)
    service.answer = lambda sent: httpx.Response(400, content=said.encode()) if sent.get("tools") else plain(sent)
    sent, told = service.ask("早安", "早安")
    assert [bool(s.get("tools")) for s in sent] == [True, False, False] and told == [NOTICE]


@pytest.mark.parametrize("language", ["zh", "ja"])
@pytest.mark.parametrize("says", SEARCH_ONLY)
def test_when_only_the_search_is_refused_the_external_tools_stay(says: str, language: str) -> None:
    service = Service("anthropic", says=says, language=language)
    plain = service._answer
    takes = {"mcp__cal__list"}
    service.answer = lambda sent: plain(sent if any(t["name"] not in takes for t in sent.get("tools", [])) else {**sent, "tools": None})
    first, told = service.ask("早安")
    assert [[t["name"] for t in s.get("tools", [])] for s in first] == [["web_search", "mcp__cal__list"], ["mcp__cal__list"]]
    service.models.update("m1", ModelProfileUpdate(llm_search_mode="off"))
    off, _ = service.ask("早安")
    assert [read_by_the_model(s) for s in off] == [read_by_the_model(s) for s in first[1:]]  # as if it had never been switched on
    service.models.update("m1", ModelProfileUpdate(llm_search_mode="native"))
    again, told_again = service.ask("早安")
    assert again == first[1:] and told == [NO_SEARCH] and told_again == []  # that it takes no external tools would be wrong
    takes.clear()
    service.says = NO_TOOLS
    sent, told = service.ask("早安", "早安")
    assert [bool(s.get("tools")) for s in sent] == [True, False, False] and told == [NOTICE]


@pytest.mark.parametrize("external", [True, False])
@pytest.mark.parametrize("says", SEARCH_ONLY)
def test_that_the_search_is_refused_is_said_once(says: str, external: bool) -> None:
    service = Service("anthropic", says=says)
    service.tools = service.tools if external else []
    plain = service._answer
    service.answer = lambda sent: plain(sent if any(t["name"] == "web_search" for t in sent.get("tools", [])) else {**sent, "tools": None})
    sent, told = service.ask("早安", "早安", somebody_there=False)
    assert [len(s.get("tools", [])) for s in sent] == ([2, 1, 1] if external else [1, 0, 0])
    assert told == [NO_SEARCH] * 2  # nobody was there to read it
    sent, told = service.ask("早安", "早安")
    assert len(sent) == 2 and told == [NO_SEARCH]


@pytest.mark.parametrize("external", [True, False])
@pytest.mark.parametrize("says", ["Input tag 'web_search_20250305' found using 'type' does not match any of the expected tags", "web_search is only for paid plans"])
def test_that_the_search_did_not_work_is_said_once_too(says: str, external: bool) -> None:
    """It does not say that there is none, so the next question tries again."""
    service = Service("anthropic", says=says)
    service.tools = service.tools if external else []
    plain = service._answer
    service.answer = lambda sent: plain(sent if any(t["name"] == "web_search" for t in sent.get("tools", [])) else {**sent, "tools": None})
    sent, told = service.ask("早安", "早安")
    assert [len(s.get("tools", [])) for s in sent] == ([2, 1] if external else [1, 0]) * 2 and told == [NO_SEARCH]


@pytest.mark.parametrize("says, known", [("x_search is not supported for this model", True), ("Unknown tool type: x_search", True), ("x_search: from_date is too old", False), ("Unknown tool: news. There are web_search and x_search.", False)])
def test_when_only_x_cannot_be_searched_the_web_still_is(says: str, known: bool) -> None:
    service = Service("xai", says=says)
    plain = service._answer
    service.answer = lambda sent: plain(sent if any(t["type"] == "x_search" for t in sent.get("tools", [])) else {**sent, "tools": None})
    sent, told = service.ask("早安", "早安")
    assert [[t["type"] for t in s["tools"]] for s in sent] == [["web_search", "x_search", "function"], ["web_search", "function"]] * (1 if known else 2) + [["web_search", "function"]] * known
    assert told == [] and sent[-1] == sent[1]
    reads = read_by_the_model(sent[1])
    assert "即時網路搜尋（web_search）。" in reads and "日曆" in reads
    assert "x_search" not in reads and " X " not in reads and "X 熱門" not in reads and "x_search" in read_by_the_model(sent[0])


def test_when_the_search_and_then_the_tools_are_refused_it_goes_without_both() -> None:
    service = Service("anthropic")
    plain = service._answer

    def answer(sent: dict[str, Any]) -> httpx.Response:
        service.says = SEARCH_ONLY[0] if any(t["name"] == "web_search" for t in sent.get("tools", [])) else NO_TOOLS
        return plain(sent)

    service.answer = answer
    sent, told = service.ask("早安", "早安")
    assert [len(s.get("tools", [])) for s in sent] == [2, 1, 0, 0] and told == [NOTICE]
    assert sent[3] == sent[2] and not [word for word in ABOUT_TOOLS if word in read_by_the_model(sent[2])]


def test_it_is_tried_again_after_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    service = Service("openai_compat")
    service.ask("早安")
    now = refused_tools.time.monotonic()
    monkeypatch.setattr(refused_tools, "time", SimpleNamespace(monotonic=lambda: now + refused_tools.ASK_AGAIN_AFTER_SEC + 1))
    sent, told = service.ask("早安", "早安")
    assert [bool(s.get("tools")) for s in sent] == [True, False, False]  # the service can have been set up for them
    assert told == []  # but nobody is told twice
    assert refused_tools.ASK_AGAIN_AFTER_SEC <= 600


@pytest.mark.parametrize("way", ["omlx", "openai_compat", "anthropic"])
def test_it_waits_until_somebody_is_there_to_read_it(way: str) -> None:
    service = Service(way)
    service.ask("早安", somebody_there=False)
    sent, told = service.ask("早安", "早安")
    assert len(sent) == 2 and told == [NOTICE]


def test_who_was_interrupted_before_reading_it_is_told_later() -> None:
    async def go() -> None:
        known, told = RefusedTools(), []
        what = known.about("m1", "http://192.168.1.9", "some-model", "searxng", [])
        known.add(what)
        cbs, _ = _make_recorder()

        async def on_notice(text: str) -> bool:
            told.append(text)
            await asyncio.sleep(0 if len(told) > 1 else 5)
            return True

        cbs.on_notice = on_notice
        turn = asyncio.create_task(known.tell(what, cbs))
        await asyncio.sleep(0.01)
        turn.cancel()
        await asyncio.wait({turn})
        assert what in known
        for _ in range(2):
            await known.tell(what, cbs)
        assert told == [NOTICE, NOTICE]

    asyncio.run(go())


def test_only_so_many_are_kept() -> None:
    known = RefusedTools()
    for n in range(refused_tools.KEPT + 5):
        known.add(known.about("m1", "http://192.168.1.9", f"model-{n}", "searxng", []))
    assert len(known._known) == refused_tools.KEPT
    assert known.about("m1", "http://192.168.1.9", "model-0", "searxng", []) not in known
    assert known.about("m1", "http://192.168.1.9", f"model-{n}", "searxng", []) in known


@pytest.mark.parametrize(
    "said",
    [
        NO_TOOLS,
        "phi4-mini-reasoning does not support tools",
        "`tools` is not supported with this model",
        "Unsupported parameter: 'tools' is not supported with this model.",
        "Unrecognized request argument supplied: tools",
        '\\"auto\\" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set',
        "Function call is not supported for this model.",
        "deepseek-reasoner does not support Function Calling",
        "This model doesn't support tool use",
        "The tools parameter is not supported by this model",
        LLAMA_CPP,
        "tool_choice param requires --jinja flag",
        OPENROUTER,
        "No endpoints found that support the provided 'tool_choice' value.",
        '{"detail":[{"type":"extra_forbidden","loc":["body","tools"],"msg":"Extra inputs are not permitted"}]}',
        '{"detail":[{"type":"extra_forbidden","loc":["body","tools"],"msg":"Extra inputs are not permitted","input":[{"type":"function","function":{"name":"mcp__cal__list"}}]}]}',
        "当前模型不支持 function call",
        "模型不支持函数调用",
        "該模型不支援函數調用功能",
        "此模型不支援函式呼叫",
        "該服務不支援工具呼叫",
        *(json.dumps({"error": {"message": said}}) for said in ("该模型不支持工具调用", "'tools' is not supported")),
        r'{"error":"\u0027tools\u0027 is not supported"}',
    ],
)
def test_what_a_service_says_when_there_are_no_tools(said: str) -> None:
    assert takes_no_tools(said, "phi4-mini-reasoning") and takes_no_tools(said, "somebody/phi4-mini-reasoning:latest")


@pytest.mark.parametrize(
    "said",
    [
        TOO_LONG,
        "Invalid schema for function 'mcp__cal__list': In context=('properties', 'a'), 'format' is not permitted.",
        "Unknown tool: calendar",
        "Unknown tools: mcp__cal__list",
        "Tools ['mcp__cal__list'] are not supported",
        "The following tools are not supported: mcp__cal__list",
        "Unknown name \"additionalProperties\" at 'tools.function_declarations[0].parameters': Cannot find field.",
        "Unknown tool: calendar, available tools: search",
        "Unsupported tool 'calendar'",
        json.dumps({"error": {"message": 'The tool "calendar" is not supported'}}),
        "Tool mcp__cal__list is not available",
        "web_search tool not allowed",
        "Tool names are not allowed to be [search]",
        "Tool name `search` is not permitted",
        "Tool parameters with 'format' are not supported",
        "Invalid tool schema: 'oneOf' is not supported",
        "The schema of this tool is not supported",
        "tools.0.custom.input_schema: JSON schema is invalid. It is not supported",
        '{"detail":[{"type":"extra_forbidden","loc":["body","tools",0,"function","strict"],"msg":"Extra inputs are not permitted"}]}',
        "Unknown name \"additionalProperties\" at 'tools[0].function_declarations[0].parameters': Cannot find field.",
        "Function tools with reasoning_effort are not supported for some-model in /v1/chat/completions.",
        "Function calling is not supported while thinking is enabled",
        "思考模式下不支持工具调用",
        "不支持的参数：temperature。工具调用请参考文档",
        json.dumps("不支持的参数：max_tokens"),
        "llama3-tool-use: 'chat_template_kwargs' is not supported",
        "'tool_choice' is not supported",
        "messages with role 'tool' must be a response to a preceding message with 'tool_calls'",
        "temperature is not supported",
        "",
    ],
)
def test_what_it_says_for_other_reasons(said: str) -> None:
    assert not takes_no_tools(said, "llama3-tool-use")


@pytest.mark.parametrize("said", [*SEARCH_ONLY, "web_search tool not allowed", "Unknown tool: web_search_20250305", "Tool type 'web_search_20250305' is not supported"])
def test_what_it_says_when_it_cannot_search(said: str) -> None:
    assert takes_no_search(said, "some-model", _WEB_SEARCH_RE.pattern)
    assert not takes_no_search(f"{said} while thinking is enabled", "some-model", _WEB_SEARCH_RE.pattern)
    assert not takes_no_search("Unknown tool: calendar. There is web_search", "some-model", _WEB_SEARCH_RE.pattern)


# ---- where the user reads it ----


def read_it_all(line: Line) -> list[dict[str, Any]]:
    """Until this answer is over. The one before can still be heard when the question comes: it is stopped then, and that says "idle" as well."""
    return read(line, lambda ev: ev["type"] == "audio_end") + read(line, lambda ev: ev["type"] == "status" and ev["state"] == "idle")


@pytest.mark.parametrize("asked", ["page", "watch", "http"])
def test_the_user_is_told_once_and_not_as_an_error(service: Any, monkeypatch: pytest.MonkeyPatch, asked: str) -> None:  # noqa: F811
    answers = iter([(400, {"error": {"message": "m does not support tools"}})])
    service.says = lambda _q: next(answers, (200, openai("好呀。", "stop")))
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose(llm_search_mode="searxng", llm_enable_search=True)
        talk.client.post("/api/config", json={"searxng_base_url": "http://192.168.1.5:8080"})
        with talk.client.websocket_connect("/ws/monitor") as page_ws, talk.client.websocket_connect("/ws/watch") as watch_ws:
            page, watch = Line(page_ws), Line(watch_ws)
            for again in (False, True):
                talk.ask(asked, watch if asked == "watch" else page, "今天有什麼新聞")
                seen = read_it_all(page)
                assert [ev["message"] for ev in seen if ev["type"] == "notice"] == ([] if again else [NOTICE])
                assert not [ev for ev in seen if ev["type"] == "error"]
                if asked == "page":  # the watch did not ask, and shows nothing of this conversation
                    continue
                seen = read_it_all(watch)
                notes = [ev for ev in seen if ev["type"] == "subtitle" and ev.get("system")]
                assert [ev["text"] for ev in notes] == ([] if again else [NOTICE])
                assert not [ev for ev in seen if ev["type"] in ("error", "notice")]
                assert again or seen.index(notes[0]) < next(n for n, ev in enumerate(seen) if ev["type"] == "audio_cue")
    assert len(service.asked) == 3


@pytest.mark.parametrize("provider, what, again", [
    ("openai_compat", "the model is saved", True), ("omlx", "the model is saved", True), ("anthropic", "the model is saved", True),
    ("openai_compat", "the model is tested", True), ("omlx", "the model is tested", True), ("anthropic", "the model is tested", True),
    ("openai_compat", "another one is added", False), ("openai_compat", "another one is saved", False), ("openai_compat", "another one is tested", False),
    ("openai_compat", {"omlx_base_url": "http://192.168.1.7:8000"}, True),
    ("omlx", {"omlx_base_url": None}, True), ("omlx", {"searxng_base_url": "http://192.168.1.6:8080"}, True), ("omlx", {"timezone": "Asia/Tokyo"}, False),
    ("omlx", {"search_service": "searxng"}, True), ("openai_compat", {"tavily_api_key": "test"}, True),
])  # fmt: skip
def test_who_has_changed_something_about_it_does_not_have_to_wait(service: Any, monkeypatch: pytest.MonkeyPatch, provider: str, what: Any, again: bool) -> None:  # noqa: F811
    """The flag for tools was added, and then nothing was offered for an hour, without a word."""
    takes_them = False
    fine = (200, anthropic("好呀。", "end_turn") if provider == "anthropic" else openai("好呀。", "stop"))
    service.says = lambda _q: (400, {"error": {"message": '"auto" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set'}}) if service.offered[-1] and not takes_them else fine
    talk = Talk(service, monkeypatch)
    with talk.start():
        own = {} if isinstance(what, str) or provider != "omlx" else {"llm_base_url": "", "llm_api_key": ""}  # without one it is at the shared address
        talk.client.post("/api/config", json={"omlx_base_url": service.url, "searxng_base_url": "http://192.168.1.5:8080"})
        talk.choose(provider, llm_search_mode="searxng", llm_enable_search=True, **own)
        kept = next(m["id"] for m in talk.client.get("/api/model-profiles").json()["model_profiles"] if m["name"] == "m")
        other = {"llm_provider": provider, "llm_base_url": service.url, "llm_model": "m", "llm_api_key": "test"}
        if str(what).startswith("another one is") and "added" not in what:
            kept = talk.client.post("/api/model-profiles", json={"id": "other", "name": "other", **other}).json()["model_profile"]["id"]

        def change() -> None:
            if isinstance(what, dict):
                done = talk.client.post("/api/config", json={k: v or service.url for k, v in what.items()})
            elif what == "another one is added":
                done = talk.client.post("/api/model-profiles", json={"name": "other", **other})
            else:
                done = talk.client.post(f"/api/model-profiles/{kept}{'/test' if what.endswith('tested') else ''}", json={"llm_temperature": 0.5})
            assert done.status_code == 200

        with talk.client.websocket_connect("/ws/monitor") as ws:
            page = Line(ws)

            def ask() -> tuple[list[bool], int]:
                before = len(service.offered)
                page.send("text", text="今天有什麼新聞")
                seen = read(page, lambda ev: ev["type"] == "status" and ev["state"] == "idle")
                assert not [ev for ev in seen if ev["type"] == "error"]
                return service.offered[before:], len([ev for ev in seen if ev["type"] == "notice"])

            assert [ask(), ask()] == [([True, False], 1), ([False], 0)]
            change()
            assert ask() == (([True, False], 1) if again else ([False], 0))
            takes_them = True
            change()
            assert [ask(), ask()] == [([again], 0)] * 2


def test_a_model_with_the_name_of_a_deleted_one_is_another_one(service: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    service.says = lambda _q: (400, {"error": {"message": "m does not support tools"}}) if service.offered[-1] else (200, openai("好呀。", "stop"))
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose()
        talk.client.post("/api/config", json={"searxng_base_url": "http://192.168.1.5:8080"})
        for _ in range(2):
            made = {"id": "again", "name": "again", "llm_provider": "openai_compat", "llm_base_url": service.url, "llm_model": "m", "llm_api_key": "test", "llm_search_mode": "searxng", "llm_enable_search": True}
            assert talk.client.post("/api/model-profiles", json=made).json()["model_profile"]["id"] == "again"
            talk.client.post("/api/profiles/qianwen", json={"model_profile_id": "again"})
            talk.client.post("/api/send-text", json={"text": "早安"})
            talk.client.post("/api/profiles/qianwen", json={"model_profile_id": next(m["id"] for m in talk.client.get("/api/model-profiles").json()["model_profiles"] if m["name"] == "m")})
            assert talk.client.delete("/api/model-profiles/again").status_code == 200
    assert service.offered == [True, False] * 2


def test_with_only_a_watch_it_is_said_once_too(service: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    service.says = lambda _q: (400, {"error": {"message": "m does not support tools"}}) if service.offered[-1] else (200, openai("好呀。", "stop"))
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose(llm_search_mode="searxng", llm_enable_search=True)
        talk.client.post("/api/config", json={"searxng_base_url": "http://192.168.1.5:8080"})
        with talk.client.websocket_connect("/ws/watch") as ws:
            watch = Line(ws)
            for told in ([NOTICE], [], []):
                watch.send("text", text="今天有什麼新聞")
                seen = read(watch, lambda ev: ev["type"] == "status" and ev["state"] == "idle")
                assert [ev["text"] for ev in seen if ev["type"] == "subtitle" and ev.get("system")] == told
    assert service.offered == [True, False, False, False]


def test_with_nobody_there_nobody_was_told() -> None:
    assert asyncio.run(AppContext().make_callbacks(None).on_notice(NOTICE)) is False
