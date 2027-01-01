from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import json
import logging
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin

import httpx
from pydantic import BaseModel, Field

from . import __version__, clock
from . import config as _cfg_mod
from .config import _url_origin_key
from .lang import listed, tr
from .language_rules import before_the_rules
from .storage import InFile, backup_corrupt_file, is_there, load_json_safe, what_failed

logger = logging.getLogger("watchbot.mcp")

McpTransport = Literal["http", "stdio"]

MCP_SERVERS_PATH: Path | None = None
MCP_PROTOCOL_VERSION = "2024-11-05"
MAX_ANSWER_BYTES = 8 * 1024 * 1024
HTTP_EXTRA_SEC = 10.0  # for the greeting, on top of the time for the request
_SLUG_SAFE_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_CJK_CHAR_RE = re.compile(r"[\u3000-\u9fff\uf900-\ufaff]")
_SECRET_KEY_HINTS = ("key", "token", "secret", "pass", "auth", "ical", "cookie", "cred", "session", "bearer", "signature")
_PLAIN_HEADERS = {"accept", "accept-language", "cache-control", "content-type", "mcp-protocol-version", "user-agent"}

_MUTATING_WORDS = (
    "create",
    "add",
    "insert",
    "update",
    "edit",
    "patch",
    "modify",
    "delete",
    "remove",
    "drop",
    "cancel",
    "move",
    "rename",
    "write",
    "post",
    "send",
    "publish",
    "turn_on",
    "turn_off",
    "toggle",
    "call_service",
    "execute",
    "exec",
    "run",
    "book",
    "schedule",
    "invite",
    "rsvp",
    "respond",
    "set",
    "put",
    "clear",
    "reset",
    "mark",
    "append",
    "prepend",
    "reply",
    "transfer",
    "purge",
    "forget",
    "click",
    "press",
    "submit",
    "upload",
    "archive",
    "unarchive",
    "pin",
    "unpin",
    "assign",
    "unassign",
    "approve",
    "reject",
    "revoke",
    "grant",
    "trigger",
    "invoke",
    "restart",
    "enable",
    "disable",
    "install",
    "uninstall",
    "save",
    "store",
    "upsert",
    "replace",
    "merge",
    "commit",
    "push",
    "deploy",
    "manage",
    "sync",
    "subscribe",
    "unsubscribe",
    "flag",
    "unflag",
    "mute",
    "unmute",
    "share",
    "buy",
    "purchase",
    "pay",
    "acknowledge",
    "ack",
    "dismiss",
    "fix",
    "repair",
    "notify",
    "notification",
    "check_in",
    "checkin",
    "check_out",
    "checkout",
    "sign_in",
    "sign_out",
)
_READONLY_WORDS = (
    "list",
    "get",
    "read",
    "search",
    "find",
    "query",
    "fetch",
    "show",
    "check",
    "view",
    "count",
    "status",
    "info",
    "freebusy",
    "color",
    "current_time",
    "current-time",
    "today",
    "upcoming",
    "describe",
    "inspect",
    "browse",
    "lookup",
)


def _resolve_mcp_servers_path() -> Path:
    if MCP_SERVERS_PATH is not None:
        return MCP_SERVERS_PATH
    return _cfg_mod.DATA_DIR / "mcp_servers.json"


def _is_secret_key(k: str) -> bool:
    low = (k or "").strip().lower()
    return any(h in low for h in _SECRET_KEY_HINTS)


def _is_secret_header(k: str) -> bool:
    """Services choose the names of their headers freely, so all but the well-known harmless ones count as secret."""
    return (k or "").strip().lower() not in _PLAIN_HEADERS


def _sanitize_slug(raw: str, fallback: str = "tool", max_len: int = 24) -> str:
    cleaned = _SLUG_SAFE_RE.sub("_", (raw or "").strip()).strip("_").lower()
    return (cleaned or fallback)[:max_len]


def make_namespaced_tool_name(server_id: str, orig_name: str) -> str:
    """Create a collision-free, OpenAI/Anthropic/Gemini-safe tool identifier (`<= 64` chars)."""
    s_slug = _sanitize_slug(server_id, fallback="srv", max_len=18)
    t_slug = _sanitize_slug(orig_name, fallback="tool", max_len=38)
    name = f"mcp__{s_slug}__{t_slug}"
    return name[:64]


def is_explicit_read_only_annotation(annotations: dict[str, Any] | None) -> bool:
    """Return True ONLY when MCP tool metadata explicitly declares `readOnlyHint: true` (and not destructive)."""
    if not isinstance(annotations, dict):
        return False
    if annotations.get("destructiveHint") is True:
        return False
    return annotations.get("readOnlyHint") is True


_CHANGES_ZH = ("建立", "新增", "新建", "修改", "更新", "變更", "刪除", "移除", "取消", "傳送", "發送", "寄出", "預約", "預訂", "訂購", "設定", "執行", "上傳", "购买", "購買", "创建", "删除", "发送", "预约", "预订", "设置", "执行", "上传", "变更")


def _says_that_it_changes_something(description: str) -> bool:
    """Only how the description begins: "Creates a reservation", but not "Gets the events. Does not change anything"."""
    text = (description or "").strip()
    first = re.match(r"[A-Za-z]+", text)
    if first is None:
        return text.startswith(_CHANGES_ZH)
    word = first.group().lower()
    return bool({word, word.removesuffix("s"), word.removesuffix("es"), word.removesuffix("ing"), word.removesuffix("ing") + "e"} & set(_MUTATING_WORDS))


def classify_tool_read_only(
    name: str,
    description: str = "",
    annotations: dict[str, Any] | None = None,
) -> bool:
    """Classify whether an MCP tool appears read-only (`True`) for UI badges & one-click presets.

    Note (R6): First-discovery auto-enable uses `is_explicit_read_only_annotation()` strictly;
    this heuristic is ONLY advisory so unannotated mutating tools never auto-enable silently.
    """
    if isinstance(annotations, dict):
        if annotations.get("destructiveHint") is True or annotations.get("readOnlyHint") is False:
            return False
        if annotations.get("readOnlyHint") is True:
            return True

    # Split camelCase + punctuation into discrete word tokens so substrings like
    # `forget`/`budget`/`target`/`spread`/`thread` never false-match `get`/`read`.
    raw_name = (name or "").strip()
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw_name)
    low_name = camel_split.lower().replace("-", "_")
    tokens = [t for t in re.split(r"[^a-z0-9]+", low_name) if t]
    token_set = set(tokens)
    joined = "_".join(tokens)
    padded = f"_{joined}_"

    if "_as_read_" in padded or "_as_unread_" in padded:
        return False

    for m in _MUTATING_WORDS:
        mw = m.strip("_").replace("-", "_")
        if "_" in mw:
            if f"_{mw}_" in padded:
                return False
        elif mw in token_set:
            return False

    if _says_that_it_changes_something(description):
        return False

    for r in _READONLY_WORDS:
        rw = r.strip("_").replace("-", "_")
        if "_" in rw:
            if f"_{rw}_" in padded:
                return True
        elif rw in token_set:
            return True

    # Conservative description fallback: only trust explicit read-only statements
    low_desc = (description or "").lower()
    if any(k in low_desc for k in ("delete", "remove", "create", "update", "modify", "write", "send", "cancel")):
        return False
    if any(k in low_desc for k in ("read-only", "read only", "readonly")):
        return True
    # Conservative default: treat unknown tools as non-read-only so user opts in explicitly
    return False


