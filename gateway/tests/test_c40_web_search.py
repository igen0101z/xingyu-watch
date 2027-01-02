"""C-40: one search service for all models, and it can be Tavily. People who have SearXNG do nothing."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any, get_args
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
import yaml
from dotenv import dotenv_values
from fastapi.testclient import TestClient

from app import config, web_search
from app.config import GatewaySettings
from app.engines.gemini_live_engine import GeminiLiveSession
from app.lang import use
from app.main import create_app
from app.model_profiles import ModelProfileCreate, ModelProfileManager, ModelProfileUpdate, SearchMode
from app.profiles import ProfileManager
from app.storage import sanitize_error_message
from app.web_search import SEARCH_FAILED, WebSearch
from tests.guides import guides
from tests.test_c61_kept_and_refused import SEARCHES, Service, Talk, gemini, service  # noqa: F401
from tests.test_c87_says_why import anthropic, openai
from tests.test_refused_tools import Service as Model
from tests.test_refused_tools import tool
from tests.test_reply_pipeline import _anthropic_sse_bytes, _make_recorder, _openai_sse_bytes

REPO = Path(config.GATEWAY_DIR).parent
KEY = "tvly-dev-a-key-for-this-test"
FOUND = {"query": "q", "results": [
    {"title": "少一點", "url": "https://a.example/1", "content": "次要", "score": 0.3},
    {"title": "台北市<b>天氣</b>預報", "url": "https://www.cwa.example/tpe", "content": "今日 18 度", "score": 0.9, "published_date": "Sat, 02 Jan 2027 06:00:00 GMT"},
]}  # fmt: skip


class Searches:
    """Tavily and SearXNG at once, on this computer. `says` is the status and the body of what comes next, or who writes that."""

    def __init__(self) -> None:
        self.asked: list[SimpleNamespace] = []
        self.says: tuple[int, Any] = (200, FOUND)
        me = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
                me.asked.append(SimpleNamespace(method=self.command, path=self.path, headers=self.headers, key=self.headers["authorization"], raw=body, body=json.loads(body) if body else None))
                status, what = me.says
                self.send_response(status)
                self.end_headers()
                with suppress(OSError):  # nobody waits for the rest of it
                    what(self.wfile.write) if callable(what) else self.wfile.write((what if isinstance(what, str) else json.dumps(what)).encode())

            do_GET = do_POST

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()  # it stops at once, and not after half a second
        self.url = f"http://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def searches(monkeypatch: pytest.MonkeyPatch) -> Iterator[Searches]:
    made = Searches()
    monkeypatch.setenv("WATCHBOT_TAVILY_URL", f"{made.url}/search")
    yield made
    made.server.shutdown()
    made.server.server_close()


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


TODAY = (json.dumps('{"query": "新聞"}'), json.dumps('{"query": "新聞", "time_range": "day"}'))  # as a model asks for it


def tavily(**more: Any) -> GatewaySettings:
    return GatewaySettings(search_service="tavily", **{"tavily_api_key": KEY, **more})


def one_of(name: str, searches: Searches, **more: Any) -> WebSearch:
    return WebSearch(tavily(**more) if name == "tavily" else GatewaySettings(search_service="searxng", searxng_base_url=searches.url, **more))


BOTH = pytest.mark.parametrize("name", ["tavily", "searxng"])


# ---- which service counts ----


def test_who_has_searxng_does_nothing(isolate_gateway_data_dir: Any) -> None:
    file = isolate_gateway_data_dir / "runtime_config.json"
    file.write_text(json.dumps({"searxng_base_url": "http://192.168.1.5:8080", "schema_version": 2}), encoding="utf-8")
    before = file.read_text(encoding="utf-8")
    settings = config.ConfigManager().settings
    assert settings.search_service == "" and settings.search_service_now == "searxng" and WebSearch(settings).ready
    assert file.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("stored, now, ready", [
    ({}, "none", False),
    ({"searxng_base_url": " "}, "none", False),
    ({"tavily_api_key": KEY}, "none", False),
    ({"search_service": "none", "searxng_base_url": "http://192.168.1.5:8080", "tavily_api_key": KEY}, "none", False),
    ({"search_service": "tavily", "searxng_base_url": "http://192.168.1.5:8080"}, "tavily", False),
    ({"search_service": "tavily", "tavily_api_key": " "}, "tavily", False),
    ({"search_service": "tavily", "tavily_api_key": KEY}, "tavily", True),
    ({"search_service": "searxng", "tavily_api_key": KEY}, "searxng", False),
])  # fmt: skip
def test_which_one_counts(client: TestClient, stored: dict[str, str], now: str, ready: bool) -> None:
    assert client.post("/api/config", json=stored).json()["search_service_now"] == now
    assert WebSearch(client.app.state.config_mgr.settings).ready is ready


def test_an_old_page_sends_only_the_address(client: TestClient) -> None:
    assert client.post("/api/config", json={"searxng_base_url": "192.168.1.5:8080/search"}).json()["search_service_now"] == "searxng"
    assert client.post("/api/config", json={"searxng_base_url": ""}).json()["search_service_now"] == "none"


@pytest.mark.parametrize("address, now", [("", "none"), ("http://192.168.1.5:8080", "searxng")])
def test_what_the_gateway_says_can_be_sent_back(client: TestClient, address: str, now: str) -> None:
    client.post("/api/config", json={"ui_language": "zh-TW", "searxng_base_url": address})
    shown = client.get("/api/config").json()
    assert (shown["search_service"], shown["search_service_now"]) == ("", now)
    sent = client.post("/api/config", json=shown)
    assert sent.status_code == 200 and sent.json() == shown == client.get("/api/config").json()


def test_nothing_chosen_means_that_the_older_settings_decide(client: TestClient, searches: Searches) -> None:
    client.post("/api/config", json={"search_service": "tavily", "tavily_api_key": KEY, "searxng_base_url": searches.url})
    assert client.post("/api/test-search", json={"search_service": ""}).json()["ok"] is True and searches.asked[0].key is None
    assert client.post("/api/config", json={"search_service": ""}).json()["search_service_now"] == "searxng"
    assert config.ConfigManager().settings.search_service == ""
    assert client.post("/api/config", json={"search_service": "duckduckgo"}).status_code == 422


def test_an_older_version_still_reads_the_models(client: TestClient) -> None:
    """It knows these three, and sets the whole file aside when it finds another one."""
    assert get_args(SearchMode) == ("off", "native", "searxng")
    client.post("/api/config", json={"search_service": "tavily", "tavily_api_key": KEY})
    made = client.post("/api/model-profiles", json={"name": "m", "llm_provider": "omlx", "llm_model": "m", "llm_search_mode": "searxng"}).json()["model_profile"]
    assert made["resolved_search_mode"] == "searxng"


# ---- the key ----


def test_the_key_stays_here(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    stored = lambda: config.ConfigManager().settings.tavily_api_key
    shown = lambda answer: (answer["tavily_api_key"], answer["tavily_api_key_set"])
    assert shown(client.get("/api/config").json()) == ("", False)
    with caplog.at_level(logging.DEBUG), client.websocket_connect("/ws/monitor") as page:
        answers = [client.post("/api/config", json={"search_service": "tavily", "tavily_api_key": KEY}).json(), client.get("/api/config").json()]
        while (told := page.receive_json())["type"] != "config_updated":
            pass
        answers.append(told["config"])
        for kept in ({"tavily_api_key": "***"}, {"searxng_max_results": 4}, {"search_service": "none"}):
            answers.append(client.post("/api/config", json=kept).json())
    assert [shown(a) for a in answers] == [("***", True)] * 6 and KEY not in json.dumps(answers) and KEY not in caplog.text
    assert stored() == KEY
    assert shown(client.post("/api/config", json={"tavily_api_key": ""}).json()) == ("", False) and stored() == ""


def test_a_key_in_an_error_is_taken_out() -> None:
    assert KEY not in sanitize_error_message(f"no such key: {KEY}")


@pytest.mark.parametrize("name", ["somebody", "some@body", ""])
def test_the_password_in_the_address_of_searxng_stays_here(searches: Searches, caplog: pytest.LogCaptureFixture, name: str) -> None:
    """Every error of the service repeats the whole address, and the model is told why a search failed."""
    searches.says = (500, "")
    address = searches.url.replace("://", f"://{name}:a-password@")
    query, told = asyncio.run(WebSearch(GatewaySettings(search_service="searxng", searxng_base_url=address)).answer({"query": "新聞"}))
    assert searches.asked and query == "新聞" and "500 Internal Server Error" in told and searches.url in told
    assert "a-password" not in told and "a-password" not in caplog.text and "SearXNG query failed" in caplog.text


@pytest.mark.parametrize("password", ["tiger/lion", "tigerlion/", "tiger#lion", "tiger?lion", "tiger lion", "tiger@lion", "a/b@tigerlion"])
def test_neither_does_one_that_makes_the_address_wrong(searches: Searches, caplog: pytest.LogCaptureFixture, password: str) -> None:
    searches.says = (500, "")
    address = searches.url.replace("://", f"://somebody:{password}@")
    _, told = asyncio.run(WebSearch(GatewaySettings(search_service="searxng", searxng_base_url=address)).answer({"query": "新聞"}))
    assert "SearXNG query failed" in caplog.text and told.startswith("搜尋暫時失敗（")
    assert not [word for word in ("tiger", "lion") if word in told or word in caplog.text]


# ---- what Tavily is asked, and what comes of it ----


def test_what_is_asked_of_tavily(searches: Searches) -> None:
    res = asyncio.run(WebSearch(tavily(tavily_api_key=f" {KEY} ", searxng_max_results=3)).search("天" * 500, time_range="Week"))
    asked = searches.asked[0]
    assert (asked.path, asked.key) == ("/search", f"Bearer {KEY}") and KEY not in asked.raw
    assert asked.body == {"query": "天" * 400, "search_depth": "basic", "max_results": 3, "time_range": "week"}
    assert [(r["title"], r["domain"], r["published_date"]) for r in res["results"]] == [("台北市 天氣 預報", "cwa.example", "Sat, 02 Jan 2027"), ("少一點", "a.example", "")]
    assert res["ok"] and res["count"] == 2 and "1. 台北市 天氣 預報（cwa.example · Sat, 02 Jan 2027）：今日 18 度" in res["formatted"]
    asyncio.run(WebSearch(tavily()).search("早安", time_range="century"))
    assert "time_range" not in searches.asked[1].body


@pytest.mark.parametrize("period", ["", "day", "century"])
@pytest.mark.parametrize("way", ["answer", "search"])
@BOTH
def test_what_arrives_at_the_service(searches: Searches, name: str, way: str, period: str) -> None:
    """The whole request. oMLX uses `search`, the others `answer`."""
    searches.says = (200, {"results": [{"title": f"第 {n} 則", "url": f"https://a.example/{n}", "content": "c"} for n in range(9)]})
    search = one_of(name, searches, searxng_max_results=4)
    if way == "answer":
        query, text = asyncio.run(search.answer(json.dumps({"query": " 台北 天氣&q=1 ", "time_range": period})))
        assert query == "台北 天氣&q=1" and [line[:2] for line in text.split("\n")[2:]] == ["1.", "2.", "3.", "4."]
    else:
        assert asyncio.run(search.search("台北 天氣&q=1", time_range=period))["count"] == 4
    asked, when = searches.asked[0], {"time_range": "day"} if period == "day" else {}
    address = urlsplit(asked.path)
    assert len(searches.asked) == 1 and address.path == "/search"
    if name == "tavily":
        assert (asked.method, address.query, asked.key) == ("POST", "", f"Bearer {KEY}")
        assert asked.body == {"query": "台北 天氣&q=1", "search_depth": "basic", "max_results": 4, **when}
    else:  # it knows no number of results: what is too much is left out here
        assert (asked.method, asked.raw, asked.key) == ("GET", "", None)
        assert parse_qsl(address.query, keep_blank_values=True) == [("q", "台北 天氣&q=1"), ("format", "json"), *when.items()]
        assert (asked.headers["accept"], asked.headers["user-agent"]) == ("application/json", "WatchBot-Gateway/2.4")


def test_the_character_does_not_wait_long_for_tavily() -> None:
    limits: list[Any] = []

    async def go() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: limits.append(r.extensions["timeout"]) or httpx.Response(200, json=FOUND))) as client:
            return await WebSearch(tavily()).search("早安", client=client)

    assert asyncio.run(go())["ok"] and limits == [{"connect": 4.0, "read": 8.0, "write": 8.0, "pool": 8.0}]


@pytest.mark.parametrize("says, error, english", [
    ((401, {"detail": {"error": f"Unauthorized: {KEY}"}}), "API Key 錯誤", "Wrong API key"),
    ((432, {"detail": {"error": "This request exceeds your plan's set usage limit."}}), "Tavily 的額度已用完", "Your Tavily credits are used up"),
    ((433, {"detail": {"error": "pay-as-you-go limit"}}), "Tavily 的額度已用完", "Your Tavily credits are used up"),
    ((429, {"detail": {"error": "slow down"}}), "搜尋次數過多，請稍後再試", "Too many searches. Try again later"),
    ((400, {"detail": {"error": "Query is missing"}}), "此服務拒絕要求（400）", "This service rejected the request (400)"),
    ((500, "<html>"), "此服務發生內部錯誤（500）", "This service had an internal error (500)"),
    ((503, ""), "此服務暫時無法使用（503）", "This service is temporarily unavailable (503)"),
    ((307, ""), "此服務回應錯誤（307）", "This service returned an error (307)"),
    ((200, "<html>"), "此服務傳回的格式錯誤", "This service sent an answer in the wrong format"),
    ("nobody is there", "無法連線到此服務", "Can’t connect to this service"),
])  # fmt: skip
def test_what_goes_wrong_is_said_in_the_language_of_the_page(
    client: TestClient, searches: Searches, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, says: Any, error: str, english: str
) -> None:
    if isinstance(says, str):
        monkeypatch.setenv("WATCHBOT_TAVILY_URL", "http://127.0.0.1:9/search")
    else:
        searches.says = says
    test = lambda: client.post("/api/test-search", json={"search_service": "tavily", "tavily_api_key": KEY}).json()
    with caplog.at_level(logging.DEBUG, logger="watchbot"):
        answer = test()
        assert answer["ok"] is False and answer["error"] == error
        assert asyncio.run(WebSearch(tavily()).answer({"query": "我的秘密"})) == ("我的秘密", SEARCH_FAILED)
    assert "Tavily query failed" in caplog.text and KEY not in caplog.text and "我的秘密" not in caplog.text
    use("en")
    assert test()["error"] == english


@pytest.mark.parametrize("says", [[], {"results": None}, {"results": ["?"]}, {"results": [{"title": None, "url": None, "content": None, "score": None}]}])
def test_an_answer_without_results_is_none(searches: Searches, says: Any) -> None:
    searches.says = (200, says)
    res = asyncio.run(WebSearch(tavily()).search("早安"))
    assert res["ok"] and res["count"] == 0 and "未找到相關網頁結果" in res["formatted"]


def test_what_tavily_says_is_read_without_its_marks(searches: Searches) -> None:
    """It answers with about 1000 characters of Markdown, which often begins with the title once more. With 220 of them the numbers were cut off."""
    said = "# 2026 年成績\n## 打者\n| 項目 | 成績 |\n|---|:---:|\n| 安打 | 144 |\n| 打率 | .275 | [...] \n**投手**：8 勝\n- 防御率 1.79 | " + "完" * 500
    searches.says = (200, {"results": [{"title": "2026 年成績 | 體育新聞", "url": "https://a.example", "content": said}, {"title": "# 1", "url": "https://b.example", "content": "#1 是 C# 和 a-b"}]})
    first, second = asyncio.run(WebSearch(tavily()).search("成績"))["results"]
    assert first["snippet"].startswith("打者 項目 成績 安打 144 打率 .275 … 投手：8 勝 - 防御率 1.79 完完") and len(first["snippet"]) == 400
    assert second["snippet"] == "#1 是 C# 和 a-b"


# ---- an answer that is not as it should be ----


def rows(*some: Any) -> dict[str, Any]:
    return {"results": [*some, {"title": "好的", "url": "https://good.example/1", "content": "今日 18 度", "score": 0.5, "engines": ["bing"]}]}


@pytest.mark.parametrize("bad", [
    *({"score": score} for score in ("abc", [1], {"a": 1}, float("nan"), float("inf"), 10**400)),
    *({"url": url} for url in ("http://[::1", "https://a\u2100b.example/", 5, ["https://a.example"], {"a": 1})),
    *({"engines": engines} for engines in (1, "google", {"google": 1}, [None, {"a": 1}, ["a"]])),
    *({"published_date": date, "publishedDate": date} for date in ({"year": 2027}, ["2027"])),
])  # fmt: skip
@BOTH
def test_a_bad_value_costs_only_itself(searches: Searches, name: str, bad: dict[str, Any]) -> None:
    searches.says = (200, rows({"title": "怪的", "url": "https://odd.example/1", "content": "也是 18 度", "score": 0.1, **bad}))
    res = asyncio.run(one_of(name, searches).search("早安"))
    assert res["ok"] and sorted(r["title"] for r in res["results"]) == ["好的", "怪的"] and "好的（good.example）：今日 18 度" in res["formatted"]
    odd = next(r for r in res["results"] if r["title"] == "怪的")
    assert odd["snippet"] == "也是 18 度" and not [words for words in "{[" if words in res["formatted"]]
    assert odd["domain"] == ("" if "url" in bad else "odd.example") and ("score" not in bad or odd["score"] == 0) and res["engines"] == ["bing"]


@pytest.mark.parametrize("bad", [None, 5, "?", ["a"], {}, {"title": {"a": 1}, "content": ["b"]}, {"title": "", "content": "<b></b>"}])
@BOTH
def test_a_bad_row_is_left_out(searches: Searches, name: str, bad: Any) -> None:
    searches.says = (200, rows(bad, bad))
    res = asyncio.run(one_of(name, searches).search("早安"))
    assert [r["title"] for r in res["results"]] == ["好的"]


@pytest.mark.parametrize("more, told", [
    ({"answers": [5, None, {"answer": {"a": 1}}, ["b"], " ", "台北 18 度", {"answer": "多雲"}]}, "即時摘要：台北 18 度 / 多雲"),
    ({"answers": 5, "infoboxes": {"content": "c"}}, None),
    ({"infoboxes": [{"content": ["c"]}]}, None),
    ({"infoboxes": ["c"]}, None),
])  # fmt: skip
def test_what_searxng_sums_up_is_taken_only_as_text(searches: Searches, more: dict[str, Any], told: str | None) -> None:
    searches.says = (200, {**rows(), **more})
    lines = asyncio.run(one_of("searxng", searches).search("早安"))["formatted"].split("\n")
    assert lines[1:] == [*([told] if told else []), "搜尋結果：", "1. 好的（good.example）：今日 18 度"]


@BOTH
def test_half_of_an_emoji_does_not_stop_the_answer(searches: Searches, name: str) -> None:
    """A service that cuts a text in the middle of one sends it like this, and then nothing could be sent to the model."""
    searches.says = (200, {"results": [{"title": "晴\ud83d", "url": "https://a.example", "content": "今日 18 度\ud83d"}], "answers": ["好\ud83d"]})
    _, text = asyncio.run(one_of(name, searches).answer({"query": "早安"}))
    assert text.encode().decode().endswith("1. 晴（a.example）：今日 18 度")


@pytest.mark.parametrize("place", ["title", "content", "score", "url", "published_date", "engine", "engines", "cut"])
def test_a_key_that_is_repeated_goes_nowhere(client: TestClient, searches: Searches, caplog: pytest.LogCaptureFixture, place: str) -> None:
    said = {"url": f"https://{KEY}.example/{KEY}", "engines": [KEY]}.get(place, KEY)
    title = "字" * 105 + KEY if place == "cut" else "好的"  # the title ends in the middle of it
    searches.says = (200, {"query": KEY, "results": [{"title": title, "url": "https://a.example", "content": "今日 18 度", "score": 0.5, place: said}]})
    with caplog.at_level(logging.DEBUG, logger="watchbot"):
        page = client.post("/api/test-search", json={"search_service": "tavily", "tavily_api_key": KEY}).json()
        res = asyncio.run(WebSearch(tavily()).search("早安"))
        _, text = asyncio.run(WebSearch(tavily()).answer({"query": "早安"}))
    assert page["ok"] and res["count"] == 1 and "1. " in text
    assert not [where for where in (json.dumps(page), json.dumps(res), text, caplog.text) if KEY[:9] in where.lower()]


@pytest.mark.parametrize("key", ["test", "1"])
def test_a_key_of_somebody_elses_service_changes_no_words(searches: Searches, key: str) -> None:
    """`WATCHBOT_TAVILY_URL` can be a service of one's own, where anything is a key."""
    searches.says = (200, {"results": [{"title": "the latest test", "url": "https://a.example", "content": "18 degrees", "score": 0.1}]})
    res = asyncio.run(WebSearch(tavily(tavily_api_key=key)).search("早安"))["results"][0]
    assert (res["title"], res["snippet"], res["score"]) == ("the latest test", "18 degrees", 0.1)


