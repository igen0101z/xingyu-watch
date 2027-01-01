from __future__ import annotations

import json
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from ..context import NO_CHARACTER, AppContext
from ..lang import tr
from ..memory_store import normalize_scope
from ..storage import StoreUnavailableError
from ..voice_service import explain_service_error


class MemoryCreateRequest(BaseModel):
    content: str
    scope: str = "shared"
    kind: str = "note"
    importance: int = 3


class MemoryUpdateRequest(BaseModel):
    content: str | None = None
    scope: str | None = None
    kind: str | None = None
    importance: int | None = None


class MemoryExtractRequest(BaseModel):
    profile_id: str | None = None


class MemorySearchRequest(BaseModel):
    query: str = ""
    scope: str | None = None
    profile_id: str | None = None
    limit: int = 20
    by_meaning: bool = True  # if not, every memory that has these words in it, as they are


class MemoryReindexRequest(BaseModel):
    force_all: bool = False


def build_memories_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    def check_whose(scope: str | None) -> None:
        """Another page may have deleted her in the meantime. What is kept for her id would belong to the next one who gets it."""
        whose = normalize_scope(scope)
        if whose != "shared" and all(normalize_scope(p.id) != whose for p in ctx.profile_mgr.all()):
            raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))

    @router.get("/api/memories")
    async def list_memories(
        scope: str | None = None,
        kind: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """There is no search here: addresses are written down, by this program and by whatever is in front of it (C-52)."""
        items = ctx.memory_store.list_memories(scope=scope, kind=kind, limit=limit)
        s = ctx.config_mgr.settings
        eff_extract_mp = (s.memory_extract_model_profile_id or "").strip()
        if not eff_extract_mp:
            if s.memory_extract_provider == "omlx":
                eff_extract_mp = "qwen"
            elif s.memory_extract_provider == "gemini":
                eff_extract_mp = "gemini"
        return {
            "memories": items,
            "stats": ctx.memory_stats(),
            "enabled": s.memory_enabled,
            "auto_extract": s.memory_auto_extract,
            "extract_provider": s.memory_extract_provider,
            "extract_model_profile_id": eff_extract_mp or "auto",
            "retrieval_mode": s.memory_retrieval_mode,
            "embedding_provider": s.memory_embedding_provider,
            "embedding_model": s.memory_embedding_model,
            "semantic_dedup": s.memory_semantic_dedup,
            "dedup_threshold": s.memory_dedup_threshold,
        }

    @router.post("/api/memories")
    async def create_memory(req: MemoryCreateRequest) -> dict[str, Any]:
        emb_blob: bytes | None = None
        emb_model = ""
        already = len(ctx.deleted)
        if ctx.config_mgr.settings.memory_embedding_provider != "none" and req.content.strip():
            emb_blob, emb_model = await ctx.embedding_client.embed_one(req.content, timeout=4.0)
        if normalize_scope(req.scope) in map(normalize_scope, ctx.deleted[already:]):  # while waiting. Another one may have her id by now.
            raise HTTPException(status_code=404, detail=tr("找不到此角色，可能已被刪除"))
        check_whose(req.scope)
        try:
            item, created = ctx.memory_store.add_memory(
                req.content,
                scope=req.scope,
                kind=req.kind,
                importance=req.importance,
                source="manual",
                embedding=emb_blob,
                embedding_model=emb_model,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        stats = ctx.memory_stats()
        await ctx.hub.broadcast_monitors({"type": "memory_updated", "added": [item], "stats": stats})
        return {"ok": True, "created": created, "memory": item, "stats": stats}

    @router.patch("/api/memories/{mem_id}")
    async def patch_memory(mem_id: int, req: MemoryUpdateRequest) -> dict[str, Any]:
        check_whose(req.scope)
        try:
            item = ctx.memory_store.update_memory(
                mem_id,
                content=req.content,
                scope=req.scope,
                kind=req.kind,
                importance=req.importance,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        if item is None:
            raise HTTPException(status_code=404, detail=tr("找不到該筆記憶"))
        if req.content is not None and ctx.config_mgr.settings.memory_embedding_provider != "none":
            emb_blob, emb_model = await ctx.embedding_client.embed_one(item["content"], timeout=4.0)
            if emb_blob:
                ctx.memory_store.set_embedding(item["id"], emb_blob, emb_model, of=item["content"])
                item = ctx.memory_store.get_memory(item["id"]) or item
        stats = ctx.memory_stats()
        await ctx.hub.broadcast_monitors({"type": "memory_updated", "updated": item, "stats": stats})
        return {"ok": True, "memory": item, "stats": stats}

    @router.delete("/api/memories/{mem_id}")
    async def delete_memory(mem_id: int) -> dict[str, Any]:
        try:
            deleted = ctx.memory_store.delete_memory(mem_id)
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        if not deleted:
            raise HTTPException(status_code=404, detail=tr("找不到該筆記憶"))
        stats = ctx.memory_stats()
        await ctx.hub.broadcast_monitors({"type": "memory_updated", "deleted_id": mem_id, "stats": stats})
        return {"ok": True, "deleted_id": mem_id, "stats": stats}

    @router.get("/api/memories/export")
    async def export_memories() -> Response:
        try:
            memories = ctx.memory_store.export_all()
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        payload = {"version": 2, "exported_at": time.time(), "stats": ctx.memory_stats(), "memories": memories}
        return Response(
            content=json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="watchbot_memories.json"'},
        )

    @router.post("/api/memories/extract-now")
    async def extract_memories_now(req: MemoryExtractRequest | None = None) -> dict[str, Any]:
        pid = (req.profile_id if req and req.profile_id else ctx.profile_mgr.active_id)
        if not pid:
            raise HTTPException(status_code=409, detail=tr(NO_CHARACTER))
        try:
            return await ctx.memory_extractor.extract_now(pid)
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))

    @router.post("/api/memories/test-embedding")
    async def test_memory_embedding() -> dict[str, Any]:
        return await ctx.embedding_client.test_connection()

    @router.post("/api/memories/reindex")
    async def reindex_memories(req: MemoryReindexRequest | None = None) -> dict[str, Any]:
        force_all = bool(req.force_all) if req is not None else False
        t0 = time.perf_counter()
        try:
            fts_rows = ctx.memory_store.rebuild_fts()
        except StoreUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        s = ctx.config_mgr.settings
        model_key = ctx.embedding_client.active_model_key(s)
        embedded_now = 0
        failed_count = 0
        missed: dict[int, str] = {}
        failures: list[Exception] = []
        nothing_came = False
        if s.memory_embedding_provider != "none" and model_key:
            todo = ctx.memory_store.list_needing_embedding(model_key, force_all=force_all)
            batch_size = 16
            for start in range(0, len(todo), batch_size):
                chunk = todo[start : start + batch_size]
                blobs, used_model = await ctx.embedding_client.embed_batch(
                    [r["content"] for r in chunk],
                    timeout=15.0,
                    settings=s,
                    failures=failures,
                )
                for row_item, blob in zip(chunk, blobs):
                    if blob and ctx.memory_store.set_embedding(row_item["id"], blob, used_model or model_key, of=row_item["content"]):
                        embedded_now += 1
                    else:
                        missed[row_item["id"]] = row_item["content"]
                        nothing_came = nothing_came or not blob
            if missed:
                try:
                    now = {m["id"]: m["content"] for m in ctx.memory_store.list_memories(limit=None, raise_on_error=True)}
                except StoreUnavailableError:
                    now = missed
                lacking = {r["id"] for r in ctx.memory_store.list_needing_embedding(model_key)}
                # One that was deleted in the meantime is no failure, nor one that was changed and has what it needs
                failed_count = sum(mem_id in now and (now[mem_id] == text or mem_id in lacking) for mem_id, text in missed.items())
        why = ""
        if failed_count:
            why = explain_service_error(failures[0]) if failures else tr("模型回傳空向量") if nothing_came else tr("長期記憶資料庫暫時無法存取")
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        stats = ctx.memory_stats()
        await ctx.hub.broadcast_monitors({"type": "memory_updated", "reindexed": True, "stats": stats})
        return {
            "ok": failed_count == 0 or embedded_now > 0 or s.memory_embedding_provider == "none",
            "embedded_now": embedded_now,
            "failed": failed_count,
            "error": why,
            "fts_rows": fts_rows,
            "model_key": model_key,
            "latency_ms": latency_ms,
            "stats": stats,
        }

    @router.post("/api/memories/search")
    async def search_memories_hybrid(req: MemorySearchRequest) -> dict[str, Any]:
        q = (req.query or "").strip()
        if not q:
            return {"ok": True, "query": "", "used_vector": False, "results": [], "latency_ms": 0.0}
        if not req.by_meaning:
            return {"ok": True, "query": q, "memories": ctx.memory_store.list_memories(scope=req.scope, query=q), "stats": ctx.memory_stats()}
        t0 = time.perf_counter()
        s = ctx.config_mgr.settings
        q_emb: bytes | None = None
        emb_model = ""
        if s.memory_embedding_provider != "none":
            q_emb, emb_model = await ctx.embedding_client.embed_one(q, timeout=4.0, settings=s)
        results = ctx.memory_store.search_hybrid(
            q,
            scope=req.scope,
            profile_id=req.profile_id,
            query_embedding=q_emb,
            embedding_model=emb_model,
            limit=req.limit,
        )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "ok": True,
            "query": q,
            "used_vector": q_emb is not None,
            "embedding_model": emb_model,
            "latency_ms": latency_ms,
            "results": results,
        }

    return router
