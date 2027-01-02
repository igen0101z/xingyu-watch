from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Coroutine
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request, WebSocket

from .affection_store import AffectionStore
from .auth import (
    AuthResult,
    authorize_connection,
    cookie_is_enough,
    extract_token_from_http,
    extract_token_from_ws,
    other_websites_allowed,
)
from .config import ConfigManager
from .console_login import Tickets
from .drawings import Drawings
from .embeddings import EmbeddingClient
from .engines import (
    AnthropicEngine,
    EngineCallbacks,
    GeminiLiveEngine,
    HybridEngine,
    MuseBridgeEngine,
    OmlxEngine,
    OpenAICompatEngine,
)
from .hajimi_migration import migrate_hajimi_to_gemini
from .lang import tr
from .languages import speech_of
from .mcp_manager import McpManager
from .memory_store import ContextSummarizer, MemoryExtractor, MemoryStore
from .model_profiles import ModelProfileManager
from .muse_bridge import MuseBridgeClient
from .profiles import CharacterProfileUpdate, ProfileManager, build_effective_system_prompt, load_character_defaults
from .protocol import WATCH_OUTPUT_SAMPLE_RATE
from .rig_manager import NO_RIG, RigManager
from .session_store import ChatMessage, SessionHub
from .storage import StoreUnavailableError, all_or_nothing, what_failed
from .updates import Updates
from .usage_billing import BillingBalanceService
from .voice_profiles import VoiceProfileManager
from .voice_service import VoiceService, format_service_error
from .watch_pairing import WatchPairingManager
from .watch_telemetry import WatchTelemetryTracker

if TYPE_CHECKING:
    from .voice_session import VoiceWebSocketSession

logger = logging.getLogger("watchbot.gateway")


SEND_TIMEOUT_SEC = 5.0
SEND_AUDIO_TIMEOUT_SEC = 20.0  # sound is much larger, and a watch may be on a slow network

NO_CHARACTER = "尚未新增角色"  # stands on the watch in place of a name


class CharacterNotForgottenError(RuntimeError):
    """Something of a character could not be deleted."""


def has_affection(prof) -> bool:
    """Meta Muse has a mind of its own and is never told how close she feels, so nothing is counted or shown (C-25)."""
    return prof is not None and bool(prof.id) and prof.engine != "muse_bridge"


async def send_in_time(ws: WebSocket, payload: dict[str, Any] | bytes, hub: SessionHub | None = None) -> bool:
    """A device that has gone out of reach must not hold up whoever speaks next. With `hub`, it is waited for only once:
    then it is disconnected, because the sound of one answer comes in many pieces.

    Not with `asyncio.wait_for`: in Python 3.11 a turn that is stopped at the moment something was sent would go on."""
    try:
        async with asyncio.timeout(SEND_AUDIO_TIMEOUT_SEC if isinstance(payload, bytes) else SEND_TIMEOUT_SEC):
            if hub is not None and hub.is_closing(ws):
                return False
            await (ws.send_bytes(payload) if isinstance(payload, bytes) else ws.send_json(payload))
        return True
    except TimeoutError:
        if hub is not None:
            hub.give_up(ws)
        return False
    except Exception:
        return False


class Exchange:
    """A question and its answer, until both are in the conversation.

    An answer belongs there as soon as all of it was shown (C-61). Speaking it takes longer, and the next question ends that.
    So whoever makes the answer calls `keep`, and whoever ends it before that does so as well."""

    def __init__(self, ctx: AppContext, prof, engine: str, source: str, question: str = "") -> None:
        self.ctx, self.prof, self.engine, self.source = ctx, prof, engine, source
        self.question = question
        self.waits = bool(question)  # the question is not in the conversation yet
        self.answer: tuple[str, str] | None = None  # with the expression; not in the conversation yet
        self.shown: tuple[str, str] | None = None  # the same, and it stays here
        self.follows = False  # it is in the conversation, but what follows from it has not been done yet
        self.refused = self.question_refused = False  # by the rules of the service: what there is of the answer, and the question
        self._asked: ChatMessage | None = None

    def heard(self, question: str) -> None:
        if question and not self.question:
            self.question, self.waits = question, True

    def answered(self, text: str, emotion: str) -> None:
        if self.shown is None and text:
            self.answer = self.shown = (text, emotion)

    def noting(self, callbacks: EngineCallbacks) -> EngineCallbacks:
        """The same, and what they are told is noted here."""

        async def on_user_transcript(text: str, final: bool) -> None:
            if final:
                self.heard(text)
            await callbacks.on_user_transcript(text, final)

        async def on_answer(text: str, emotion: str) -> None:
            self.answered(text, emotion)

        async def on_refused(question: bool) -> None:
            self.refused, self.question_refused = True, question
            if question and self._asked is not None:  # at once: what there is of the answer is still spoken, and memories can be made meanwhile
                self.ctx.hub.was_refused(self._asked)

        return replace(callbacks, on_user_transcript=on_user_transcript, on_answer=on_answer, on_refused=on_refused)

    async def keep(self) -> None:
        """Writes down what is not in the conversation yet. Each part is taken before it is written: this can be stopped at
        any moment, and then it is called again."""
        ctx, pid = self.ctx, self.prof.id
        if ctx.profile_mgr.get(pid) is None:  # deleted meanwhile: nothing may be written for her again
            return
        if self.waits:
            self.waits = False
            self._asked = await ctx.hub.add_message("user", self.question, engine=self.engine, source=self.source, profile_id=pid, refused=self.question_refused)
        answer, self.answer = self.answer, None
        if answer is not None:
            self.follows = True
            await ctx.hub.add_message("assistant", answer[0], emotion=answer[1], engine=self.engine, source=self.source, profile_id=pid, refused=self.refused)
        if not self.follows:
            return
        self.follows = False
        if self.engine != "muse_bridge":
            ctx.memory_extractor.schedule(pid)
            ctx.context_summarizer.maybe_schedule(pid, keep_turns=ctx.context_turns_for(self.prof))
        await ctx.count_talk(self.prof, self.question)