# ---- how long it can take, and how much is read ----


def slowly(seconds: float) -> Callable[[Callable[[bytes], Any]], None]:
    """Each read is quick, so the limit of a read never ends it."""

    def write(send: Callable[[bytes], Any]) -> None:
        for _ in range(round(seconds / 0.05)):
            send(b" ")
            time.sleep(0.05)
        send(json.dumps(FOUND).encode())

    return write


@BOTH
def test_a_search_ends_although_something_still_comes(client: TestClient, searches: Searches, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    searches.says = (200, slowly(6))
    monkeypatch.setattr(web_search, "WHOLE_SEARCH_SEC", 0.5, raising=False)
    began = time.perf_counter()
    _, told = asyncio.run(one_of(name, searches).answer({"query": "早安"}))
    page = client.post("/api/test-search", json={"search_service": name, "tavily_api_key": KEY, "searxng_base_url": searches.url}).json()
    assert time.perf_counter() - began < 5 and page["ok"] is False and page["error"] == "此服務回應逾時"
    searches.says = (200, lambda _send: time.sleep(1))
    monkeypatch.undo()
    monkeypatch.setenv("WATCHBOT_TAVILY_URL", f"{searches.url}/search")
    search = one_of(name, searches)
    assert asyncio.run(search.search("早安", timeout=0.2))["ok"] is False
    # and the model is told what it was always told when nothing came
    assert told == ("搜尋暫時失敗（無法連線 SearXNG），請誠實簡短告知無法查詢即時資料。" if name == "searxng" else SEARCH_FAILED)


@BOTH
def test_a_slow_service_is_waited_for(searches: Searches, name: str) -> None:
    searches.says = (200, slowly(0.8))
    assert asyncio.run(one_of(name, searches).search("早安", timeout=0.5))["count"] == 2
    assert web_search.WHOLE_SEARCH_SEC > 4 + 4 + 8  # to connect, the certificate, and until the first word


@BOTH
def test_not_everything_is_read(client: TestClient, searches: Searches, name: str) -> None:
    searches.says = (200, " " * 6_000_000 + json.dumps(FOUND))
    page = client.post("/api/test-search", json={"search_service": name, "tavily_api_key": KEY, "searxng_base_url": searches.url}).json()
    assert page["ok"] is False and page["error"] == "此服務傳回的格式錯誤"
    searches.says = (200, " " * 1_000_000 + json.dumps(FOUND))
    assert asyncio.run(one_of(name, searches).search("早安"))["count"] == 2


@pytest.mark.parametrize("field, long", [("content", "-" * 60_000 + "x"), ("title", "<" * 200_000), ("content", "<" * 200_000), ("title", f"&#{'1' * 5000};")], ids=["marks", "title", "content", "number"])
@BOTH
def test_a_long_text_does_not_hold_up_everybody(searches: Searches, name: str, field: str, long: str) -> None:
    searches.says = (200, rows({"title": "長的", "url": "https://a.example", "content": "很長", "score": 0.9, field: long}))
    began = time.perf_counter()
    res = asyncio.run(one_of(name, searches).search("早安"))
    assert time.perf_counter() - began < 2 and res["count"] == 2 and len(res["results"][0]["title"]) <= 120 and len(res["results"][0]["snippet"]) <= 400


@BOTH
def test_neither_do_many_of_them(searches: Searches, name: str) -> None:
    one = {"title": "<" * 2000, "url": "https://a.example", "content": "-" * 1990 + "x"}
    searches.says = (200, {"results": [one] * 600, "answers": ["<" * 2000] * 600})
    search = one_of(name, searches)
    began = time.perf_counter()
    assert "1. <<" in asyncio.run(search.answer({"query": "早安"}))[1]
    assert time.perf_counter() - began < 1


@BOTH
def test_a_long_host_name_is_cut(searches: Searches, name: str) -> None:
    usual = "www.a-quite-long-name-of-a-bucket.s3-website.ap-northeast-1.amazonaws.com"
    searches.says = (200, rows({"title": "長的", "url": f"https://{'very.' * 300}long.example/", "content": "c"}, {"title": "平常的", "url": f"https://{usual}/", "content": "c"}))
    found = {r["title"]: r["domain"] for r in asyncio.run(one_of(name, searches).search("早安"))["results"]}
    assert found["平常的"] == usual.removeprefix("www.") and len(found["長的"]) == 100 and found["長的"].endswith("very.long.example")  # the end says whose it is


# ---- the models ----


def test_only_searxng_is_named_to_the_models() -> None:
    searx = WebSearch(GatewaySettings(searxng_base_url="http://192.168.1.5:8080"))
    for api, name in (("openai", "使用 SearXNG "), ("anthropic", " via SearXNG"), ("gemini", " via SearXNG")):
        theirs, other = json.dumps(searx.tool(api), ensure_ascii=False), json.dumps(WebSearch(tavily()).tool(api), ensure_ascii=False)
        assert name in theirs and theirs.replace(name, "") == other and not [n for n in ("SearXNG", "Tavily") if n in other]


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("way", ["omlx", "openai_compat", "deepseek", "deepseek, which refuses", "anthropic, with SearXNG"])
def test_the_models_search_with_tavily(searches: Searches, way: str, fails: bool) -> None:
    """DeepSeek's own search does not go together with other tools, so it changes to this one."""
    model = Model("deepseek" if way.startswith("deepseek") else way)
    if way == "deepseek, which refuses":  # only when it thinks is it asked for both
        model.models.update("m1", ModelProfileUpdate(llm_disable_thinking=False))
    model.settings = tavily(dual_track_opencc=False)
    if fails:
        searches.says = (432, {})
    claude = way.startswith("anthropic")

    def answer(sent: dict[str, Any]) -> httpx.Response:
        if "search_depth" in sent:  # oMLX searches with the client that it has for the model
            return httpx.Response(searches.says[0], json=searches.says[1])
        asked = [s for s in model.asked if "messages" in s]
        if way == "deepseek, which refuses":
            if len(asked) == 1:
                return httpx.Response(400, json={"error": {"message": "deepseek_web_search cannot be used with function tools"}})
            asked.pop()
        if len(asked) == 1:
            content = "".join(e if e == "[DONE]" else f"data: {json.dumps(e)}\n\n" for e in SEARCHES["anthropic" if claude else "openai_compat"]).replace(TODAY[0], TODAY[1]).encode()
        else:
            content = _anthropic_sse_bytes(["你好。"], stop_reason="end_turn") if claude else _openai_sse_bytes(["你好。"])
        return httpx.Response(200, content=content, headers={"content-type": "text/event-stream"})

    model.answer = answer
    sent = [s for s in model.ask("今天有什麼新聞？")[0] if "messages" in s]
    first, last = sent[-2], json.dumps(sent[-1], ensure_ascii=False)
    described = next(t.get("function") or t for t in first["tools"] if "web_search" in (t.get("name"), t.get("function", {}).get("name")))
    assert "SearXNG" not in json.dumps(described, ensure_ascii=False)
    assert ("今日 18 度" in last, SEARCH_FAILED in last) == (not fails, fails)
    assert "SearXNG" not in last and "額度" not in last
    if way.startswith("deepseek"):  # it is told of the search that it has now
        said = sent[-1]["messages"][0]["content"]
        assert "deepseek_web_search" not in said and "web_search" in said
    query = next(s for s in model.asked if "search_depth" in s) if way == "omlx" else searches.asked[-1].body
    assert (query["query"], query["time_range"]) == ("新聞", "day")


@pytest.mark.parametrize("way", ["deepseek", "deepseek, which refuses"])
def test_deepseek_with_tools_has_no_search_without_a_service(way: str) -> None:
    model = Model("deepseek")
    if way == "deepseek, which refuses":
        model.models.update("m1", ModelProfileUpdate(llm_disable_thinking=False))
    model.settings = GatewaySettings(dual_track_opencc=False, search_service="none", searxng_base_url="http://192.168.1.5:8080")
    refusal = httpx.Response(400, json={"error": {"message": "deepseek_web_search cannot be used with function tools"}})
    model.answer = lambda sent: refusal if "deepseek_web_search" in json.dumps(sent.get("tools")) else httpx.Response(200, content=_openai_sse_bytes(["你好。"]), headers={"content-type": "text/event-stream"})
    sent = [s for s in model.ask("今天有什麼新聞？")[0] if "messages" in s]
    assert len(sent) == (2 if way == "deepseek, which refuses" else 1)
    assert [t["function"]["name"] for t in sent[-1]["tools"]] == [model.tools[0].full_name] and "web_search" not in json.dumps(sent[-1])  # nor is it told that it can


@pytest.mark.parametrize("mode, searched", [("off", False), ("searxng", True)])
def test_a_model_that_may_not_search_does_not(searches: Searches, mode: str, searched: bool) -> None:
    """It can ask for the search although it was not offered, and then the words went to Tavily."""
    model = Model("openai_compat")
    model.settings = tavily(dual_track_opencc=False)
    model.models.update("m1", ModelProfileUpdate(llm_search_mode=mode))

    def answer(sent: dict[str, Any]) -> httpx.Response:
        first = len([s for s in model.asked if "messages" in s]) == 1
        content = "".join(e if e == "[DONE]" else f"data: {json.dumps(e)}\n\n" for e in SEARCHES["openai_compat"]).encode() if first else _openai_sse_bytes(["你好。"])
        return httpx.Response(200, content=content, headers={"content-type": "text/event-stream"})

    model.answer = answer
    sent = [s for s in model.ask("今天有什麼新聞？")[0] if "messages" in s]
    assert len(sent) == 2 and bool(searches.asked) == searched and ("今日 18 度" in json.dumps(sent[-1], ensure_ascii=False)) == searched


def asks_to_search(provider: str = "openai_compat") -> httpx.Response:
    return httpx.Response(200, content="".join(e if e == "[DONE]" else f"data: {json.dumps(e)}\n\n" for e in SEARCHES[provider]).encode(), headers={"content-type": "text/event-stream"})


def says_hello() -> httpx.Response:
    return httpx.Response(200, content=_openai_sse_bytes(["你好。"]), headers={"content-type": "text/event-stream"})


def test_deepseek_that_searches_itself_does_not_ask_tavily(searches: Searches) -> None:
    """It thinks, so its own search goes together with other tools. It can still ask for the one that it was not offered."""
    model = Model("deepseek")
    model.models.update("m1", ModelProfileUpdate(llm_disable_thinking=False))
    model.settings = tavily(dual_track_opencc=False)
    model.answer = lambda _sent: asks_to_search() if len(model.asked) == 1 else says_hello()
    sent, _ = model.ask("今天有什麼新聞？")
    assert len(sent) == 2 and searches.asked == []
    assert all([t.get("type") for t in s["tools"]][::len(s["tools"]) - 1] == ["deepseek_web_search", "function"] for s in sent)
    assert sent[1]["messages"][-1]["role"] == "tool" and "不支援的工具：web_search" in sent[1]["messages"][-1]["content"]


@pytest.mark.parametrize("refuses", [True, False])
@pytest.mark.parametrize("way", ["omlx", "openai_compat", "anthropic, with SearXNG"])
def test_a_model_that_takes_no_tools_does_not_search(searches: Searches, way: str, refuses: bool) -> None:
    """The user was told that it cannot."""
    model, claude = Model(way), way.startswith("anthropic")
    model.settings = tavily(dual_track_opencc=False)
    plain = model._answer

    def answer(sent: dict[str, Any]) -> httpx.Response:
        if "search_depth" in sent:  # oMLX searches with the client that it has for the model
            return httpx.Response(200, json=FOUND)
        if refuses and sent.get("tools"):
            return plain(sent)
        if "工具" in json.dumps(sent["messages"][-1], ensure_ascii=False) or "今日 18 度" in json.dumps(sent["messages"][-1], ensure_ascii=False):
            return httpx.Response(200, content=_anthropic_sse_bytes(["你好。"]), headers={"content-type": "text/event-stream"}) if claude else says_hello()
        return asks_to_search("anthropic" if claude else "openai_compat")

    model.answer = answer
    sent, told = model.ask("今天有什麼新聞？")
    searched = [s for s in sent if "search_depth" in s] if way == "omlx" else searches.asked
    assert bool(told) is refuses and bool(searched) is not refuses
    assert ("不支援的工具：web_search" in json.dumps(sent[-1], ensure_ascii=False)) is refuses


def test_gemini_searches_with_tavily(service: Service, searches: Searches, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    asked = gemini(monkeypatch, lambda _sent: ("好。", "") if len(asked) > 1 else ("", "tool"))
    offered = offered_to_gemini(monkeypatch)
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose("gemini", llm_search_mode="searxng", llm_enable_search=True)
        talk.client.post("/api/config", json={"search_service": "tavily", "tavily_api_key": KEY, "searxng_base_url": "http://192.168.1.5:8080"})
        assert talk.client.post("/api/send-text", json={"text": "有什麼新聞"}).json()["ok"] is True
    assert [s.body["query"] for s in searches.asked] == ["新聞"] and "今日 18 度" in asked[-1][-1]
    assert [t["name"] for t in offered[0]] == ["web_search"] and "SearXNG" not in str(offered)


def offered_to_gemini(monkeypatch: pytest.MonkeyPatch) -> list[list[Any]]:
    """The tools of every question that goes to what `gemini` puts in place of the service."""
    from google import genai

    made, offered = genai.Client, []

    def client(*a: Any, **kw: Any) -> Any:
        one = made(*a, **kw)
        ask = one.aio.interactions.create

        async def create(**sent: Any) -> Any:
            offered.append(sent.get("tools") or [])
            return await ask(**sent)

        one.aio.interactions.create = create
        return one

    monkeypatch.setattr(genai, "Client", client)
    return offered


def test_gemini_is_offered_nothing_without_a_service(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    gemini(monkeypatch, lambda _sent: ("好。", ""))
    offered = offered_to_gemini(monkeypatch)
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose("gemini", llm_search_mode="searxng", llm_enable_search=True)
        for settings in ({"searxng_base_url": "http://192.168.1.5:8080"}, {"search_service": "none"}, {"search_service": "tavily"}, {"tavily_api_key": KEY}):
            talk.client.post("/api/config", json=settings)
            talk.client.post("/api/send-text", json={"text": "早安"})
    assert [bool(tools) for tools in offered] == [True, False, False, True]


@pytest.mark.parametrize("provider", ["omlx", "openai_compat", "anthropic"])
def test_nothing_is_offered_without_a_service(service: Service, monkeypatch: pytest.MonkeyPatch, provider: str) -> None:  # noqa: F811
    service.says = lambda _q: (200, anthropic("好。", "end_turn") if provider == "anthropic" else openai("好。", "stop"))
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose(provider, llm_search_mode="searxng", llm_enable_search=True)
        for settings in ({"searxng_base_url": "http://192.168.1.5:8080"}, {"search_service": "none"}, {"search_service": "tavily"}, {"tavily_api_key": KEY}):
            talk.client.post("/api/config", json=settings)
            talk.client.post("/api/send-text", json={"text": "早安"})
    assert service.offered == [True, False, False, True]


@pytest.mark.parametrize("stored, searches_itself", [("searxng", True), ("native", True), ("off", False)])
def test_gemini_live_can_only_search_with_google(monkeypatch: pytest.MonkeyPatch, stored: str, searches_itself: bool) -> None:
    asked: list[Any] = []

    def connect(**kw: Any) -> Any:
        asked.append(kw["config"])
        raise RuntimeError("that is enough")

    monkeypatch.setattr("google.genai.Client", lambda **_kw: SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=connect))))
    settings, profiles = tavily(), ProfileManager()
    models = ModelProfileManager(settings, profiles)
    made = models.create(ModelProfileCreate(name="g", llm_provider="gemini", llm_api_key="test", llm_model="m", gemini_live_model="live", voice_pipeline="gemini_live", llm_search_mode=stored))
    profiles._profiles[profiles.active_id] = profiles.active_profile.model_copy(update={"model_profile_id": made.id})
    callbacks, _ = _make_recorder()
    session = GeminiLiveSession(lambda: settings, profiles, callbacks, lambda *_a, **_kw: None, model_mgr=models)
    with pytest.raises(RuntimeError, match="that is enough"):
        asyncio.run(session.connect())
    assert bool(asked[0].tools) is searches_itself and (not searches_itself or asked[0].tools[0].google_search is not None)


