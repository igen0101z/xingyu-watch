from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import re
from typing import Any
from urllib.parse import unquote_plus

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from .auth import (
    AUTH_COOKIE_NAME,
    CONSOLE_HEADER,
    SmallPublicRequests,
    generate_access_token,
    is_authorized,
    is_public_http_path,
    keep_signed_in,
    other_websites_allowed,
)
from .config import ConfigManager, GATEWAY_DIR, RuntimeConfigUpdate
from .console_login import LoginGuard, hash_password, password_matches, tidy, too_simple
from .context import AppContext
from .first_start import make_first_key, makes_first_key
from .lang import LANGUAGES, answer_like, tr
from .readiness import first_time
from .routes import register_routes
from .storage import CANNOT_SAVE, NotSavedError
from .voice_session import handle_voice_ws

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
for name in ("httpx", "httpx2"):  # they write down every address, and that of a web search has the question in it (C-52)
    logging.getLogger(name).setLevel(logging.WARNING)

_NAME_IN_ADDRESS_RE = re.compile(r"[?&]([^?&=\s]+)=")
_VALUE_IN_ADDRESS_RE = re.compile(r"[^&\s]+")
# What the name ends with. "key" has to be a word of its own, or stand behind one of these: a hotkey or a monkey is no secret
_SECRET_NAME_RE = re.compile(r"(?:token|secret|password|ticket|(?:(?<![a-z])|api|auth|access|secret|private)key)[\W\d_]*$", re.IGNORECASE)


def _hidden(address: str) -> str:
    parts, at = [], 0
    for name in _NAME_IN_ADDRESS_RE.finditer(address):
        # `to%6Ben` is `token` for whoever reads the address
        if name.start() >= at and _SECRET_NAME_RE.search(unquote_plus(name[1])) and (value := _VALUE_IN_ADDRESS_RE.match(address, name.end())):
            parts += address[at:name.end()], "***"
            at = value.end()
    return "".join(parts) + address[at:]


def without_keys(record: logging.LogRecord) -> bool:
    """A program can connect with the access key in the address (`?token=`), and uvicorn writes down every address (C-59)."""
    if isinstance(record.args, tuple):
        record.args = tuple(_hidden(arg) if isinstance(arg, str) else arg for arg in record.args)
    return True


for name in ("uvicorn.access", "uvicorn.error"):  # the second one is for connections
    logging.getLogger(name).addFilter(without_keys)
logger = logging.getLogger("watchbot.gateway")

STATIC_DIR = GATEWAY_DIR / "static"


class AuthLoginRequest(BaseModel):
    token: str = ""  # the password or the access key


class PasswordRequest(BaseModel):
    password: str = ""


