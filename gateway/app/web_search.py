from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

from .config import GatewaySettings
from .lang import tr
from .language_rules import before_the_rules
from .storage import what_failed

logger = logging.getLogger("watchbot.web_search")

_WHITESPACE_RE = re.compile(r"\s+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BARE_URL_RE = re.compile(r"https?://\S+")
_MARKDOWN_MARKS_RE = re.compile(r"^#+[ \t]+|^[ \t|:-]*-{3}[ \t|:-]*$|\|", re.MULTILINE)

SEARXNG_IN_DOCKER = "http://searxng:8080"  # the service of docker-compose.yml
VALID_TIME_RANGES = frozenset({"day", "week", "month", "year"})

WHOLE_SEARCH_SEC = 20.0  # to connect, the certificate and the first word can take 16 of them
MOST_BYTES = 4_000_000  # a search has ten or a few hundred thousand

LOCAL_WEB_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "使用 SearXNG 搜尋即時網路資訊（如天氣、氣溫、最新新聞、股價、賽事、即時事件、人物或查證事實）。"
                "一般日常閒聊不需要呼叫。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "簡潔明確的搜尋關鍵字（可包含城市、日期或主題）",
                    },
                    "time_range": {
                        "type": "string",
                        "enum": ["", "day", "week", "month", "year"],
                        "description": "選填時效過濾：查詢今日天氣或最新新聞可用 day 或 week，一般搜尋留空即可。",
                    },
                },
                "required": ["query"],
            },
        },
    }
]

ANTHROPIC_SEARXNG_TOOL: dict[str, Any] = {
    "name": "web_search",
    "description": (
        "Search the live web via SearXNG for real-time weather, news, stock prices, events, or factual lookup. "
        "Do not call for casual everyday conversation."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Concise search query (may include city, date, or topic).",
            },
            "time_range": {
                "type": "string",
                "enum": ["", "day", "week", "month", "year"],
                "description": "Optional recency filter (e.g. 'day' or 'week' for weather/news); leave empty otherwise.",
            },
        },
        "required": ["query"],
    },
}

GEMINI_SEARXNG_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "web_search",
    "description": (
        "Search the live web via SearXNG for real-time weather, news, stock prices, events, or factual lookup. "
        "Do not call for casual everyday conversation."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Concise search query (may include city, date, or topic).",
            },
            "time_range": {
                "type": "string",
                "enum": ["", "day", "week", "month", "year"],
                "description": "Optional recency filter (day, week, month, year); leave empty otherwise.",
            },
        },
        "required": ["query"],
    },
}


def parse_web_search_args(raw_args: Any) -> tuple[str, str]:
    """Parse tool arguments (dict or JSON string) into `(query, time_range)`."""
    if isinstance(raw_args, dict):
        parsed = raw_args
    else:
        txt = str(raw_args or "").strip()
        if not txt:
            return "", ""
        try:
            obj = json.loads(txt)
            parsed = obj if isinstance(obj, dict) else {"query": str(obj)}
        except json.JSONDecodeError:
            m = re.search(r'"query"\s*:\s*"([^"]+)"', txt)
            parsed = {"query": m.group(1)} if m else {"query": txt[:120]}
    query = str(parsed.get("query") or parsed.get("q") or "").strip()
    time_range = str(parsed.get("time_range") or "").strip().lower()
    if time_range not in VALID_TIME_RANGES:
        time_range = ""
    return query, time_range


LOCAL_WEB_SEARCH_HINT = (
    "【即時聯網查詢能力】你已內建即時網路搜尋工具（web_search）。"
    "當主人詢問天氣、氣溫、新聞、股價、賽事、即時資訊，或請你幫忙查詢／搜尋時，"
    "請直接靜默呼叫 web_search（不要先說「讓我查一下」「請稍等」），取得最新事實後再以你的角色口吻簡短回覆最終結果（1～3 句）；"
    "切勿說自己無法連網或憑空猜測，也不要把內心思考過程、搜尋步驟、工具名稱或網址唸出來。"
    "即使搜尋結果是中文或英文，最終回覆仍必須嚴格遵守目前的語言模式與輸出格式（日語模式必須翻譯成純日語，雙語模式每行嚴格使用 `純日語||台灣繁體中文`）。"
    "平常日常閒聊不需要搜尋，直接自然回應即可。"
)