# ---- the buttons of the page ----


def test_a_test_saves_nothing(client: TestClient, searches: Searches) -> None:
    client.post("/api/config", json={"searxng_base_url": "http://192.168.1.5:8080"})
    before = client.get("/api/config").json()
    test = lambda **page: client.post("/api/test-search", json=page).json()
    res = test(search_service="tavily", tavily_api_key=KEY)
    assert {k: res[k] for k in ("ok", "count", "sample_title")} == {"ok": True, "count": 2, "sample_title": "台北市 天氣 預報"} and res["latency_ms"] > 0
    assert searches.asked[-1].body["max_results"] == 3
    assert test(search_service="tavily")["error"] == "尚未設定 API Key"
    assert test(search_service="none")["error"] == "尚未選擇搜尋服務"
    assert test(search_service="searxng", searxng_base_url="")["error"] == "未設定 SearXNG 網址"
    assert test(search_service="searxng", searxng_base_url=f"{searches.url}/")["ok"] is True and searches.asked[-1].path.startswith("/search?q=")
    assert client.get("/api/config").json() == before


@pytest.mark.parametrize("page", [{}, {"tavily_api_key": ""}, {"tavily_api_key": "***"}, None])
def test_without_a_key_the_stored_one_is_tested(client: TestClient, searches: Searches, page: Any) -> None:
    client.post("/api/config", json={"search_service": "tavily", "tavily_api_key": KEY})
    assert client.post("/api/test-search", json=page).json()["ok"] is True and searches.asked[0].key == f"Bearer {KEY}"
    client.post("/api/test-search", json={"tavily_api_key": "tvly-another"})
    assert searches.asked[1].key == "Bearer tvly-another"