class ConsoleStatic(StaticFiles):
    """Static files that the browser re-checks on every visit, so an update never mixes old and new modules.

    Fonts never change under the same name, so those are kept.
    """

    def file_response(self, full_path: Any, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(full_path, *args, **kwargs)
        keep = str(full_path).endswith(".woff2")
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if keep else "no-cache"
        return response


def create_app() -> FastAPI:
    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        mc = getattr(_app.state, "muse_client", None)
        if mc is not None and mc.is_paired():
            await mc.start()
        ctx.updates.start()
        yield
        await ctx.updates.stop()
        await ctx.drawings.stop()
        if mc is not None:
            await mc.stop()
        vs = getattr(_app.state, "voice_service", None)
        if vs is not None:
            await vs.aclose()
        mgr = getattr(_app.state, "mcp_mgr", None)
        if mgr is not None:
            await mgr.close_all()

    config_mgr = ConfigManager()
    make_first_key(config_mgr)
    app = FastAPI(title="XingYu Gateway", version=__version__, lifespan=_lifespan)
    if cors_origins := other_websites_allowed(config_mgr.settings):
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-WatchBot-Token", CONSOLE_HEADER],
        )

    ctx = AppContext(config_mgr=config_mgr)
    ctx.attach_to_app(app)

    app.add_middleware(SmallPublicRequests)  # before the next one, which would turn its answer into a 400

    @app.exception_handler(NotSavedError)
    async def not_saved(_request: Request, exc: NotSavedError) -> JSONResponse:
        logger.error("Not saved: %s", exc)
        return JSONResponse(status_code=503, content={"detail": tr(CANNOT_SAVE)})

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        if not ctx.config_mgr.settings.ui_language:
            answer_like(request.headers.get("accept-language", ""))
        if request.method == "OPTIONS" or is_public_http_path(request.url.path):
            return await call_next(request)
        auth = ctx.authorize(request)
        if auth.by_cookie and not auth.allowed:  # a page from before C-49, or one of another program
            return JSONResponse(status_code=403, content={"detail": tr("網頁已更新，請重新整理")})
        if not auth.allowed:
            detail = (
                tr("尚未設定存取金鑰，目前僅能從主機存取")
                if not ctx.expected_token()
                else "Unauthorized"
            )
            return JSONResponse(status_code=401, content={"detail": detail, "auth_required": True, "token_configured": bool(ctx.expected_token())})
        return await call_next(request)

    # ---------------- REST API: Auth ----------------

    @app.get("/api/auth/status")
    async def auth_status(request: Request) -> dict[str, Any]:
        expected, auth = ctx.expected_token(), ctx.authorize(request)
        return {
            "auth_required": bool(expected) or not auth.allowed,
            "authenticated": auth.allowed,
            "token_configured": bool(expected),
            "password_set": bool(ctx.config_mgr.settings.console_password_hash),
            "key_in_log": makes_first_key() and not auth.allowed and first_time(ctx),  # see `first_start`
        }

    guard = LoginGuard()

    @app.post("/api/auth/login")
    async def auth_login(req: AuthLoginRequest, request: Request, response: Response) -> dict[str, Any]:
        expected, password_hash = ctx.expected_token(), ctx.config_mgr.settings.console_password_hash
        if not expected:
            return {"ok": True, "auth_required": False}
        who = (request.client.host if request.client else "", (request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for") or "")[:60])
        right = is_authorized(expected, req.token)
        if right and len(expected) >= 16:  # nobody guesses that, so strangers who use up the tries cannot lock its owner out
            keep_signed_in(request, response, ctx.config_mgr.settings)
            return {"ok": True, "auth_required": True}
        if wait := guard.wait(*who):
            raise HTTPException(status_code=429, detail=tr("嘗試次數過多，請於 {wait} 秒後再試，或使用存取金鑰登入。", wait=wait), headers={"Retry-After": str(wait)})
        # Counted before it is looked at: many tries at the same moment must not all be looked at
        guard.wrong(*who)
        if not right and password_hash and req.token.strip() and len(req.token) <= 200:
            right = await asyncio.to_thread(password_matches, tidy(req.token), password_hash)
        if not right:
            raise HTTPException(status_code=401, detail=tr("密碼或存取金鑰錯誤"))
        guard.right(*who)
        keep_signed_in(request, response, ctx.config_mgr.settings)
        return {"ok": True, "auth_required": True}

    @app.post("/api/auth/password")
    async def auth_password(req: PasswordRequest, request: Request, response: Response) -> dict[str, Any]:
        """Set, change or (empty) remove the password. All other pages have to sign in again."""
        password, new_key = tidy(req.password), ""
        if password and (reason := too_simple(password)):
            raise HTTPException(status_code=400, detail=reason)
        password_hash = await asyncio.to_thread(hash_password, password) if password else ""
        if password and not ctx.expected_token():
            new_key = generate_access_token()  # without one only this computer gets in, password or not
            ctx.config_mgr.update(RuntimeConfigUpdate(watchbot_access_token=new_key))
        ctx.config_mgr.set_console_password(password_hash)
        keep_signed_in(request, response, ctx.config_mgr.settings)
        pub = ctx.config_mgr.public_dict()
        await ctx.hub.broadcast_monitors({"type": "config_updated", "config": pub})
        asyncio.create_task(ctx.hub.let_pages_sign_in_again())
        return {"ok": True, "new_key": new_key, "config": pub}

    @app.post("/api/auth/ticket")
    async def auth_ticket(request: Request) -> dict[str, str]:
        """For the next connection of this page. Without an access key nobody asks for it."""
        return {"ticket": ctx.tickets.give(request.cookies.get(AUTH_COOKIE_NAME) or "")}

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request, response: Response) -> dict[str, Any]:
        auth = ctx.authorize(request)
        if auth.by_cookie and not auth.allowed:  # another program on this host must not sign the owner out either
            raise HTTPException(status_code=403, detail=tr("網頁已更新，請重新整理"))
        response.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
        return {"ok": True}

    @app.post("/api/auth/generate-token")
    async def auth_generate_token(request: Request, response: Response) -> dict[str, Any]:
        new_token = generate_access_token()
        ctx.config_mgr.update(RuntimeConfigUpdate(watchbot_access_token=new_token))
        keep_signed_in(request, response, ctx.config_mgr.settings)
        asyncio.create_task(ctx.hub.let_pages_sign_in_again())
        pub = ctx.config_mgr.public_dict()
        await ctx.hub.broadcast_monitors({"type": "config_updated", "config": pub})
        return {"ok": True, "token": new_token, "config": pub}

    # ---------------- REST API: Domain Routers ----------------

    register_routes(app, ctx)

    # ---------------- WebSocket: Watch & Interactive Voice Client ----------------

    @app.websocket("/ws/watch")
    async def ws_watch(ws: WebSocket) -> None:
        await handle_voice_ws(ctx, ws, is_watch=True)

    @app.websocket("/ws/monitor")
    async def ws_monitor(ws: WebSocket) -> None:
        await handle_voice_ws(ctx, ws, is_watch=False)

    # ---------------- Static Synced Mobile Web UI ----------------

    if STATIC_DIR.exists():
        app.mount("/static", ConsoleStatic(directory=str(STATIC_DIR)), name="static")

    def in_our_language(page: str) -> HTMLResponse:
        """The page has to know its language before it draws anything. Empty: nobody chose one yet, so it takes the browser's."""
        html = (STATIC_DIR / page).read_text(encoding="utf-8")
        chosen = ctx.config_mgr.settings.ui_language
        if chosen in LANGUAGES:
            html = html.replace('data-lang=""', f'data-lang="{chosen}"', 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

    @app.get("/")
    async def index() -> HTMLResponse:
        return in_our_language("index.html")

    @app.get("/rig")
    async def rig_studio() -> HTMLResponse:
        return in_our_language("rig.html")

    @app.get("/new")
    async def new_console() -> RedirectResponse:
        """For bookmarks from the time when the console was here. Browsers keep `#...` across HTTP 302."""
        return RedirectResponse(
            url="/",
            status_code=302,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    return app


app = create_app()
