"""Who gets told, and when.

Pure decision logic lives in `should_notify` so it can be tested without time,
network, or a database.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Optional
from zoneinfo import ZoneInfo

from ..db import UserRoomPrefs


def alert_probability_threshold(sensitivity: float) -> float:
    """How sure the model must be. sensitivity 0 -> 0.85, 0.5 -> 0.60, 1 -> 0.35."""
    return 0.85 - 0.5 * min(1.0, max(0.0, sensitivity))


def in_schedule(schedules: list, when: dt.datetime) -> bool:
    """True if `when` (already in the user's timezone) falls in any window.

    An empty list means "always". Windows may cross midnight; the day refers
    to the day the window *starts*.
    """
    if not schedules:
        return True
    mins = when.hour * 60 + when.minute
    for w in schedules:
        try:
            sh, sm = (int(x) for x in w["start"].split(":"))
            eh, em = (int(x) for x in w["end"].split(":"))
        except (KeyError, ValueError):
            continue
        start, end = sh * 60 + sm, eh * 60 + em
        days = w.get("days") or list(range(7))
        today, yesterday = when.weekday(), (when.weekday() - 1) % 7
        if start <= end:
            if today in days and start <= mins < end:
                return True
        else:  # crosses midnight
            if (today in days and mins >= start) or (yesterday in days and mins < end):
                return True
    return False


@dataclass
class Decision:
    notify: bool
    reason: Optional[str] = None   # why not, when notify is False


def should_notify(prefs: UserRoomPrefs, *, room_sensitivity: float, shadow_mode: bool,
                  alert_seconds_at: dict[float, float], now: float, tz: str,
                  last_sent: Optional[float]) -> Decision:
    """Decide for one user.

    alert_seconds_at maps a probability threshold to the seconds of this event
    that scored at or above it (computed once per event per distinct threshold).
    """
    if not prefs.enabled:
        return Decision(False, "disabled")
    sens = prefs.sensitivity if prefs.sensitivity is not None else room_sensitivity
    secs = alert_seconds_at.get(round(alert_probability_threshold(sens), 3), 0.0)
    if secs < prefs.min_duration_s:
        return Decision(False, "too_short")
    if last_sent is not None and now - last_sent < max(1, prefs.realert_minutes) * 60:
        return Decision(False, "already_sent")
    if shadow_mode:
        return Decision(False, "shadow_mode")
    if now < prefs.snooze_until:
        return Decision(False, "snoozed")
    try:
        local = dt.datetime.fromtimestamp(now, ZoneInfo(tz))
    except Exception:  # noqa: BLE001
        local = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    if not in_schedule(prefs.schedules, local):
        return Decision(False, "outside_schedule")
    return Decision(True)


# ---------- per-type rules: which sounds alert this person, and during which hours ----------

# How many seconds of a sound, within about a minute, it takes to alert. Types not
# listed use the person's "alert after" time for the room. Calls and screams are
# short: "Daddy!" lasts a second or two, so they could never reach a time that
# suits crying.
QUICK_KINDS = {"calling": 3, "scream": 3}


def default_class_rules(room_alert_classes) -> dict:
    from ..config import CLASSES, DEFAULT_ALERT_CLASSES
    on = set(room_alert_classes or ()) | set(DEFAULT_ALERT_CLASSES)
    return {c: {"enabled": c in on, "start": None, "end": None, "seconds": QUICK_KINDS.get(c)}
            for c in CLASSES if c not in ("background", "other")}


def merged_class_rules(stored: Optional[dict], room_alert_classes) -> dict:
    """Stored choices over the defaults. start/end are "HH:MM" or None for all day."""
    rules = default_class_rules(room_alert_classes)
    for cls, r in (stored or {}).items():
        if cls in rules and isinstance(r, dict):
            rules[cls] = {"enabled": bool(r.get("enabled", False)),
                          "start": r.get("start") or None, "end": r.get("end") or None,
                          "seconds": r.get("seconds") or QUICK_KINDS.get(cls)}
    return rules


def active_classes(rules: dict, when: dt.datetime) -> tuple[str, ...]:
    """The sound types that alert at this local time."""
    out = []
    for cls, r in rules.items():
        if not r.get("enabled"):
            continue
        if r.get("start") and r.get("end"):
            if not in_schedule([{"start": r["start"], "end": r["end"]}], when):
                continue
        out.append(cls)
    return tuple(out)


def local_time(now: float, tz: str) -> dt.datetime:
    try:
        return dt.datetime.fromtimestamp(now, ZoneInfo(tz))
    except Exception:  # noqa: BLE001
        return dt.datetime.fromtimestamp(now, dt.timezone.utc)