@pytest.mark.parametrize("says, error", [((403, ""), "SearXNG 回傳 403 Forbidden：請確認 settings.yml 的 search.formats 已加入 json"), ((500, ""), "此服務發生內部錯誤（500）"), ((200, "<html>"), "此服務傳回的格式錯誤")])
def test_the_page_finds_the_searxng_of_docker(client: TestClient, searches: Searches, monkeypatch: pytest.MonkeyPatch, says: Any, error: str) -> None:
    monkeypatch.setattr("app.routes.system.SEARXNG_IN_DOCKER", searches.url)
    res = client.post("/api/find-searxng").json()
    assert res["ok"] is True and res["url"] == searches.url
    searches.says = says
    for answer in (client.post("/api/find-searxng").json(), client.post("/api/test-search", json={"search_service": "searxng", "searxng_base_url": searches.url}).json()):
        assert answer["ok"] is False and answer["error"] == error
    assert client.get("/api/config").json()["searxng_base_url"] == ""
    assert web_search.SEARXNG_IN_DOCKER == "http://searxng:8080"


def in_docker() -> dict[str, Any]:
    return yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))["services"]


def test_docker_can_add_a_searxng() -> None:
    """It is there only for who asks for it, where the page looks for it, and nobody else on the network reaches it."""
    assert [name for name, service in in_docker().items() if "profiles" not in service] == ["watchbot-gateway"]
    made = in_docker()["searxng"]
    assert web_search.SEARXNG_IN_DOCKER == "http://searxng:8080" and "ports" not in made and "network_mode" not in made
    command = f"docker compose --profile {made['profiles'][0]} up -d"
    page = (REPO / "gateway/static/console/pages/searchSettings.js").read_text(encoding="utf-8")
    assert all(command in text for text in (page, guides(), (REPO / "docker-compose.yml").read_text(encoding="utf-8")))
    assert made.pop("entrypoint")[2].endswith("/usr/local/searxng/entrypoint.sh")
    assert made == {
        "image": "docker.io/searxng/searxng:latest", "container_name": "watchbot-searxng", "profiles": ["searxng"], "restart": "unless-stopped",
        "volumes": ["./searxng:/etc/searxng:ro"], "tmpfs": "/var/cache/searxng", "environment": ["GRANIAN_HOST=0.0.0.0"],
    }  # fmt: skip
    assert "depends_on" not in in_docker()["watchbot-gateway"]  # it is not there without the profile
    settings = yaml.safe_load((REPO / "searxng/settings.yml").read_text(encoding="utf-8"))
    # html too: without it, its own page does not work. A secret in this file would be the same for everybody
    assert settings == {"use_default_settings": True, "search": {"formats": ["html", "json"]}, "server": {"limiter": False}}


