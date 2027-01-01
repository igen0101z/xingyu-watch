from __future__ import annotations

from dataclasses import dataclass
import hmac
import secrets
from typing import TYPE_CHECKING, Any, Literal, Sequence
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response, WebSocket

from .console_login import SESSION_PREFIX, Tickets, session_value
from .lang import tr

if TYPE_CHECKING:
    from .config import GatewaySettings

AUTH_COOKIE_NAME = "watchbot_token"
CONSOLE_HEADER = "x-xingyu-console"  # our own pages send it, see `cookie_is_enough`

# Endpoints that must remain accessible before login so the web shell, login form, & watch pairing can work
PUBLIC_EXACT_PATHS = frozenset(
    {
        "/",
        "/new",
        "/rig",
        "/api/health",
        "/api/auth/status",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/watches/pairing/request",
        "/api/watches/pairing/poll",
    }
)
PUBLIC_PREFIXES = ("/static/",)
MAX_PUBLIC_BODY = 64 * 1024  # a key, a password or the name of a watch
DEFAULT_WATCH_LAN_PORT = 18765


@dataclass(frozen=True)
class AuthResult:
    allowed: bool
    kind: Literal["none", "admin", "watch"] = "none"
    watch: dict[str, Any] | None = None
    by_cookie: bool = False  # nothing but the cookie says so. Without `allowed`: it is right, but not enough, see `cookie_is_enough`


def generate_access_token() -> str:
    """Generate a URL-safe 32-character high-entropy bearer token."""
    return secrets.token_urlsafe(24)


def is_public_http_path(path: str) -> bool:
    if path in PUBLIC_EXACT_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in PUBLIC_PREFIXES)


