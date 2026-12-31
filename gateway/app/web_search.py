from __future__ import annotations

import html
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from .lang import tr
from .language_rules import before_the_rules
from .storage import what_failed

logger = logging.getLogger("watchbot.web_search")

_WHITESPACE_RE = re.compile(r"\s+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BARE_URL_RE = re.compile(r"https?://\S+")

VALID_TIME_RANGES = frozenset({"day", "week", "month", "year"})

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


async def execute_searxng_tool_call(
    base_url: str,
    raw_args: Any,
    *,
    max_results: int = 5,
    timeout: float = 8.0,
    client: httpx.AsyncClient | None = None,
) -> tuple[str, str]:
    """Execute one `web_search` function call against SearXNG and return `(query, formatted_text)`."""
    query, time_range = parse_web_search_args(raw_args)
    if not query:
        return "", "缺少搜尋關鍵字，請改用具體關鍵字或直接回覆。"
    res = await searxng_search(
        base_url,
        query,
        max_results=max_results,
        time_range=time_range,
        timeout=timeout,
        client=client,
    )
    if res.get("ok"):
        return query, format_search_results_for_llm(
            query,
            res.get("results") or [],
            res.get("answers") or [],
        )
    return query, f"搜尋暫時失敗（{res.get('error') or '無法連線 SearXNG'}），請誠實簡短告知無法查詢即時資料。"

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
        clean_ans = [_clean_snippet(a, max_chars=240) for a in answers if (a or "").strip()]
        if clean_ans:
            lines.append("即時摘要：" + " / ".join(clean_ans[:2]))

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
        resp = await http.get(
            search_url,
            params=params,
            headers={"Accept": "application/json", "User-Agent": "WatchBot-Gateway/2.4"},
            timeout=httpx.Timeout(timeout, connect=4.0),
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
        payload = resp.json()
    except Exception as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        logger.warning("SearXNG query failed (%s): %s", search_url, what_failed(exc))
        return {
            "ok": False,
            "query": clean_q,
            "url": search_url,
            "latency_ms": latency_ms,
            "error": str(exc),
            "results": [],
            "answers": [],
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
            if isinstance(ans, str) and ans.strip():
                answers.append(ans.strip())
            elif isinstance(ans, dict) and str(ans.get("answer") or "").strip():
                answers.append(str(ans.get("answer")).strip())

    raw_infoboxes = payload.get("infoboxes") if isinstance(payload, dict) else []
    if isinstance(raw_infoboxes, list):
        for box in raw_infoboxes[:1]:
            if isinstance(box, dict):
                bc = str(box.get("content") or "").strip()
                if bc:
                    answers.append(bc)

    # Deduplicate by normalized URL / title and keep top-scoring results
    sorted_raw = sorted(
        [r for r in raw_results if isinstance(r, dict)],
        key=lambda r: float(r.get("score") or 0.0),
        reverse=True,
    )
    cap = max(1, min(int(max_results or 5), 10))
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    engines_used: set[str] = set()
    for r in sorted_raw:
        url = str(r.get("url") or "").strip()
        title = _clean_snippet(str(r.get("title") or ""), max_chars=120)
        snippet = _clean_snippet(str(r.get("content") or ""), max_chars=220)
        if not title and not snippet:
            continue
        url_key = url.rstrip("/").lower()
        if url_key and url_key in seen_urls:
            continue
        if url_key:
            seen_urls.add(url_key)
        domain = urlparse(url).netloc.lower().removeprefix("www.") if url else ""
        pub = str(r.get("publishedDate") or r.get("pubdate") or "").strip()[:16]
        eng = str(r.get("engine") or "").strip()
        if eng:
            engines_used.add(eng)
        for e in (r.get("engines") or []):
            if isinstance(e, str) and e.strip():
                engines_used.add(e.strip())
        items.append(
            {
                "title": title,
                "url": url,
                "domain": domain,
                "snippet": snippet,
                "published_date": pub,
                "score": round(float(r.get("score") or 0.0), 3),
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


async def test_searxng_connection(base_url: str, *, query: str = "taipei weather") -> dict[str, Any]:
    """Quick connectivity & JSON-format health check for SearXNG."""
    res = await searxng_search(base_url, query, max_results=3, timeout=6.0)
    if not res.get("ok"):
        return {
            "ok": False,
            "url": res.get("url") or normalize_searxng_url(base_url),
            "latency_ms": res.get("latency_ms", 0.0),
            "error": res.get("error") or tr("連線失敗"),
        }
    return {
        "ok": True,
        "url": res["url"],
        "latency_ms": res["latency_ms"],
        "count": res["count"],
        "engines": res.get("engines", []),
        "sample_title": res["results"][0]["title"] if res["results"] else "",
    }