def inject_local_web_search_hint(
    messages: list[dict[str, Any]],
    *,
    hint_text: str = LOCAL_WEB_SEARCH_HINT,
) -> list[dict[str, Any]]:
    """Inject local web_search capability note into the system prompt without mutating stored history."""
    out = [dict(m) for m in messages]
    for m in out:
        if m.get("role") == "system":
            content = str(m.get("content") or "")
            if "web_search" in content or "即時聯網" in content:
                return out
            m["content"] = before_the_rules(content, hint_text)
            return out
    out.insert(0, {"role": "system", "content": hint_text})
    return out


def normalize_searxng_url(raw_url: str) -> str:
    """Normalize a SearXNG base URL to `http(s)://host[:port]` (without trailing `/search`)."""
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = f"http://{url}"
    if url.endswith("/search"):
        url = url[: -len("/search")].rstrip("/")
    return url


def _clean_snippet(raw: str, max_chars: int = 220) -> str:
    txt = html.unescape(raw or "")
    txt = _HTML_TAG_RE.sub(" ", txt)
    txt = _WHITESPACE_RE.sub(" ", txt).strip()
    if len(txt) > max_chars:
        txt = txt[: max_chars - 1].rstrip() + "…"
    return txt


def strip_urls_for_speech(text: str) -> str:
    """Strip markdown links / bare URLs so TTS never reads raw URLs aloud."""
    if not text:
        return ""
    out = _MARKDOWN_LINK_RE.sub(r"\1", text)
    out = _BARE_URL_RE.sub("", out)
    out = re.sub(r"\[\s*\d+\s*\]", "", out)
    return _WHITESPACE_RE.sub(" ", out).strip()


def format_search_results_for_llm(
    query: str,
    results: list[dict[str, Any]],
    answers: list[str] | None = None,
) -> str:
    """Render compact, high-signal search context for local LLM consumption."""
    lines: list[str] = [f"搜尋關鍵字：{query}"]
    if answers:
        clean_ans = [_clean_snippet(a, max_chars=240) for a in [a for a in answers if (a or "").strip()][:2]]
        if clean_ans:
            lines.append("即時摘要：" + " / ".join(clean_ans))

    if not results:
        lines.append("（未找到相關網頁結果，請誠實告知目前查無確切資訊，不要編造數據。）")
        return "\n".join(lines)

    lines.append("搜尋結果：")
    for idx, item in enumerate(results, start=1):
        title = item.get("title") or "(無標題)"
        snippet = item.get("snippet") or ""
        source = item.get("domain") or ""
        pub = item.get("published_date") or ""
        meta_parts = [p for p in (source, pub) if p]
        meta = f"（{' · '.join(meta_parts)}）" if meta_parts else ""
        if snippet:
            lines.append(f"{idx}. {title}{meta}：{snippet}")
        else:
            lines.append(f"{idx}. {title}{meta}")
    return "\n".join(lines)


async def _ask(http: httpx.AsyncClient, method: str, url: str, *, timeout: float, **sent: Any) -> tuple[httpx.Response, bytes]:
    """The answer and what is in it. `timeout` is for each read, and never ends one that comes a little at a time: so the whole has
    a limit too."""
    content = bytearray()
    try:
        async with asyncio.timeout(WHOLE_SEARCH_SEC), http.stream(method, url, timeout=httpx.Timeout(timeout, connect=4.0), **sent) as resp:
            async for piece in resp.aiter_bytes():
                content += piece
                if len(content) > MOST_BYTES:
                    raise json.JSONDecodeError("Too long", "", 0)
    except TimeoutError as exc:
        raise httpx.ReadTimeout("") from exc  # as if nothing had come: the models are told the same
    return resp, bytes(content)


def _text(value: Any) -> str:
    """One value of an answer, when it is a text. It is cut here, because cleaning a very long one holds up everybody. Half of an
    emoji is left out: with it, nothing could be sent to the model."""
    return str(value or "")[:2000].encode("utf-8", "ignore").decode() if isinstance(value, (str, int, float)) else ""


