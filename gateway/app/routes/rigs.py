from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import Response

from ..context import AppContext
from ..lang import tr
from ..profiles import load_character_defaults
from ..rig_manager import MAX_NAME, NO_RIG

logger = logging.getLogger("watchbot.gateway")

MAX_RIG_PSD_BYTES = 50 * 1024 * 1024
MAX_RIG_PNG_FILE_BYTES = 15 * 1024 * 1024
MAX_RIG_TOTAL_BYTES = 60 * 1024 * 1024
MAX_RIG_FILE_COUNT = 64


async def _read_upload_limited(upload: UploadFile, max_bytes: int, label: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            limit_mb = max(1, max_bytes // (1024 * 1024))
            raise HTTPException(
                status_code=413,
                detail=tr("{label} 檔案過大，單檔上限為 {limit_mb} MB", label=label, limit_mb=limit_mb),
            )
        chunks.append(chunk)
    return b"".join(chunks)


def build_rigs_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    async def import_layers(files: list[UploadFile], pick_id: Callable[[], str], name: str = "") -> dict[str, Any]:
        """The id is chosen after everything has arrived, so that two at the same time do not get the same one."""
        if not files:
            raise HTTPException(status_code=400, detail=tr("請選擇 .psd 或一個以上的 .png 圖層檔"))
        if len(files) > MAX_RIG_FILE_COUNT:
            raise HTTPException(status_code=413, detail=tr("一次最多僅能匯入 {max_rig_file_count} 個圖層檔", max_rig_file_count=MAX_RIG_FILE_COUNT))
        try:
            if len(files) == 1 and (files[0].filename or "").lower().endswith(".psd"):
                psd_bytes = await _read_upload_limited(files[0], MAX_RIG_PSD_BYTES, tr("PSD 立繪"))
                rig = ctx.rig_mgr.import_psd(pick_id(), psd_bytes, name)
            else:
                png_pairs: list[tuple[str, bytes]] = []
                total_bytes = 0
                for f in files:
                    raw = await _read_upload_limited(f, MAX_RIG_PNG_FILE_BYTES, f.filename or tr("PNG 圖層"))
                    total_bytes += len(raw)
                    if total_bytes > MAX_RIG_TOTAL_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail=tr("立繪圖層總容量超過上限（{what} MB）", what=MAX_RIG_TOTAL_BYTES // (1024 * 1024)),
                        )
                    png_pairs.append((f.filename or "layer.png", raw))
                rig = ctx.rig_mgr.import_pngs(pick_id(), png_pairs, name)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Rig import failed")
            raise HTTPException(status_code=400, detail=tr("匯入失敗：{why}", why=exc))
        await ctx.announce_rig(rig["avatar_id"])
        return {"ok": True, "rig": rig}

    @router.get("/api/rigs")
    async def list_rigs() -> dict[str, Any]:
        return {"rigs": ctx.rigs_public()}

    @router.post("/api/rigs")
    async def add_rig(name: str = Form(""), files: list[UploadFile] = File(...)) -> dict[str, Any]:
        """A new drawing. Nobody uses it until it is chosen on the page of a character."""
        if not (name := " ".join(name.split())[:MAX_NAME]):
            raise HTTPException(status_code=400, detail=tr("請輸入立繪名稱"))
        return await import_layers(files, lambda: ctx.rig_mgr.new_id(name, (*load_character_defaults(), *(p.avatar_id for p in ctx.profile_mgr.all()))), name)

    @router.get("/api/drawings")
    async def get_drawings() -> dict[str, Any]:
        """Whether the drawings of the characters that come with the program are here (B-8)."""
        return ctx.drawings.public()

    @router.post("/api/drawings")
    async def download_drawings() -> dict[str, Any]:
        """Somebody has agreed to their licence. The answer comes at once; how it goes is told in messages."""
        ctx.drawings.begin()
        return ctx.drawings.public()

    @router.get("/api/rigs/{avatar_id}")
    async def get_rig(avatar_id: str) -> dict[str, Any]:
        resolved_id = ctx.resolve_avatar_id(avatar_id)
        rig = ctx.rig_mgr.get_rig(resolved_id)
        if rig is None:
            return {"exists": False, "avatar_id": avatar_id, "rig": None}
        return {"exists": True, "avatar_id": resolved_id, "rig": rig}

    @router.get("/api/rigs/{avatar_id}/assets/{filename}")
    async def get_rig_asset(avatar_id: str, filename: str, v: str = "") -> Response:
        resolved_id = ctx.resolve_avatar_id(avatar_id)
        path = ctx.rig_mgr.get_layer_image_path(resolved_id, filename)
        try:
            data = await asyncio.to_thread(path.read_bytes) if path else None
        except FileNotFoundError:  # the drawing was removed or replaced this very moment
            data = None
        if data is None:
            raise HTTPException(status_code=404, detail=tr("找不到此立繪圖層"))
        # with `?v=<rig version>` the address changes whenever the drawing does
        return Response(data, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"} if v else None)

    @router.get("/api/rigs/{avatar_id}/face.webp")
    async def get_rig_face(avatar_id: str) -> Response:
        """Face picture for lists. The console adds `?v=<rig version>`, so a changed rig shows at once."""
        resolved_id = ctx.resolve_avatar_id(avatar_id)
        try:
            data = await asyncio.to_thread(ctx.rig_mgr.face_webp, resolved_id)
        except Exception as exc:  # a damaged layer must not break the list that shows the picture
            logger.warning("Face picture for %s failed: %s", avatar_id, exc)
            data = None
        if data is None:
            raise HTTPException(status_code=404, detail=tr("此角色沒有立繪"))
        return Response(data, media_type="image/webp", headers={"Cache-Control": "private, max-age=86400"})

    @router.post("/api/rigs/{avatar_id}/import")
    async def import_rig_files(avatar_id: str, files: list[UploadFile] = File(...)) -> dict[str, Any]:
        rid = ctx.rig_mgr.id_of(avatar_id)
        if rid.lower() in ("", NO_RIG):
            raise HTTPException(status_code=400, detail=tr("找不到此立繪"))
        return await import_layers(files, lambda: rid.lower() if rid.lower() in load_character_defaults() else rid)

    @router.post("/api/rigs/{avatar_id}")
    async def update_rig(avatar_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        try:
            rig = ctx.rig_mgr.rename(avatar_id, str(patch["name"] or "")) if "name" in patch else None
            others = {k: v for k, v in patch.items() if k != "name"}
            if others or rig is None:
                rig = ctx.rig_mgr.update_rig(avatar_id, others)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ctx.announce_rig(rig["avatar_id"], watches=bool(others) or not patch)
        return {"ok": True, "rig": rig, "watch_count": ctx.hub.watch_count}

    @router.post("/api/rigs/{avatar_id}/sync-watch")
    async def sync_rig_to_watch(avatar_id: str) -> dict[str, Any]:
        rig = ctx.rig_mgr.get_rig(avatar_id)
        if rig is None:
            raise HTTPException(status_code=404, detail=tr("尚未匯入此角色的 2.5D 立繪"))
        await ctx.hub.broadcast_watches({"type": "rig_updated", "avatar_id": rig["avatar_id"], "version": rig["version"]})
        return {"ok": True, "watch_count": ctx.hub.watch_count, "version": rig["version"]}

    @router.delete("/api/rigs/{avatar_id}")
    async def delete_rig(avatar_id: str) -> dict[str, Any]:
        if ctx.rig_mgr.id_of(avatar_id).lower() in load_character_defaults():
            raise HTTPException(status_code=400, detail=tr("無法刪除內建立繪"))
        try:
            return {"ok": True, "removed": await ctx.forget_rig(avatar_id)}
        except OSError as exc:
            logger.exception("Removing the drawing %s failed", avatar_id)
            raise HTTPException(status_code=500, detail=tr("刪除失敗，請再試一次")) from exc

    return router