@pytest.mark.skipif(sys.platform == "win32", reason="it runs in the container")
def test_searxng_gets_a_new_secret_each_time() -> None:
    shell, option, script = in_docker()["searxng"]["entrypoint"]
    start = "exec /usr/local/searxng/entrypoint.sh"
    assert script.endswith(start) and "$" not in script.replace("$$", "")  # compose would put something of its own there
    shown = script.replace("$$", "$").replace(start, "env")
    secrets = {line for _ in range(2) for line in subprocess.run([shell, option, shown], capture_output=True, text=True, check=True).stdout.splitlines() if line.startswith("SEARXNG_SECRET=")}
    assert len(secrets) == 2 and all(re.fullmatch("SEARXNG_SECRET=[0-9a-f]{64}", s) for s in secrets)


def test_it_can_be_chosen_in_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("SEARCH_SERVICE", "tavily"), ("TAVILY_API_KEY", KEY), ("SEARXNG_BASE_URL", "http://192.168.1.20:8888")):
        assert dotenv_values(REPO / "gateway/.env.example")[name] == ""
        monkeypatch.setenv(name, value)
    s = GatewaySettings()
    assert (s.search_service_now, s.tavily_api_key, s.searxng_base_url) == ("tavily", KEY, "http://192.168.1.20:8888")
