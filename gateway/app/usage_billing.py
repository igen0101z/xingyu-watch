from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TypeVar
from urllib.parse import urlparse

import httpx

from . import clock
from . import config as _config_mod
from .lang import tr
from .model_profiles import LOCAL_LLM_PRESETS, ModelProfile, is_local_endpoint
from .storage import (
    RateLimitedWarn,
    connect_sqlite,
    is_sqlite_corrupt_error,
    quarantine_corrupt_sqlite,
    read_surviving_rows,
    restore_rows,
    sanitize_error_message,
    what_failed,
)

logger = logging.getLogger("watchbot.billing")
_T = TypeVar("_T")

USAGE_DB_PATH: Path | None = None
BALANCE_CACHE_TTL_SEC = 300.0
XAI_USD_TICKS_PER_DOLLAR = 10_000_000_000.0


def _today() -> str:
    return clock.day()


def _month_prefix() -> str:
    return clock.day()[:7]


def estimate_tokens_for_text(text: str) -> int:
    """Lightweight CJK + ASCII token count estimator when an API omits `usage`."""
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        o = ord(ch)
        if (0x4E00 <= o <= 0x9FFF) or (0x3040 <= o <= 0x30FF) or (0x3400 <= o <= 0x4DBF):
            cjk += 1
        elif not ch.isspace():
            other += 1
    return max(1, int(cjk * 0.78 + other * 0.28 + 0.5))


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            total += estimate_tokens_for_text(content) + 4
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total += estimate_tokens_for_text(part["text"])
            total += 4
    return total


def _words(part: Any) -> str:
    """All that is said in a part of a request. Every service has another place for what a tool was asked and what it found."""
    if isinstance(part, str):
        return part
    if isinstance(part, list):
        return "".join(map(_words, part))
    if not isinstance(part, dict):
        return ""
    said = "".join(_words(part.get(key)) for key in ("content", "text", "tool_calls", "function", "output", "result"))
    return said + "".join(str(part[key]) for key in ("arguments", "input") if part.get(key))


@dataclass
class _Request:
    sent: list[dict[str, Any]]
    besides: int
    went_in: int = 0
    came_out: int = 0
    since_then: list[str] = field(default_factory=list)  # what was written after the service last said how much it is


class AnswerUsage:
    """What one answer has used so far: one request for the question, and another one after every tool.

    When somebody stops it, the service has not said everything. The rest is estimated, for each request by what was sent and written."""

    def __init__(self) -> None:
        self._requests: list[_Request] = []

    def taken(self, sent: list[dict[str, Any]], *, besides: int = 0) -> None:
        """The service has taken a request. `besides` are the tokens of what is not text."""
        self._requests.append(_Request(list(sent), besides))  # a copy: what a tool finds is added to the list later

    def wrote(self, *parts: Any) -> None:
        """Before the same event is counted or shown: an answer can be stopped while it is shown."""
        self._requests[-1].since_then += [_words(part) for part in parts]

    def reported(self, went_in: int, came_out: int) -> None:
        """Each time for all of the request so far. Some services say it with every piece, and some only the first at once."""
        now = self._requests[-1]
        now.went_in = max(now.went_in, went_in)
        if came_out > now.came_out:
            now.came_out, now.since_then = came_out, []

    def chat_chunk(self, chunk: dict[str, Any]) -> None:
        """One event of Chat Completions. Its own words are in the usage that comes with them."""
        delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
        self.wrote(delta.get("content"), delta.get("reasoning_content") or delta.get("reasoning"), delta.get("tool_calls"))
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            self.reported(
                int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
                int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
            )

    @property
    def input_tokens(self) -> int:
        return sum(one.went_in for one in self._requests)

    @property
    def output_tokens(self) -> int:
        return sum(one.came_out for one in self._requests)

    @property
    def known(self) -> bool:
        """Whether the service has said anything about it."""
        return self.input_tokens > 0 or self.output_tokens > 0

    def when_stopped(self) -> tuple[int, int, bool]:
        """The input, the output, and whether any of it is estimated."""
        went_in, came_out, estimated = 0, self.output_tokens, False
        for one in self._requests:
            went_in += one.went_in or one.besides + estimate_messages_tokens([{"content": _words(message)} for message in one.sent])
            written = "".join(one.since_then)
            came_out += estimate_tokens_for_text(written)
            estimated = estimated or not one.went_in or not one.came_out or bool(written)
        return went_in, came_out, estimated


