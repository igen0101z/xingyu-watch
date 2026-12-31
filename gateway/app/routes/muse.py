from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..context import AppContext


class MuseImportRequest(BaseModel):
    bundle: dict[str, Any] | None = None
    pairing: dict[str, Any] | None = None
    identity: dict[str, Any] | None = None
    sdk_token: str | None = None


def build_muse_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    async def _broadcast_muse_status() -> dict[str, Any]:
        st = ctx.muse_client.status_dict()
        await ctx.hub.broadcast_monitors({"type": "muse_status", "status": st})
        return st

    @router.get("/api/muse/status")
    async def get_muse_status() -> dict[str, Any]:
        return {"ok": True, "status": ctx.muse_client.status_dict()}

    @router.post("/api/muse/import-pairing")
    async def import_muse_pairing(req: MuseImportRequest) -> dict[str, Any]:
        try:
            ctx.muse_client.import_bundle(
                bundle=req.bundle,
                pairing=req.pairing,
                identity=req.identity,
                sdk_token=req.sdk_token,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ctx.muse_client.start()
        st = await _broadcast_muse_status()
        return {"ok": True, "status": st}

    @router.post("/api/muse/test")
    async def test_muse_connection() -> dict[str, Any]:
        res = await ctx.muse_client.test_connection()
        await _broadcast_muse_status()
        return res

    @router.delete("/api/muse/pairing")
    async def delete_muse_pairing() -> dict[str, Any]:
        ctx.muse_client.clear_pairing()
        st = await _broadcast_muse_status()
        return {"ok": True, "status": st}

    return router