class ApiTurn:
    """An answer to a question that came by HTTP. In `AppContext.sessions` with the open connections as long as it is being
    made: only one answer is made at a time, and whoever changes the character or clears the conversation ends it."""

    recording = False

    def __init__(self, exchange: Exchange, watch: WebSocket | None, callbacks: EngineCallbacks, answer: Coroutine[Any, Any, dict[str, Any]]) -> None:
        self.ctx, self.exchange, self.watch, self.callbacks = exchange.ctx, exchange, watch, callbacks
        self.task = asyncio.create_task(answer)

    def turn_running(self) -> bool:
        return not self.task.done()

    def busy_with(self, profile_id: str) -> bool:
        return self.turn_running() and self.exchange.prof.id == profile_id

    async def end_turn(self, *, for_good: bool = False) -> bool:
        if self.task.done():
            return False
        self.task.cancel()
        await asyncio.wait({self.task}, timeout=1.0)
        await self.exchange.keep()
        await self.callbacks.on_clear_audio()
        if self.watch is not None:  # the consoles hear what goes on from whoever ended this turn
            prof = self.ctx.profile_mgr.active_profile
            await send_in_time(self.watch, {"type": "status", "state": "idle", "engine": prof.engine, "profile_id": prof.id})
        return True


class AppContext:
    """Shared managers, engines, and helper functions constructed once per FastAPI app instance."""

    def __init__(self, config_mgr: ConfigManager | None = None) -> None:
        self.config_mgr = config_mgr if config_mgr is not None else ConfigManager()
        self.tickets = Tickets()
        self.migration_report = migrate_hajimi_to_gemini()
        self.profile_mgr = ProfileManager()
        self.rig_mgr = RigManager()
        self.drawings = Drawings(self.rig_mgr, self.tell_drawings)
        self.updates = Updates(self.config_mgr, self.tell_updates)
        known = None if self.profile_mgr.damaged else self.profile_mgr._profiles  # damaged: nobody can say who there was
        self.hub = SessionHub(initial_profile_id=self.profile_mgr.active_id, known=known)
        self.hub.on_unsaved = self.on_storage_corrupt

        self._corrupt_stores: list[Any] = []

        self.memory_store = MemoryStore(on_corrupt=self.on_storage_corrupt)
        self.embedding_client = EmbeddingClient(lambda: self.config_mgr.settings, lambda s: self.model_mgr.gemini_key(s))
        self.affection_store = AffectionStore(
            get_bond_profile=lambda pid: (p.bond if (p := self.profile_mgr.get(pid)) is not None else None),
            on_corrupt=self.on_storage_corrupt,
        )
        self.telemetry_tracker = WatchTelemetryTracker()
        self.watch_mgr = WatchPairingManager(on_corrupt=self.on_storage_corrupt)
        self._last_watch_identity: str | None = None
        self._corrupt_stores.extend([self.affection_store, self.memory_store, self.watch_mgr])

        self.model_mgr = ModelProfileManager(self.config_mgr.settings, profile_mgr=self.profile_mgr)
        self.voice_mgr = VoiceProfileManager(profile_mgr=self.profile_mgr)
        self.mcp_mgr = McpManager()
        self.billing_svc = BillingBalanceService(on_corrupt=self.on_storage_corrupt)
        self._corrupt_stores.append(self.billing_svc.usage_store)

        self.memory_extractor = MemoryExtractor(
            store=self.memory_store,
            get_settings=lambda: self.config_mgr.settings,
            get_profile=self.profile_mgr.get,
            get_history=self.hub.get_history,
            on_memories_added=self.on_memories_added,
            on_run_saved=self.on_extract_run_saved,
            describe_error=lambda exc: format_service_error(exc, kind="llm"),
            model_mgr=self.model_mgr,
            embedder=self.embedding_client,
        )
        self.context_summarizer = ContextSummarizer(
            hub=self.hub,
            extractor=self.memory_extractor,
            get_settings=lambda: self.config_mgr.settings,
            get_profile=self.profile_mgr.get,
        )

        self._last_watch_voice_badge: str | None = None
        self.voice_service = VoiceService(
            lambda: self.config_mgr.settings,
            profile_mgr=self.profile_mgr,
            model_mgr=self.model_mgr,
            voice_mgr=self.voice_mgr,
            has_connected_clients=lambda: (self.hub.watch_count + self.hub.monitor_count) > 0,
            on_status_change=self.on_voice_service_status_change,
        )
        self.omlx_engine = OmlxEngine(
            lambda: self.config_mgr.settings,
            profile_mgr=self.profile_mgr,
            model_mgr=self.model_mgr,
            mcp_mgr=self.mcp_mgr,
            voice_mgr=self.voice_mgr,
            voice_service=self.voice_service,
        )
        self.gemini_engine = GeminiLiveEngine(
            lambda: self.config_mgr.settings,
            profile_mgr=self.profile_mgr,
            get_memory_block=self.memory_block_for,
            get_telemetry_block=lambda: self.telemetry_tracker.build_readonly_block(
                enabled=self.config_mgr.settings.telemetry_enabled
            ),
            get_affection_block=self.affection_block_for,
            model_mgr=self.model_mgr,
        )
        self.hybrid_engine = HybridEngine(
            lambda: self.config_mgr.settings,
            self.voice_service,
            profile_mgr=self.profile_mgr,
            model_mgr=self.model_mgr,
            mcp_mgr=self.mcp_mgr,
        )
        self.openai_compat_engine = OpenAICompatEngine(
            lambda: self.config_mgr.settings,
            self.voice_service,
            profile_mgr=self.profile_mgr,
            model_mgr=self.model_mgr,
            mcp_mgr=self.mcp_mgr,
        )
        self.anthropic_engine = AnthropicEngine(
            lambda: self.config_mgr.settings,
            self.voice_service,
            profile_mgr=self.profile_mgr,
            model_mgr=self.model_mgr,
            mcp_mgr=self.mcp_mgr,
        )
        self.muse_client = MuseBridgeClient()
        self.muse_engine = MuseBridgeEngine(
            lambda: self.config_mgr.settings,
            self.voice_service,
            self.muse_client,
            profile_mgr=self.profile_mgr,
            model_mgr=self.model_mgr,
        )

        self.pet_voice_last_at: dict[str, float] = {}
        self.deleted: list[str] = []  # ids of characters, since the start. The same one can be there twice.
        # When each client will have finished playing what it was sent. A reply is generated much faster than it is
        # spoken, so "the turn is over" does not mean the character has stopped talking.
        self.playback_until: dict[WebSocket, float] = {}
        self.sessions: set[VoiceWebSocketSession | ApiTurn] = set()  # every open connection, and who asks by HTTP
        self.turn_lock = asyncio.Lock()

        # Sync initial engine setting with active profile
        self.config_mgr.settings.watchbot_engine = self.profile_mgr.active_profile.engine

    def attach_to_app(self, app: FastAPI) -> None:
        """Expose every manager and engine on `app.state` identically to before E-14."""
        app.state.config_mgr = self.config_mgr
        app.state.profile_mgr = self.profile_mgr
        app.state.model_mgr = self.model_mgr
        app.state.voice_mgr = self.voice_mgr
        app.state.voice_service = self.voice_service
        app.state.mcp_mgr = self.mcp_mgr
        app.state.billing_svc = self.billing_svc
        app.state.rig_mgr = self.rig_mgr
        app.state.drawings = self.drawings
        app.state.updates = self.updates
        app.state.memory_store = self.memory_store
        app.state.embedding_client = self.embedding_client
        app.state.affection_store = self.affection_store
        app.state.pet_voice_last_at = self.pet_voice_last_at
        app.state.telemetry_tracker = self.telemetry_tracker
        app.state.watch_mgr = self.watch_mgr
        app.state.memory_extractor = self.memory_extractor
        app.state.context_summarizer = self.context_summarizer
        app.state.hub = self.hub
        app.state.omlx_engine = self.omlx_engine
        app.state.gemini_engine = self.gemini_engine
        app.state.hybrid_engine = self.hybrid_engine
        app.state.openai_compat_engine = self.openai_compat_engine
        app.state.anthropic_engine = self.anthropic_engine
        app.state.muse_client = self.muse_client
        app.state.muse_engine = self.muse_engine

    def expected_token(self) -> str:
        return (self.config_mgr.settings.watchbot_access_token or "").strip()

    def authorize(self, conn: Request | WebSocket, *, is_watch_ws: bool = False) -> AuthResult:
        """Who is asking? Every request and every connection goes through here."""
        http, allowed_websites = isinstance(conn, Request), other_websites_allowed(self.config_mgr.settings)
        auth = authorize_connection(
            self.expected_token(),
            extract_token_from_http(conn) if http else extract_token_from_ws(conn),
            conn,
            watch_mgr=self.watch_mgr,
            method=conn.method if http else "",
            path=conn.url.path if http else "",
            is_watch_ws=is_watch_ws,
            password_hash=self.config_mgr.settings.console_password_hash,
            since=self.config_mgr.settings.console_signed_in_since,
            other_websites=allowed_websites,
        )
        if auth.by_cookie and not cookie_is_enough(conn, self.tickets, allowed_websites):
            return AuthResult(allowed=False, by_cookie=True)
        return auth

    def is_playing(self, ws: WebSocket) -> bool:
        return time.monotonic() < self.playback_until.get(ws, 0.0)

    def resolve_profile_id(self, profile_id: str | None) -> str | None:
        """Accept legacy `hajimi` ID from un-updated watch apps as `gemini` once migrated."""
        pid = (profile_id or "").strip()
        if not pid:
            return None
        if pid == "hajimi" and self.profile_mgr.get("hajimi") is None and self.profile_mgr.get("gemini") is not None:
            return "gemini"
        return pid

    def resolve_avatar_id(self, avatar_id: str | None) -> str:
        """Accept legacy `hajimi` rig ID from un-updated watch apps as `gemini` once migrated."""
        aid = self.rig_mgr.id_of(avatar_id)
        if aid == "hajimi" and self.rig_mgr.get_rig("hajimi") is None and self.rig_mgr.get_rig("gemini") is not None:
            return "gemini"
        return aid

    def rigs_public(self) -> dict[str, Any]:
        """Every drawing with its name and the characters that use it (C-23)."""
        rigs = self.rig_mgr.list_rigs()
        defaults = load_character_defaults()
        for rid, rig in rigs.items():
            own = self.profile_mgr.get(rid)  # a drawing from before C-23 has no name, but the id of the character it was made for
            rig["named"] = bool(rig["name"])
            first = defaults.get(rid) or {}
            in_english = first.get("called", {}).get("en") if self.config_mgr.language == "en" else ""
            rig["name"] = rig["name"] or (own.name if own else "") or in_english or first.get("name") or rid
            rig["builtin"] = rid in defaults  # comes with the program
            rig["used_by"] = []
        for prof in self.profile_mgr.all():
            if (rid := self.resolve_avatar_id(prof.avatar_id)) in rigs:
                rigs[rid]["used_by"].append(prof.id)
        return rigs

    async def tell_drawings(self, came: list[str]) -> None:
        """How the download of the drawings goes, or which ones came (B-8)."""
        for rid in came:
            try:
                await self.announce_rig(rid)
            except (KeyError, OSError) as exc:  # it cannot be read at the moment; that the download is over has to be said all the same
                logger.warning("Nobody was told of the new drawing %s: %r", rid, exc)
        await self.hub.broadcast_monitors({"type": "drawings", "drawings": self.drawings.public()})

    async def tell_updates(self) -> None:
        await self.hub.broadcast_monitors({"type": "updates", "updates": self.updates.public()})

    async def announce_rig(self, avatar_id: str, watches: bool = True) -> None:
        rig = self.rigs_public()[avatar_id]
        if watches:
            await self.hub.broadcast_watches({"type": "rig_updated", "avatar_id": avatar_id, "version": rig["version"]})
        await self.hub.broadcast_monitors({"type": "rig_updated", **rig})

    async def forget_rig(self, avatar_id: str) -> bool:
        """Removes a drawing. Whoever used it has none then; nothing else of the characters changes."""
        avatar_id = self.rig_mgr.id_of(avatar_id)
        for tries_left in reversed(range(20)):
            used_by = (self.rigs_public().get(avatar_id) or {}).get("used_by", [])
            try:
                if not self.rig_mgr.delete_rig(avatar_id):
                    return False
                break
            except PermissionError:  # Windows: one of its pictures is being sent this very moment (C-63)
                if not tries_left:
                    raise
                await asyncio.sleep(0.05)
        for pid in used_by:
            try:
                self.profile_mgr.update(pid, CharacterProfileUpdate(avatar_id=NO_RIG))
            except Exception:  # she is shown without a drawing all the same, because there is none with that id
                logger.exception("%s still refers to the removed drawing %s", pid, avatar_id)
        await self.hub.broadcast_watches({"type": "rig_deleted", "avatar_id": avatar_id})
        await self.hub.broadcast_monitors({"type": "rig_deleted", "avatar_id": avatar_id})
        if self.profile_mgr.active_id in used_by:
            await self.broadcast_profile_change()
        elif used_by:
            await self.hub.broadcast_monitors({"type": "profiles_updated", **self.list_profiles_public()})
            await self.hub.broadcast_watches({"type": "profiles_updated", "profiles": self.profile_mgr.list_watch_compact(self.model_mgr)})
        return True

    def collect_storage_warnings(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        if self.profile_mgr.damaged:
            items.append({"message": tr("角色資料檔損壞，無法讀取。原檔案已保留為 profiles.json.corrupt-*，請查看資料夾。")})
        if self.hub.unsaved:
            items.append({"message": tr("無法儲存對話，重新啟動後會遺失。請檢查磁碟空間和資料夾權限。")})
        if self.migration_report.warnings:
            items.extend(dict(w) for w in self.migration_report.warnings)
        for st in self._corrupt_stores:
            try:
                items.extend(st.get_corrupt_notices())
            except Exception:
                pass
        return items

    def on_storage_corrupt(self, _notice: dict[str, Any] | None = None) -> None:
        async def _tell_console() -> None:
            # Runs after the store has finished, so the warning can say how much was saved
            await self.hub.broadcast_monitors({"type": "storage_warning", "warnings": self.collect_storage_warnings()})

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(_tell_console())

    async def on_voice_service_status_change(
        self,
        new_status: dict[str, Any],
        _prev_status: dict[str, Any],
    ) -> None:
        await self.hub.broadcast_monitors({"type": "voice_service_status", **new_status})
        await self._tell_watch_about_voice(new_status)

    async def _tell_watch_about_voice(self, status: dict[str, Any]) -> None:
        """Say it once per change. A watch that was away hears of the change when it connects."""
        if not self.hub.watch_count:
            return
        states = (status["asr"], status["tts"])
        badge = tr("語音離線") if "offline" in states else tr("備用語音") if "backup" in states else None
        if badge == self._last_watch_voice_badge:
            return
        self._last_watch_voice_badge = badge
        if badge is not None:
            await self.hub.broadcast_watches(
                {"type": "telemetry_badge", "text": badge, "profile_id": self.profile_mgr.active_id}
            )

    async def handle_watch_identity(self, *, watch_id: str | None = None, device_id: str = "") -> bool:
        """Track which watch owns current telemetry; clear readings when switching to a different watch."""
        clean_dev = (device_id or "").strip()
        if clean_dev:
            identity = f"dev:{clean_dev}"
        elif watch_id:
            identity = f"watch:{watch_id}"
        else:
            return False
        prev = self._last_watch_identity
        self._last_watch_identity = identity
        if prev is not None and prev != identity:
            cleared = self.telemetry_tracker.clear()
            await self.hub.broadcast_monitors({"type": "watch_telemetry", "telemetry": cleared})
            return True
        return False

    async def broadcast_watches_updated(self) -> None:
        state = self.watch_mgr.public_state(connected_watch_ids=self.hub.connected_watch_ids())
        await self.hub.broadcast_monitors({"type": "watches_updated", **state})

    async def on_client_connected(self) -> None:
        await self.voice_service.on_client_connected()
        await self._tell_watch_about_voice(self.voice_service.status_dict())

    def memory_stats(self) -> dict[str, Any]:
        return self.memory_store.stats(active_embedding_model=self.embedding_client.active_model_key())

    def memory_block_for(self, prof) -> str:
        if not self.config_mgr.settings.memory_enabled or prof is None:
            return ""
        try:
            return self.memory_store.build_prompt_block(
                prof.id,
                profile_name=prof.name,
                max_items=self.config_mgr.settings.memory_max_prompt_items,
                retrieval_mode="recent",
            )
        except Exception as exc:
            logger.warning("Failed to load long-term memory block: %s", exc)
            return ""

    async def memory_block_for_async(self, prof, user_text: str = "") -> str:
        s = self.config_mgr.settings
        if not s.memory_enabled or prof is None:
            return ""
        try:
            q_text = (user_text or "").strip()
            q_emb: bytes | None = None
            emb_model = ""
            if (
                s.memory_retrieval_mode == "hybrid"
                and q_text
                and s.memory_embedding_provider != "none"
                and self.memory_store.count_visible(prof.id) > s.memory_max_prompt_items
            ):
                q_emb, emb_model = await self.embedding_client.embed_one(q_text, timeout=3.0, settings=s)
            return self.memory_store.build_prompt_block(
                prof.id,
                profile_name=prof.name,
                max_items=s.memory_max_prompt_items,
                query_text=q_text,
                query_embedding=q_emb,
                embedding_model=emb_model,
                retrieval_mode=s.memory_retrieval_mode,
            )
        except Exception as exc:
            logger.warning("Failed to load hybrid long-term memory block: %s", what_failed(exc))
            return self.memory_block_for(prof)

    def uses_affection(self, prof) -> bool:
        """Whether this character's affection is counted. Whatever there was is kept, for when it is used again."""
        return self.config_mgr.settings.affection_enabled and has_affection(prof)

    async def count_talk(self, prof, user_text: str) -> None:
        """What was said to a character changes how close she feels."""
        if self.uses_affection(prof) and user_text:
            allowed = self.config_mgr.settings.affection_allow_decrease
            await self.emit_affection_event(prof.id, self.affection_store.record_chat_turn(prof.id, user_text, allow_decrease=allowed))

    def affection_block_for(self, prof) -> str:
        if not self.uses_affection(prof):
            return ""
        try:
            return self.affection_store.build_prompt_block(prof.id, enabled=True)
        except Exception as exc:
            logger.warning("Failed to build affection prompt block: %s", exc)
            return ""

    def summary_block_for(self, prof) -> str:
        if not self.config_mgr.settings.context_summary_enabled or prof is None:
            return ""
        try:
            return self.hub.get_summary_prompt_block(prof.id)
        except Exception as exc:
            logger.warning("Failed to load context summary block: %s", exc)
            return ""

    def combine_memory_and_summary(self, mem_block: str, prof) -> str:
        sum_block = self.summary_block_for(prof)
        return "\n\n".join(p for p in (mem_block, sum_block) if p).strip()

    async def build_prompt_with_telemetry(
        self,
        prof,
        *,
        for_live_audio: bool = False,
        user_text: str = "",
        ephemeral: bool = False,
    ) -> tuple[str, str | None]:
        tel_block, badge = self.telemetry_tracker.consume_for_turn(
            enabled=self.config_mgr.settings.telemetry_enabled,
            proactive_enabled=self.config_mgr.settings.telemetry_proactive_enabled,
            user_text=user_text,
            ephemeral=ephemeral,
        )
        mem_block = await self.memory_block_for_async(prof, user_text=user_text)
        prompt = build_effective_system_prompt(
            prof,
            speech_of(prof, self.config_mgr.settings),
            for_live_audio=for_live_audio,
            memory_block=self.combine_memory_and_summary(mem_block, prof),
            telemetry_block=tel_block,
            affection_block=self.affection_block_for(prof),
        )
        return prompt, badge

    async def on_memories_added(self, added: list[dict[str, Any]], stats: dict[str, Any]) -> None:
        await self.hub.broadcast_monitors({"type": "memory_updated", "added": added, "stats": stats})

    async def clear_conversation(self, profile_id: str) -> None:
        await self.empty_conversation(profile_id)
        await self.tell_cleared(profile_id)

    async def empty_conversation(self, profile_id: str) -> None:
        await self.hub.clear_history(profile_id)
        self.memory_extractor.on_cleared(profile_id)

    async def tell_cleared(self, profile_id: str) -> None:
        await self.hub.broadcast_monitors({"type": "history_cleared", "profile_id": profile_id})
        await self.on_extract_run_saved()
        if profile_id == self.profile_mgr.active_id:
            await self.hub.set_emotion("neutral")

    async def on_extract_run_saved(self) -> None:
        await self.hub.broadcast_monitors({"type": "memory_updated", "stats": self.memory_stats()})

    def context_turns_for(self, prof) -> int:
        if prof is None:
            return 12
        try:
            mp = self.model_mgr.resolve_for_character(prof)
            return max(4, min(30, int(getattr(mp, "llm_context_turns", 12))))
        except Exception:
            return 12

    def enrich_profile_dict(self, prof) -> dict[str, Any] | None:
        if not prof.id:
            return None  # there is no character
        d = self.profile_mgr.profile_public_dict(prof)
        mp = self.model_mgr.resolve_for_character(prof)
        d["model_profile_id"] = mp.id
        d["model_profile_name"] = mp.name
        d["model_profile_badge"] = mp.badge
        d["model_profile_provider"] = mp.llm_provider
        d["model_profile_voice_pipeline"] = mp.voice_pipeline
        vp = self.voice_mgr.resolve_for_character(prof)
        if vp is not None:
            vp_pub = self.voice_mgr.public_dict(vp, profile_mgr=self.profile_mgr)
            d["voice_profile_id"] = vp.id
            d["voice_profile_name"] = vp.name
            d["voice_profile"] = vp_pub
            d["tts_mode"] = vp.tts_mode
            d["tts_instruct"] = vp.tts_instruct
            d["tts_instruct_ja"] = vp.tts_instruct_ja
            d["ref_audio_file"] = vp.ref_audio_file
            d["ref_text"] = vp.ref_text
            d["ref_audio_file_ja"] = vp.ref_audio_file_ja
            d["ref_text_ja"] = vp.ref_text_ja
            d["openai_voice"] = vp.openai_voice
            d["has_ref_audio"] = vp_pub["has_ref_audio"]
            d["ref_audio_size"] = vp_pub["ref_audio_size"]
            d["has_ref_audio_ja"] = vp_pub["has_ref_audio_ja"]
            d["ref_audio_size_ja"] = vp_pub["ref_audio_size_ja"]
        else:
            d["voice_profile_id"] = prof.voice_profile_id or ""
            d["voice_profile_name"] = ""
            d["voice_profile"] = None
            d["openai_voice"] = ""
        d["affection"] = self.affection_store.get_state(prof.id) if has_affection(prof) else None
        d["mcp_summary"] = self.mcp_mgr.summary_for_profile(
            prof.id,
            profile_mcp_enabled=bool(getattr(prof, "mcp_enabled", True)),
        )
        return d

    def watch_affection_compact(self, profile_id: str) -> dict[str, Any] | None:
        if not self.uses_affection(self.profile_mgr.get(profile_id)):
            return None
        st = self.affection_store.get_state(profile_id)
        return {
            "level": st["level"],
            "score": st["score"],
            "title": st["title"],
        }

    async def emit_affection_event(
        self,
        profile_id: str,
        ev: dict[str, Any],
        *,
        force_broadcast: bool = False,
    ) -> None:
        delta = int(ev.get("delta") or 0)
        if (delta == 0 and not force_broadcast) or not has_affection(self.profile_mgr.get(profile_id)):
            return
        payload = {
            "type": "affection_updated",
            "profile_id": profile_id,
            "affection": ev["state"],
            "delta": delta,
            "leveled_up": bool(ev.get("leveled_up")),
            "reason": ev.get("reason") or "",
        }

        async def tell() -> None:
            await self.hub.broadcast_monitors(payload)
            await self.hub.broadcast_watches(payload)

        await asyncio.shield(tell())  # as with a message: it is written down already

    def list_profiles_public(self) -> dict[str, Any]:
        base = self.profile_mgr.list_public()
        base["profiles"] = [
            self.enrich_profile_dict(self.profile_mgr.get(p["id"]))
            for p in base["profiles"]
            if self.profile_mgr.get(p["id"])
        ]
        base["model_profiles"] = self.model_mgr.list_public(self.config_mgr.settings)
        base["voice_profiles"] = self.voice_mgr.list_public(self.profile_mgr)
        return base

    def active_engine_mode(self) -> str:
        return self.profile_mgr.active_profile.engine

    def active_engine(self):
        mode = self.active_engine_mode()
        if mode == "gemini_live":
            return self.gemini_engine
        if mode == "hybrid":
            return self.hybrid_engine
        if mode == "openai_compat":
            return self.openai_compat_engine
        if mode == "anthropic":
            return self.anthropic_engine
        if mode == "muse_bridge":
            return self.muse_engine
        return self.omlx_engine

    # ---------------- one answer at a time, whichever connection asked ----------------

    def offer_tools_again(self, model_id: str | None = None) -> None:
        """This model was saved or tested, and that can be because its service was just set up for tools. Without one: what
        all of them share was changed."""
        for engine in (self.omlx_engine, self.openai_compat_engine, self.anthropic_engine):
            engine._refused_tools.forget(model_id)

    def occupied(self, *, besides: VoiceWebSocketSession | None = None) -> bool:
        """Whether somebody is being answered, or is speaking into a microphone."""
        return any(s.turn_running() or s.recording for s in self.sessions if s is not besides)

    async def stop_turns(self, *, besides: VoiceWebSocketSession | None = None, profile_id: str | None = None, for_good: bool = False) -> bool:
        """Ends the answers that are still being made, for one character or for all; returns whether there were any.
        `for_good` also ends what is being recorded. Whoever changes the character or clears a conversation holds
        `turn_lock` meanwhile, or the next question slips in between."""
        ended = False
        for s in list(self.sessions):
            if s is not besides and (profile_id is None or s.busy_with(profile_id)):
                ended = await s.end_turn(for_good=for_good) or ended
        return ended

    async def stop_voices(self, *, asking: VoiceWebSocketSession | None = None) -> None:
        """For the next question: speech is sent faster than it is spoken, so the last answer can be finished here and
        still be heard at the watch or at the computer. `asking` hears what goes on anyway."""
        for s in list(self.sessions):
            if not isinstance(s, ApiTurn) and self.is_playing(s.ws):
                await s.callbacks.on_clear_audio()
                if s is not asking:
                    await s.tell_the_watch_it_is_over()

    # ---------------- what belongs to one character ----------------

    def belongings(self, profile_id: str) -> dict[str, Any]:
        """What is deleted together with a character: for the question that is asked before. A drawing always stays: it
        can be used by others, and nobody could draw it again."""
        return {
            "messages": len(self.hub.get_history(profile_id)),
            "affection": self.affection_store.score_of(profile_id),  # also while it is switched off: it goes all the same
            "memories": self.memory_store.count_private(profile_id),
        }

    def has_leftovers(self, profile_id: str) -> bool:
        """Whether an earlier character with this id has left something behind. An error when that cannot be found out:
        it would be the same for the next id, and for every one after it."""
        return bool(
            self.hub.left_behind(profile_id)
            or self.affection_store.score_of(profile_id) is not None
            or self.memory_store.count_private(profile_id)
            or self.rig_mgr.has_rig(profile_id)
        )

    def forget_character(self, profile_id: str) -> bool:
        """Deletes a character and everything that is only hers, or nothing at all and an error (C-58). Returns whether the
        lists of who may use a tool changed. Files can be put back, so the two databases are saved only when the files are done."""
        self.profile_mgr.check_removable(profile_id)
        doing, tools = "角色清單", False
        taken: dict[str, Any] | None = None

        def lists() -> None:
            nonlocal doing, tools
            doing = "工具的使用權限"
            tools = self.mcp_mgr.forget_profile(profile_id)
            doing = "角色清單"
            self.profile_mgr.delete(profile_id)
            doing = "對話紀錄"
            files_are_gone()  # an error if they could come back. What follows cannot be taken back.
            doing = "好感度"

        def affection_and_lists() -> None:
            nonlocal doing, taken
            doing = "好感度"
            taken = self.affection_store.forget(profile_id, with_it=lists)
            doing = "記憶"

        try:
            with all_or_nothing(self.mcp_mgr, self.profile_mgr):
                doing = "對話紀錄"
                with self.hub.forgetting(profile_id) as files_are_gone:
                    doing = "記憶"
                    self.memory_store.forget(profile_id, with_it=affection_and_lists)
        except Exception as exc:
            logger.exception("Deleting %s: %s failed", profile_id, doing)
            if taken is not None:  # the other database was saved already (C-60)
                try:
                    self.affection_store.put_back(taken)
                except StoreUnavailableError:
                    logger.exception("What there was between the user and %s could not be put back: %s", profile_id, taken)
            raise CharacterNotForgottenError(tr("無法刪除{what}，角色已保留，請再試一次", what=tr(doing))) from exc
        self.deleted.append(profile_id)
        self.memory_extractor.forget(profile_id)
        self.context_summarizer.forget(profile_id)
        self.pet_voice_last_at.pop(profile_id, None)
        return tools

    async def broadcast_idle(self) -> None:
        """For the consoles, after an answer was ended by something that is not a conversation."""
        prof = self.profile_mgr.active_profile
        await self.hub.broadcast_monitors({"type": "status", "state": "idle", "engine": prof.engine, "profile_id": prof.id})

    async def broadcast_profile_change(self) -> dict[str, Any]:
        prof = self.profile_mgr.active_profile
        switched = self.hub.active_profile_id != prof.id
        self.hub.set_active_profile(prof.id)
        self.config_mgr.settings.watchbot_engine = prof.engine
        pub_profile = self.enrich_profile_dict(prof)
        all_profiles = self.list_profiles_public()
        history = self.hub.history_for_pages(prof.id)

        if switched:
            await self.hub.set_emotion("neutral")

        await self.hub.broadcast_monitors(
            {
                "type": "profile_changed",
                "profile": pub_profile,
                "profiles": all_profiles["profiles"],
                "model_profiles": all_profiles["model_profiles"],
                "voice_profiles": all_profiles["voice_profiles"],
                "active_id": prof.id,
                "history": history,
            }
        )
        await self.hub.broadcast_watches(
            {
                "type": "profile_changed",
                "profile_id": prof.id,
                "name": prof.name or tr(NO_CHARACTER),
                "badge": prof.badge,
                "avatar_id": prof.avatar_id,
                "engine": prof.engine,
                "model_name": self.model_mgr.resolve_for_character(prof).name,
                "language_mode": prof.language_mode,
                "theme_color": prof.theme_color,
                "purr_style": prof.purr_style,
                "affection": self.watch_affection_compact(prof.id),
                "profiles": self.profile_mgr.list_watch_compact(self.model_mgr),
            }
        )
        await self.voice_service.sync_status_for_active_profile()
        return pub_profile

    def make_callbacks(
        self,
        target_ws: WebSocket | None,
        broadcast_audio_to_monitors: bool = False,
        *,
        is_watch: bool = False,
    ) -> EngineCallbacks:
        async def _send_json(payload: dict[str, Any]) -> None:
            pages = self.hub.broadcast_monitors(payload, exclude=target_ws)
            if target_ws is None:
                await pages
            else:  # at the same time: behind a slow watch, a late `clear_audio` would end the next answer at the pages
                await asyncio.gather(send_in_time(target_ws, payload, self.hub), pages)

        async def _play(ws: WebSocket, data: bytes) -> None:
            if await send_in_time(ws, data, self.hub):
                seconds = len(data) / (WATCH_OUTPUT_SAMPLE_RATE * 2)
                self.playback_until[ws] = max(self.playback_until.get(ws, 0.0), time.monotonic()) + seconds

        async def _send_bytes(data: bytes) -> None:
            if target_ws is not None:
                await _play(target_ws, data)
            if broadcast_audio_to_monitors:
                await asyncio.gather(*(_play(mws, data) for mws in list(self.hub._monitors) if mws is not target_ws))

        async def on_status(state: str) -> None:
            prof = self.profile_mgr.active_profile
            await _send_json(
                {
                    "type": "status",
                    "state": state,
                    "engine": prof.engine,
                    "profile_id": prof.id,
                }
            )

        async def on_user_transcript(text: str, final: bool) -> None:
            await _send_json({"type": "user_transcript", "text": text, "final": final})
            if final and text:
                q_badge = self.telemetry_tracker.badge_for_query(
                    text,
                    enabled=self.config_mgr.settings.telemetry_enabled,
                )
                if q_badge:
                    badge_msg = {"type": "telemetry_badge", "text": q_badge, "profile_id": self.profile_mgr.active_id}
                    await self.hub.broadcast_watches(badge_msg)
                    await self.hub.broadcast_monitors(badge_msg)

        async def on_subtitle(text: str, append: bool, final: bool) -> None:
            payload = {"type": "subtitle", "text": text, "append": append, "final": final}
            # On Watch 8, captions are driven strictly by sample-accurate FIFO `audio_cue` markers
            # so full LLM text never flashes on screen before sentence 1 audio begins playing!
            if is_watch:
                await self.hub.broadcast_monitors(payload)
            else:
                await _send_json(payload)

        async def on_watch_fallback_subtitle(text: str) -> None:
            if is_watch and target_ws is not None and text.strip():
                await send_in_time(target_ws, {"type": "subtitle", "text": text.strip(), "append": False, "final": True}, self.hub)

        async def on_emotion(emotion: str) -> None:
            await self.hub.set_emotion(emotion, exclude=target_ws)
            if target_ws is not None:
                await send_in_time(target_ws, {"type": "emotion", "emotion": emotion}, self.hub)

        async def on_audio_start(sample_rate: int) -> None:
            await _send_json({"type": "audio_start", "sample_rate": sample_rate})

        async def on_audio_cue(text: str) -> None:
            if target_ws is not None and text.strip():
                await send_in_time(target_ws, {"type": "audio_cue", "text": text.strip()}, self.hub)

        async def on_audio_chunk(chunk: bytes) -> None:
            await _send_bytes(chunk)

        async def on_audio_end() -> None:
            # speech is sent faster than it is spoken; the console moves the mouth until the watch has finished
            left = self.playback_until.get(target_ws, 0.0) - time.monotonic() if target_ws is not None else 0.0
            await _send_json({"type": "audio_end", "remaining": round(max(0.0, left), 2)})

        async def on_clear_audio() -> None:
            for ws in (target_ws, *self.hub._monitors):  # all the consoles are told
                self.playback_until.pop(ws, None)
            await _send_json({"type": "clear_audio"})

        async def on_error(message: str) -> None:
            await _send_json({"type": "error", "message": message})

        async def on_tts_error(message: str) -> None:
            # E-9: On a watch turn where subtitle was delivered, never overwrite the watch subtitle with an error.
            if is_watch or (target_ws is not None and target_ws in self.hub._watches):
                await self.hub.broadcast_monitors({"type": "error", "message": message})
                return
            await _send_json({"type": "error", "message": message})

        async def on_notice(message: str) -> bool:
            # Not as an error: the answer comes all the same. On the watch it covers her first words, but only once (C-61).
            on_watch = target_ws is not None and (is_watch or target_ws in self.hub._watches)
            told = on_watch and await send_in_time(target_ws, {"type": "subtitle", "text": message, "append": False, "final": True, "system": True}, self.hub)
            await self.hub.broadcast_monitors({"type": "notice", "message": message})
            return told or self.hub.monitor_count > 0

        async def on_usage(info: dict[str, Any]) -> None:
            try:
                mp_id = (info.get("model_profile_id") or "").strip()
                if not mp_id:
                    mp_id = self.model_mgr.resolve_for_character(self.profile_mgr.active_profile).id
                usage_stats = self.billing_svc.record_usage(
                    mp_id,
                    requests=1,
                    input_tokens=int(info.get("input_tokens") or 0),
                    output_tokens=int(info.get("output_tokens") or 0),
                    search_calls=int(info.get("search_calls") or 0),
                    cost_usd=float(info.get("cost_usd") or 0.0),
                    estimated=bool(info.get("estimated", True)),
                )
                await self.hub.broadcast_monitors(
                    {"type": "usage_updated", "model_profile_id": mp_id, "usage": usage_stats}
                )
            except Exception as exc:
                logger.debug("Usage recording skipped: %s", exc)

        return EngineCallbacks(
            on_status=on_status,
            on_user_transcript=on_user_transcript,
            on_subtitle=on_subtitle,
            on_emotion=on_emotion,
            on_audio_start=on_audio_start,
            on_audio_cue=on_audio_cue,
            on_watch_fallback_subtitle=on_watch_fallback_subtitle,
            on_audio_chunk=on_audio_chunk,
            on_audio_end=on_audio_end,
            on_clear_audio=on_clear_audio,
            on_error=on_error,
            on_tts_error=on_tts_error,
            on_notice=on_notice,
            on_usage=on_usage,
        )