def estimate_tool_tokens(name: str, description: str, input_schema: dict[str, Any] | None) -> int:
    """Estimate prompt token overhead of one tool definition (0 ms heuristic, ~±10-15%)."""
    payload = {
        "name": name or "",
        "description": (description or "")[:480],
        "parameters": input_schema or {"type": "object", "properties": {}},
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    cjk_cnt = len(_CJK_CHAR_RE.findall(raw))
    other_cnt = max(0, len(raw) - cjk_cnt)
    est = int(round(cjk_cnt * 0.78 + other_cnt / 3.8)) + 16
    return max(24, est)


def _normalize_input_schema(raw_schema: Any) -> dict[str, Any]:
    if not isinstance(raw_schema, dict):
        return {"type": "object", "properties": {}}
    schema = dict(raw_schema)
    if "type" not in schema:
        schema["type"] = "object"
    if schema.get("type") == "object" and "properties" not in schema:
        schema["properties"] = {}
    return schema


class McpToolConfig(BaseModel):
    name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})
    enabled: bool = False
    read_only: bool = True
    est_tokens: int = 80


class McpServerConfig(BaseModel):
    id: str
    name: str
    badge: str = "🧩"
    enabled: bool = True
    transport: McpTransport = "stdio"
    # HTTP / SSE transport
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    # stdio transport
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    # Character-level authorization: empty list [] = all characters; non-empty = only listed profile IDs
    allowed_profiles: list[str] = Field(default_factory=list)
    # Cached discovered tools + per-tool allowlist
    tools: list[McpToolConfig] = Field(default_factory=list)
    last_discovered_at: float = 0.0
    last_error: str = ""


class McpServerCreate(BaseModel):
    id: str | None = None
    name: str
    badge: str = "🧩"
    enabled: bool = True
    transport: McpTransport = "stdio"
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    allowed_profiles: list[str] = Field(default_factory=list)


class McpServerUpdate(BaseModel):
    name: str | None = None
    badge: str | None = None
    enabled: bool | None = None
    transport: McpTransport | None = None
    url: str | None = None
    headers: dict[str, str] | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    allowed_profiles: list[str] | None = None
    tool_states: dict[str, bool] | None = None


class ResolvedMcpTool(BaseModel):
    full_name: str
    server_id: str
    server_name: str
    server_badge: str
    original_name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool
    est_tokens: int


DEFAULT_ALLOWED_STDIO_COMMANDS: frozenset[str] = frozenset(
    {
        "python",
        "python3",
        "node",
        "npx",
        "uv",
        "uvx",
        "deno",
        "bun",
        "bunx",
        "google-calendar-mcp",
    }
)
_INLINE_EVAL_FLAGS: frozenset[str] = frozenset({"-c", "-e", "--eval", "-p", "--print"})


def is_web_stdio_mcp_allowed() -> bool:
    """Return True only when host operator explicitly opts in to creating/editing stdio MCP servers via Web API."""
    return (os.environ.get("WATCHBOT_ALLOW_WEB_STDIO_MCP") or "").strip().lower() in ("1", "true", "yes")


def validate_stdio_command(command: str, args: list[str] | None = None) -> None:
    """Secondary defense-in-depth executable check for stdio MCP servers.

    Primary security boundaries are Access Token authentication plus `WATCHBOT_ALLOW_WEB_STDIO_MCP=1`
    opt-in (default OFF for web creation/modification). This allowlist is supplementary hygiene only.
    """
    cmd = (command or "").strip()
    if not cmd:
        raise ValueError(tr("stdio 模式必須填寫執行指令（例如 npx、uvx、node 或 python）"))
    if (os.environ.get("WATCHBOT_MCP_ALLOW_ANY_COMMAND") or "").strip().lower() in ("1", "true", "yes"):
        return

    extra_raw = (os.environ.get("WATCHBOT_MCP_ALLOWED_COMMANDS") or "").strip()
    allowed = set(DEFAULT_ALLOWED_STDIO_COMMANDS)
    if extra_raw:
        for item in extra_raw.split(","):
            tok = item.strip().lower()
            if tok:
                allowed.add(tok)

    base = Path(cmd).name.lower()
    for ext in (".exe", ".cmd", ".bat", ".sh"):
        if base.endswith(ext):
            base = base[: -len(ext)]
            break
    if base not in allowed:
        allowed_disp = ", ".join(sorted(DEFAULT_ALLOWED_STDIO_COMMANDS))
        raise ValueError(
            tr("不允許的 stdio MCP 指令 `{cmd}`（預設白名單：{allowed_disp}；若需放寬請於環境變數設定 WATCHBOT_MCP_ALLOWED_COMMANDS）", cmd=cmd, allowed_disp=allowed_disp)
        )

    if base in ("python", "python3", "node", "deno", "bun"):
        for a in (args or []):
            tok = str(a).strip().lower()
            if tok in _INLINE_EVAL_FLAGS or tok.startswith("--eval="):
                raise ValueError(tr("基於安全考量，stdio MCP 指令 `{base}` 禁止透過 `{a}` 執行內嵌程式碼", base=base, a=a))


class McpRefusedError(RuntimeError):
    """The server answered, and said no."""


class McpNoAnswerError(RuntimeError):
    """The server was asked, and nobody knows whether it did it."""