def detect_billing_provider(mp: ModelProfile) -> str:
    """Identify which balance / billing provider applies to a ModelProfile."""
    force_paid = bool(getattr(mp, "billing_force_paid", False))
    if mp.llm_provider == "omlx":
        return "openai_compat" if force_paid else "local"
    if mp.llm_provider == "gemini":
        return "gemini"
    if mp.llm_provider == "anthropic":
        return "anthropic"
    if mp.llm_provider == "muse_bridge":
        return "muse_bridge"
    base = (mp.llm_base_url or "").strip().lower()
    preset = (mp.llm_preset or "").strip().lower()
    if "deepseek.com" in base or (preset == "deepseek" and (not base or "deepseek" in base)):
        return "deepseek"
    if "api.x.ai" in base or (preset == "xai" and (not base or "x.ai" in base)):
        return "xai"
    if "openrouter.ai" in base or (preset == "openrouter" and (not base or "openrouter" in base)):
        return "openrouter"
    if not force_paid and (is_local_endpoint(mp.llm_base_url) or preset in LOCAL_LLM_PRESETS):
        return "local"
    return "openai_compat"


def _parse_xai_cents(obj: Any) -> int | None:
    """Parse xAI billing wrapper `{"val": "-1000"}` or raw numeric string into integer USD cents."""
    if obj is None:
        return None
    raw = obj.get("val") if isinstance(obj, dict) else obj
    if raw is None or raw == "":
        return None
    try:
        return int(round(float(str(raw).strip())))
    except (TypeError, ValueError):
        return None


def _format_currency(amount: float, currency: str) -> str:
    cur = (currency or "USD").upper()
    if cur == "CNY":
        return f"¥{amount:.2f}"
    if cur == "EUR":
        return f"€{amount:.2f}"
    if cur == "JPY":
        return f"¥{amount:.0f}"
    if cur == "USD":
        return f"${amount:.2f}"
    return f"{cur} {amount:.2f}"


