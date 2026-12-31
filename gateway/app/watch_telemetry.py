from __future__ import annotations

import math
import re
import threading
import time
from typing import Any

from . import clock
from .lang import tr


HR_FRESH_SEC = 900.0        # 15 min
BATTERY_FRESH_SEC = 1800.0  # 30 min
STEPS_FRESH_SEC = 21600.0   # 6 hours (same day)

HIGH_HR_THRESHOLD = 108
LOW_STEPS_THRESHOLD = 1500
LOW_STEPS_START_HOUR = 15
STEPS_GOAL_THRESHOLD = 8000

HIGH_HR_COOLDOWN_SEC = 1800.0     # 30 min
LOW_STEPS_COOLDOWN_SEC = 10800.0  # 3 hours

_HR_QUERY_RE = re.compile(r"(心跳|心率|脈搏|心拍|bpm|heart\s*rate)", re.IGNORECASE)
_STEPS_QUERY_RE = re.compile(r"(步數|幾步|走[了過]?多少|運動量?|久坐|歩数|steps?)", re.IGNORECASE)
_BATTERY_QUERY_RE = re.compile(r"(手錶電量|手錶剩|電量剩|剩幾趴|剩多少電|バッテリー)", re.IGNORECASE)


class WatchTelemetryTracker:
    """In-memory Galaxy Watch sensor telemetry + deterministic cooldown-gated context injector."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._heart_rate: int | None = None
        self._heart_rate_at: float = 0.0
        self._steps: int | None = None
        self._steps_at: float = 0.0
        self._steps_day: str = ""
        self._battery: int | None = None
        self._battery_at: float = 0.0
        self._updated_at: float = 0.0
        self._device: str = ""

        # Cooldown state (prevents repetitive LLM nagging across consecutive turns)
        self._last_high_hr_cue_at: float = 0.0
        self._last_low_steps_cue_at: float = 0.0
        self._last_steps_goal_day: str = ""

    def clear(self) -> dict[str, Any]:
        """Reset all cached sensor readings and cooldowns (called when switching to a different watch)."""
        with self._lock:
            self._heart_rate = None
            self._heart_rate_at = 0.0
            self._steps = None
            self._steps_at = 0.0
            self._steps_day = ""
            self._battery = None
            self._battery_at = 0.0
            self._updated_at = 0.0
            self._device = ""
            self._last_high_hr_cue_at = 0.0
            self._last_low_steps_cue_at = 0.0
            self._last_steps_goal_day = ""
            return self.public_dict()

    def update(
        self,
        *,
        heart_rate: int | float | None = None,
        heart_rate_age: int | float | None = None,
        steps: int | float | None = None,
        battery: int | float | None = None,
        device: str | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """`heart_rate_age`: how many seconds ago it was measured. The watch says what it knows more than once (C-60)."""
        ts = now_ts if now_ts is not None else time.time()
        day = clock.day(ts)
        known = isinstance(heart_rate_age, (int, float)) and not isinstance(heart_rate_age, bool) and math.isfinite(heart_rate_age)
        measured_at = ts - max(0.0, float(heart_rate_age)) if known else ts
        with self._lock:
            changed = False
            if heart_rate is not None:
                try:
                    hr_val = int(round(float(heart_rate)))
                except (TypeError, ValueError):
                    hr_val = 0
                if 30 <= hr_val <= 240:
                    self._heart_rate = hr_val
                    self._heart_rate_at = measured_at
                    changed = True

            if steps is not None:
                try:
                    st_val = int(round(float(steps)))
                except (TypeError, ValueError):
                    st_val = -1
                if st_val >= 0:
                    self._steps = st_val
                    self._steps_at = ts
                    self._steps_day = day
                    changed = True

            if battery is not None:
                try:
                    bat_val = int(round(float(battery)))
                except (TypeError, ValueError):
                    bat_val = -1
                if 0 <= bat_val <= 100:
                    self._battery = bat_val
                    self._battery_at = ts
                    changed = True

            if device:
                self._device = str(device).strip()[:48]
            if changed:
                self._updated_at = ts
            return self.public_dict(now_ts=ts)

    def _fresh_values(self, now_ts: float) -> tuple[int | None, int | None, int | None]:
        today = clock.day(now_ts)
        hr = (
            self._heart_rate
            if self._heart_rate is not None and (now_ts - self._heart_rate_at) <= HR_FRESH_SEC
            else None
        )
        steps = (
            self._steps
            if (
                self._steps is not None
                and self._steps_day == today
                and (now_ts - self._steps_at) <= STEPS_FRESH_SEC
            )
            else None
        )
        bat = (
            self._battery
            if self._battery is not None and (now_ts - self._battery_at) <= BATTERY_FRESH_SEC
            else None
        )
        return hr, steps, bat

    def public_dict(self, *, now_ts: float | None = None) -> dict[str, Any]:
        ts = now_ts if now_ts is not None else time.time()
        with self._lock:
            hr, steps, bat = self._fresh_values(ts)
            has_any = (hr is not None) or (steps is not None) or (bat is not None)
            return {
                "has_data": has_any,
                "heart_rate": hr,
                "heart_rate_age_sec": int(max(0, ts - self._heart_rate_at)) if hr is not None else None,
                "steps": steps,
                "battery": bat,
                "updated_at": self._updated_at if has_any else 0.0,
                "device": self._device,
            }

    def build_readonly_block(self, *, enabled: bool = True, now_ts: float | None = None) -> str:
        """Non-consuming neutral read-only facts block (safe for long-lived sessions like Gemini Live)."""
        if not enabled:
            return ""
        ts = now_ts if now_ts is not None else time.time()
        with self._lock:
            hr, steps, bat = self._fresh_values(ts)
            return self._format_readonly_line(hr, steps, bat)

    def _format_readonly_line(self, hr: int | None, steps: int | None, bat: int | None) -> str:
        parts: list[str] = []
        if hr is not None:
            parts.append(f"心率={hr}bpm")
        if steps is not None:
            parts.append(f"今日步數={steps:,}步")
        if bat is not None:
            parts.append(f"手錶電量={bat}%")
        if not parts:
            return ""
        return (
            "【手錶唯讀感測器參考（僅在主人直接詢問心跳、心率、步數、運動量或電量時才引用回答；"
            "其他日常話題請完全忽略，嚴禁主動提起）】\n"
            + "、".join(parts)
        )

    def consume_for_turn(
        self,
        *,
        enabled: bool = True,
        proactive_enabled: bool = True,
        user_text: str = "",
        ephemeral: bool = False,
        now_ts: float | None = None,
    ) -> tuple[str, str | None]:
        """Build turn-level prompt telemetry block and optional UI badge.

        Layer 1: Neutral read-only facts (no emotional labels, zero nagging).
        Layer 2: Deterministic cooldown-gated one-shot proactive cue; once consumed on a turn,
        immediately enters cooldown so the very next turn will NEVER repeat the reminder.
        """
        if not enabled:
            return "", None

        ts = now_ts if now_ts is not None else time.time()
        dt = clock.local(ts)
        today = dt.strftime("%Y-%m-%d")

        with self._lock:
            hr, steps, bat = self._fresh_values(ts)
            base_block = self._format_readonly_line(hr, steps, bat)
            if not base_block:
                return "", None

            cue_line = ""
            badge: str | None = None

            if proactive_enabled and not ephemeral:
                if hr is not None and hr >= HIGH_HR_THRESHOLD and (ts - self._last_high_hr_cue_at) >= HIGH_HR_COOLDOWN_SEC:
                    self._last_high_hr_cue_at = ts
                    cue_line = (
                        f"\n【本輪一次性順口關心】主人剛測得即時心率為 {hr} bpm（較高或剛活動完），"
                        "請先正常回答主人的話，再依你的角色口吻簡短順口關心一句（僅此一次、自然不說教）。"
                    )
                    badge = f"❤️ {hr} bpm"
                elif steps is not None and steps >= STEPS_GOAL_THRESHOLD and self._last_steps_goal_day != today:
                    self._last_steps_goal_day = today
                    cue_line = (
                        f"\n【本輪一次性順口關心】主人今日步數已突破 {steps:,} 步達標了！"
                        "請先正常回答主人的話，再依你的角色口吻自然誇獎或慶祝一句（僅此一次）。"
                    )
                    badge = tr("🏆 {steps:,} 步", steps=steps)
                elif (
                    dt.hour >= LOW_STEPS_START_HOUR
                    and steps is not None
                    and steps < LOW_STEPS_THRESHOLD
                    and (ts - self._last_low_steps_cue_at) >= LOW_STEPS_COOLDOWN_SEC
                ):
                    self._last_low_steps_cue_at = ts
                    cue_line = (
                        f"\n【本輪一次性順口關心】現在已經超過下午三點，但主人今日步數只有 {steps:,} 步，"
                        "請先正常回答主人的話，再依你的角色口吻（溫柔提醒或吐槽皆可）順口提一句起來走動一下（僅此一次、切勿碎念）。"
                    )
                    badge = tr("👟 {steps:,} 步", steps=steps)

            # If user explicitly asked about HR / steps / battery, also surface the subtle badge
            if badge is None and user_text:
                badge = self._match_query_badge(user_text, hr, steps, bat)

            return base_block + cue_line, badge

    def _match_query_badge(
        self,
        user_text: str,
        hr: int | None,
        steps: int | None,
        bat: int | None,
    ) -> str | None:
        if not user_text:
            return None
        if hr is not None and _HR_QUERY_RE.search(user_text):
            return f"❤️ {hr} bpm"
        if steps is not None and _STEPS_QUERY_RE.search(user_text):
            return tr("👟 {steps:,} 步", steps=steps)
        if bat is not None and _BATTERY_QUERY_RE.search(user_text):
            return f"🔋 {bat}%"
        return None

    def badge_for_query(self, user_text: str, *, enabled: bool = True, now_ts: float | None = None) -> str | None:
        if not enabled or not user_text:
            return None
        ts = now_ts if now_ts is not None else time.time()
        with self._lock:
            hr, steps, bat = self._fresh_values(ts)
            return self._match_query_badge(user_text, hr, steps, bat)