class _StdioMcpSession:
    """Lazy persistent JSON-RPC 2.0 stdio session for a single MCP server."""

    _STDERR_MAX_BYTES = 8192

    def __init__(self, cfg: McpServerConfig) -> None:
        self._cfg = cfg
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._req_id = 0
        self._initialized = False
        self._stderr_buf = bytearray()
        self._stderr_task: asyncio.Task[None] | None = None
        self._zone_name = ""  # that it was started with

    def _resolve_command(self) -> tuple[str, list[str]]:
        cmd = (self._cfg.command or "").strip()
        args = [str(a) for a in (self._cfg.args or [])]
        validate_stdio_command(cmd, args)
        # Map `python`/`python3` to the active gateway virtualenv interpreter so built-in modules always work
        if cmd.lower() in ("python", "python3"):
            return sys.executable, args
        found = shutil.which(cmd)
        if not found:
            raise RuntimeError(tr("找不到指令 `{cmd}`，請確認 Gateway 的主機已安裝該執行環境", cmd=cmd))
        return found, args

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """Continuously drain child stderr into a bounded ring buffer so noisy servers never deadlock."""
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    break
                self._stderr_buf.extend(chunk)
                if len(self._stderr_buf) > self._STDERR_MAX_BYTES:
                    del self._stderr_buf[: -self._STDERR_MAX_BYTES]
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _ensure_started(self, timeout: float = 20.0) -> None:
        if self._proc is not None and self._proc.returncode is None and self._initialized and self._zone_name == clock.zone_name():
            return
        await self.close()
        exe, args = self._resolve_command()
        self._zone_name = clock.zone_name()
        env = {
            **os.environ,
            "WATCHBOT_TIMEZONE": self._zone_name,  # our calendar server asks for it
            "PYTHONIOENCODING": "utf-8",  # what MCP is written in; Python on Windows would take the system's (C-67)
        }
        for k, v in (self._cfg.env or {}).items():
            if str(k).strip():
                env[str(k).strip()] = str(v)
        cwd = str(_cfg_mod.GATEWAY_DIR)
        self._stderr_buf.clear()
        self._proc = await asyncio.create_subprocess_exec(
            exe,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=cwd,
            limit=MAX_ANSWER_BYTES,  # an answer is one line
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc))
        self._req_id = 0
        self._initialized = False
        try:
            await self._rpc_unlocked(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "watchbot-gateway", "version": __version__},
                },
                timeout=timeout,
            )
            await self._notify_unlocked("notifications/initialized", {})
            self._initialized = True
        except Exception:
            await self.close()
            raise

    async def _notify_unlocked(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self._proc is None or self._proc.stdin is None:
            return
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        line = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        await self._proc.stdin.drain()

    async def _read_stderr_tail(self) -> str:
        task = self._stderr_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=0.15)
            except Exception:
                pass
        return self._stderr_buf.decode("utf-8", errors="ignore").strip()

    async def _rpc_unlocked(self, method: str, params: dict[str, Any] | None, *, timeout: float) -> Any:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError(tr("MCP stdio 子程序尚未啟動"))
        self._req_id += 1
        req_id = self._req_id
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            async with asyncio.timeout(timeout):  # sending counts too: a program that does not read makes that wait
                self._proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                await self._proc.stdin.drain()
                return _result_of(await self._answer(req_id))
        except TimeoutError as exc:
            raise TimeoutError(tr("MCP `{method}` 等待逾時（>{timeout:.0f}s）", method=method, timeout=timeout)) from exc

    async def _answer(self, req_id: int) -> dict[str, Any]:
        while True:
            try:
                raw_line = await self._proc.stdout.readline()
            except ValueError as exc:
                raise RuntimeError(tr("MCP 伺服器的回應過大")) from exc
            if not raw_line:
                err_tail = await self._read_stderr_tail()
                detail = f"：{err_tail[:220]}" if err_tail else ""
                raise RuntimeError(tr("MCP stdio 子程序意外結束（code={returncode}）{detail}", returncode=self._proc.returncode, detail=detail))
            txt = raw_line.decode("utf-8", errors="ignore").strip()
            if not txt or not txt.startswith("{"):
                continue
            try:
                msg = json.loads(txt)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            # Ignore notifications / logs from server while waiting for our response ID
            if msg.get("id") == req_id:
                return msg

    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 18.0) -> Any:
        async with self._lock:
            for attempt in range(2):
                asked = False
                try:
                    await self._ensure_started(timeout=max(timeout, 20.0))
                    asked = method == "tools/call"
                    return await self._rpc_unlocked(method, params, timeout=timeout)
                except McpRefusedError:
                    raise
                except Exception as exc:
                    await self.close()
                    if asked:  # it may have been done, and doing it again would be a second event in the calendar
                        raise McpNoAnswerError(str(exc)) from exc
                    if attempt == 1:
                        raise
            raise RuntimeError(tr("MCP stdio 呼叫失敗"))

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        stderr_task = self._stderr_task
        self._stderr_task = None
        if proc is not None:
            try:
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:
                pass
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.2)
                except Exception:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=1.2)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            try:
                transport = getattr(proc, "_transport", None)
                if transport is not None:
                    transport.close()
            except Exception:
                pass
        if stderr_task is not None:
            if not stderr_task.done():
                stderr_task.cancel()
            try:
                await asyncio.wait_for(stderr_task, timeout=0.5)
            except (asyncio.CancelledError, Exception):
                pass
        self._stderr_buf.clear()


def _answer_to(raw: str, expected_id: int) -> dict[str, Any] | None:
    """The answer to this request, when it is in there. Other messages may come first, and answers to other requests are not ours."""
    try:
        found = json.loads(raw)
    except ValueError:
        return None
    for msg in found if isinstance(found, list) else [found]:
        if not isinstance(msg, dict) or not ("result" in msg or msg.get("error") is not None):
            continue
        if str(msg.get("id")) == str(expected_id) or (msg.get("id") is None and msg.get("error") is not None):
            return msg
    return None


async def _read_answer(resp: httpx.Response, expected_id: int) -> dict[str, Any] | None:
    """Reads only until the answer is there: some servers keep the connection open afterwards."""
    size = 0
    if "text/event-stream" not in (resp.headers.get("content-type") or "").lower():
        body = bytearray()
        async for chunk in resp.aiter_bytes():
            body += chunk
            if len(body) > MAX_ANSWER_BYTES:
                raise RuntimeError(tr("MCP 伺服器的回應過大"))
        return _answer_to(body.decode("utf-8", errors="replace"), expected_id)
    data: list[str] = []
    async for line in resp.aiter_lines():
        size += len(line)
        if size > MAX_ANSWER_BYTES:
            raise RuntimeError(tr("MCP 伺服器的回應過大"))
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line and data:
            if (msg := _answer_to("\n".join(data), expected_id)) is not None:
                return msg
            data.clear()
    return _answer_to("\n".join(data), expected_id)


def _result_of(msg: dict[str, Any]) -> Any:
    if msg.get("error") is not None:
        err = msg["error"]
        raise McpRefusedError(f"MCP error: {err.get('message') if isinstance(err, dict) else err}")
    return msg.get("result")


def _is_same_service(a: httpx.URL, b: httpx.URL) -> bool:
    """Also when a server sends everybody from http to https."""
    port = {"http": 80, "https": 443}
    one, other = ((u.host, u.scheme, u.port or port.get(u.scheme)) for u in (a, b))
    return one == other or (one[0] == other[0] and one[1:] == ("http", 80) and other[1:] == ("https", 443))