class SmallPublicRequests:
    """Anybody may send something to the public paths. A request is kept in memory until it is complete, so without a
    limit a stranger could use up all of it (C-50). It counts what arrives: a request does not have to say how long it is."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not is_public_http_path(scope["path"]):
            return await self.app(scope, receive, send)
        size = 0

        async def receive_a_little() -> dict[str, Any]:
            nonlocal size
            message = await receive()
            size += len(message.get("body") or b"")
            if size > MAX_PUBLIC_BODY:
                raise HTTPException(status_code=413, detail=tr("傳送的內容過大"), headers={"Connection": "close"})
            return message

        await self.app(scope, receive_a_little, send)


def _extract_bearer(auth_header: str | None) -> str:
    if not auth_header:
        return ""
    parts = auth_header.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def extract_token_from_http(request: Request) -> str:
    """Extract access token from HTTP headers or HttpOnly cookie (never URL query params to avoid log/history leaks)."""
    bearer = _extract_bearer(request.headers.get("authorization"))
    if bearer:
        return bearer
    header_tok = (request.headers.get("x-watchbot-token") or "").strip()
    if header_tok:
        return header_tok
    cookie_tok = (request.cookies.get(AUTH_COOKIE_NAME) or "").strip()
    return cookie_tok


def extract_token_from_ws(ws: WebSocket) -> str:
    bearer = _extract_bearer(ws.headers.get("authorization"))
    if bearer:
        return bearer
    header_tok = (ws.headers.get("x-watchbot-token") or "").strip()
    if header_tok:
        return header_tok
    cookie_tok = (ws.cookies.get(AUTH_COOKIE_NAME) or "").strip()
    if cookie_tok:
        return cookie_tok
    query_tok = (ws.query_params.get("token") or "").strip()
    return query_tok


def _parse_ipv4_octets(host: str) -> tuple[int, int, int, int] | None:
    parts = host.split(".")
    if len(parts) != 4:
        return None
    nums: list[int] = []
    for p in parts:
        if not p or len(p) > 3 or not p.isdigit():
            return None
        n = int(p)
        if not (0 <= n <= 255):
            return None
        nums.append(n)
    return (nums[0], nums[1], nums[2], nums[3])


def _is_loopback_ipv4(host: str) -> bool:
    octets = _parse_ipv4_octets(host)
    return octets is not None and octets[0] == 127


def is_lan_host(host: str | None) -> bool:
    """Strictly classify LAN / loopback / Tailscale / local mDNS hosts (shared rules with Wear OS GatewayClient)."""
    h = (host or "").strip().lower()
    if not h:
        return False
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h in ("localhost", "::1"):
        return True
    if h.endswith((".local", ".lan", ".home.arpa")):
        return len(h) > 5 and not h.startswith(".")
    ipv4_host = h[7:] if h.startswith("::ffff:") else h
    octets = _parse_ipv4_octets(ipv4_host)
    if octets is None:
        return False
    a, b, _, _ = octets
    return (
        a == 127
        or a == 10
        or (a == 192 and b == 168)
        or (a == 172 and 16 <= b <= 31)
        or (a == 169 and b == 254)
        or (a == 100 and 64 <= b <= 127)
    )


def is_loopback_host(host: str | None) -> bool:
    """Return True strictly for real local loopback hosts (never trusts proxy or testclient aliases)."""
    h = (host or "").strip().lower()
    if not h:
        return False
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h in ("127.0.0.1", "::1", "localhost"):
        return True
    if _is_loopback_ipv4(h):
        return True
    if h.startswith("::ffff:") and _is_loopback_ipv4(h[7:]):
        return True
    return False


def is_loopback_host_header(host_header: str | None) -> bool:
    """Validate the HTTP/WS Host header against loopback hosts to block DNS rebinding when token is unset."""
    raw = (host_header or "").strip().lower()
    if not raw or any(ch in raw for ch in (" ", "\t", "/", "@", "\\")):
        return False
    hostname = raw
    if raw.startswith("["):
        end_idx = raw.find("]")
        if end_idx <= 1:
            return False
        hostname = raw[1:end_idx]
        rest = raw[end_idx + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return False
    elif ":" in raw:
        host_part, port_part = raw.rsplit(":", 1)
        if not port_part.isdigit() or ":" in host_part:
            return False
        hostname = host_part
    return is_loopback_host(hostname)


def is_local_loopback_request(conn: Request | WebSocket) -> bool:
    """Return True ONLY for direct local loopback connections with no forwarding headers and loopback Host."""
    # R4: Never allow unauthenticated tokenless access if ANY reverse-proxy forwarding header is present.
    for hdr in ("cf-connecting-ip", "x-forwarded-for", "x-real-ip", "forwarded"):
        if (conn.headers.get(hdr) or "").strip():
            return False
    client = getattr(conn, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    if not is_loopback_host(host):
        return False
    # R2: Require loopback Host header to block DNS rebinding from malicious websites.
    return is_loopback_host_header(conn.headers.get("host"))


def other_websites_allowed(settings: GatewaySettings) -> list[str]:
    """The addresses in WATCHBOT_CORS_ORIGINS. "*" would be everybody, so it counts for nothing."""
    return [o for o in (part.strip() for part in (settings.watchbot_cors_origins or "").split(",")) if o and o != "*"]


def is_from_allowed_website(conn: Request | WebSocket, allowed: Sequence[str]) -> bool:
    origin = (conn.headers.get("origin") or "").strip().lower()
    return bool(origin) and origin in (a.rstrip("/").lower() for a in allowed)


def cookie_is_enough(conn: Request | WebSocket, tickets: Tickets, allowed: Sequence[str]) -> bool:
    """For those who get in with the cookie alone. Browsers do not tell ports apart: the cookie goes along with whatever a page of
    another program on the same host asks for, and it could read along and control everything (C-49). `Origin` is no help,
    because some proxies change the Host or drop its port. But only our own pages can add a header of their own (the others
    would need permission, see `CORSMiddleware`), and with that they get a ticket for a connection, which has no such header.

    What only reads needs none: the browser does not show the answer to other pages, and pictures cannot have one. `refresh` is
    more than reading: another service is asked every time, in the name of the owner."""
    if is_from_allowed_website(conn, allowed):
        return True
    if isinstance(conn, Request):
        only_reads = conn.method in ("GET", "HEAD", "OPTIONS") and conn.query_params.get("refresh", "0") == "0"
        return only_reads or CONSOLE_HEADER in conn.headers
    return tickets.take(conn.query_params.get("ticket") or "", conn.cookies.get(AUTH_COOKIE_NAME) or "")


def is_from_another_website(conn: Request | WebSocket, allowed: Sequence[str] = ()) -> bool:
    """Any website that is open in a browser on this computer can send requests here, and open a WebSocket and read along.
    The browser says which page is asking. Programs that are not a browser say nothing (C-48)."""
    origin = (conn.headers.get("origin") or "").strip().lower()
    if not origin:
        return (conn.headers.get("sec-fetch-site") or "").strip().lower() in ("cross-site", "same-site")
    if is_from_allowed_website(conn, allowed):
        return False
    return origin.partition("://")[2] != (conn.headers.get("host") or "").strip().lower()  # "null" is nobody's address


def _same_token(a: str, b: str) -> bool:
    # As bytes: compare_digest raises an error for text outside ASCII, such as Chinese typed into the login box
    return hmac.compare_digest(a.encode("utf-8", "surrogateescape"), b.encode("utf-8", "surrogateescape"))


def is_authorized(expected_token: str, provided_token: str) -> bool:
    expected = (expected_token or "").strip()
    if not expected:
        return True
    provided = (provided_token or "").strip()
    if not provided:
        return False
    return _same_token(provided, expected)


def is_watch_allowed_http(method: str, path: str) -> bool:
    """Per-watch tokens may only download rigs (`GET /api/rigs/...`) over HTTP; every other HTTP route is 401."""
    return (method or "").upper() == "GET" and (path or "").startswith("/api/rigs/")


def authorize_connection(
    expected_token: str,
    provided_token: str,
    conn: Request | WebSocket,
    *,
    watch_mgr: Any | None = None,
    method: str = "",
    path: str = "",
    is_watch_ws: bool = False,
    password_hash: str = "",
    since: str = "",
    other_websites: Sequence[str] = (),
) -> AuthResult:
    """Single source of truth for HTTP & WebSocket authorization (shared token, loopback, or scoped watch token)."""
    expected = (expected_token or "").strip()
    provided = (provided_token or "").strip()
    watch_scope = is_watch_ws or is_watch_allowed_http(method, path)

    # A program of the owner's own that runs in a browser. It has the key, so what the browser brings along as a cookie does not matter.
    if expected and isinstance(conn, WebSocket) and _is_from_a_cookie(conn) and is_authorized(expected, conn.query_params.get("token") or ""):
        return AuthResult(allowed=True, kind="admin")
    if expected and provided.startswith(SESSION_PREFIX) and _same_token(provided, session_value(expected, password_hash, since)):
        return AuthResult(allowed=True, kind="admin", by_cookie=_is_from_a_cookie(conn))
    # Browsers used to keep the key itself. Once everybody had to sign in again, that is worth nothing either.
    if expected and provided and _same_token(provided, expected) and not ((password_hash or since) and _is_from_a_cookie(conn)):
        return AuthResult(allowed=True, kind="admin", by_cookie=_is_from_a_cookie(conn))

    # Paired watch tokens (`wbw_...`) are strictly scoped to `/ws/watch` and `GET /api/rigs/...`
    # and never gain admin access via loopback fallback.
    if provided and watch_mgr is not None:
        matched_watch = watch_mgr.verify_token(provided)
        if matched_watch is not None:
            if watch_scope:
                return AuthResult(allowed=True, kind="watch", watch=matched_watch)
            return AuthResult(allowed=False, kind="none", watch=None)
        if provided.startswith("wbw_"):
            return AuthResult(allowed=False, kind="none", watch=None)

    if not expected and is_local_loopback_request(conn) and not is_from_another_website(conn, other_websites):
        return AuthResult(allowed=True, kind="admin")
    return AuthResult(allowed=False, kind="none")


def _is_from_a_cookie(conn: Request | WebSocket) -> bool:
    """The same order as in `extract_token_from_http` and `extract_token_from_ws`: what stands in the address comes last."""
    return bool((conn.cookies.get(AUTH_COOKIE_NAME) or "").strip()) and not (_extract_bearer(conn.headers.get("authorization")) or (conn.headers.get("x-watchbot-token") or "").strip())


def is_https_request(request: Request) -> bool:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded_proto == "https":
        return True
    return request.url.scheme.lower() == "https"


def keep_signed_in(request: Request, response: Response, settings: GatewaySettings) -> None:
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=session_value(settings.watchbot_access_token.strip(), settings.console_password_hash, settings.console_signed_in_since),
        max_age=60 * 60 * 24 * 30,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
        path="/",
    )


def _split_authority_host_port(authority: str) -> tuple[str, bool]:
    auth = authority.rsplit("@", 1)[-1].strip()
    if not auth:
        return "", False
    if auth.startswith("["):
        end = auth.find("]")
        if end == -1:
            return auth, False
        host = auth[1:end]
        rest = auth[end + 1 :]
        return host, rest.startswith(":") and len(rest) > 1
    if ":" in auth:
        host, port_part = auth.rsplit(":", 1)
        if port_part.isdigit() and ":" not in host:
            return host, True
    return auth, False


def watch_would_use(ws_url: str) -> bool:
    """Whether the watch connects to this address as it stands. Outside the home network it never goes without encryption and
    makes wss out of ws (`GatewayClient.normalizeWsUrl`), where nobody answers then."""
    scheme, _, rest = ws_url.partition("://")
    return scheme != "ws" or is_lan_host(_split_authority_host_port(rest.split("/", 1)[0])[0])


def normalize_watch_ws_url(raw: str, *, default_lan_port: int = DEFAULT_WATCH_LAN_PORT) -> str:
    """Normalize a user-entered IP/domain/HTTP(S)/WS(S) string into a Watch WebSocket URL."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        authority = cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        host, has_port = _split_authority_host_port(authority)
        if is_lan_host(host):
            if not has_port:
                rest = cleaned[len(authority) :]
                cleaned = f"ws://{authority}:{default_lan_port}{rest}"
            else:
                cleaned = "ws://" + cleaned
        else:
            cleaned = "wss://" + cleaned
    try:
        parsed = urlparse(cleaned)
    except ValueError:  # for example an IPv6 address without its last bracket
        return ""
    scheme = parsed.scheme.lower()
    if scheme == "https":
        ws_scheme = "wss"
    elif scheme == "http":
        ws_scheme = "ws"
    elif scheme in ("ws", "wss"):
        ws_scheme = scheme
    else:
        return ""
    if not parsed.netloc:
        return ""
    path = parsed.path.rstrip("/")
    if not path or path == "/":
        path = "/ws/watch"
    elif not path.endswith("/ws/watch"):
        path = path + "/ws/watch"
    return f"{ws_scheme}://{parsed.netloc}{path}"
