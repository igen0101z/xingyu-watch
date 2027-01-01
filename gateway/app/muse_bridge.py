"""Persistent Meta Muse Bridge client (Noise XX over WSS, pure chat-only boundary).

Connects WatchBot directly to the user's existing Meta Muse cloud persona using
the vendored pure-Python subset of ``facebookincubator/muse-gadget-sdk``.

Security boundary:
- Registers ``commands={}`` and ``guide=None`` so Muse NEVER receives shell
  execution (``system.run``) or filesystem access (``file.read`` / ``file.write``).
- Persists ``pairing.json``, ``identity.json``, and ``sdk_token`` atomically under
  ``MUSE_DIR`` with POSIX ``0600`` permissions; raw tokens are never returned by
  status endpoints.
- Rotates the 4-hour device ``access_token`` every 3 hours and persists the new
  pair atomically before reconnects.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .config import DATA_DIR
from .lang import tr
from .model_profiles import LLMHTTPError, broken_off
from .muse_sdk import link_client, muse_api, server_hosts
from .muse_sdk.link_client import DeviceDescription, HttpStreamError, LinkSession, Outcome, acknowledgement
from .muse_sdk.muse_turn import AgentStatus, MuseTurn, Reply
from .storage import NotSavedError, atomic_write_bytes, atomic_write_json, is_there, load_json_safe, sanitize_error_message, what_failed

logger = logging.getLogger("watchbot.muse_bridge")

MUSE_DIR = DATA_DIR / "muse"
TOKEN_REFRESH_AGE_S = 3 * 3600  # Rotate device token every 3h (expires at ~4h)
TOKEN_CHECK_INTERVAL_S = 15 * 60
CONNECT_WAIT_S = 15.0
DEFAULT_TURN_TIMEOUT_S = 90.0
WATCHBOT_MODEL_ID = "watchbot-wearable-bridge"
WATCHBOT_MODEL_NAME = "WatchBot Wearable Bridge"
WATCHBOT_BRIDGE_VERSION = "2.6.0"
_WATCHBOT_MUSE_SESSION_NS = uuid.UUID("7fdd3d1c-38ea-46cf-8b46-314ecf5f240c")


def normalize_muse_session_id(raw: str | None) -> str | None:
    """Normalize a Muse side-chat session_id to the UUID format required by Muse VM.

    - Empty / whitespace -> ``None`` (routes to the Muse main chat synced with the app).
    - Valid UUID string -> canonical lowercase UUID string preserved verbatim.
    - Human-friendly slug (e.g. ``"watchbot-wearable"``) -> deterministic UUIDv5 so
      the same friendly label always targets the exact same Muse side chat.
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        return str(uuid.UUID(cleaned))
    except ValueError:
        return str(uuid.uuid5(_WATCHBOT_MUSE_SESSION_NS, f"watchbot-muse-chat:{cleaned}"))


def _not_taken(status: Any, detail: str = "") -> RuntimeError:
    """Muse did not take a message. What is too much, or wrong on its side, is said like with any other model (C-61)."""
    if isinstance(status, int) and status >= 429:
        return LLMHTTPError(status, detail)
    suffix = f" ({sanitize_error_message(detail)})" if detail else ""
    return RuntimeError(tr("Muse 拒絕對話請求：HTTP {what}{suffix}", what=status, suffix=suffix))