async def _http_mcp_request(cfg: McpServerConfig, method: str, params: dict[str, Any] | None = None, *, timeout: float = 18.0) -> Any:
    """Call an HTTP MCP server (supports Streamable HTTP 2025-03-26 JSON/SSE + legacy `/sse` transport)."""
    asked = asyncio.Event()  # set when the request itself goes out, after the greeting
    try:
        async with asyncio.timeout(timeout + HTTP_EXTRA_SEC):
            return await _http_mcp_call(cfg, method, params, asked, timeout=timeout)
    except (McpRefusedError, httpx.ConnectError, httpx.ConnectTimeout):
        raise
    except Exception as exc:
        why = tr("MCP `{method}` 等待逾時（>{timeout:.0f}s）", method=method, timeout=timeout) if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else str(exc)
        raise (McpNoAnswerError if asked.is_set() else RuntimeError)(why) from exc


async def _http_mcp_call(cfg: McpServerConfig, method: str, params: dict[str, Any] | None, asked: asyncio.Event, *, timeout: float) -> Any:
    url = (cfg.url or "").strip()
    if not url:
        raise ValueError(tr("HTTP MCP 必須填寫伺服器網址（URL）"))
    if not url.startswith(("http://", "https://")):
        url = f"http://{url}"

    base_headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    own = {str(k).strip(): str(v).strip() for k, v in (cfg.headers or {}).items() if str(k).strip() and str(v).strip()}
    base_headers.update(own)

    async def _only_to_that_service(request: httpx.Request) -> None:
        """What was entered for a service, keys above all, does not go where it sends us (C-62)."""
        if not _is_same_service(httpx.URL(url), request.url):
            for name in (*own, "Mcp-Session-Id"):
                if name.lower() not in ("content-type", "accept"):
                    request.headers.pop(name, None)

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=8.0), follow_redirects=True, event_hooks={"request": [_only_to_that_service]}
    ) as client:
        # Legacy SSE endpoint detection (`/sse` path)
        if url.rstrip("/").endswith("/sse"):
            return await _legacy_sse_mcp_request(client, url, base_headers, method, params, asked, timeout=timeout)

        session_id = ""

        async def _post_rpc(rpc_id: int | None, rpc_method: str, rpc_params: dict[str, Any] | None) -> Any:
            nonlocal session_id
            headers = dict(base_headers)
            if session_id:
                headers["Mcp-Session-Id"] = session_id
            body: dict[str, Any] = {"jsonrpc": "2.0", "method": rpc_method}
            if rpc_id is not None:
                body["id"] = rpc_id
            if rpc_params is not None:
                body["params"] = rpc_params

            async with client.stream("POST", url, headers=headers, json=body) as resp:
                if resp.status_code == 405 and rpc_method == "initialize":
                    raise _FallbackLegacySse()
                if resp.status_code in (401, 403):
                    raise McpRefusedError(tr("MCP 驗證失敗（HTTP {status_code}），請檢查 Headers 授權金鑰", status_code=resp.status_code))
                resp.raise_for_status()
                sid = resp.headers.get("mcp-session-id")
                if sid:
                    session_id = sid.strip()
                if rpc_id is None or resp.status_code == 202:
                    return None
                msg = await _read_answer(resp, rpc_id)
            if msg is None:
                raise RuntimeError(tr("MCP SSE 回應未包含有效 JSON-RPC 結果"))
            return _result_of(msg)

        try:
            await _post_rpc(
                1,
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "watchbot-gateway", "version": __version__},
                },
            )
            try:
                await _post_rpc(None, "notifications/initialized", {})
            except Exception:
                pass
            asked.set()
            return await _post_rpc(2, method, params)
        except _FallbackLegacySse:
            return await _legacy_sse_mcp_request(client, url, base_headers, method, params, asked, timeout=timeout)


class _FallbackLegacySse(Exception):
    pass


async def _legacy_sse_mcp_request(
    client: httpx.AsyncClient,
    sse_url: str,
    headers: dict[str, str],
    method: str,
    params: dict[str, Any] | None,
    asked: asyncio.Event,
    *,
    timeout: float = 18.0,
) -> Any:
    """Support legacy MCP HTTP+SSE servers (`GET /sse` -> `event: endpoint` -> `POST` messages)."""
    sse_headers = {**headers, "Accept": "text/event-stream"}
    sse_headers.pop("Content-Type", None)

    async with client.stream("GET", sse_url, headers=sse_headers) as stream:
        if stream.status_code in (401, 403):
            raise McpRefusedError(tr("MCP SSE 驗證失敗（HTTP {status_code}）", status_code=stream.status_code))
        stream.raise_for_status()

        post_url = ""
        responses: dict[int, dict[str, Any]] = {}
        got_endpoint = asyncio.Event()
        got_reply: dict[int, asyncio.Event] = {1: asyncio.Event(), 2: asyncio.Event()}

        async def _reader() -> None:
            nonlocal post_url
            ev_name = "message"
            data_buf: list[str] = []

            def _dispatch() -> None:
                nonlocal post_url, ev_name
                if not data_buf:
                    return
                raw = "\n".join(data_buf).strip()
                data_buf.clear()
                if ev_name == "endpoint":
                    post_url = urljoin(sse_url, raw)
                    got_endpoint.set()
                else:
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        return
                    if isinstance(obj, dict) and obj.get("id") in got_reply:
                        rid = int(obj["id"])
                        responses[rid] = obj
                        got_reply[rid].set()
                ev_name = "message"

            async for line in stream.aiter_lines():
                if not line:
                    _dispatch()
                    continue
                if line.startswith("event:"):
                    ev_name = line[6:].strip() or "message"
                elif line.startswith("data:"):
                    data_buf.append(line[5:].lstrip())
            _dispatch()

        reader_task = asyncio.create_task(_reader())
        try:
            await asyncio.wait_for(got_endpoint.wait(), timeout=min(8.0, timeout))
            init_resp = await client.post(
                post_url,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "watchbot-gateway", "version": __version__},
                    },
                },
            )
            init_resp.raise_for_status()
            await asyncio.wait_for(got_reply[1].wait(), timeout=min(8.0, timeout))

            await client.post(
                post_url,
                headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            )

            call_body: dict[str, Any] = {"jsonrpc": "2.0", "id": 2, "method": method}
            if params is not None:
                call_body["params"] = params
            asked.set()
            call_resp = await client.post(post_url, headers=headers, json=call_body)
            call_resp.raise_for_status()
            await asyncio.wait_for(got_reply[2].wait(), timeout=timeout)

            return _result_of(responses[2])
        finally:
            reader_task.cancel()
            try:
                await reader_task
            except BaseException:
                pass


_ZH_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


def _parse_iso_dt(obj: Any) -> tuple[datetime | None, bool]:
    """Parse a Google Calendar start/end dict (`{'dateTime': ...}` or `{'date': ...}`) into the time of the user."""
    if not isinstance(obj, dict):
        return None, False
    dt_raw = obj.get("dateTime")
    if isinstance(dt_raw, str) and dt_raw.strip():
        s = dt_raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=clock.zone())
            return clock.local(dt), False
        except Exception:
            return None, False
    d_raw = obj.get("date")
    if isinstance(d_raw, str) and d_raw.strip():
        try:
            d = date.fromisoformat(d_raw.strip()[:10])
            return datetime(d.year, d.month, d.day, 0, 0, tzinfo=clock.zone()), True
        except Exception:
            return None, True
    return None, False


