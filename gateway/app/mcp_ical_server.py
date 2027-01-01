"""Standard MCP stdio server for read-only Google Calendar / iCal (`.ics`) feeds.

Run via: `python -m app.mcp_ical_server`
Env:
  ICAL_URLS: One or more `.ics` URLs separated by newlines or commas (optional `Label=https://...`).
  ICAL_CACHE_TTL_SEC: In-memory feed cache TTL in seconds (default 300).
  WATCHBOT_TIMEZONE: The time zone of the user, set by the Gateway.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from dateutil.rrule import rrulestr

from . import clock

clock.use(os.environ.get("WATCHBOT_TIMEZONE", ""))

_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_WEEKDAYS_ZH = ("週一", "週二", "週三", "週四", "週五", "週六", "週日")
_BYDAY_MAP = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def _parse_ical_sources() -> list[tuple[str, str]]:
    raw = (os.environ.get("ICAL_URLS") or os.environ.get("ICAL_URL") or "").strip()
    if not raw:
        return []
    sources: list[tuple[str, str]] = []
    for part in re.split(r"[\r\n,]+", raw):
        s = part.strip()
        if not s:
            continue
        lbl, named, url = (piece.strip() for piece in s.partition("="))
        # An address can have a = in it too. The name of a calendar goes to the model, so an address must never be taken for one (C-73)
        if named and "://" not in lbl and ("/" not in lbl or re.match(r"https?://", url, re.IGNORECASE)):
            sources.append((lbl or "日曆", url))
        else:
            sources.append(("日曆", s))
    return sources


def _unfold_ics_lines(raw_text: str) -> list[str]:
    lines: list[str] = []
    for raw_ln in raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw_ln.startswith((" ", "\t")) and lines:
            lines[-1] += raw_ln[1:]
        else:
            lines.append(raw_ln)
    return lines


def _unescape_ics(val: str) -> str:
    return (
        val.replace("\\n", " ")
        .replace("\\N", " ")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
        .strip()
    )


def _parse_ics_dt_orig(val: str, params: str) -> tuple[datetime, bool]:
    """Parse an ICS date/datetime preserving its original timezone (UTC or TZID) for RFC 5545 RRULE expansion."""
    v = val.strip()
    tz: Any = clock.zone()
    m_tz = re.search(r"TZID=([^;:]+)", params, re.IGNORECASE)
    if m_tz:
        tz_name = m_tz.group(1).strip().strip('"')
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = clock.zone()

    # All-day YYYYMMDD
    if len(v) == 8 and v.isdigit():
        d = datetime(int(v[0:4]), int(v[4:6]), int(v[6:8]), 0, 0, tzinfo=clock.zone())
        return d, True

    is_utc = v.endswith("Z")
    core = v[:-1] if is_utc else v
    m = re.match(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})?", core)
    if not m:
        return clock.local(), False
    yr, mo, dy, hh, mm, ss = (
        int(m.group(1)),
        int(m.group(2)),
        int(m.group(3)),
        int(m.group(4)),
        int(m.group(5)),
        int(m.group(6) or 0),
    )
    dt = datetime(yr, mo, dy, hh, mm, ss, tzinfo=timezone.utc if is_utc else tz)
    return dt, False


def _parse_ics_dt(val: str, params: str) -> tuple[datetime, bool]:
    dt_orig, all_day = _parse_ics_dt_orig(val, params)
    return dt_orig.astimezone(clock.zone()), all_day


def _normalize_rrule_until_for_naive_tz(rrule_str: str, orig_tz: Any) -> str:
    """Convert RRULE UNTIL value into naive local wall-clock time of `orig_tz` for DST-safe `dateutil.rrule` expansion."""
    segs: list[str] = []
    for raw_seg in rrule_str.split(";"):
        seg = raw_seg.strip()
        if not seg:
            continue
        if seg.upper().startswith("UNTIL="):
            until_val = seg.split("=", 1)[1].strip()
            try:
                until_orig, all_day = _parse_ics_dt_orig(until_val, "")
                if all_day:
                    until_local = until_orig.replace(hour=23, minute=59, second=59, tzinfo=None)
                else:
                    until_local = until_orig.astimezone(orig_tz).replace(tzinfo=None)
                segs.append(f"UNTIL={until_local:%Y%m%dT%H%M%S}")
                continue
            except Exception:
                pass
        segs.append(seg)
    return ";".join(segs)


def _expand_rrule(
    ev: dict[str, Any],
    win_start: datetime,
    win_end: datetime,
) -> list[dict[str, Any]]:
    """Expand an RFC 5545 RRULE using `python-dateutil` in the event's original timezone, then convert to the time of the user."""
    rrule_raw = (ev.get("rrule") or "").strip()
    if not rrule_raw:
        return [ev]

    start_orig: datetime = ev.get("start_orig") or ev["start"]
    end_orig: datetime = ev.get("end_orig") or ev["end"]
    orig_tz = start_orig.tzinfo or clock.zone()
    if start_orig.tzinfo is None:
        start_orig = start_orig.replace(tzinfo=orig_tz)
    if end_orig.tzinfo is None:
        end_orig = end_orig.replace(tzinfo=orig_tz)

    # Preserve wall-clock duration across DST shifts when both endpoints share `orig_tz`
    if end_orig.tzinfo == orig_tz:
        wall_duration = end_orig.replace(tzinfo=None) - start_orig.replace(tzinfo=None)
        if wall_duration < timedelta(0):
            wall_duration = end_orig.astimezone(timezone.utc) - start_orig.astimezone(timezone.utc)
    else:
        wall_duration = end_orig.astimezone(timezone.utc) - start_orig.astimezone(timezone.utc)
    exact_duration = max(timedelta(0), end_orig.astimezone(timezone.utc) - start_orig.astimezone(timezone.utc))

    dtstart_naive = start_orig.replace(tzinfo=None)
    norm_rrule = _normalize_rrule_until_for_naive_tz(rrule_raw, orig_tz)
    try:
        rule = rrulestr(norm_rrule, dtstart=dtstart_naive)
    except Exception:
        return [ev]

    # Query with a ±1 day safety pad in orig_tz local wall-clock to never miss DST/timezone boundary overlaps
    win_s_orig = win_start.astimezone(orig_tz).replace(tzinfo=None) - max(exact_duration, wall_duration) - timedelta(days=1)
    win_e_orig = win_end.astimezone(orig_tz).replace(tzinfo=None) + timedelta(days=1)

    exdates: set[date] = ev.get("exdates") or set()
    exdates_orig: set[date] = ev.get("exdates_orig") or set()

    occurrences: list[dict[str, Any]] = []
    for cand_naive in rule.between(win_s_orig, win_e_orig, inc=True):
        cand_orig = cand_naive.replace(tzinfo=orig_tz)
        cand_local = cand_orig.astimezone(clock.zone())
        if cand_orig.date() in exdates_orig or cand_local.date() in exdates:
            continue
        if end_orig.tzinfo == orig_tz:
            cand_end_orig = (cand_naive + wall_duration).replace(tzinfo=orig_tz)
            cand_end_local = cand_end_orig.astimezone(clock.zone())
        else:
            cand_end_local = cand_local + exact_duration
        if cand_end_local >= win_start and cand_local <= win_end:
            occurrences.append({**ev, "start": cand_local, "end": cand_end_local})

    return occurrences


