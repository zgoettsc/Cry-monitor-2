"""Is the sound machine on or off?

A room with a sound machine has two backgrounds, and they can be 30 dB apart.
The sound-machine profile (see `Baseline`) follows slowly from one to the other,
which left half a minute of poor hearing after each switch and logged the
machine itself as a sound. This module remembers both backgrounds, recognises a
switch within a few seconds, and says which one the room is in now.

The children only sleep with the machine on, so "on" also means "asleep": the
hub asks for a person's review only for sounds from then.

Nothing here decides alerts. If the state is wrong or unknown, sounds are
heard, scored and alerted on exactly as before.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

APART_DB = 6.0           # the two backgrounds must differ by at least this to be told apart
SAME_DB = 4.0            # a background this close to a remembered one is the same one
STEADY_FLUX_DB = 3.0     # half-second to half-second change; a voice swings by more
ON_WINDOWS = 10          # 5.5 s looked at before calling "on"
OFF_WINDOWS = 6          # 3.5 s looked at before calling "off" ...
OFF_NEEDED = 3           # ... of which this many must be far too quiet for a running machine
REPLACE_AFTER = 4        # settled looks (5 min apart) at a new background before it is believed
REPLACE_KNOWN = 24       # ... and before it replaces one of two already known: about two hours
RULES = 2                # raise to have every room find its two backgrounds again from past audio


@dataclass
class Background:
    """One of a room's two backgrounds."""
    typical: np.ndarray      # middle level of each band
    top: np.ndarray          # level the sound-machine profile sits at (near the top of its swell)
    dbfs: float = -60.0      # overall level

    def to_json(self) -> dict:
        return {"typical": [round(float(x), 2) for x in self.typical],
                "top": [round(float(x), 2) for x in self.top], "dbfs": round(float(self.dbfs), 1)}

    @staticmethod
    def from_json(d: Optional[dict]) -> "Optional[Background]":
        if not d:
            return None
        return Background(np.array(d["typical"], dtype=float), np.array(d["top"], dtype=float), float(d["dbfs"]))


def describe(bands: np.ndarray, dbfs: float) -> Background:
    """A background from a stretch of windows (rows) with nothing else going on."""
    low = np.percentile(bands, 20, axis=0)
    return Background(np.median(bands, axis=0),
                      low + np.minimum(np.percentile(bands, 85, axis=0) - low, 6.0), dbfs)


def apart(a: Background, b: Background) -> float:
    return float(np.mean(a.typical) - np.mean(b.typical))