def _relative_week_tag(ev_date: date, today: date) -> str:
    wd = _ZH_WEEKDAYS[ev_date.weekday()]
    this_mon = today - timedelta(days=today.weekday())
    this_sun = this_mon + timedelta(days=6)
    next_mon = this_mon + timedelta(days=7)
    next_sun = this_mon + timedelta(days=13)
    prev_mon = this_mon - timedelta(days=7)

    if this_mon <= ev_date <= this_sun:
        wk = f"本週{wd}"
    elif next_mon <= ev_date <= next_sun:
        wk = f"下週{wd}"
    elif prev_mon <= ev_date < this_mon:
        wk = f"上週{wd}"
    else:
        wk = f"週{wd}"

    diff = (ev_date - today).days
    if diff == 0:
        return f"今天・{wk}"
    if diff == 1:
        return f"明天・{wk}"
    if diff == 2:
        return f"後天・{wk}"
    if diff == -1:
        return f"昨天・{wk}"
    return wk


def _try_compact_calendar_json(raw_text: str, *, now: datetime | None = None) -> str | None:
    """Compact verbose Google Calendar MCP JSON into concise lines with explicit week labels.

    Eliminates JSON bloat (`htmlLink`/`etag`/`creator`/`reminders`), prevents 2,400-char truncation,
    and pre-computes exact `本週X / 下週X / 今天 / 明天` labels so LLMs never miscalculate calendar dates.
    """
    txt = (raw_text or "").strip()
    if not txt.startswith("{"):
        return None
    try:
        data = json.loads(txt)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    # 1) Calendar events payload (`list-events` / `search-events`)
    events = data.get("events")
    if isinstance(events, list):
        cur_dt = clock.local(now)
        today = cur_dt.date()
        this_mon = today - timedelta(days=today.weekday())
        this_sun = this_mon + timedelta(days=6)
        next_mon = this_mon + timedelta(days=7)
        next_sun = this_mon + timedelta(days=13)
        header = (
            f"【日曆查詢結果】今天是 {today:%Y-%m-%d}（週{_ZH_WEEKDAYS[today.weekday()]}）；"
            f"本週={this_mon.month}/{this_mon.day}(一)～{this_sun.month}/{this_sun.day}(日)；"
            f"下週={next_mon.month}/{next_mon.day}(一)～{next_sun.month}/{next_sun.day}(日)。"
        )
        if not events:
            return f"{header}\n此查詢區間內沒有任何行程活動。"
        lines = [f"{header} 共 {len(events)} 筆活動："]
        for ev in events[:30]:
            if not isinstance(ev, dict):
                continue
            summary = str(ev.get("summary") or "（無標題行程）").strip()
            st_dt, is_all_day = _parse_iso_dt(ev.get("start"))
            en_dt, _ = _parse_iso_dt(ev.get("end"))
            if st_dt is not None:
                rel = _relative_week_tag(st_dt.date(), today)
                last = clock.last_day(st_dt, en_dt or st_dt)
                if is_all_day:
                    until = f"～{last:%Y-%m-%d}（{_relative_week_tag(last, today)}）" if last > st_dt.date() else ""
                    when = f"{st_dt:%Y-%m-%d}（{rel}）{until}全天"
                elif last > st_dt.date():
                    when = f"{st_dt:%Y-%m-%d}（{rel}）{st_dt:%H:%M}～{en_dt:%Y-%m-%d}（{_relative_week_tag(en_dt.date(), today)}）{en_dt:%H:%M}"
                elif en_dt is not None and en_dt.date() == st_dt.date():
                    when = f"{st_dt:%Y-%m-%d}（{rel}）{st_dt:%H:%M}–{en_dt:%H:%M}"
                elif en_dt is not None:
                    when = f"{st_dt:%Y-%m-%d %H:%M}（{rel}）～{en_dt:%m/%d %H:%M}"
                else:
                    when = f"{st_dt:%Y-%m-%d}（{rel}）{st_dt:%H:%M}"
            else:
                when = "（日期未知）"
            extras: list[str] = []
            loc = str(ev.get("location") or "").strip()
            if loc:
                extras.append(f"地點：{loc[:80]}")
            desc = re.sub(r"\s+", " ", str(ev.get("description") or "")).strip()
            if desc:
                extras.append(f"備註：{desc[:120]}")
            cal_name = str(ev.get("calendarName") or ev.get("calendarSummary") or "").strip()
            if cal_name:
                extras.append(f"日曆：{cal_name[:30]}")
            suffix = ("｜" + "｜".join(extras)) if extras else ""
            lines.append(f"- {when}｜{summary}{suffix}")
        return "\n".join(lines)

    # 2) Calendars list payload (`list-calendars`)
    cals = data.get("calendars")
    if isinstance(cals, list):
        if not cals:
            return "【日曆清單】目前找不到可用日曆。"
        lines = [f"【日曆清單】共 {len(cals)} 個日曆："]
        for c in cals[:25]:
            if not isinstance(c, dict):
                continue
            name = str(c.get("summary") or c.get("id") or "未命名").strip()
            cid = str(c.get("id") or "").strip()
            prim = "（主日曆）" if c.get("primary") else ""
            role = str(c.get("accessRole") or "").strip()
            role_txt = f" [{role}]" if role else ""
            lines.append(f"- {name}{prim}{role_txt}｜id={cid}")
        return "\n".join(lines)

    return None


def format_mcp_call_result(result: Any, *, max_chars: int = 3200) -> str:
    """Convert an MCP `tools/call` result object into concise plain text for LLM consumption."""
    if result is None:
        return "（工具未回傳內容）"
    if isinstance(result, str):
        compacted = _try_compact_calendar_json(result)
        txt = compacted if compacted is not None else result.strip()
        return txt[:max_chars] or "（空白結果）"
    if isinstance(result, dict):
        is_error = bool(result.get("isError"))
        content = result.get("content")
        parts: list[str] = []
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    parts.append(str(block))
                    continue
                btype = block.get("type")
                if btype == "text" and block.get("text"):
                    raw_t = str(block["text"]).strip()
                    comp = None if is_error else _try_compact_calendar_json(raw_t)
                    parts.append(comp if comp is not None else raw_t)
                elif btype == "resource":
                    res = block.get("resource") or {}
                    if isinstance(res, dict) and res.get("text"):
                        parts.append(str(res["text"]).strip())
                elif btype == "image":
                    parts.append("（回傳了一張圖片）")
        if not parts:
            parts.append(json.dumps(result, ensure_ascii=False))
        joined = "\n".join(p for p in parts if p).strip()
        if len(joined) > max_chars:
            joined = joined[: max_chars - 1].rstrip() + "…"
        if is_error:
            return f"工具執行失敗：{joined}"
        return joined or "（執行完成，無文字回傳）"
    return str(result)[:max_chars]