def parse_ics_events(raw_text: str, label: str = "日曆") -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    in_event = False
    cur: dict[str, Any] = {}
    for ln in _unfold_ics_lines(raw_text):
        if ln == "BEGIN:VEVENT":
            in_event = True
            cur = {"label": label, "summary": "", "location": "", "rrule": "", "exdates": set(), "exdates_orig": set()}
            continue
        if ln == "END:VEVENT":
            in_event = False
            if "start" in cur:
                if "end" not in cur:
                    delta = timedelta(days=1) if cur.get("all_day") else timedelta(hours=1)
                    cur["end"] = cur["start"] + delta
                    if "start_orig" in cur:
                        cur["end_orig"] = cur["start_orig"] + delta
                events.append(cur)
            cur = {}
            continue
        if not in_event or ":" not in ln:
            continue
        head, val = ln.split(":", 1)
        if ";" in head:
            prop, params = head.split(";", 1)
        else:
            prop, params = head, ""
        prop_u = prop.strip().upper()
        if prop_u == "SUMMARY":
            cur["summary"] = _unescape_ics(val)
        elif prop_u == "LOCATION":
            cur["location"] = _unescape_ics(val)
        elif prop_u == "DTSTART":
            dt_orig, all_day = _parse_ics_dt_orig(val, params)
            cur["start_orig"] = dt_orig
            cur["start"] = dt_orig.astimezone(clock.zone())
            cur["all_day"] = all_day
        elif prop_u == "DTEND":
            dt_orig, _ = _parse_ics_dt_orig(val, params)
            cur["end_orig"] = dt_orig
            cur["end"] = dt_orig.astimezone(clock.zone())
        elif prop_u == "RRULE":
            cur["rrule"] = val.strip()
        elif prop_u == "EXDATE":
            for item in val.split(","):
                try:
                    ex_orig, _ = _parse_ics_dt_orig(item.strip(), params)
                    cur["exdates_orig"].add(ex_orig.date())
                    cur["exdates"].add(ex_orig.astimezone(clock.zone()).date())
                except Exception:
                    pass
    return events


