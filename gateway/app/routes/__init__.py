from __future__ import annotations

from fastapi import FastAPI

from ..context import AppContext
from .mcp import build_mcp_router
from .memories import build_memories_router
from .models import build_models_router
from .muse import build_muse_router
from .profiles import build_profiles_router
from .rigs import build_rigs_router
from .system import build_system_router
from .voices import build_voices_router
from .watches import build_watches_router


def register_routes(app: FastAPI, ctx: AppContext) -> None:
    """Register all REST routers in deterministic order (matching pre-E-14 relative path priority)."""
    app.include_router(build_system_router(ctx))
    app.include_router(build_profiles_router(ctx))
    app.include_router(build_models_router(ctx))
    app.include_router(build_voices_router(ctx))
    app.include_router(build_rigs_router(ctx))
    app.include_router(build_memories_router(ctx))
    app.include_router(build_mcp_router(ctx))
    app.include_router(build_muse_router(ctx))
    app.include_router(build_watches_router(ctx))