_CONNECTION = ("transport", "url", "headers", "command", "args", "env")


class McpManager(InFile):
    """Central MCP Client Hub: manages MCP servers, per-tool allowlists, character scoping & live calls."""

    _kept_in_file = ("_servers",)

    def __init__(self) -> None:
        self._servers: dict[str, McpServerConfig] = {}
        self._stdio_sessions: dict[str, _StdioMcpSession] = {}
        self._load()
        self._as_in_file()

    def _load(self) -> None:
        path = _resolve_mcp_servers_path()
        self._servers = {}
        if not is_there(path):
            return
        raw, was_corrupt = load_json_safe(path, kind=(dict, list), log=logger)
        if was_corrupt:
            return
        try:
            items = raw.get("servers") if isinstance(raw, dict) else raw
            for item in items or []:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                try:
                    srv = McpServerConfig(**item)
                    self._servers[srv.id] = srv
                except Exception as exc:
                    logger.warning("Skipping invalid MCP server config %s: %s", item.get("id"), what_failed(exc))
        except Exception as exc:
            backup_corrupt_file(path, exc, log=logger)

    def _file(self) -> Path:
        return _resolve_mcp_servers_path()

    def _save(self) -> None:
        payload = {"servers": [s.model_dump() for s in self._servers.values()]}
        self._write_or_undo(payload)

    def _generate_unique_id(self, requested: str | None, name: str) -> str:
        base = _sanitize_slug(requested or name, fallback="mcp", max_len=20)
        if base not in self._servers:
            return base
        idx = 2
        while f"{base}_{idx}" in self._servers:
            idx += 1
        return f"{base}_{idx}"

    def get(self, server_id: str) -> McpServerConfig | None:
        return self._servers.get(server_id)

    def public_dict(self, srv: McpServerConfig) -> dict[str, Any]:
        d = srv.model_dump()
        d["headers"] = {k: ("***" if _is_secret_header(k) and v else v) for k, v in srv.headers.items()}
        d["env"] = {k: ("***" if _is_secret_key(k) and v else v) for k, v in srv.env.items()}
        enabled_tools = [t for t in srv.tools if t.enabled]
        d["tools_count"] = len(srv.tools)
        d["enabled_tools_count"] = len(enabled_tools)
        d["enabled_est_tokens"] = sum(t.est_tokens for t in enabled_tools) if srv.enabled else 0
        return d

    def list_public(self) -> list[dict[str, Any]]:
        return [self.public_dict(s) for s in self._servers.values()]

    def global_stats(self) -> dict[str, Any]:
        total_servers = len(self._servers)
        active_servers = sum(1 for s in self._servers.values() if s.enabled)
        enabled_tools = sum(
            sum(1 for t in s.tools if t.enabled)
            for s in self._servers.values()
            if s.enabled
        )
        est_tokens = sum(
            sum(t.est_tokens for t in s.tools if t.enabled)
            for s in self._servers.values()
            if s.enabled
        )
        return {
            "total_servers": total_servers,
            "active_servers": active_servers,
            "enabled_tools": enabled_tools,
            "est_tokens": est_tokens,
        }

    def create(self, req: McpServerCreate) -> McpServerConfig:
        name = (req.name or "").strip()[:32]
        if not name:
            raise ValueError(tr("請輸入 MCP 伺服器名稱"))
        if req.transport == "http" and not (req.url or "").strip():
            raise ValueError(tr("HTTP / SSE 模式必須填寫伺服器網址"))
        if req.transport == "stdio":
            validate_stdio_command(req.command, [str(a) for a in (req.args or []) if str(a) != ""])
        sid = self._generate_unique_id(req.id, name)
        srv = McpServerConfig(
            id=sid,
            name=name,
            badge=((req.badge or "🧩").strip()[:4] or "🧩"),
            enabled=bool(req.enabled),
            transport=req.transport,
            url=(req.url or "").strip(),
            headers={str(k).strip(): str(v).strip() for k, v in (req.headers or {}).items() if str(k).strip()},
            command=(req.command or "").strip(),
            args=[str(a) for a in (req.args or []) if str(a) != ""],
            env={str(k).strip(): str(v).strip() for k, v in (req.env or {}).items() if str(k).strip()},
            allowed_profiles=[str(p).strip() for p in (req.allowed_profiles or []) if str(p).strip()],
        )
        self._servers[sid] = srv
        self._save()
        return srv

    async def update(self, server_id: str, patch: McpServerUpdate) -> McpServerConfig:
        cur = self._servers.get(server_id)
        if cur is None:
            raise KeyError(f"Unknown MCP server: {server_id}")
        updates = patch.model_dump(exclude_none=True)
        tool_states = updates.pop("tool_states", None)
        if "name" in updates:
            clean = str(updates["name"]).strip()[:32]
            if not clean:
                raise ValueError(tr("請輸入 MCP 伺服器名稱"))
            updates["name"] = clean
        if "badge" in updates:
            updates["badge"] = (str(updates["badge"]).strip()[:4] or "🧩")
        if "url" in updates:
            updates["url"] = str(updates["url"]).strip()
        if "command" in updates:
            updates["command"] = str(updates["command"]).strip()
        if "args" in updates:
            updates["args"] = [str(a) for a in updates["args"] if str(a) != ""]
        if "allowed_profiles" in updates:
            cleaned_profiles = [str(p).strip() for p in updates["allowed_profiles"] if str(p).strip()]
            non_sentinel = [p for p in cleaned_profiles if p != "__none__"]
            updates["allowed_profiles"] = non_sentinel if non_sentinel else (["__none__"] if "__none__" in cleaned_profiles else [])
        # A key belongs to the service it was entered for, and never goes to another address
        if "url" in updates and _url_origin_key(updates["url"]) != _url_origin_key(cur.url):
            sent = {str(k).strip(): str(v).strip() for k, v in updates.get("headers", cur.headers).items()}
            left = [k for k, v in sent.items() if v and _is_secret_header(k) and ("headers" not in updates or v == "***") and cur.headers.get(k)]
            if left:
                raise ValueError(tr("網址已變更為其他服務，請重新輸入金鑰：{names}", names=listed(left)))
        if "headers" in updates:
            merged_h: dict[str, str] = {}
            for k, v in updates["headers"].items():
                ks = str(k).strip()
                if not ks:
                    continue
                vs = str(v).strip()
                merged_h[ks] = cur.headers.get(ks, "") if vs == "***" else vs
            updates["headers"] = merged_h
        if "env" in updates:
            merged_e: dict[str, str] = {}
            for k, v in updates["env"].items():
                ks = str(k).strip()
                if not ks:
                    continue
                vs = str(v).strip()
                merged_e[ks] = cur.env.get(ks, "") if vs == "***" else vs
            updates["env"] = merged_e

        connection_changed = any(k in updates for k in _CONNECTION)
        updated = cur.model_copy(update=updates)
        if updated.transport == "stdio":
            validate_stdio_command(updated.command, updated.args)

        if isinstance(tool_states, dict) and updated.tools:
            new_tools: list[McpToolConfig] = []
            for t in updated.tools:
                if t.name in tool_states:
                    new_tools.append(t.model_copy(update={"enabled": bool(tool_states[t.name])}))
                else:
                    new_tools.append(t)
            updated = updated.model_copy(update={"tools": new_tools})

        self._servers[server_id] = updated
        self._save()
        if connection_changed or not updated.enabled:
            await self._close_session(server_id)
        return updated

    def forget_profile(self, profile_id: str) -> bool:
        """Takes a deleted character off the lists of who may use a tool; returns whether she was on any."""
        found = False
        for sid, srv in self._servers.items():
            if profile_id in srv.allowed_profiles:
                left = [p for p in srv.allowed_profiles if p != profile_id]
                # An empty list means "everybody": a tool that was only for her must not become one for all
                self._servers[sid] = srv.model_copy(update={"allowed_profiles": left or ["__none__"]})
                found = True
        if found:
            self._save()
        return found

    async def delete(self, server_id: str) -> bool:
        if server_id not in self._servers:
            raise KeyError(f"Unknown MCP server: {server_id}")
        await self._close_session(server_id)
        self._servers.pop(server_id, None)
        self._save()
        return True

    async def _close_session(self, server_id: str) -> None:
        sess = self._stdio_sessions.pop(server_id, None)
        if sess is not None:
            await sess.close()

    async def close_all(self) -> None:
        for sid in list(self._stdio_sessions.keys()):
            await self._close_session(sid)

    async def _rpc(self, srv: McpServerConfig, method: str, params: dict[str, Any] | None = None, *, timeout: float = 20.0) -> Any:
        if srv.transport == "http":
            return await _http_mcp_request(srv, method, params, timeout=timeout)
        sess = self._stdio_sessions.get(srv.id)
        if sess is None:
            sess = _StdioMcpSession(srv)
            self._stdio_sessions[srv.id] = sess
        return await sess.request(method, params, timeout=timeout)

    def _still_there(self, server_id: str) -> McpServerConfig:
        if (srv := self._servers.get(server_id)) is None:
            raise KeyError(f"Unknown MCP server: {server_id}")
        return srv

    async def discover_tools(self, server_id: str, *, auto_enable_readonly: bool = True) -> dict[str, Any]:
        """Connect to the MCP server, list its tools, classify read-only vs write, and cache schemas."""
        srv = self._still_there(server_id)
        t0 = time.perf_counter()
        try:
            result = await self._rpc(srv, "tools/list", {}, timeout=25.0)
            raw_tools = result.get("tools") if isinstance(result, dict) else []
            asked, srv = srv, self._still_there(server_id)
            if any(getattr(asked, k) != getattr(srv, k) for k in _CONNECTION):
                raise RuntimeError(tr("連線設定已變更，請重新讀取工具"))
            existing_map = {t.name: t.enabled for t in srv.tools}
            had_existing = bool(existing_map)

            discovered: list[McpToolConfig] = []
            for item in raw_tools or []:
                if not isinstance(item, dict):
                    continue
                t_name = str(item.get("name") or "").strip()
                if not t_name:
                    continue
                t_desc = str(item.get("description") or "").strip()
                t_schema = _normalize_input_schema(item.get("inputSchema") or item.get("input_schema"))
                t_ann = item.get("annotations") if isinstance(item.get("annotations"), dict) else None
                t_ro = classify_tool_read_only(t_name, t_desc, t_ann)
                t_explicit_ro = is_explicit_read_only_annotation(t_ann)
                t_toks = estimate_tool_tokens(t_name, t_desc, t_schema)
                if t_name in existing_map:
                    t_enabled = existing_map[t_name]
                elif not had_existing and auto_enable_readonly:
                    # R6: Only auto-enable tools explicitly annotated `readOnlyHint: true`;
                    # unannotated tools default OFF (heuristic `read_only` is UI badge only).
                    t_enabled = t_explicit_ro
                else:
                    t_enabled = False
                discovered.append(
                    McpToolConfig(
                        name=t_name,
                        description=t_desc,
                        input_schema=t_schema,
                        enabled=t_enabled,
                        read_only=t_ro,
                        est_tokens=t_toks,
                    )
                )

            updated = srv.model_copy(
                update={
                    "tools": discovered,
                    "last_discovered_at": time.time(),
                    "last_error": "",
                }
            )
            self._servers[server_id] = updated
            self._save()
            return {
                "ok": True,
                "server": self.public_dict(updated),
                "tools_count": len(discovered),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        except KeyError:
            raise
        except Exception as exc:
            err_txt = str(exc)
            updated = self._still_there(server_id).model_copy(update={"last_error": err_txt[:260]})
            self._servers[server_id] = updated
            self._save()
            return {
                "ok": False,
                "server": self.public_dict(updated),
                "error": err_txt,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

    async def set_readonly_only(self, server_id: str) -> McpServerConfig:
        """One-click safety preset: enable all read-only tools and disable all mutating tools on `server_id`."""
        srv = self._servers.get(server_id)
        if srv is None:
            raise KeyError(f"Unknown MCP server: {server_id}")
        new_tools = [t.model_copy(update={"enabled": bool(t.read_only)}) for t in srv.tools]
        updated = srv.model_copy(update={"tools": new_tools})
        self._servers[server_id] = updated
        self._save()
        return updated

    def get_tools_for_profile(
        self,
        profile_id: str | None,
        *,
        profile_mcp_enabled: bool = True,
    ) -> list[ResolvedMcpTool]:
        """Return all enabled MCP tools authorized for `profile_id`."""
        if not profile_mcp_enabled:
            return []
        pid = (profile_id or "").strip()
        out: list[ResolvedMcpTool] = []
        used_names: set[str] = set()
        for srv in self._servers.values():
            if not srv.enabled:
                continue
            if "__none__" in srv.allowed_profiles:
                continue
            if srv.allowed_profiles and pid and pid not in srv.allowed_profiles:
                continue
            for t in srv.tools:
                if not t.enabled:
                    continue
                full_name = make_namespaced_tool_name(srv.id, t.name)
                if full_name in used_names:
                    idx = 2
                    while f"{full_name[:58]}_{idx}" in used_names:
                        idx += 1
                    full_name = f"{full_name[:58]}_{idx}"
                used_names.add(full_name)
                out.append(
                    ResolvedMcpTool(
                        full_name=full_name,
                        server_id=srv.id,
                        server_name=srv.name,
                        server_badge=srv.badge,
                        original_name=t.name,
                        description=t.description or f"{srv.name} 工具：{t.name}",
                        input_schema=t.input_schema,
                        read_only=t.read_only,
                        est_tokens=t.est_tokens,
                    )
                )
        return out

    def summary_for_profile(
        self,
        profile_id: str | None,
        *,
        profile_mcp_enabled: bool = True,
    ) -> dict[str, Any]:
        tools = self.get_tools_for_profile(profile_id, profile_mcp_enabled=profile_mcp_enabled)
        by_srv: dict[str, str] = {}
        for t in tools:
            by_srv[t.server_id] = f"{t.server_badge} {t.server_name}"
        return {
            "mcp_enabled": bool(profile_mcp_enabled),
            "tools_count": len(tools),
            "est_tokens": sum(t.est_tokens for t in tools),
            "servers": list(by_srv.values()),
        }

    async def call_tool(
        self,
        full_name: str,
        raw_arguments: Any,
        *,
        profile_id: str | None = None,
        profile_mcp_enabled: bool = True,
        timeout: float = 18.0,
    ) -> tuple[str, str]:
        """Execute an authorized MCP tool call and return `(display_label, formatted_result)`."""
        allowed = self.get_tools_for_profile(profile_id, profile_mcp_enabled=profile_mcp_enabled)
        target = next((t for t in allowed if t.full_name == full_name), None)
        if target is None:
            return full_name, f"工具 `{full_name}` 未啟用或此角色無使用權限。"
        srv = self._servers.get(target.server_id)
        if srv is None or not srv.enabled:
            return target.original_name, f"MCP 伺服器「{target.server_name}」目前已停用。"

        label = f"{target.server_badge} {target.server_name} · {target.original_name}"
        args_dict: Any = raw_arguments or {}
        if isinstance(raw_arguments, str):
            try:
                args_dict = json.loads(raw_arguments.strip() or "{}")
            except ValueError:  # cut off: with what is left it would do something else than was asked
                args_dict = None
        if not isinstance(args_dict, dict):
            return label, f"工具 `{full_name}` 的參數不是完整的 JSON，沒有執行。請用完整的參數重新呼叫。"
        needed = target.input_schema.get("required")
        if missing := [str(k) for k in needed if k not in args_dict] if isinstance(needed, list) else []:
            return label, f"工具 `{full_name}` 缺少參數 {', '.join(missing)}，沒有執行。請補上後重新呼叫，不知道時請詢問對方。"

        try:
            res = await self._rpc(
                srv,
                "tools/call",
                {"name": target.original_name, "arguments": args_dict},
                timeout=timeout,
            )
            return label, format_mcp_call_result(res)
        except Exception as exc:
            logger.warning("MCP tool call %s (%s) failed: %s", target.original_name, srv.id, what_failed(exc))
            if isinstance(exc, McpNoAnswerError) and not target.read_only:
                return label, f"外部工具「{target.server_name}」沒有回覆結果，不確定有沒有完成。不要再呼叫一次，請誠實簡短告知，並請對方自己確認。"
            # Only what the server said to us. Other errors can have paths and addresses of this computer in them.
            why = str(exc)[:180] if isinstance(exc, McpRefusedError) else "沒有回應"
            return label, f"外部工具「{target.server_name}」暫時呼叫失敗（{why}），請誠實簡短告知目前查不到資料。"

    async def test_tool_call(self, server_id: str, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Admin/UI test call for a specific tool on a server (works even before enabling)."""
        srv = self._servers.get(server_id)
        if srv is None:
            raise KeyError(f"Unknown MCP server: {server_id}")
        t0 = time.perf_counter()
        try:
            res = await self._rpc(
                srv,
                "tools/call",
                {"name": tool_name, "arguments": arguments or {}},
                timeout=20.0,
            )
            formatted = format_mcp_call_result(res)
            return {
                "ok": True,
                "output": formatted,
                "text": formatted,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": str(exc),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }


# ---------------- Protocol-Specific Tool Formatters & Prompt Hint ----------------


def format_mcp_tools_openai(tools: list[ResolvedMcpTool]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t.full_name,
                "description": f"[{t.server_name}] {t.description}"[:480],
                "parameters": t.input_schema,
            },
        }
        for t in tools
    ]


def format_mcp_tools_xai_responses(tools: list[ResolvedMcpTool]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": t.full_name,
            "description": f"[{t.server_name}] {t.description}"[:480],
            "parameters": t.input_schema,
        }
        for t in tools
    ]


def format_mcp_tools_anthropic(tools: list[ResolvedMcpTool]) -> list[dict[str, Any]]:
    return [
        {
            "name": t.full_name,
            "description": f"[{t.server_name}] {t.description}"[:480],
            "input_schema": t.input_schema,
        }
        for t in tools
    ]


def format_mcp_tools_gemini(tools: list[ResolvedMcpTool]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": t.full_name,
            "description": f"[{t.server_name}] {t.description}"[:480],
            "parameters": t.input_schema,
        }
        for t in tools
    ]


def build_mcp_prompt_hint(tools: list[ResolvedMcpTool]) -> str:
    """Build a compact static capability note for enabled MCP tools (inserted before dynamic clock)."""
    if not tools:
        return ""
    brief_list = "、".join(f"{t.server_name}/{t.original_name}" for t in tools[:12])
    return (
        f"【外部 MCP 工具能力】你目前可使用以下外部工具：{brief_list}。"
        "當主人詢問行程、日曆、裝置或相關個人資料時，請直接靜默呼叫對應工具（不要先輸出「讓我查一下」「請稍等」），"
        "取得結果後再以角色口吻簡短自然回覆（1～3 句），切勿唸出工具名稱或原始 JSON；日常閒聊不需呼叫。"
        "播報日曆行程時，務必明確講出完整日期與週別（例如「下週一 12 月 21 日」），嚴格區分「本週」與「下週」，不可省略月日。"
        "若主人追問或懷疑日期／內容是否正確，必須重新呼叫對應工具核實，嚴禁未呼叫工具就口頭說「再確認一下」或憑記憶猜測。"
    )


def inject_mcp_prompt_hint_into_messages(messages: list[dict[str, Any]], tools: list[ResolvedMcpTool]) -> list[dict[str, Any]]:
    hint = build_mcp_prompt_hint(tools)
    if not hint:
        return list(messages)
    out = [dict(m) for m in messages]
    for m in out:
        if m.get("role") == "system":
            content = str(m.get("content") or "")
            if "【外部 MCP 工具能力】" in content:
                return out
            m["content"] = before_the_rules(content, hint)
            return out
    out.insert(0, {"role": "system", "content": hint})
    return out


def inject_mcp_prompt_hint_into_text(sys_text: str, tools: list[ResolvedMcpTool]) -> str:
    hint = build_mcp_prompt_hint(tools)
    if not hint:
        return sys_text
    if not sys_text:
        return hint
    if "【外部 MCP 工具能力】" in sys_text:
        return sys_text
    return before_the_rules(sys_text, hint)
