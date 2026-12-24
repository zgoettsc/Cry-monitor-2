"""What the tags say about how loud each kind of sound is in a room.

Every tagged clip gets two numbers, both in dB above the sound machine:
  peak    the loudest second
  steady  the middle of the seconds where the sound was present
The steady number is the one that matters for the trigger: a cry that peaks at
15 dB starts well below that, and the trigger decides when a clip opens.

Nothing here changes a setting. It reports, and suggests once there is enough
to go on; a person decides.
"""
from __future__ import annotations

import datetime as dt
import math
import statistics
from zoneinfo import ZoneInfo

ALERT_KINDS = ("cry", "scream", "calling")
DEFAULT_TRIGGER_DB = 4.0
MIN_TAGS = 20          # tagged crying / screaming / calling clips needed before suggesting anything
MIN_NIGHTS = 5         # ...spread over at least this many nights
MARGIN_DB = 3.0        # suggest this far below the quietest one heard
MAX_SUGGESTED_DB = 12.0
PRESENT_DB = 4.0


def clip_levels(novelty: list[float]) -> tuple[float, float] | None:
    """(peak, steady) for one tagged clip from its per-second levels."""
    if not novelty:
        return None
    present = [n for n in novelty if n >= PRESENT_DB] or novelty
    return round(max(novelty), 1), round(statistics.median(present), 1)


FLOOR_WINDOW_S = 900     # look this far either side of a tag
FLOOR_BAD_DB = 8.0       # a room whose quietest moments sit this far above its profile has a wrong profile


def reference_ok(around: list[float]) -> bool:
    """Was the sound-machine profile right when this tag's levels were measured?

    With a correct profile the room's quiet moments read about 0 dB. If even the
    quietest tenth of the half hour around a tag sits far above that, the profile
    was wrong (it happened on the first evening, when dropped audio dragged it
    down), and the tag's figures mean nothing. Too little to judge counts as ok."""
    if len(around) < 60:
        return True
    return sorted(around)[len(around) // 10] < FLOOR_BAD_DB


def night_of(ts: float, tz: str) -> str:
    """Nights run noon to noon, so 11 pm and 3 am belong to the same one."""
    try:
        zone = ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        zone = dt.timezone.utc
    return (dt.datetime.fromtimestamp(ts, zone) - dt.timedelta(hours=12)).date().isoformat()


def summarize(clips: list[tuple[str, float, float, str]]) -> dict:
    """clips: (kind, peak, steady, night). Returns per-kind figures and a suggestion."""
    by: dict[str, list[tuple[float, float]]] = {}
    for kind, peak, steady, _ in clips:
        if kind != "background":        # the sound machine is what everything is measured against
            by.setdefault(kind, []).append((peak, steady))
    kinds = [{"cls": k, "count": len(v),
              "quietest": round(min(s for _, s in v), 1),
              "typical": round(statistics.median(s for _, s in v), 1),
              "loudest": round(max(p for p, _ in v), 1)}
             for k, v in sorted(by.items(), key=lambda kv: (kv[0] not in ALERT_KINDS, -len(kv[1])))]

    alert = [(steady, night) for kind, _, steady, night in clips if kind in ALERT_KINDS]
    nights = len({n for _, n in alert})
    out = {"ready": False, "tags": len(alert), "nights": nights, "need_tags": MIN_TAGS,
           "need_nights": MIN_NIGHTS, "quietest": None, "safe_db": None}
    if alert:
        out["quietest"] = round(min(s for s, _ in alert), 1)
    if len(alert) >= MIN_TAGS and nights >= MIN_NIGHTS:
        safe = math.floor((out["quietest"] - MARGIN_DB) * 2) / 2
        out["ready"] = True
        out["safe_db"] = max(DEFAULT_TRIGGER_DB, min(MAX_SUGGESTED_DB, safe))
    return {"kinds": kinds, "suggestion": out}