def _chmod_600(path: Path) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _chmod_700(path: Path) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _chmod_700(path.parent)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        _chmod_600(tmp_path)
        os.replace(tmp_path, path)
        _chmod_600(path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _mask_token(token: str) -> str:
    raw = (token or "").strip()
    if not raw:
        return ""
    if len(raw) <= 10:
        return "***"
    return f"{raw[:6]}…{raw[-4:]}"


def _deny_all_commands(command: str, params: dict, timeout_ms: int | None) -> dict:
    """Hard security boundary: WatchBot bridge never executes remote commands."""
    logger.warning("Refused inbound Muse command '%s': WatchBot bridge is chat-only.", command)
    return {"ok": False, "error": "disabled: WatchBot bridge is chat-only"}


def select_vm(vms: list[dict[str, Any]], preferred_vm_id: str = "") -> dict[str, Any] | None:
    if not vms:
        return None
    pref = (preferred_vm_id or "").strip()
    if pref:
        for vm in vms:
            if muse_api.vm_session_id(vm) == pref or vm.get("vm_id") == pref:
                return vm
    for vm in vms:
        if vm.get("is_default"):
            return vm
    return vms[0]


class MuseBridgeClient:
    """Manages Meta Muse credentials, persistent Noise LinkSession, and streaming chat turns."""

    def __init__(
        self,
        data_dir: Path | None = None,
        *,
        api_module: Any = None,
        session_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._explicit_dir = data_dir
        self._api = api_module or muse_api
        self._session_factory = session_factory or LinkSession

        self._generation = 0
        self._state = "unpaired"
        self._last_error = ""
        self._last_connected_at: float | None = None
        self._vm_name = ""
        self._vm_id = ""
        self._muse_name: str | None = None

        self._session: Any | None = None
        self._session_stop: asyncio.Event | None = None
        self._stop_event: asyncio.Event | None = None
        self._wakeup: asyncio.Event | None = None
        self._supervisor_task: asyncio.Task[None] | None = None
        self._token_lock = asyncio.Lock()

    @property
    def data_dir(self) -> Path:
        return self._explicit_dir if self._explicit_dir is not None else MUSE_DIR

    @property
    def pairing_path(self) -> Path:
        return self.data_dir / "pairing.json"

    @property
    def identity_path(self) -> Path:
        return self.data_dir / "identity.json"

    @property
    def sdk_token_path(self) -> Path:
        return self.data_dir / "sdk_token"

    @property
    def _files(self) -> tuple[Path, Path, Path]:
        return self.pairing_path, self.identity_path, self.sdk_token_path

    # ---- Credential Storage -------------------------------------------------

    def _load(self, path: Path) -> Any:
        try:
            return load_json_safe(path, log=logger, wait=())[0]
        except OSError as exc:  # it is asked for again and again, and written only when somebody pairs it anew
            logger.warning("%s cannot be read: %s", path.name, exc)
            return None

    def load_pairing(self) -> dict[str, Any] | None:
        data = self._load(self.pairing_path)
        if not isinstance(data, dict):
            return None
        if not data.get("access_token") or not data.get("refresh_token"):
            return None
        return data

    def load_identity(self) -> dict[str, Any] | None:
        data = self._load(self.identity_path)
        return data if isinstance(data, dict) else None

    def load_sdk_token(self) -> str:
        try:
            if self.sdk_token_path.exists():
                return self.sdk_token_path.read_text(encoding="utf-8").strip()
        except OSError:
            pass
        return ""

    def is_paired(self) -> bool:
        return self.load_pairing() is not None

    def _save_pairing(self, pairing: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        _chmod_700(self.data_dir)
        atomic_write_json(self.pairing_path, pairing)
        _chmod_600(self.pairing_path)

    def _save_identity(self, identity: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        _chmod_700(self.data_dir)
        atomic_write_json(self.identity_path, identity)
        _chmod_600(self.identity_path)

    def _save_sdk_token(self, token: str) -> None:
        cleaned = (token or "").strip()
        if cleaned:
            _atomic_write_text(self.sdk_token_path, cleaned + "\n")

    def import_bundle(
        self,
        *,
        bundle: dict[str, Any] | None = None,
        pairing: dict[str, Any] | None = None,
        identity: dict[str, Any] | None = None,
        sdk_token: str | None = None,
    ) -> dict[str, Any]:
        """Validate and atomically persist a Muse pairing bundle, then trigger reconnect."""
        raw_pairing = pairing
        raw_identity = identity
        raw_sdk_token = sdk_token

        if isinstance(bundle, dict):
            if raw_pairing is None and isinstance(bundle.get("pairing"), dict):
                raw_pairing = bundle["pairing"]
            if raw_identity is None and isinstance(bundle.get("identity"), dict):
                raw_identity = bundle["identity"]
            if raw_sdk_token is None and isinstance(bundle.get("sdk_token"), str):
                raw_sdk_token = bundle["sdk_token"]
            # Allow flat pairing.json pasted directly when access_token + refresh_token are at top level
            if raw_pairing is None and bundle.get("access_token") and bundle.get("refresh_token"):
                raw_pairing = bundle

        # Allow updating sdk_token alone if already paired
        if raw_pairing is None and raw_sdk_token is not None and self.is_paired():
            cleaned_tok = raw_sdk_token.strip()
            if not cleaned_tok:
                raise ValueError(tr("缺少 sdk_token"))
            self._save_sdk_token(cleaned_tok)
            if self._state == "auth_error":  # worth another try
                self._state, self._last_error = "connecting", ""
            self._trigger_reconnect()
            return self.status_dict()

        if not isinstance(raw_pairing, dict):
            raise ValueError(tr("缺少 pairing 憑證內容（需包含 access_token 與 refresh_token）"))

        access_token = str(raw_pairing.get("access_token") or "").strip()
        refresh_token = str(raw_pairing.get("refresh_token") or "").strip()
        if not access_token or not refresh_token:
            raise ValueError(tr("pairing.json 必須同時包含 access_token 與 refresh_token"))

        api_url_v2 = str(raw_pairing.get("api_url_v2") or "").strip()
        noise_host = str(raw_pairing.get("noise_host") or "").strip()
        if api_url_v2 and not server_hosts.api_allowed(api_url_v2):
            raise ValueError(tr("不允許的 Muse API 伺服器位址：{api_url_v2}", api_url_v2=api_url_v2))
        if noise_host and not server_hosts.noise_allowed(noise_host):
            raise ValueError(tr("不允許的 Muse Noise 主機位址：{noise_host}", noise_host=noise_host))

        id_dict = dict(raw_identity) if isinstance(raw_identity, dict) else {}
        mac_str = str(id_dict.get("mac") or "").strip().lower()
        derived_device_id = f"hatch-link:{mac_str}" if mac_str else ""
        derived_node_id = (
            f"gadget-{mac_str.replace(':', '')[-6:]}" if len(mac_str.replace(":", "")) >= 6 else ""
        )
        node_id = (
            str(raw_pairing.get("node_id") or "").strip()
            or str(id_dict.get("setup_node_id") or "").strip()
            or derived_node_id
            or str(id_dict.get("device_id") or "").strip()
            or f"gadget-{uuid.uuid4().hex[:6]}"
        )
        device_id = (
            str(id_dict.get("device_id") or "").strip()
            or derived_device_id
            or str(raw_pairing.get("device_id") or "").strip()
            or node_id
        )

        saved_at = raw_pairing.get("access_token_saved_at")
        try:
            saved_at_f = float(saved_at) if saved_at is not None else time.time()
        except (TypeError, ValueError):
            saved_at_f = time.time()

        clean_pairing = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "username": str(raw_pairing.get("username") or "").strip(),
            "api_url_v2": api_url_v2 or muse_api.API_BASE,
            "noise_host": noise_host or server_hosts.NOISE_HOST,
            "node_id": node_id,
            "preferred_vm_id": str(raw_pairing.get("preferred_vm_id") or "").strip(),
            "access_token_saved_at": saved_at_f,
        }
        clean_identity = {
            "device_id": device_id,
            "mac": mac_str,
            "setup_node_id": str(id_dict.get("setup_node_id") or node_id).strip(),
            "ble_name": str(id_dict.get("ble_name") or "").strip(),
        }

        before = {path: path.read_bytes() if is_there(path) else None for path in self._files}
        try:
            self._save_pairing(clean_pairing)
            self._save_identity(clean_identity)
            if raw_sdk_token is not None and raw_sdk_token.strip():
                self._save_sdk_token(raw_sdk_token.strip())
        except OSError:  # all of it or nothing: the account of one pairing does not go with the device of another
            for path, content in before.items():
                with contextlib.suppress(OSError):
                    if content is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic_write_bytes(path, content)
                        _chmod_600(path)
            raise

        self._last_error = ""
        self._state = "connecting"
        self._trigger_reconnect()
        return self.status_dict()

    def clear_pairing(self) -> dict[str, Any]:
        """Disconnect active session and wipe stored Muse credentials. Raises when one of them is still there."""
        failed: OSError | None = None
        still_paired = False
        for path in self._files:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                failed, still_paired = exc, still_paired or path == self.pairing_path
        if failed is not None and still_paired:
            raise NotSavedError(failed.errno, failed.strerror)
        self._generation += 1
        if self._session_stop is not None:
            self._session_stop.set()
        self._session = None
        self._state = "unpaired"
        self._last_error = ""
        self._vm_name = ""
        self._vm_id = ""
        self._muse_name = None
        if self._wakeup is not None:
            self._wakeup.set()
        if failed is not None:
            raise NotSavedError(failed.errno, failed.strerror)
        return self.status_dict()

    def _trigger_reconnect(self) -> None:
        self._generation += 1
        if self._session_stop is not None:
            self._session_stop.set()
        if self._wakeup is not None:
            self._wakeup.set()

    # ---- Status & Diagnostics ----------------------------------------------

    def build_device_description(self, pairing: dict[str, Any], identity: dict[str, Any] | None) -> DeviceDescription:
        node_id = (
            str(pairing.get("node_id") or "").strip()
            or str((identity or {}).get("setup_node_id") or "").strip()
            or str((identity or {}).get("device_id") or "").strip()
            or "watchbot-bridge"
        )
        return DeviceDescription(
            node_id=node_id,
            display_name=WATCHBOT_MODEL_NAME,
            version=WATCHBOT_BRIDGE_VERSION,
            commands={},  # SECURITY: zero remote shell/file commands
            model_id=WATCHBOT_MODEL_ID,
            model_name=WATCHBOT_MODEL_NAME,
            guide=None,
        )

    def is_connected(self) -> bool:
        sess = self._session
        return bool(sess is not None and sess.registered.is_set() and not getattr(sess, "_closed", False))

    def status_dict(self) -> dict[str, Any]:
        pairing = self.load_pairing()
        identity = self.load_identity() or {}
        sdk_tok = self.load_sdk_token()
        paired = pairing is not None
        sess = self._session
        registered = bool(sess is not None and sess.registered.is_set() and not getattr(sess, "_closed", False))
        muse_name = (getattr(sess, "muse_name", None) if sess is not None else None) or self._muse_name
        if muse_name:
            self._muse_name = muse_name

        token_age_sec: int | None = None
        if paired and isinstance(pairing.get("access_token_saved_at"), (int, float)):
            token_age_sec = max(0, int(time.time() - float(pairing["access_token_saved_at"])))

        state = self._state
        if not paired:
            state = "unpaired"
        elif registered:
            state = "connected"

        return {
            "paired": paired,
            "connected": registered,
            "registered": registered,
            "state": state,
            "muse_name": muse_name,
            "vm_name": self._vm_name,
            "vm_id": self._vm_id,
            "username": str((pairing or {}).get("username") or ""),
            "node_id": str((pairing or {}).get("node_id") or ""),
            "device_id": str(identity.get("device_id") or ""),
            "has_sdk_token": bool(sdk_tok),
            "sdk_token_masked": _mask_token(sdk_tok),
            "token_age_sec": token_age_sec,
            "last_connected_at": self._last_connected_at,
            "last_error": self._last_error,
            "commands_registered": 0,
        }

    # ---- Token Refresh & VM Discovery --------------------------------------

    async def _maybe_refresh_token(self, *, force: bool = False) -> tuple[dict[str, Any] | None, int | None]:
        """Rotate device access_token if stale (>= 3h) or forced (e.g. after 401)."""
        async with self._token_lock:
            pairing = self.load_pairing()
            if pairing is None:
                return None, None
            saved_at = float(pairing.get("access_token_saved_at") or 0.0)
            age = time.time() - saved_at
            if not force and saved_at > 0 and age < TOKEN_REFRESH_AGE_S:
                return pairing, 200

            identity = self.load_identity() or {}
            mac_str = str(identity.get("mac") or "").strip().lower()
            device_id = (
                str(identity.get("device_id") or "").strip()
                or (f"hatch-link:{mac_str}" if mac_str else "")
                or str(pairing.get("node_id") or "").strip()
            )
            refresh_token = str(pairing.get("refresh_token") or "").strip()
            api_root = self._api.api_root(str(pairing.get("api_url_v2") or ""))
            sdk_token = self.load_sdk_token() or None

            tokens, status = await asyncio.to_thread(
                self._api.refresh_device_token,
                refresh_token,
                device_id,
                api_root,
                sdk_token,
            )
            now = self.load_pairing()
            if now is None or now["refresh_token"] != pairing["refresh_token"]:  # undone or replaced meanwhile
                return now, None
            if tokens and tokens.get("access_token") and tokens.get("refresh_token"):
                updated = dict(pairing)
                updated["access_token"] = str(tokens["access_token"]).strip()
                updated["refresh_token"] = str(tokens["refresh_token"]).strip()
                updated["access_token_saved_at"] = time.time()
                self._save_pairing(updated)
                logger.info("Muse device token rotated successfully.")
                return updated, 200
            if status == 401:
                self._state = "auth_error"
                self._last_error = tr("Meta Muse 裝置配對憑證已失效（HTTP 401），請重新執行一次配對並匯入新憑證。")
                return None, 401
            # Non-401 transient failure: if not forced, keep existing token so connection can proceed
            return (pairing if not force else None), status

    async def _fetch_vms(self) -> tuple[list[dict[str, Any]], dict[str, Any] | None, int | None]:
        pairing, refresh_status = await self._maybe_refresh_token(force=False)
        if pairing is None:
            return [], None, refresh_status

        api_root = self._api.api_root(str(pairing.get("api_url_v2") or ""))
        vms, status = await asyncio.to_thread(
            self._api.fetch_vms_with_status,
            str(pairing["access_token"]),
            api_root,
        )
        if status == 401:
            pairing, refresh_status = await self._maybe_refresh_token(force=True)
            if pairing is None:
                return [], None, refresh_status
            vms, status = await asyncio.to_thread(
                self._api.fetch_vms_with_status,
                str(pairing["access_token"]),
                api_root,
            )
        return vms, pairing, status

    async def test_connection(self) -> dict[str, Any]:
        """Verify live Meta Muse cloud connectivity and leased VM availability."""
        if not self.is_paired():
            return {"ok": False, "error": tr("尚未匯入 Meta Muse 配對憑證，請先完成一次性配對並匯入。")}
        try:
            vms, pairing, status = await self._fetch_vms()
        except Exception as exc:
            err = sanitize_error_message(exc, strip_urls=True)
            return {"ok": False, "error": tr("連線測試失敗：{why}", why=err), "status": self.status_dict()}

        if status == 401:
            return {
                "ok": False,
                "error": self._last_error or tr("裝置憑證已過期或遭撤銷（HTTP 401），請重新配對。"),
                "status": self.status_dict(),
            }
        if status is None or not (200 <= status < 300):
            return {
                "ok": False,
                "error": tr("無法連線至 Meta Muse API（HTTP {why}）", why=status or 'network error'),
                "status": self.status_dict(),
            }
        if not vms:
            return {
                "ok": False,
                "error": tr("帳號連線正常，但沒有可用的 Muse VM，請先開啟 Muse App。"),
                "vms_count": 0,
                "status": self.status_dict(),
            }
        chosen = select_vm(vms, str(pairing.get("preferred_vm_id") or ""))
        vm_name = str((chosen or {}).get("vm_name") or "")
        vm_id = muse_api.vm_session_id(chosen) if chosen else ""
        # Kick supervisor if it isn't connected yet
        if not self.is_connected() and self._wakeup is not None:
            self._wakeup.set()
        return {
            "ok": True,
            "vms_count": len(vms),
            "vm_name": vm_name,
            "vm_id": vm_id,
            "connected": self.is_connected(),
            "muse_name": self.status_dict().get("muse_name"),
            "status": self.status_dict(),
        }

    # ---- Background Supervisor ---------------------------------------------

    async def start(self) -> None:
        if self._supervisor_task is not None and not self._supervisor_task.done():
            return
        self._stop_event = asyncio.Event()
        self._wakeup = asyncio.Event()
        self._supervisor_task = asyncio.create_task(self._supervisor_loop(), name="muse-bridge-supervisor")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._session_stop is not None:
            self._session_stop.set()
        if self._wakeup is not None:
            self._wakeup.set()
        task = self._supervisor_task
        self._supervisor_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._session = None

    async def _wait_backoff(self, seconds: float) -> None:
        if self._stop_event is None or self._wakeup is None:
            await asyncio.sleep(seconds)
            return
        self._wakeup.clear()
        stop_wait = asyncio.create_task(self._stop_event.wait())
        wake_wait = asyncio.create_task(self._wakeup.wait())
        try:
            await asyncio.wait({stop_wait, wake_wait}, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop_wait.cancel()
            wake_wait.cancel()

    async def _token_keepalive_loop(self, session_stop: asyncio.Event) -> None:
        while not session_stop.is_set():
            try:
                await asyncio.wait_for(session_stop.wait(), timeout=TOKEN_CHECK_INTERVAL_S)
                return
            except asyncio.TimeoutError:
                pass
            try:
                _, status = await self._maybe_refresh_token(force=False)
                if status == 401:
                    session_stop.set()
                    return
            except Exception as exc:
                logger.warning("Periodic Muse token refresh check failed: %s", what_failed(exc))

    async def _supervisor_loop(self) -> None:
        assert self._stop_event is not None and self._wakeup is not None
        backoff = 2.0
        while not self._stop_event.is_set():
            if not self.is_paired():
                self._state = "unpaired"
                await self._wait_backoff(30.0)
                continue

            if self._state == "auth_error":
                # Wait for user to import fresh credentials rather than hammering 401
                await self._wait_backoff(300.0)
                continue

            self._state = "connecting" if self._last_connected_at is None else "reconnecting"
            gen = self._generation
            try:
                vms, pairing, status = await self._fetch_vms()
                if self._stop_event.is_set():
                    break
                if gen != self._generation:
                    continue
                if status == 401:
                    self._state = "auth_error"
                    self._last_error = self._last_error or tr("裝置憑證已失效（HTTP 401），請重新配對。")
                    continue
                if not vms:
                    self._state = "reconnecting"
                    self._last_error = (
                        tr("無法連線至 Meta Muse API（HTTP {why}）", why=status or "network error")
                        if status is None or not (200 <= status < 300)
                        else tr("目前沒有可用的 Muse VM，等待重試…")
                    )
                    await self._wait_backoff(backoff)
                    backoff = min(backoff * 2.0, 60.0)
                    continue

                vm = select_vm(vms, str(pairing.get("preferred_vm_id") or ""))
                if vm is None:
                    await self._wait_backoff(backoff)
                    backoff = min(backoff * 2.0, 60.0)
                    continue

                vm_id = muse_api.vm_session_id(vm)
                if not vm_id:
                    self._last_error = tr("Muse VM 回傳缺少 vm_id")
                    await self._wait_backoff(backoff)
                    backoff = min(backoff * 2.0, 60.0)
                    continue

                self._vm_name = str(vm.get("vm_name") or "")
                self._vm_id = vm_id
                identity = self.load_identity()
                device = self.build_device_description(pairing, identity)
                noise_host = server_hosts.noise_host(pairing.get("noise_host"))

                session_stop = asyncio.Event()
                self._session_stop = session_stop
                session = self._session_factory(
                    noise_host=noise_host,
                    vm_id=vm_id,
                    vm_auth_token=str(vm["vm_auth_token"]),
                    device=device,
                    run_command=_deny_all_commands,
                    owner_guard=lambda expected=gen: self._generation == expected,
                )
                self._session = session

                async def _watch_registered(sess: Any) -> None:
                    await sess.registered.wait()
                    if self._session is sess:
                        self._state = "connected"
                        self._last_error = ""
                        self._last_connected_at = time.time()
                        if getattr(sess, "muse_name", None):
                            self._muse_name = sess.muse_name
                        logger.info(
                            "Muse Bridge connected & registered (vm=%s, muse=%s, commands=0)",
                            self._vm_name or self._vm_id,
                            self._muse_name or "unknown",
                        )

                reg_watcher = asyncio.create_task(_watch_registered(session))
                keepalive = asyncio.create_task(self._token_keepalive_loop(session_stop))
                try:
                    outcome = await session.run(session_stop)
                finally:
                    session_stop.set()
                    reg_watcher.cancel()
                    keepalive.cancel()
                    if self._session is session:
                        self._session = None
                    if self._session_stop is session_stop:
                        self._session_stop = None

                if self._stop_event.is_set():
                    break
                if gen != self._generation:
                    backoff = 2.0
                    continue

                if outcome == Outcome.UNPAIRED:
                    self._state = "auth_error"
                    self._last_error = tr("Muse 端已解除此裝置配對，請重新配對並匯入新憑證。")
                    continue
                if outcome == Outcome.AUTH_REJECTED:
                    self._last_error = tr("VM 認證已過期，正在重新取得憑證…")
                    backoff = 2.0
                    await self._wait_backoff(1.0)
                    continue
                if outcome == Outcome.FORBIDDEN:
                    self._last_error = tr("Muse VM 暫時拒絕連線（HTTP 403），稍後自動重試…")
                elif outcome == Outcome.CLOSED:
                    self._last_error = tr("Muse 連線已中斷，正在自動重連…")
                    backoff = 2.0 if self._last_connected_at else min(backoff * 2.0, 60.0)
                await self._wait_backoff(backoff)
                backoff = min(backoff * 2.0, 60.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._state = "error"
                self._last_error = sanitize_error_message(exc, strip_urls=True)
                logger.warning("Muse Bridge supervisor error: %s", self._last_error)
                await self._wait_backoff(backoff)
                backoff = min(backoff * 2.0, 60.0)

    # ---- Chat Streaming API ------------------------------------------------

    async def ensure_connected(self, timeout: float = CONNECT_WAIT_S) -> Any:
        if not self.is_paired():
            raise RuntimeError(tr("尚未配對 Meta Muse，請前往「設定 → 對話模型」匯入配對憑證。"))
        if self._state == "auth_error":
            raise RuntimeError(self._last_error or tr("Meta Muse 憑證已失效，請重新配對並匯入。"))
        if self._supervisor_task is None or self._supervisor_task.done():
            await self.start()
        if self._wakeup is not None and not self.is_connected():
            self._wakeup.set()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            sess = self._session
            if sess is not None and sess.registered.is_set() and not getattr(sess, "_closed", False):
                return sess
            if self._state == "auth_error":
                raise RuntimeError(self._last_error or tr("Meta Muse 憑證已失效，請重新配對並匯入。"))
            await asyncio.sleep(0.15)
        detail = f"（{self._last_error}）" if self._last_error else ""
        raise RuntimeError(tr("等待 Meta Muse 連線逾時{detail}", detail=detail))

    async def stream_chat_turn(
        self,
        user_text: str,
        *,
        session_id: str = "",
        wearable_hint: bool = True,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
        on_activity: Callable[[str], Awaitable[None]] | None = None,
        timeout: float = DEFAULT_TURN_TIMEOUT_S,
    ) -> str:
        """Send one message to Meta Muse and stream assistant text deltas until the turn completes."""
        text = (user_text or "").strip()
        if not text:
            return ""
        session = await self.ensure_connected()
        target_session = normalize_muse_session_id(session_id)
        device_hint = "mcu-wearable" if wearable_hint else None

        # Check if a named side chat already exists; a brand-new side chat returns 404 on subscribe
        # until the first send_chat creates it.
        side_exists = True
        if target_session:
            try:
                side = await session.open_side_chat(target_session)
                side_exists = bool(side.exists)
            except HttpStreamError as exc:
                if exc.status == 404:
                    side_exists = False
                else:
                    raise _not_taken(exc.status) from exc

        turn = MuseTurn(target_session)
        emitted_len: dict[str, int] = {}
        emitted_order: list[str] = []

        def _extract_ack(res: dict[str, Any]) -> dict[str, Any]:
            if not res.get("ok"):
                resp = res.get("response")
                detail = ""
                if isinstance(resp, dict):
                    err_obj = resp.get("error")
                    if isinstance(err_obj, dict):
                        detail = str(err_obj.get("message") or err_obj.get("code") or "")
                    elif isinstance(err_obj, str):
                        detail = err_obj
                elif isinstance(resp, str):
                    detail = resp[:180]
                raise _not_taken(res.get("status"), detail)
            return acknowledgement(res)

        async def _dispatch_events(events: list[Any]) -> None:
            for item in events:
                if isinstance(item, AgentStatus) and on_activity is not None:
                    label = item.activity_text or item.activity_code or ""
                    if label:
                        await on_activity(label)
                elif isinstance(item, Reply):
                    prev = emitted_len.get(item.message_id, 0)
                    if len(item.text) > prev:
                        delta = item.text[prev:]
                        if item.message_id not in emitted_len and emitted_order:
                            delta = "\n" + delta
                        if item.message_id not in emitted_len:
                            emitted_order.append(item.message_id)
                        emitted_len[item.message_id] = len(item.text)
                        if delta and on_delta is not None:
                            await on_delta(delta)

        event_queue: asyncio.Queue[dict[str, Any] | BaseException | None] = asyncio.Queue()
        opened = asyncio.Event()

        async def _reader(sub_session_id: str | None) -> None:
            try:
                async for ev in session.subscribe_chat(sub_session_id, opened=opened):
                    await event_queue.put(ev)
                await event_queue.put(None)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                opened.set()
                await event_queue.put(exc)

        reader_task: asyncio.Task[None] | None = None
        snapshot_max_seq: int | None = None
        saw_turn_activity = failed = False

        def _whole() -> bool:
            """Everything that was begun has been said to the end, and nothing went wrong before that."""
            replies = [r for r in turn.replies.values() if r.text.strip()]
            return bool(replies) and (all(r.done for r in replies) or (turn.task_finished and not failed))

        try:
            if side_exists:
                reader_task = asyncio.create_task(_reader(target_session))
                await asyncio.wait_for(opened.wait(), timeout=15.0)
                if reader_task.done() and not event_queue.empty():
                    maybe_err = event_queue.get_nowait()
                    if isinstance(maybe_err, BaseException):
                        raise maybe_err

                # Drain immediate initial state snapshot replayed by Muse VM on subscribe
                # (e.g. previous turn's `task.status: completed`, `agent.status: online`,
                # `approvals.snapshot`) BEFORE sending the new message so stale terminal
                # states never prematurely terminate the new turn.
                drain_deadline = time.monotonic() + 0.15
                while True:
                    rem_drain = drain_deadline - time.monotonic()
                    if rem_drain <= 0:
                        break
                    try:
                        snap = await asyncio.wait_for(event_queue.get(), timeout=min(0.06, rem_drain))
                    except asyncio.TimeoutError:
                        break
                    if snap is None:
                        break
                    if isinstance(snap, BaseException):
                        raise snap
                    seq_val = snap.get("seq")
                    if isinstance(seq_val, int):
                        snapshot_max_seq = seq_val if snapshot_max_seq is None else max(snapshot_max_seq, seq_val)
                    if snap.get("event") == "approvals.snapshot":
                        break

                send_res = await session.send_chat(
                    text,
                    session_id=target_session,
                    output_modality="text",
                    device=device_hint,
                )
                ack = _extract_ack(send_res)
                await _dispatch_events(turn.acknowledge(ack))
            else:
                # Brand-new side chat: send first to create it, then immediately subscribe.
                send_res = await session.send_chat(
                    text,
                    session_id=target_session,
                    output_modality="text",
                    device=device_hint,
                )
                ack = _extract_ack(send_res)
                await _dispatch_events(turn.acknowledge(ack))
                reader_task = asyncio.create_task(_reader(target_session))
                await asyncio.wait_for(opened.wait(), timeout=15.0)

            deadline = time.monotonic() + timeout
            while True:
                now = time.monotonic()
                has_reply = any(r.text.strip() for r in turn.replies.values())
                if (has_reply and turn.complete(now)) or (saw_turn_activity and turn.settled(now)):
                    break
                remaining = deadline - now
                if remaining <= 0 or (failed and turn.task_finished):
                    if not _whole():
                        raise broken_off()
                    break
                try:
                    item = await asyncio.wait_for(event_queue.get(), timeout=min(0.25, remaining))
                except asyncio.TimeoutError:
                    continue
                if item is None:
                    if not _whole():
                        raise broken_off()
                    break
                if isinstance(item, BaseException):
                    raise item

                ev_seq = item.get("seq")
                if snapshot_max_seq is not None and isinstance(ev_seq, int) and ev_seq <= snapshot_max_seq:
                    continue

                ev_name = item.get("event")
                ev_payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                ev_parent = ev_payload.get("reply_to_message_id") or ev_payload.get("parent_message_id")
                parent_matches = isinstance(ev_parent, str) and ev_parent in turn._user_ids

                if ev_name in ("delta.message_start", "delta.text_append", "delta.message_done", "message.assistant"):
                    if ev_payload.get("role") != "user":
                        saw_turn_activity = True
                elif ev_name == "task.status":
                    st_val = str(ev_payload.get("status") or "").lower()
                    if st_val in ("running", "queued", "in_progress"):
                        saw_turn_activity = True
                    elif st_val in ("completed", "failed", "errored", "cancelled", "canceled"):
                        # Ignore a stray parentless terminal snapshot arriving before this turn began
                        if not saw_turn_activity and not parent_matches:
                            continue
                        if not ev_parent or parent_matches or ev_parent in turn.replies:
                            failed = st_val != "completed"
                elif ev_name == "agent.status":
                    act_val = str(ev_payload.get("activity_code") or "").lower()
                    if act_val and act_val not in ("online", "idle"):
                        saw_turn_activity = True

                await _dispatch_events(turn.feed(item))

            final_parts = [r.text.strip() for r in turn.replies.values() if r.text.strip()]
            return "\n".join(final_parts).strip()
        except HttpStreamError as exc:
            raise _not_taken(exc.status) from exc
        finally:
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
                try:
                    await reader_task
                except (asyncio.CancelledError, Exception):
                    pass