def _score(row: dict[str, Any]) -> float:
    try:
        score = float(row.get("score") or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return score if math.isfinite(score) else 0.0


def _domain(url: str) -> str:
    try:
        domain = urlparse(url).netloc.lower().removeprefix("www.")
    except ValueError:
        return ""
    return domain if len(domain) <= 100 else "…" + domain[-99:]  # the end says whose it is


def _without_sign_in(text: str) -> str:
    """An address can have a name and a password in it, before the `@`."""
    return re.sub(r"(?<=://)[^/\s]*@", "", text)


def _why_for_the_model(exc: Exception) -> str:
    """What the models were always told, but not the password of the address. With a `/` in it, the address is none, and the error
    repeats the password as if it were the port."""
    return "Invalid URL" if isinstance(exc, httpx.InvalidURL) else _without_sign_in(str(exc))


async def searxng_search(
    base_url: str,
    query: str,
    *,
    max_results: int = 5,
    time_range: str = "",
    timeout: float = 8.0,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Query a SearXNG instance via its JSON API and return normalized results."""
    from .voice_service import explain_service_error  # it uses this module

    norm_base = normalize_searxng_url(base_url)
    clean_q = (query or "").strip()
    if not norm_base:
        return {"ok": False, "query": clean_q, "error": tr("未設定 SearXNG 網址"), "results": [], "answers": []}
    if not clean_q:
        return {"ok": False, "query": clean_q, "error": tr("缺少搜尋關鍵字"), "results": [], "answers": []}

    params: dict[str, str] = {"q": clean_q, "format": "json"}
    period = (time_range or "").strip().lower()
    if period in VALID_TIME_RANGES:
        params["time_range"] = period

    search_url = f"{norm_base}/search"
    t0 = time.perf_counter()
    close_client = client is None
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=4.0))
    try:
        resp, content = await _ask(
            http,
            "GET",
            search_url,
            params=params,
            headers={"Accept": "application/json", "User-Agent": "WatchBot-Gateway/2.4"},
            timeout=timeout,
        )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if resp.status_code == 403:
            return {
                "ok": False,
                "query": clean_q,
                "url": search_url,
                "latency_ms": latency_ms,
                "error": tr("SearXNG 回傳 403 Forbidden：請確認 settings.yml 的 search.formats 已加入 json"),
                "results": [],
                "answers": [],
            }
        resp.raise_for_status()
        payload = json.loads(content)
    except Exception as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        logger.warning("SearXNG query failed (%s): %s", re.sub(r"(?s)(?<=://).*@", "", search_url), what_failed(exc))
        return {
            "ok": False,
            "query": clean_q,
            "url": search_url,
            "latency_ms": latency_ms,
            "error": _why_for_the_model(exc),
            "results": [],
            "answers": [],
            "for_page": explain_service_error(exc),
        }
    finally:
        if close_client:
            await http.aclose()

    raw_results = payload.get("results") if isinstance(payload, dict) else []
    if not isinstance(raw_results, list):
        raw_results = []

    raw_answers = payload.get("answers") if isinstance(payload, dict) else []
    answers: list[str] = []
    if isinstance(raw_answers, list):
        for ans in raw_answers:
            if isinstance(ans, (str, dict)) and (said := _text(ans.get("answer") if isinstance(ans, dict) else ans).strip()):
                answers.append(said)

    raw_infoboxes = payload.get("infoboxes") if isinstance(payload, dict) else []
    if isinstance(raw_infoboxes, list):
        for box in raw_infoboxes[:1]:
            if isinstance(box, dict):
                bc = _text(box.get("content")).strip()
                if bc:
                    answers.append(bc)

    return _found(clean_q, search_url, latency_ms, raw_results, answers, max_results)


def _how_many(max_results: int) -> int:
    return max(1, min(int(max_results or 5), 10))


def _found(
    clean_q: str,
    search_url: str,
    latency_ms: float,
    raw_results: list[Any],
    answers: list[str],
    max_results: int,
    max_chars: int = 220,
) -> dict[str, Any]:
    # Deduplicate by normalized URL / title and keep top-scoring results
    sorted_raw = sorted([r for r in raw_results if isinstance(r, dict)], key=_score, reverse=True)
    cap = _how_many(max_results)
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    engines_used: set[str] = set()
    for r in sorted_raw:
        url = _text(r.get("url")).strip()
        url_key = url.rstrip("/").lower()
        if url_key and url_key in seen_urls:
            continue
        title = _clean_snippet(_text(r.get("title")), max_chars=120)
        snippet = _clean_snippet(_text(r.get("content")), max_chars=max_chars)
        if not title and not snippet:
            continue
        if url_key:
            seen_urls.add(url_key)
        pub = (_text(r.get("publishedDate")) or _text(r.get("pubdate"))).strip()[:16]
        engines = r.get("engines")
        engines_used |= {e.strip() for e in map(_text, [r.get("engine"), *(engines if isinstance(engines, list) else [])]) if e.strip()}
        items.append(
            {
                "title": title,
                "url": url,
                "domain": _domain(url),
                "snippet": snippet,
                "published_date": pub,
                "score": round(_score(r), 3),
            }
        )
        if len(items) >= cap:
            break

    formatted = format_search_results_for_llm(clean_q, items, answers)
    return {
        "ok": True,
        "query": clean_q,
        "url": search_url,
        "latency_ms": latency_ms,
        "count": len(items),
        "engines": sorted(engines_used),
        "results": items,
        "answers": answers,
        "formatted": formatted,
    }


def tavily_url() -> str:
    """`WATCHBOT_TAVILY_URL` is another place that answers in the same way."""
    return os.environ.get("WATCHBOT_TAVILY_URL", "").strip() or "https://api.tavily.com/search"


def _without_marks(markdown: str, title: str) -> str:
    """The text of a page as Tavily has it: without the marks, and without the title at the beginning, which is there already."""
    first, _, rest = markdown.partition("\n")
    heading = first.lstrip("# ").strip()
    text = rest if first.startswith("#") and heading and heading in title else markdown
    return _MARKDOWN_MARKS_RE.sub(" ", text.replace("[...]", "…").replace("**", ""))


async def tavily_search(
    api_key: str,
    query: str,
    *,
    max_results: int = 5,
    time_range: str = "",
    timeout: float = 8.0,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Ask Tavily, and return the same as `searxng_search`."""
    from .voice_service import format_service_error  # it uses this module

    clean_q = query.strip()
    if not clean_q:
        return {"ok": False, "query": clean_q, "error": tr("缺少搜尋關鍵字"), "results": [], "answers": []}
    # A longer question is refused
    asked: dict[str, Any] = {"query": clean_q[:400], "search_depth": "basic", "max_results": _how_many(max_results)}
    if (period := time_range.strip().lower()) in VALID_TIME_RANGES:
        asked["time_range"] = period
    url, t0 = tavily_url(), time.perf_counter()
    http = client or httpx.AsyncClient()
    try:
        resp, content = await _ask(http, "POST", url, json=asked, headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout)
        resp.raise_for_status()
        if len(api_key) >= 8:  # it can be repeated in there. A shorter one is none of Tavily, and could be a part of a word
            content = content.replace(api_key.encode(), b"***")
        payload = json.loads(content)
    except Exception as exc:
        logger.warning("Tavily query failed: %s", what_failed(exc))
        used_up = tr("Tavily 的額度已用完")
        known = {401: tr("API Key 錯誤"), 429: tr("搜尋次數過多，請稍後再試"), 432: used_up, 433: used_up}
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
        return {
            "ok": False,
            "query": clean_q,
            "url": url,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "error": known.get(status) or format_service_error(exc, kind="service"),
            "results": [],
            "answers": [],
        }
    finally:
        if client is None:
            await http.aclose()
    results = payload.get("results") if isinstance(payload, dict) else None
    read = [
        {**r, "publishedDate": r.get("published_date"), "content": _without_marks(_text(r.get("content")), _text(r.get("title")))}
        for r in (results[:20] if isinstance(results, list) else [])  # it never has more
        if isinstance(r, dict)
    ]
    # It sends about 1000 characters of each page. In the first 220 the answer is often missing
    return _found(clean_q, url, round((time.perf_counter() - t0) * 1000.0, 1), read, [], max_results, max_chars=400)


@dataclass(frozen=True)
class _Service:
    access: Callable[[GatewaySettings], str]  # the key or the address. Without it nothing can be searched
    missing: str
    search: Callable[..., Awaitable[dict[str, Any]]]


_SERVICES = {
    "tavily": _Service(lambda s: s.tavily_api_key.strip(), "尚未設定 API Key", tavily_search),
    "searxng": _Service(lambda s: normalize_searxng_url(s.searxng_base_url), "未設定 SearXNG 網址", searxng_search),
    "none": _Service(lambda _: "", "尚未選擇搜尋服務", searxng_search),  # it is never asked
}

# For the model. Why it failed is in the log, and on the page that tests the search
SEARCH_FAILED = "搜尋暫時失敗，請誠實簡短告知無法查詢即時資料。"


class WebSearch:
    """The search service that is chosen in `settings`, for all models that do not search by themselves."""

    def __init__(self, settings: GatewaySettings) -> None:
        self.id = settings.search_service_now
        self._service = _SERVICES[self.id]
        self._access = self._service.access(settings)
        self._max_results = settings.searxng_max_results

    @property
    def ready(self) -> bool:
        return bool(self._access)

    def tool(self, api: Literal["openai", "anthropic", "gemini"]) -> dict[str, Any]:
        """How it is described to the model. What was always said about SearXNG stays; the others are not named."""
        tool = json.loads(json.dumps({"openai": LOCAL_WEB_TOOLS[0], "anthropic": ANTHROPIC_SEARXNG_TOOL, "gemini": GEMINI_SEARXNG_TOOL}[api]))
        if self.id != "searxng":
            described = tool["function"] if api == "openai" else tool
            described["description"] = described["description"].replace("使用 SearXNG ", "").replace(" via SearXNG", "")
        return tool

    async def search(
        self,
        query: str,
        *,
        max_results: int | None = None,
        time_range: str = "",
        timeout: float = 8.0,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        if not self.ready:
            return {"ok": False, "query": query, "error": tr(self._service.missing), "results": [], "answers": []}
        return await self._service.search(
            self._access,
            query,
            max_results=max_results or self._max_results,
            time_range=time_range,
            timeout=timeout,
            client=client,
        )

    async def answer(self, raw_args: Any) -> tuple[str, str]:
        """Execute one `web_search` function call and return `(query, formatted_text)`."""
        query, time_range = parse_web_search_args(raw_args)
        if not query:
            return "", "缺少搜尋關鍵字，請改用具體關鍵字或直接回覆。"
        res = await self.search(query, time_range=time_range)
        if res.get("ok"):
            return query, format_search_results_for_llm(
                query,
                res.get("results") or [],
                res.get("answers") or [],
            )
        if self.id == "searxng":
            return query, f"搜尋暫時失敗（{res.get('error') or '無法連線 SearXNG'}），請誠實簡短告知無法查詢即時資料。"
        return query, SEARCH_FAILED


def _tested(res: dict[str, Any]) -> dict[str, Any]:
    """What a page is told about a search that was only a test."""
    if not res.get("ok"):
        return {
            "ok": False,
            "url": res.get("url") or "",
            "latency_ms": res.get("latency_ms", 0.0),
            "error": res.get("for_page") or res.get("error") or tr("連線失敗"),
        }
    return {
        "ok": True,
        "url": res["url"],
        "latency_ms": res["latency_ms"],
        "count": res["count"],
        "engines": res.get("engines", []),
        "sample_title": res["results"][0]["title"] if res["results"] else "",
    }


async def test_searxng_connection(base_url: str, *, query: str = "taipei weather") -> dict[str, Any]:
    """Quick connectivity & JSON-format health check for SearXNG."""
    return _tested(await searxng_search(base_url, query, max_results=3, timeout=6.0))


async def try_search(settings: GatewaySettings) -> dict[str, Any]:
    """The same for the service that is chosen in `settings`."""
    return _tested(await WebSearch(settings).search("taipei weather", max_results=3))