@dataclass
class MachineTracker:
    on: Optional[Background] = None
    off: Optional[Background] = None
    is_on: Optional[bool] = None         # None = cannot tell yet
    _recent: deque = field(default_factory=lambda: deque(maxlen=60), repr=False)     # (bands, dbfs)
    _new: Optional[Background] = field(default=None, repr=False)
    _new_seen: int = field(default=0, repr=False)
    dirty: bool = False                  # something worth saving changed
    fresh: bool = False                  # new monitor in the room: believe its levels sooner
    retired: list = field(default_factory=list, repr=False)     # (levels just replaced, looks it took)

    def knows_both(self) -> bool:
        return self.on is not None and self.off is not None and apart(self.on, self.off) >= APART_DB

    def _telling(self) -> tuple[np.ndarray, np.ndarray]:
        """Bands where the two backgrounds clearly differ, and by how much."""
        gap = self.on.typical - self.off.typical        # type: ignore[union-attr]
        mask = gap >= max(APART_DB, float(np.percentile(gap, 50)) * 0.6)
        return mask, gap

    def update(self, bands: np.ndarray, dbfs: float, voice_like: bool = False) -> Optional[str]:
        """Feed one window. Returns "on" or "off" when the machine has just switched."""
        self._recent.append((bands, dbfs))
        if not self.knows_both():
            return None
        mask, gap = self._telling()
        if not mask.any():
            return None
        on = self.on.typical                            # type: ignore[union-attr]
        if self.is_on is not False and len(self._recent) >= OFF_WINDOWS:
            # A running machine never lets the room fall far below its own level,
            # whatever else is going on, so a few windows of that are proof.
            last = [b for b, _ in list(self._recent)[-OFF_WINDOWS:]]
            quiet = sum(float(np.median((b - on)[mask] + 0.5 * gap[mask])) < 0 for b in last)
            if quiet >= OFF_NEEDED:
                return self._switch(False)
        if self.is_on is not True and len(self._recent) >= ON_WINDOWS and not voice_like:
            last = np.stack([b for b, _ in list(self._recent)[-ON_WINDOWS:]])
            flux = float(np.median(np.mean(np.abs(np.diff(last, axis=0)), axis=1)))
            d = (np.median(last, axis=0) - on)[mask]
            if flux < STEADY_FLUX_DB and -4 < np.median(d) < 5 and np.percentile(d, 10) > -7:
                return self._switch(True)
        return None

    def _switch(self, on: bool) -> str:
        self.is_on = on
        self.dirty = True
        keep = OFF_WINDOWS // 2 if not on else ON_WINDOWS // 2
        for _ in range(max(0, len(self._recent) - keep)):
            self._recent.popleft()
        self._new, self._new_seen = None, 0
        return "on" if on else "off"

    def background(self) -> Optional[Background]:
        return None if self.is_on is None else (self.on if self.is_on else self.off)

    def settle(self, night: bool = True) -> None:
        """Called every few minutes with no sound in progress: learn from the last 30 s."""
        if len(self._recent) < 60:
            return
        rows = np.stack([b for b, _ in self._recent])
        if float(np.median(np.mean(np.abs(np.diff(rows, axis=0)), axis=1))) >= STEADY_FLUX_DB:
            return
        self.learn(describe(rows, float(np.median([d for _, d in self._recent]))), night)

    def learn(self, seen: Background, night: bool = True) -> None:
        for name in ("on", "off"):
            known = getattr(self, name)
            if known is not None and float(np.mean(np.abs(seen.typical - known.typical))) <= SAME_DB:
                known.typical = known.typical + 0.2 * (seen.typical - known.typical)
                known.top = known.top + 0.2 * (seen.top - known.top)
                known.dbfs += 0.2 * (seen.dbfs - known.dbfs)
                self.fresh = self.fresh and name != "on"
                if self.knows_both():
                    self.is_on = name == "on"      # half a quiet minute at a known level settles it
                self._new, self._new_seen = None, 0
                self.dirty = True
                return
        # The children sleep with the machine on, so its level is only relearned at
        # night. A fan or heater running by day once took its place, and every
        # tag made over the real machine was then measured against the wrong level.
        both = self.knows_both()
        if both and not night and abs(apart(seen, self.on)) <= abs(apart(seen, self.off)):   # type: ignore[arg-type]
            self._new, self._new_seen = None, 0
            return
        # Not one we know. Ask for a few looks before believing it.
        if self._new is not None and float(np.mean(np.abs(seen.typical - self._new.typical))) <= SAME_DB:
            self._new_seen += 1
        else:
            self._new, self._new_seen = seen, 1
        if self._new_seen < (REPLACE_KNOWN if both and not self.fresh else REPLACE_AFTER):
            return
        looks, before = self._new_seen, self.to_json()
        new, self._new, self._new_seen = seen, None, 0
        self.dirty = True
        if self.on is None and self.off is None:
            self.off = new                     # cannot say which yet; sorted out when the other is met
        elif self.on is None or self.off is None:
            old = self.on or self.off
            loud, soft = (new, old) if apart(new, old) > 0 else (old, new)     # type: ignore[arg-type]
            if apart(loud, soft) >= APART_DB:                                  # type: ignore[arg-type]
                self.on, self.off, self.is_on = loud, soft, loud is new
            else:
                self.on, self.off = None, new
        else:
            # A new volume or a new spot for the monitor: it replaces whichever it is nearer to.
            is_on = abs(apart(new, self.on)) <= abs(apart(new, self.off))
            if is_on and apart(new, self.off) >= APART_DB:
                self.retired.append((before, looks))
                self.on, self.is_on, self.fresh = new, True, False
            elif not is_on and apart(self.on, new) >= APART_DB:
                self.retired.append((before, looks))
                self.off, self.is_on = new, False

    def tagged_on(self, seen: Background) -> None:
        """A person said this stretch is the sound machine: that settles what "on" is."""
        if self.off is None and self.on is not None and apart(seen, self.on) >= APART_DB:
            self.off = self.on
        if self.off is not None and apart(seen, self.off) < APART_DB:
            if float(np.mean(np.abs(seen.typical - self.off.typical))) <= SAME_DB or apart(self.off, seen) > 0:
                self.off = None                # what we took for "off" was the machine
        self.on, self.dirty = seen, True
        self.is_on = True if self.off is not None else self.is_on

    def to_json(self) -> dict:
        return {"on": self.on.to_json() if self.on else None, "off": self.off.to_json() if self.off else None}

    @staticmethod
    def from_json(d: Optional[dict]) -> "MachineTracker":
        d = d or {}
        return MachineTracker(on=Background.from_json(d.get("on")), off=Background.from_json(d.get("off")))


def two_backgrounds(samples: list[Background]) -> Optional[tuple[Background, Background]]:
    """(on, off) from quiet stretches taken over a day or more, or None if the
    room does not clearly have two."""
    if len(samples) < 6:
        return None
    order = sorted(samples, key=lambda b: float(np.mean(b.typical)))
    level = np.array([float(np.mean(b.typical)) for b in order])
    # Split where the two sides are tightest around their own middles.
    best, cut = None, 0
    for i in range(3, len(level) - 2):
        cost = float(np.abs(level[:i] - np.median(level[:i])).sum() + np.abs(level[i:] - np.median(level[i:])).sum())
        if best is None or cost < best:
            best, cut = cost, i
    if best is None:
        return None
    soft, loud = order[:cut], order[cut:]

    def middle(group: list[Background]) -> Background:
        return Background(np.median([b.typical for b in group], axis=0), np.median([b.top for b in group], axis=0),
                          float(np.median([b.dbfs for b in group])))
    on, off = middle(loud), middle(soft)
    spread = max(float(np.median(np.abs(level[:cut] - np.median(level[:cut])))),
                 float(np.median(np.abs(level[cut:] - np.median(level[cut:])))))
    gap = apart(on, off)
    return (on, off) if gap >= APART_DB and gap >= 3 * spread else None


def was_on(dbfs: list[float], on_dbfs: float, off_dbfs: float) -> Optional[bool]:
    """Whether the machine was running during a past stretch, from its
    per-second levels: a running machine holds the quietest moments up."""
    if len(dbfs) < 20 or on_dbfs - off_dbfs < APART_DB:
        return None
    return float(np.percentile(dbfs, 15)) >= (on_dbfs + off_dbfs) / 2