class UsageStore:
    """Single-file SQLite WAL daily/monthly usage tracker per ModelProfile."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        on_corrupt: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._explicit_path = db_path
        self._on_corrupt = on_corrupt
        self._lock = threading.RLock()
        self._initialized_path: Path | None = None
        self._corrupt_notices: list[dict[str, Any]] = []
        self._surviving_rows: list[dict[str, Any]] = []
        self._warn = RateLimitedWarn(logger, "usage.db")
        self._ensure_schema()

    def get_corrupt_notices(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(n) for n in self._corrupt_notices]

    def _quarantine_and_record(self, path: Path, exc: BaseException) -> Path | None:
        self._initialized_path = None
        backup = quarantine_corrupt_sqlite(path, exc, log=logger)
        if backup is not None:
            self._surviving_rows = read_surviving_rows(backup, "usage_daily")
            notice = {
                "store": "usage",
                "label": tr("用量統計資料庫"),
                "filename": path.name,
                "backup_filename": backup.name,
                "backup_path": str(backup),
                "detected_at": time.time(),
                "reason": sanitize_error_message(exc),
                "restored_rows": 0,
            }
            if not any(n.get("backup_path") == notice["backup_path"] for n in self._corrupt_notices):
                self._corrupt_notices.append(notice)
            if self._on_corrupt is not None:
                try:
                    self._on_corrupt(dict(notice))
                except Exception:
                    pass
        return backup

    @staticmethod
    def _empty_stats() -> dict[str, Any]:
        zero = {
            "requests": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "search_calls": 0,
            "cost_usd": 0.0,
            "estimated": True,
        }
        return {
            "day": _today(),
            "month_key": _month_prefix(),
            "today": dict(zero),
            "month": dict(zero),
        }

    @property
    def db_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        if USAGE_DB_PATH is not None:
            return USAGE_DB_PATH
        return _config_mod.DATA_DIR / "usage.db"

    def _connect(self, *, enable_wal: bool = False) -> sqlite3.Connection:
        return connect_sqlite(self.db_path, enable_wal=enable_wal)

    def _restore_surviving_rows(self, conn: sqlite3.Connection) -> None:
        """Bring back what could still be read from a damaged file (see `_quarantine_and_record`)."""
        if self._surviving_rows:
            self._corrupt_notices[-1]["restored_rows"] = restore_rows(
                conn,
                "usage_daily",
                self._surviving_rows,
                lambda r: len(str(r["day"])) == 10 and int(r["requests"]) >= 0 and float(r["cost_usd"]) >= 0,
            )

    def _init_schema_once(self, path: Path) -> None:
        conn = self._connect(enable_wal=True)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS usage_daily (
                    day              TEXT NOT NULL,
                    model_profile_id TEXT NOT NULL,
                    requests         INTEGER NOT NULL DEFAULT 0,
                    input_tokens     INTEGER NOT NULL DEFAULT 0,
                    output_tokens    INTEGER NOT NULL DEFAULT 0,
                    search_calls     INTEGER NOT NULL DEFAULT 0,
                    cost_usd         REAL NOT NULL DEFAULT 0.0,
                    estimated_only   INTEGER NOT NULL DEFAULT 1,
                    updated_at       REAL NOT NULL,
                    PRIMARY KEY (day, model_profile_id)
                );
                CREATE INDEX IF NOT EXISTS idx_usage_daily_mp_day
                    ON usage_daily (model_profile_id, day);
                """
            )
            self._restore_surviving_rows(conn)
            conn.commit()
            self._surviving_rows = []
            self._initialized_path = path
        finally:
            conn.close()

    def _ensure_schema(self) -> bool:
        with self._lock:
            path = self.db_path
            if self._initialized_path == path and path.exists():
                return True
            for attempt in range(2):
                try:
                    self._init_schema_once(path)
                    self._warn.mark_healthy()
                    return True
                except sqlite3.Error as exc:
                    if attempt == 0 and is_sqlite_corrupt_error(exc):
                        if self._quarantine_and_record(path, exc) is not None:
                            continue
                    self._warn.warn("init", exc)
                    return False
            return False

    def _run_db(self, action: str, fn: Callable[[sqlite3.Connection], _T], fallback: Callable[[], _T]) -> _T:
        with self._lock:
            path = self.db_path
            if not self._ensure_schema():
                return fallback()
            for attempt in range(2):
                conn: sqlite3.Connection | None = None
                try:
                    conn = self._connect()
                    res = fn(conn)
                    self._warn.mark_healthy()
                    return res
                except sqlite3.Error as exc:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    if attempt == 0 and is_sqlite_corrupt_error(exc):
                        if self._quarantine_and_record(path, exc) is not None:
                            if self._ensure_schema():
                                continue
                    self._warn.warn(action, exc)
                    return fallback()
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
            return fallback()

    def record(
        self,
        model_profile_id: str,
        *,
        requests: int = 1,
        input_tokens: int = 0,
        output_tokens: int = 0,
        search_calls: int = 0,
        cost_usd: float = 0.0,
        estimated: bool = True,
        day: str | None = None,
    ) -> dict[str, Any]:
        mp_id = (model_profile_id or "").strip() or "qwen"
        target_day = day or _today()
        req_n = max(0, int(requests))
        in_tok = max(0, int(input_tokens))
        out_tok = max(0, int(output_tokens))
        srch_n = max(0, int(search_calls))
        cost_val = max(0.0, float(cost_usd or 0.0))
        est_flag = 1 if estimated else 0
        now = time.time()

        def _op(conn: sqlite3.Connection) -> bool:
            conn.execute(
                """
                INSERT INTO usage_daily (
                    day, model_profile_id, requests, input_tokens, output_tokens,
                    search_calls, cost_usd, estimated_only, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day, model_profile_id) DO UPDATE SET
                    requests = requests + excluded.requests,
                    input_tokens = input_tokens + excluded.input_tokens,
                    output_tokens = output_tokens + excluded.output_tokens,
                    search_calls = search_calls + excluded.search_calls,
                    cost_usd = cost_usd + excluded.cost_usd,
                    estimated_only = MIN(estimated_only, excluded.estimated_only),
                    updated_at = excluded.updated_at
                """,
                (target_day, mp_id, req_n, in_tok, out_tok, srch_n, cost_val, est_flag, now),
            )
            conn.commit()
            return True

        ok = self._run_db("record", _op, fallback=lambda: False)
        return self.get_stats(mp_id) if ok else self._empty_stats()

    def ever_used(self) -> bool:
        """Whether any model has ever answered here. When that cannot be told, it has."""
        return self._run_db(
            "ever_used",
            lambda conn: conn.execute("SELECT 1 FROM usage_daily WHERE requests > 0 LIMIT 1").fetchone() is not None,
            fallback=lambda: True,
        )

    def get_stats(self, model_profile_id: str) -> dict[str, Any]:
        mp_id = (model_profile_id or "").strip() or "qwen"
        today = _today()
        month_like = f"{_month_prefix()}-%"

        def _fmt(row: sqlite3.Row | None) -> dict[str, Any]:
            if row is None:
                return {
                    "requests": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "search_calls": 0,
                    "cost_usd": 0.0,
                    "estimated": True,
                }
            in_t = int(row["input_tokens"] or 0)
            out_t = int(row["output_tokens"] or 0)
            return {
                "requests": int(row["requests"] or 0),
                "input_tokens": in_t,
                "output_tokens": out_t,
                "total_tokens": in_t + out_t,
                "search_calls": int(row["search_calls"] or 0),
                "cost_usd": round(float(row["cost_usd"] or 0.0), 6),
                "estimated": bool(row["estimated_only"]),
            }

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            t_row = conn.execute(
                """
                SELECT requests, input_tokens, output_tokens, search_calls, cost_usd, estimated_only
                FROM usage_daily
                WHERE model_profile_id = ? AND day = ?
                """,
                (mp_id, today),
            ).fetchone()
            m_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(requests), 0) AS requests,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(search_calls), 0) AS search_calls,
                    COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                    COALESCE(MIN(estimated_only), 1) AS estimated_only
                FROM usage_daily
                WHERE model_profile_id = ? AND day LIKE ?
                """,
                (mp_id, month_like),
            ).fetchone()
            return {
                "day": today,
                "month_key": _month_prefix(),
                "today": _fmt(t_row),
                "month": _fmt(m_row),
            }

        return self._run_db("get_stats", _op, fallback=self._empty_stats)


class BillingBalanceService:
    """Combines persistent local usage stats with cached live provider balance queries."""

    def __init__(
        self,
        usage_store: UsageStore | None = None,
        cache_ttl_sec: float = BALANCE_CACHE_TTL_SEC,
        *,
        on_corrupt: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.usage_store = usage_store or UsageStore(on_corrupt=on_corrupt)
        self.cache_ttl_sec = cache_ttl_sec
        self._balance_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._team_id_cache: dict[str, str] = {}
        self._http_client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(10.0, connect=5.0),
                limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
            )
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        self._http_client = None

    def invalidate(self, model_profile_id: str | None = None) -> None:
        if model_profile_id is None:
            self._balance_cache.clear()
        else:
            self._balance_cache.pop(model_profile_id, None)

    def record_usage(
        self,
        model_profile_id: str,
        *,
        requests: int = 1,
        input_tokens: int = 0,
        output_tokens: int = 0,
        search_calls: int = 0,
        cost_usd: float = 0.0,
        estimated: bool = True,
    ) -> dict[str, Any]:
        return self.usage_store.record(
            model_profile_id,
            requests=requests,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            search_calls=search_calls,
            cost_usd=cost_usd,
            estimated=estimated,
        )

    def _key_fingerprint(self, key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

    async def _fetch_deepseek_balance(self, mp: ModelProfile) -> dict[str, Any]:
        api_key = (mp.llm_api_key or "").strip()
        if not api_key:
            return {
                "status": "needs_key",
                "supported": True,
                "provider": "deepseek",
                "hint": tr("尚未設定 DeepSeek API Key"),
            }
        raw_base = (mp.llm_base_url or "https://api.deepseek.com/v1").strip().rstrip("/")
        parsed = urlparse(raw_base)
        origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else "https://api.deepseek.com"
        url = f"{origin}/user/balance"

        client = self._get_client()
        resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        if resp.status_code != 200:
            return {
                "status": "error",
                "supported": True,
                "provider": "deepseek",
                "error": f"HTTP {resp.status_code}: {resp.text[:120]}",
            }
        data = resp.json()
        infos = data.get("balance_infos") or []
        if not infos:
            return {
                "status": "ok",
                "supported": True,
                "provider": "deepseek",
                "is_available": bool(data.get("is_available", False)),
                "amount": 0.0,
                "currency": "CNY",
                "formatted": "¥0.00",
                "low_balance": True,
                "fetched_at": time.time(),
            }

        # Prefer first balance with positive amount, else CNY, else first entry
        chosen = next((b for b in infos if float(b.get("total_balance") or 0) > 0), None)
        if chosen is None:
            chosen = next((b for b in infos if str(b.get("currency") or "").upper() == "CNY"), infos[0])

        currency = str(chosen.get("currency") or "CNY").upper()
        amount = float(chosen.get("total_balance") or 0.0)
        granted = float(chosen.get("granted_balance") or 0.0)
        topped_up = float(chosen.get("topped_up_balance") or 0.0)
        low_threshold = 5.0 if currency == "CNY" else 1.0
        return {
            "status": "ok",
            "supported": True,
            "provider": "deepseek",
            "is_available": bool(data.get("is_available", amount > 0)),
            "amount": round(amount, 4),
            "currency": currency,
            "formatted": _format_currency(amount, currency),
            "low_balance": amount < low_threshold,
            "granted_balance": round(granted, 4),
            "topped_up_balance": round(topped_up, 4),
            "fetched_at": time.time(),
        }

    async def _fetch_openrouter_balance(self, mp: ModelProfile) -> dict[str, Any]:
        api_key = (mp.llm_api_key or "").strip()
        if not api_key:
            return {
                "status": "needs_key",
                "supported": True,
                "provider": "openrouter",
                "hint": tr("尚未設定 OpenRouter API Key"),
            }
        base = (mp.llm_base_url or "https://openrouter.ai/api/v1").strip().rstrip("/")
        url = f"{base}/credits"
        client = self._get_client()
        resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        if resp.status_code != 200:
            return {
                "status": "error",
                "supported": True,
                "provider": "openrouter",
                "error": f"HTTP {resp.status_code}: {resp.text[:120]}",
            }
        payload = resp.json()
        body = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
        total_credits = float(body.get("total_credits") or 0.0)
        total_usage = float(body.get("total_usage") or 0.0)
        remaining = max(0.0, total_credits - total_usage)
        return {
            "status": "ok",
            "supported": True,
            "provider": "openrouter",
            "amount": round(remaining, 4),
            "currency": "USD",
            "formatted": _format_currency(remaining, "USD"),
            "low_balance": remaining < 1.0,
            "total_credits": round(total_credits, 4),
            "total_usage": round(total_usage, 4),
            "fetched_at": time.time(),
        }

    async def _discover_xai_team_id(self, inference_key: str) -> str:
        fp = self._key_fingerprint(inference_key)
        cached = self._team_id_cache.get(fp)
        if cached:
            return cached
        client = self._get_client()
        resp = await client.get(
            "https://api.x.ai/v1/api-key",
            headers={"Authorization": f"Bearer {inference_key}", "Accept": "application/json"},
        )
        if resp.status_code != 200:
            raise RuntimeError(tr("無法取得 xAI Team ID（HTTP {status_code}），請自行輸入", status_code=resp.status_code))
        data = resp.json()
        team_id = str(data.get("team_id") or data.get("teamId") or "").strip()
        if not team_id:
            raise RuntimeError(tr("無法取得 xAI Team ID，請自行輸入"))
        self._team_id_cache[fp] = team_id
        return team_id

    async def _fetch_xai_balance(self, mp: ModelProfile) -> dict[str, Any]:
        mgmt_key = (mp.billing_api_key or "").strip()
        if not mgmt_key:
            return {
                "status": "needs_key",
                "supported": True,
                "provider": "xai",
                "hint": tr("輸入 Management Key 後即可查詢餘額"),
            }
        team_id = (mp.billing_team_id or "").strip()
        if not team_id:
            inf_key = (mp.llm_api_key or "").strip()
            if not inf_key:
                return {
                    "status": "error",
                    "supported": True,
                    "provider": "xai",
                    "error": tr("查詢 xAI 餘額須設定 API Key 或 Team ID"),
                }
            try:
                team_id = await self._discover_xai_team_id(inf_key)
            except Exception as exc:
                return {
                    "status": "error",
                    "supported": True,
                    "provider": "xai",
                    "error": str(exc),
                }

        client = self._get_client()
        headers = {"Authorization": f"Bearer {mgmt_key}", "Accept": "application/json"}
        bal_url = f"https://management-api.x.ai/v1/billing/teams/{team_id}/prepaid/balance"
        resp = await client.get(bal_url, headers=headers)
        if resp.status_code != 200:
            return {
                "status": "error",
                "supported": True,
                "provider": "xai",
                "team_id": team_id,
                "error": f"HTTP {resp.status_code}: {resp.text[:140]}",
            }
        bal_data = resp.json()
        raw_total_cents = _parse_xai_cents(bal_data.get("total"))
        if raw_total_cents is None:
            raw_total_cents = _parse_xai_cents(bal_data.get("balance"))
        # xAI prepaid ledger stores credit pools with inverted sign ("-1000" == $10.00 remaining)
        prepaid_pool_cents = -raw_total_cents if raw_total_cents is not None else 0

        # Best-effort fetch of active-cycle unsettled prepaid consumption via invoice preview
        cycle_used_cents = 0
        try:
            inv_url = f"https://management-api.x.ai/v1/billing/teams/{team_id}/postpaid/invoice/preview"
            inv_resp = await client.get(inv_url, headers=headers)
            if inv_resp.status_code == 200:
                inv_data = inv_resp.json()
                core = inv_data.get("coreInvoice") or inv_data.get("core_invoice") or {}
                if isinstance(core, dict):
                    used_raw = _parse_xai_cents(
                        core.get("prepaidCreditsUsed") or core.get("prepaid_credits_used")
                    )
                    if used_raw is not None:
                        cycle_used_cents = abs(used_raw)
        except Exception as exc:
            logger.debug("xAI invoice preview optional fetch skipped: %s", what_failed(exc))

        remaining_cents = max(0, prepaid_pool_cents - cycle_used_cents) if prepaid_pool_cents > 0 else max(0, prepaid_pool_cents)
        remaining_usd = remaining_cents / 100.0
        out: dict[str, Any] = {
            "status": "ok",
            "supported": True,
            "provider": "xai",
            "team_id": team_id,
            "amount": round(remaining_usd, 4),
            "currency": "USD",
            "formatted": _format_currency(remaining_usd, "USD"),
            "low_balance": remaining_usd < 1.0,
            "fetched_at": time.time(),
        }
        if cycle_used_cents > 0:
            out["cycle_used_usd"] = round(cycle_used_cents / 100.0, 4)
        return out

    async def get_balance(self, mp: ModelProfile, *, force_refresh: bool = False) -> dict[str, Any]:
        provider = detect_billing_provider(mp)
        if provider == "local":
            return {
                "status": "local_free",
                "supported": False,
                "provider": "local",
                "label": tr("本機免費推論"),
            }
        if provider == "muse_bridge":
            return {
                "status": "muse_bridge",
                "supported": False,
                "provider": "muse_bridge",
                "label": tr("Meta Muse 雲端橋樑"),
            }
        if provider not in ("deepseek", "xai", "openrouter"):
            return {
                "status": "usage_only",
                "supported": False,
                "provider": provider,
                "label": tr("本機用量統計"),
            }

        now = time.time()
        if not force_refresh:
            cached = self._balance_cache.get(mp.id)
            if cached is not None:
                ts, payload = cached
                if now - ts < self.cache_ttl_sec:
                    return {**payload, "cached": True}

        try:
            if provider == "deepseek":
                res = await self._fetch_deepseek_balance(mp)
            elif provider == "openrouter":
                res = await self._fetch_openrouter_balance(mp)
            else:
                res = await self._fetch_xai_balance(mp)
        except Exception as exc:
            logger.warning("Balance check failed for %s (%s): %s", mp.id, provider, what_failed(exc))
            res = {
                "status": "error",
                "supported": True,
                "provider": provider,
                "error": str(exc)[:140],
            }

        # Cache successful & needs_key results; cache errors briefly (30s) to avoid hammering
        ttl_stamp = now if res.get("status") != "error" else (now - max(0.0, self.cache_ttl_sec - 30.0))
        self._balance_cache[mp.id] = (ttl_stamp, res)
        return {**res, "cached": False}

    async def get_profile_billing(self, mp: ModelProfile, *, force_refresh: bool = False) -> dict[str, Any]:
        balance = await self.get_balance(mp, force_refresh=force_refresh)
        usage = self.usage_store.get_stats(mp.id)
        return {
            "model_profile_id": mp.id,
            "model_name": mp.name,
            "badge": mp.badge,
            "billing_provider": detect_billing_provider(mp),
            "balance": balance,
            "usage": usage,
        }

    async def get_all_billing(
        self,
        model_profiles: list[ModelProfile],
        *,
        force_refresh: bool = False,
    ) -> dict[str, dict[str, Any]]:
        results = await asyncio.gather(
            *(self.get_profile_billing(mp, force_refresh=force_refresh) for mp in model_profiles),
            return_exceptions=False,
        )
        return {item["model_profile_id"]: item for item in results}
