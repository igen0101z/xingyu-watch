from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..context import AppContext
from ..lang import tr
from ..mcp_manager import McpServerCreate, McpServerUpdate, is_web_stdio_mcp_allowed


class McpTestCallRequest(BaseModel):
    tool_name: str
    arguments: dict[str, Any] = {}


def build_mcp_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()

    async def _broadcast_mcp_update() -> dict[str, Any]:
        servers = ctx.mcp_mgr.list_public()
        stats = ctx.mcp_mgr.global_stats()
        pub_profiles = ctx.list_profiles_public()
        await ctx.hub.broadcast_monitors(
            {
                "type": "mcp_updated",
                "servers": servers,
                "stats": stats,
                "profiles": pub_profiles["profiles"],
                "active_id": pub_profiles["active_id"],
            }
        )
        return {"servers": servers, "stats": stats}

    @router.get("/api/mcp/servers")
    async def list_mcp_servers() -> dict[str, Any]:
        return {
            "ok": True,
            "servers": ctx.mcp_mgr.list_public(),
            "stats": ctx.mcp_mgr.global_stats(),
            "web_stdio_mcp_allowed": is_web_stdio_mcp_allowed(),
        }

    @router.post("/api/mcp/servers")
    async def create_mcp_server(req: McpServerCreate) -> dict[str, Any]:
        if req.transport == "stdio" and not is_web_stdio_mcp_allowed():
            raise HTTPException(
                status_code=403,
                detail=tr("基於安全考量，預設禁止透過網頁 API 新增 stdio 本機指令 MCP 伺服器；請在 .env（Docker 在根目錄，其他方式在 gateway/）設定 WATCHBOT_ALLOW_WEB_STDIO_MCP=1 後重新啟動 Gateway（或改用 HTTP/SSE 遠端 MCP）。"),
            )
        try:
            created = ctx.mcp_mgr.create(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        snap = await _broadcast_mcp_update()
        return {"ok": True, "server": ctx.mcp_mgr.public_dict(created), **snap}

    @router.post("/api/mcp/servers/{server_id}")
    @router.patch("/api/mcp/servers/{server_id}")
    async def update_mcp_server(server_id: str, patch: McpServerUpdate) -> dict[str, Any]:
        cur = ctx.mcp_mgr.get(server_id)
        if cur is not None and not is_web_stdio_mcp_allowed():
            switching_to_stdio = patch.transport == "stdio" and cur.transport != "stdio"
            mutating_stdio_exec = False
            if cur.transport == "stdio" or switching_to_stdio:
                if patch.command is not None and patch.command.strip() != cur.command:
                    mutating_stdio_exec = True
                if patch.args is not None and [str(a) for a in patch.args if str(a) != ""] != cur.args:
                    mutating_stdio_exec = True
                if patch.env is not None:
                    merged_env: dict[str, str] = {}
                    for k, v in patch.env.items():
                        ks = str(k).strip()
                        if not ks:
                            continue
                        vs = str(v).strip()
                        merged_env[ks] = cur.env.get(ks, "") if vs == "***" else vs
                    if merged_env != cur.env:
                        mutating_stdio_exec = True
            if switching_to_stdio or mutating_stdio_exec:
                raise HTTPException(
                    status_code=403,
                    detail=tr("基於安全考量，預設禁止透過網頁 API 修改 stdio MCP 執行指令、參數或環境變數；請在 .env（Docker 在根目錄，其他方式在 gateway/）設定 WATCHBOT_ALLOW_WEB_STDIO_MCP=1 後重新啟動 Gateway（啟用／停用工具與角色授權仍可直接操作）。"),
                )
        try:
            updated = await ctx.mcp_mgr.update(server_id, patch)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此 MCP 伺服器，可能已被刪除"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        snap = await _broadcast_mcp_update()
        return {"ok": True, "server": ctx.mcp_mgr.public_dict(updated), **snap}

    @router.delete("/api/mcp/servers/{server_id}")
    async def delete_mcp_server(server_id: str) -> dict[str, Any]:
        try:
            await ctx.mcp_mgr.delete(server_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此 MCP 伺服器，可能已被刪除"))
        snap = await _broadcast_mcp_update()
        return {"ok": True, "deleted_id": server_id, **snap}

    @router.post("/api/mcp/servers/{server_id}/discover")
    async def discover_mcp_server(server_id: str) -> dict[str, Any]:
        try:
            res = await ctx.mcp_mgr.discover_tools(server_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此 MCP 伺服器，可能已被刪除"))
        snap = await _broadcast_mcp_update()
        return {**res, **snap}

    @router.post("/api/mcp/servers/{server_id}/readonly")
    async def set_mcp_server_readonly(server_id: str) -> dict[str, Any]:
        try:
            updated = await ctx.mcp_mgr.set_readonly_only(server_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此 MCP 伺服器，可能已被刪除"))
        snap = await _broadcast_mcp_update()
        return {"ok": True, "server": ctx.mcp_mgr.public_dict(updated), **snap}

    @router.post("/api/mcp/servers/{server_id}/test-tool")
    async def test_mcp_server_tool(server_id: str, req: McpTestCallRequest) -> dict[str, Any]:
        try:
            return await ctx.mcp_mgr.test_tool_call(server_id, req.tool_name, req.arguments)
        except KeyError:
            raise HTTPException(status_code=404, detail=tr("找不到此 MCP 伺服器，可能已被刪除"))

    return router