def _load_all_events() -> list[dict[str, Any]]:
    sources = _parse_ical_sources()
    if not sources:
        raise RuntimeError("尚未在環境變數 `ICAL_URLS` 設定 Google 日曆 iCal 私密網址")
    ttl = float(os.environ.get("ICAL_CACHE_TTL_SEC") or "300")
    now = time.monotonic()
    all_events: list[dict[str, Any]] = []
    for label, url in sources:
        cached = _CACHE.get(url)
        if cached and (now - cached[0]) < ttl:
            all_events.extend(cached[1])
            continue
        # The address is secret: whoever has it reads the calendar. What httpx says has it inside, and this goes to the model (C-72)
        try:
            resp = httpx.get(url, timeout=12.0, follow_redirects=True)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            raise RuntimeError(f"無法讀取「{label}」：{type(exc).__name__}") from None
        if not resp.is_success:
            raise RuntimeError(f"無法讀取「{label}」：HTTP {resp.status_code}")
        parsed = parse_ics_events(resp.text, label=label)
        _CACHE[url] = (now, parsed)
        all_events.extend(parsed)
    return all_events


def _format_event_line(ev: dict[str, Any]) -> str:
    st: datetime = ev["start"]
    en: datetime = ev["end"]
    wd = _WEEKDAYS_ZH[st.weekday()]
    title = ev.get("summary") or "（無標題行程）"
    loc = f" @{ev['location']}" if ev.get("location") else ""
    last = clock.last_day(st, en)
    if ev.get("all_day"):
        until = f"～{last:%Y-%m-%d}（{_WEEKDAYS_ZH[last.weekday()]}）" if last > st.date() else ""
        return f"- {st:%Y-%m-%d}（{wd}）{until}全天｜{title}{loc}"
    if last > st.date():
        return f"- {st:%Y-%m-%d}（{wd}）{st:%H:%M}～{en:%Y-%m-%d}（{_WEEKDAYS_ZH[en.weekday()]}）{en:%H:%M}｜{title}{loc}"
    return f"- {st:%Y-%m-%d}（{wd}）{st:%H:%M}–{en:%H:%M}｜{title}{loc}"


