"""REST endpoints for watch pairing and paired-watch management (C-17)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..auth import normalize_watch_ws_url
from ..context import AppContext
from ..lang import tr
from ..storage import StoreUnavailableError
from ..watch_pairing import PairingClosedError, PairingLimitError


class PairingCodeBody(BaseModel):
    code: str = ""


class PairingRequestBody(BaseModel):
    device_id: str = ""
    name: str = ""
    model: str = ""


class PairingPollBody(BaseModel):
    poll_token: str = ""


def build_watches_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    async def _broadcast_watches() -> dict[str, Any]:
        state = ctx.watch_mgr.public_state(connected_watch_ids=ctx.hub.connected_watch_ids())
        await ctx.hub.broadcast_monitors({"type": "watches_updated", **state})
        return state

    @router.get("/api/watches")
    async def list_watches() -> dict[str, Any]:
        return ctx.watch_mgr.public_state(connected_watch_ids=ctx.hub.connected_watch_ids())

    @router.post("/api/watches/pairing")
    async def start_pairing() -> dict[str, Any]:
        res = ctx.watch_mgr.start_pairing()
        await _broadcast_watches()
        return res

    @router.delete("/api/watches/pairing")
    async def cancel_pairing() -> dict[str, Any]:
        res = ctx.watch_mgr.cancel_pairing()
        await _broadcast_watches()
        return res

    @router.post("/api/watches/pairing/lookup")
    async def lookup_pairing_code(req: PairingCodeBody) -> dict[str, Any]:
        found = ctx.watch_mgr.lookup_code(req.code)
        if found is None:
            raise HTTPException(status_code=404, detail=tr("配對碼錯誤，請重新輸入或重新配對"))
        # A watch with an app from before C-17 is not in the list, but it would be cut off all the same
        found["replaces"] = ctx.hub.other_watch_connected(found.pop("device_id")) or found["replaces"]
        return found

    @router.post("/api/watches/pairing/approve")
    async def approve_pairing_code(req: PairingCodeBody) -> dict[str, Any]:
        remote_ws = normalize_watch_ws_url(ctx.config_mgr.settings.watchbot_public_url)
        try:
            watch = ctx.watch_mgr.approve_code(req.code, remote_url=remote_ws)
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        if watch is None:
            raise HTTPException(status_code=404, detail=tr("配對碼無效或已過期"))
        state = await _broadcast_watches()
        return {"ok": True, "watch": watch, **state}

    @router.delete("/api/watches/{watch_id}")
    async def remove_watch(watch_id: str) -> dict[str, Any]:
        try:
            removed = ctx.watch_mgr.remove_watch(watch_id)
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        if not removed:
            raise HTTPException(status_code=404, detail=tr("找不到此手錶"))
        for ws in ctx.hub.watches_by_id(watch_id):
            ctx.hub.unregister_watch(ws)
            ctx.hub.close_in_background(ws, code=4401, reason="Watch removed")
        state = await _broadcast_watches()
        return {"ok": True, "deleted_id": watch_id, **state}

    # ---------------- Public watch-side pairing endpoints (self-checked) ----------------

    @router.post("/api/watches/pairing/request")
    async def request_pairing_code(req: PairingRequestBody) -> dict[str, Any]:
        try:
            return ctx.watch_mgr.request_code(req.device_id, req.name, req.model)
        except PairingClosedError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except PairingLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/watches/pairing/poll")
    async def poll_pairing_status(req: PairingPollBody) -> dict[str, Any]:
        remote_ws = normalize_watch_ws_url(ctx.config_mgr.settings.watchbot_public_url)
        return ctx.watch_mgr.poll(req.poll_token, current_remote_url=remote_ws)

    return router
