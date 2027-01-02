"""Watch device pairing (RFC 8628-style 6-digit code) and per-watch scoped token store (C-17).

Also remembers the watch that connects with the shared key, and keeps one watch: when a newly paired one connects, the
others go (C-34)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import hmac
import logging
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Callable

from . import WATCH_APP
from . import config as _config_mod
from .lang import tr
from .storage import (
    RateLimitedWarn,
    StoreUnavailableError,
    atomic_write_json,
    backup_corrupt_file,
    read_patiently,
    sanitize_error_message,
)
from .updates import older

logger = logging.getLogger("watchbot.watches")

WATCHES_PATH: Path | None = None

PAIRING_WINDOW_SEC = 300.0   # 5 minutes after clicking "連接手錶"
APPROVED_GRACE_SEC = 120.0   # 2 minutes re-poll grace after approval until watch connects
MAX_PENDING_WATCHES = 5
POLL_INTERVAL_SEC = 3
WATCH_TOKEN_PREFIX = "wbw_"
MAX_REMOVED = 50
UNNAMED = "Wear OS 手錶"

_CODE_CLEAN_RE = re.compile(r"[\s-]+")


class PairingClosedError(RuntimeError):
    """Raised when a watch requests a pairing code while pairing is closed."""


class PairingLimitError(RuntimeError):
    """Raised when too many watches are waiting in the current pairing window."""


def hash_watch_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def normalize_pairing_code(raw: str) -> str:
    cleaned = _CODE_CLEAN_RE.sub("", (raw or "").strip())
    if len(cleaned) == 6 and cleaned.isdigit():
        return cleaned
    return ""


@dataclass
class PairedWatch:
    id: str
    device_id: str
    name: str
    model: str
    token_hash: str  # empty: it was never paired, it connects with the shared key
    app_version: str = ""
    paired_at: float = 0.0
    last_seen_at: float = 0.0
    old_token_hash: str = ""  # paired again: the key from before works until the watch comes with the new one
    takes_over: bool = False  # paired, but it has not connected since: the others stay until it does

    def public_dict(self, *, connected: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "device_id": self.device_id,
            "name": self.name,
            "model": self.model,
            "app_version": self.app_version,
            "app_is_old": older(self.app_version, WATCH_APP),
            "paired_at": self.paired_at,
            "last_seen_at": self.last_seen_at,
            "paired": bool(self.token_hash),
            "connected": bool(connected),
        }


@dataclass
class _PendingRequest:
    code: str
    poll_token: str
    device_id: str
    name: str
    model: str
    created_at: float
    expires_at: float


@dataclass
class _ApprovedDelivery:
    poll_token: str
    watch_id: str
    access_token: str
    remote_url: str
    expires_at: float


class WatchPairingManager:
    """Manages paired watch records (`data/watches.json`) and short-lived in-memory pairing windows."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        on_corrupt: Callable[[dict[str, Any]], None] | None = None,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self._explicit_path = path
        self._on_corrupt = on_corrupt
        self._now = time_fn or time.time
        self._lock = threading.RLock()
        self._watches: dict[str, PairedWatch] = {}
        self._removed: list[str] = []  # devices that were removed. They may still have the shared key, but have to be paired again
        self._corrupt_notices: list[dict[str, Any]] = []
        self._warn = RateLimitedWarn(logger, "watches.json")

        # Short-lived in-memory pairing state (never persisted to disk)
        self._pairing_expires_at: float = 0.0
        self._pending_by_code: dict[str, _PendingRequest] = {}
        self._pending_by_poll: dict[str, _PendingRequest] = {}
        self._deliveries_by_poll: dict[str, _ApprovedDelivery] = {}
        self._state_rev = int(time.time() * 1000)  # goes on rising after a restart

        self._load()

    @property
    def file_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        if WATCHES_PATH is not None:
            return WATCHES_PATH
        return _config_mod.DATA_DIR / "watches.json"

    def get_corrupt_notices(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(n) for n in self._corrupt_notices]

    def _record_corrupt(self, path: Path, exc: Exception) -> None:
        backup = backup_corrupt_file(path, exc, log=logger)
        notice = {
            "store": "watches",
            "label": tr("已配對的手錶清單"),
            "filename": path.name,
            "backup_filename": backup.name if backup is not None else "",
            "backup_path": str(backup) if backup is not None else "",
            "detected_at": self._now(),
            "reason": sanitize_error_message(exc),
        }
        if not any(n.get("backup_path") == notice["backup_path"] for n in self._corrupt_notices):
            self._corrupt_notices.append(notice)
        if self._on_corrupt is not None:
            try:
                self._on_corrupt(dict(notice))
            except Exception:
                pass

    def _load(self) -> None:
        path = self.file_path
        content = read_patiently(path)  # one that cannot be read is not damaged: the next save would write over it
        if content is None:
            return
        try:
            raw = json.loads(content.decode("utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("watches"), list):
                raise ValueError(tr("watches.json 格式錯誤（缺少 watches 清單）"))
            loaded: dict[str, PairedWatch] = {}
            for item in raw["watches"]:
                watch = self._read_item(item)
                if not watch.token_hash:
                    raise ValueError(tr("watches.json 手錶項目缺少 id 或 token_hash"))
                loaded[watch.id] = watch
            for item in raw.get("with_shared_key") or []:
                watch = self._read_item(item)
                watch.token_hash = ""
                loaded[watch.id] = watch
            self._removed = [str(d) for d in raw.get("removed") or []][-MAX_REMOVED:]
            self._watches = loaded
        except Exception as exc:
            self._watches, self._removed = {}, []
            self._record_corrupt(path, exc)

    @staticmethod
    def _read_item(item: Any) -> PairedWatch:
        if not isinstance(item, dict):
            raise ValueError(tr("watches.json 含有無效的手錶項目"))
        wid = str(item.get("id") or "").strip()
        if not wid:
            raise ValueError(tr("watches.json 手錶項目缺少 id 或 token_hash"))
        return PairedWatch(
            id=wid,
            device_id=str(item.get("device_id") or "").strip(),
            name=str(item.get("name") or "").strip() or tr(UNNAMED),
            model=str(item.get("model") or "").strip(),
            app_version=str(item.get("app_version") or "").strip(),
            token_hash=str(item.get("token_hash") or "").strip(),
            old_token_hash=str(item.get("old_token_hash") or "").strip(),
            paired_at=float(item.get("paired_at") or 0.0),
            last_seen_at=float(item.get("last_seen_at") or 0.0),
            takes_over=bool(item.get("takes_over")),
        )

    def _save(self) -> None:
        # Versions before C-34 take a watch without `token_hash` for a broken file, so those have a list of their own
        payload = {
            "version": 1,
            "watches": [asdict(w) for w in self._watches.values() if w.token_hash],
            "with_shared_key": [asdict(w) for w in self._watches.values() if not w.token_hash],
            "removed": self._removed,
        }
        atomic_write_json(self.file_path, payload)

    def _save_notes(self, action: str) -> None:
        """Save what is only good to know, such as "last seen". The watch goes on working if this fails."""
        try:
            self._save()
            self._warn.mark_healthy()
        except OSError as exc:
            self._warn.warn(action, exc)

    def _save_or_undo(self, before: tuple[dict[str, PairedWatch], list[str]]) -> None:
        """Save a change to who may connect. If this fails, nothing has changed and the person is told so."""
        try:
            self._save()
        except OSError as exc:
            self._watches, self._removed = before
            raise StoreUnavailableError(tr("無法儲存手錶清單，變更未套用（{why}）", why=exc.strerror or sanitize_error_message(exc))) from exc

    def _purge_expired_locked(self, now: float) -> None:
        if self._pairing_expires_at > 0.0 and now >= self._pairing_expires_at:
            self._pairing_expires_at = 0.0
            self._pending_by_code.clear()
            self._pending_by_poll.clear()
        else:
            expired_codes = [c for c, req in self._pending_by_code.items() if now >= req.expires_at]
            for c in expired_codes:
                req = self._pending_by_code.pop(c, None)
                if req is not None:
                    self._pending_by_poll.pop(req.poll_token, None)
        expired_deliveries = [pt for pt, d in self._deliveries_by_poll.items() if now >= d.expires_at]
        for pt in expired_deliveries:
            self._deliveries_by_poll.pop(pt, None)

    # ---------------- Token Verification ----------------

    def verify_token(self, token: str) -> dict[str, Any] | None:
        """Verify a watch bearer token against stored SHA-256 hashes (constant-time comparison)."""
        clean = (token or "").strip()
        if not clean:
            return None
        cand_hash = hash_watch_token(clean)
        with self._lock:
            matched: dict[str, Any] | None = None
            for w in self._watches.values():
                for known in (w.token_hash, w.old_token_hash):
                    if known and hmac.compare_digest(known, cand_hash):
                        matched = {**w.public_dict(), "old_key": known != w.token_hash}
            return matched

    def get_watch(self, watch_id: str) -> dict[str, Any] | None:
        with self._lock:
            w = self._watches.get(watch_id)
            return w.public_dict() if w is not None else None

    # ---------------- Pairing Lifecycle ----------------

    def pairing_status(self) -> dict[str, Any]:
        with self._lock:
            now = self._now()
            self._purge_expired_locked(now)
            active = self._pairing_expires_at > now
            rem = max(0, int(round(self._pairing_expires_at - now))) if active else 0
            return {
                "active": active,
                "expires_at": self._pairing_expires_at if active else 0.0,
                "expires_in": rem,
            }

    def start_pairing(self) -> dict[str, Any]:
        with self._lock:
            now = self._now()
            self._purge_expired_locked(now)
            # Restarting invalidates all previously issued waiting codes
            self._pending_by_code.clear()
            self._pending_by_poll.clear()
            self._pairing_expires_at = now + PAIRING_WINDOW_SEC
            return {
                "ok": True,
                "active": True,
                "expires_at": self._pairing_expires_at,
                "expires_in": int(PAIRING_WINDOW_SEC),
            }

    def cancel_pairing(self) -> dict[str, Any]:
        with self._lock:
            self._pairing_expires_at = 0.0
            self._pending_by_code.clear()
            self._pending_by_poll.clear()
            return {"ok": True, "active": False, "expires_at": 0.0, "expires_in": 0}

    def request_code(self, device_id: str, name: str = "", model: str = "") -> dict[str, Any]:
        clean_dev = (device_id or "").strip()[:128]
        if not clean_dev:
            raise ValueError(tr("缺少手錶識別碼 device_id"))
        clean_model = (model or "").strip()[:64]
        clean_name = (name or "").strip()[:64] or clean_model or tr(UNNAMED)

        with self._lock:
            now = self._now()
            self._purge_expired_locked(now)
            if self._pairing_expires_at <= now:
                raise PairingClosedError(tr("尚未開始配對，請先在控制台點選「連接手錶」"))

            # Same watch requesting again invalidates its prior waiting code first
            for existing in list(self._pending_by_code.values()):
                if existing.device_id == clean_dev:
                    self._pending_by_code.pop(existing.code, None)
                    self._pending_by_poll.pop(existing.poll_token, None)

            if len(self._pending_by_code) >= MAX_PENDING_WATCHES:
                raise PairingLimitError(tr("目前等待配對的手錶過多，請稍後再試"))

            code = ""
            for _ in range(32):
                cand = f"{secrets.randbelow(1_000_000):06d}"
                if cand not in self._pending_by_code:
                    code = cand
                    break
            if not code:
                raise PairingLimitError(tr("無法產生配對碼，請再試一次"))

            poll_token = secrets.token_urlsafe(32)
            req = _PendingRequest(
                code=code,
                poll_token=poll_token,
                device_id=clean_dev,
                name=clean_name,
                model=clean_model,
                created_at=now,
                expires_at=self._pairing_expires_at,
            )
            self._pending_by_code[code] = req
            self._pending_by_poll[poll_token] = req
            expires_in = max(1, int(round(req.expires_at - now)))
            return {
                "code": code,
                "poll_token": poll_token,
                "expires_in": expires_in,
                "interval": POLL_INTERVAL_SEC,
            }

    def lookup_code(self, code: str) -> dict[str, Any] | None:
        norm = normalize_pairing_code(code)
        if not norm:
            return None
        with self._lock:
            now = self._now()
            self._purge_expired_locked(now)
            req = self._pending_by_code.get(norm)
            if req is None:
                return None
            return {"name": req.name, "model": req.model, "device_id": req.device_id, "replaces": any(w.device_id != req.device_id for w in self._watches.values())}

    def approve_code(self, code: str, *, remote_url: str = "") -> dict[str, Any] | None:
        norm = normalize_pairing_code(code)
        if not norm:
            return None
        with self._lock:
            now = self._now()
            self._purge_expired_locked(now)
            req = self._pending_by_code.get(norm)
            if req is None:
                return None

            raw_token = f"{WATCH_TOKEN_PREFIX}{secrets.token_urlsafe(24)}"
            tok_hash = hash_watch_token(raw_token)

            existing = next((w for w in self._watches.values() if w.device_id == req.device_id), None)
            if existing is not None:
                watch = PairedWatch(
                    id=existing.id,
                    device_id=req.device_id,
                    name=req.name,
                    model=req.model,
                    app_version=existing.app_version,
                    token_hash=tok_hash,
                    old_token_hash=existing.old_token_hash or existing.token_hash,
                    paired_at=now,
                    last_seen_at=existing.last_seen_at,
                    takes_over=True,
                )
            else:
                watch = PairedWatch(
                    id=f"w_{secrets.token_hex(6)}",
                    device_id=req.device_id,
                    name=req.name,
                    model=req.model,
                    app_version="",
                    token_hash=tok_hash,
                    paired_at=now,
                    last_seen_at=0.0,
                    takes_over=True,
                )

            before = self._watches, self._removed
            # Only the last one that was paired takes the place of the others
            self._watches = {k: replace(w, takes_over=False) for k, w in self._watches.items()} | {watch.id: watch}
            self._removed = [d for d in self._removed if d != watch.device_id]
            self._save_or_undo(before)

            # Drop any previous undelivered token for this watch, then record 2-min delivery grace
            self._drop_deliveries(watch.id)
            self._deliveries_by_poll[req.poll_token] = _ApprovedDelivery(
                poll_token=req.poll_token,
                watch_id=watch.id,
                access_token=raw_token,
                remote_url=(remote_url or "").strip(),
                expires_at=now + APPROVED_GRACE_SEC,
            )

            # Pairing closes as soon as one watch is approved
            self._pairing_expires_at = 0.0
            self._pending_by_code.clear()
            self._pending_by_poll.clear()

            logger.info("Watch paired: id=%s name=%s model=%s", watch.id, watch.name, watch.model)
            return watch.public_dict(connected=False)

    def poll(self, poll_token: str, *, current_remote_url: str = "") -> dict[str, Any]:
        tok = (poll_token or "").strip()
        if not tok:
            return {"status": "expired"}
        with self._lock:
            now = self._now()
            self._purge_expired_locked(now)
            delivery = self._deliveries_by_poll.get(tok)
            if delivery is not None:
                return {
                    "status": "approved",
                    "access_token": delivery.access_token,
                    "remote_url": (current_remote_url or delivery.remote_url or "").strip(),
                }
            req = self._pending_by_poll.get(tok)
            if req is not None:
                return {
                    "status": "waiting",
                    "expires_in": max(0, int(round(req.expires_at - now))),
                }
            return {"status": "expired"}

    # ---------------- Runtime Lifecycle ----------------

    def on_watch_connected(self, watch_id: str, *, old_key: bool = False) -> None:
        """Consume pending poll delivery (so the token is no longer handed out) and persist last_seen_at.

        With the key from before it was paired again, the new one is still waiting to be fetched."""
        with self._lock:
            w = self._watches.get(watch_id)
            if w is not None and old_key:
                w.last_seen_at = self._now()
                self._save_notes("connect")
                return
            self._drop_deliveries(watch_id)
            if w is None:
                return
            w.last_seen_at, w.old_token_hash = self._now(), ""
            if w.takes_over:  # only now is it certain that the new watch works, so the one from before was kept until here
                w.takes_over = False
                for other in [o for o in self._watches.values() if o.id != watch_id]:
                    self._forget(other)
                    logger.info("Watch replaced: id=%s name=%s", other.id, other.name)
            self._save_notes("connect")

    def on_key_connected(self, device_id: str) -> str | None:
        """A watch with the shared key: remember it like a paired one, so that it is not gone as soon as it is closed.

        Apps from before C-17 do not say which watch they are and stay unknown."""
        if not device_id:
            return None
        with self._lock:
            w = next((w for w in self._watches.values() if w.device_id == device_id), None)
            if w is None:
                w = PairedWatch(id=f"w_{secrets.token_hex(6)}", device_id=device_id, name=tr(UNNAMED), model="", token_hash="")
                self._watches = {k: o for k, o in self._watches.items() if o.token_hash} | {w.id: w}
            w.last_seen_at = self._now()
            self._save_notes("connect")
            return w.id

    def was_removed(self, device_id: str) -> bool:
        """For watches with the shared key, which would simply come back. It keeps nobody out who has that key: the
        watch itself says who it is."""
        with self._lock:
            return bool(device_id) and device_id in self._removed

    def _forget(self, watch: PairedWatch) -> None:
        self._watches = {k: w for k, w in self._watches.items() if k != watch.id}
        if watch.device_id:
            self._removed = [*(d for d in self._removed if d != watch.device_id), watch.device_id][-MAX_REMOVED:]
        self._drop_deliveries(watch.id)

    def on_watch_disconnected(self, watch_id: str) -> None:
        with self._lock:
            w = self._watches.get(watch_id)
            if w is None:
                return
            w.last_seen_at = self._now()
            self._save_notes("disconnect")

    def _drop_deliveries(self, watch_id: str) -> None:
        """From now on nobody can fetch this watch's key any more."""
        for pt, d in list(self._deliveries_by_poll.items()):
            if d.watch_id == watch_id:
                self._deliveries_by_poll.pop(pt, None)

    def update_watch_metadata(
        self,
        watch_id: str,
        *,
        name: str = "",
        model: str = "",
        app_version: str = "",
    ) -> bool:
        with self._lock:
            w = self._watches.get(watch_id)
            if w is None:
                return False
            changed = False
            clean_name = (name or "").strip()[:64]
            clean_model = (model or "").strip()[:64]
            clean_ver = (app_version or "").strip()[:32]
            if clean_name and clean_name != w.name:
                w.name = clean_name
                changed = True
            if clean_model and clean_model != w.model:
                w.model = clean_model
                changed = True
            if clean_ver and clean_ver != w.app_version:
                w.app_version = clean_ver
                changed = True
            if changed:
                self._save_notes("hello")
            return changed

    def remove_watch(self, watch_id: str) -> bool:
        with self._lock:
            watch = self._watches.get(watch_id)
            if watch is None:
                return False
            before, deliveries = (self._watches, self._removed), dict(self._deliveries_by_poll)
            self._forget(watch)
            try:
                self._save_or_undo(before)
            except StoreUnavailableError:
                self._deliveries_by_poll = deliveries
                raise
            logger.info("Watch removed: id=%s name=%s", watch.id, watch.name)
            return True

    def public_list(self, *, connected_watch_ids: set[str] | None = None) -> list[dict[str, Any]]:
        conn_ids = connected_watch_ids or set()
        with self._lock:
            items = [w.public_dict(connected=(w.id in conn_ids)) for w in self._watches.values()]
            items.sort(key=lambda x: (not x["connected"], -(x["last_seen_at"] or x["paired_at"])))
            return items

    def public_state(self, *, connected_watch_ids: set[str] | None = None) -> dict[str, Any]:
        """For the consoles. It goes out in messages and in answers, which can overtake each other: `rev` tells the newest."""
        with self._lock:
            self._state_rev += 1
            rev = self._state_rev
        return {
            "rev": rev,
            "watches": self.public_list(connected_watch_ids=connected_watch_ids),
            "pairing": self.pairing_status(),
        }
