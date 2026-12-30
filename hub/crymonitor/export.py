"""One file with every clip the family has tagged, for working on the detector.

Holds only tagged stretches (long ones cut to their first 30 seconds), numbered
rooms instead of names, and what is needed to repeat the hub's own test: the
kind each was tagged as, which night, and the room's two backgrounds."""

from __future__ import annotations

import json
import tempfile
import zipfile
from pathlib import Path

import soundfile as sf

from .config import CLASSES, VERSION
from .db import Label, get_setting, session
from .detect.levels import night_of
from .detect.second_ear import RESULTS_KEY

MAX_SECONDS = 30


def build(pipeline, tz: str = "America/Chicago") -> Path:
    out = Path(tempfile.mkstemp(prefix="wren-clips-", suffix=".zip")[1])
    clips = []
    with session() as s, zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z, \
            tempfile.TemporaryDirectory() as tmp:
        ear = get_setting(s, RESULTS_KEY) or {}
        nights: dict[str, int] = {}
        rooms = set()
        for lab in s.query(Label).order_by(Label.start_ts).all():
            if not lab.audio_path or not Path(lab.audio_path).exists():
                continue
            x, sr = sf.read(lab.audio_path, dtype="int16")
            name = f"{lab.id:05d}.flac"
            piece = Path(tmp) / name
            sf.write(piece, x[: MAX_SECONDS * sr], sr, format="FLAC", subtype="PCM_16")
            z.write(piece, f"clips/{name}")
            piece.unlink()
            rooms.add(lab.room_id)
            night = nights.setdefault(night_of(lab.start_ts, tz), len(nights) + 1)
            on = pipeline.machine_was_on(s, lab.room_id, lab.start_ts, lab.end_ts) if pipeline is not None else None
            clips.append({"file": name, "room": lab.room_id, "kind": lab.cls, "night": night, "machine_on": on,
                          "seconds": round(lab.end_ts - lab.start_ts, 1), "second_ear": ear.get(str(lab.id))})
        z.writestr("clips.json", json.dumps({
            "hub": VERSION, "kinds": list(CLASSES), "clips": clips,
            "rooms": {str(r): get_setting(s, f"machine:{r}") for r in sorted(rooms)},
            "earlier_levels": {str(r): get_setting(s, f"machine_history:{r}") or [] for r in sorted(rooms)}}, indent=1))
    return out