def _handle_list_events(args: dict[str, Any]) -> str:
    now = clock.local()
    start_str = str(args.get("start_date") or "").strip()
    end_str = str(args.get("end_date") or "").strip()
    days = max(1, min(30, int(args.get("days") or 3)))
    max_results = max(1, min(30, int(args.get("max_results") or 15)))

    if start_str:
        try:
            d0 = datetime.strptime(start_str[:10], "%Y-%m-%d").replace(tzinfo=clock.zone())
        except ValueError:
            d0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        d0 = now.replace(hour=0, minute=0, second=0, microsecond=0)

    if end_str:
        try:
            d1 = datetime.strptime(end_str[:10], "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=clock.zone())
        except ValueError:
            d1 = d0 + timedelta(days=days)
    else:
        d1 = (d0 + timedelta(days=days)).replace(hour=23, minute=59, second=59)

    raw_events = _load_all_events()
    matched: list[dict[str, Any]] = []
    for ev in raw_events:
        for occ in _expand_rrule(ev, d0, d1):
            if occ["end"] > d0 and occ["start"] <= d1:
                matched.append(occ)
    matched.sort(key=lambda e: e["start"])
    if not matched:
        return f"{d0:%Y-%m-%d} 至 {d1:%Y-%m-%d} 沒有安排任何行程。"
    lines = [f"行程清單（{d0:%Y-%m-%d} ～ {d1:%Y-%m-%d}，{clock.place(d0.replace(hour=12))}）："]  # at noon: summer time begins and ends at night
    lines.extend(_format_event_line(e) for e in matched[:max_results])
    return "\n".join(lines)


def _handle_search_events(args: dict[str, Any]) -> str:
    q = str(args.get("query") or "").strip().lower()
    if not q:
        return "請提供要搜尋的行程關鍵字。"
    now = clock.local()
    d0 = (now - timedelta(days=int(args.get("days_back") or 7))).replace(hour=0, minute=0, second=0, microsecond=0)
    d1 = (now + timedelta(days=int(args.get("days_ahead") or 60))).replace(hour=23, minute=59, second=59)
    raw_events = _load_all_events()
    matched: list[dict[str, Any]] = []
    for ev in raw_events:
        hay = f"{ev.get('summary', '')} {ev.get('location', '')}".lower()
        if q not in hay:
            continue
        for occ in _expand_rrule(ev, d0, d1):
            if occ["end"] > d0 and occ["start"] <= d1:
                matched.append(occ)
    matched.sort(key=lambda e: e["start"])
    if not matched:
        return f"近期日曆中找不到包含「{q}」的行程。"
    lines = [f"符合「{q}」的行程："]
    lines.extend(_format_event_line(e) for e in matched[:15])
    return "\n".join(lines)


TOOLS = [
    {
        "name": "list_calendar_events",
        "description": "查詢主人 Google 日曆在指定日期範圍內的行程（唯讀）。不填 start_date 時預設從今天起查詢 3 天。",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "選填起始日期 YYYY-MM-DD（預設今天）"},
                "end_date": {"type": "string", "description": "選填結束日期 YYYY-MM-DD"},
                "days": {"type": "integer", "description": "從起始日往後查幾天（1~30，預設 3）"},
                "max_results": {"type": "integer", "description": "最多回傳筆數（預設 15）"},
            },
        },
    },
    {
        "name": "search_calendar_events",
        "description": "依關鍵字搜尋主人近期 Google 日曆中的行程（唯讀），例如查牙醫、開會、聚餐或班機。",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "行程標題或地點關鍵字"},
                "days_ahead": {"type": "integer", "description": "往未來搜尋天數（預設 60）"},
                "days_back": {"type": "integer", "description": "往過去搜尋天數（預設 7）"},
            },
            "required": ["query"],
        },
    },
]


def _write_msg(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            _write_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "watchbot-ical-calendar", "version": "1.0.0"},
                    },
                }
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            t_name = str(params.get("name") or "")
            t_args = params.get("arguments") or {}
            try:
                if t_name == "list_calendar_events":
                    out_text = _handle_list_events(t_args)
                elif t_name == "search_calendar_events":
                    out_text = _handle_search_events(t_args)
                else:
                    raise ValueError(f"Unknown tool: {t_name}")
                _write_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": out_text}], "isError": False},
                    }
                )
            except Exception as exc:
                _write_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True},
                    }
                )
        elif req_id is not None:
            _write_msg({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}})


if __name__ == "__main__":
    main()
