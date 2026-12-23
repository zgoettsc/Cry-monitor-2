"""Rolling audio store.

Every room's audio is written continuously as one FLAC file per minute:
    <audio_dir>/<room_id>/<YYYYMMDD>/<HHMM>.flac     (UTC)
Files older than the retention window are pruned. Anything a person tags is
copied out to the permanent labeled store before it can expire.
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import shutil
import time
from pathlib import Path
from typing import Optional

import numpy as np
import soundfile as sf

log = logging.getLogger(__name__)


def _minute_path(root: Path, room_id: int, minute: int) -> Path:
    t = dt.datetime.fromtimestamp(minute * 60, dt.timezone.utc)
    return root / str(room_id) / t.strftime("%Y%m%d") / (t.strftime("%H%M") + ".flac")


class RollingAudioStore:
    """The minute being recorded lives in memory and is written when it ends,
    so a reader never touches a half-written file. A power cut loses at most
    the current minute."""

    def __init__(self, root: Path, sample_rate: int = 16000, retention_hours: int = 36) -> None:
        self.root, self.sr, self.retention_hours = Path(root), sample_rate, retention_hours
        self._per_min = 60 * sample_rate
        # room_id -> (minute index, buffer, samples filled)
        self._cur: dict[int, tuple[int, np.ndarray, int]] = {}

    def _finish(self, room_id: int) -> None:
        cur = self._cur.pop(room_id, None)
        if cur is None or cur[2] == 0:
            return
        minute, buf, filled = cur
        path = _minute_path(self.root, room_id, minute)
        data = buf[:filled]
        if path.exists():  # restarted mid-minute: keep the earlier part
            try:
                old, _ = sf.read(str(path), dtype="int16")
                if old.size > filled:
                    data = old
                else:
                    quiet = ~np.any(data[:old.size])
                    if quiet:
                        data = np.concatenate([old, data[old.size:]])
            except Exception:  # noqa: BLE001
                pass
        save_flac(path, data, self.sr)

    def append(self, room_id: int, pcm: np.ndarray, ts: Optional[float] = None) -> None:
        """Append int16 samples whose first sample was captured at `ts`."""
        ts = time.time() if ts is None else ts
        while pcm.size:
            minute = int(ts // 60)
            cur = self._cur.get(room_id)
            if cur is None or cur[0] != minute:
                self._finish(room_id)
                cur = (minute, np.zeros(self._per_min, dtype=np.int16), 0)
            _, buf, filled = cur
            # If we are behind wall-clock (packet loss, late start) leave silence.
            filled = max(filled, min(self._per_min, int(round((ts - minute * 60) * self.sr))))
            take = pcm[: self._per_min - filled]
            buf[filled:filled + take.size] = take
            filled += take.size
            self._cur[room_id] = (minute, buf, filled)
            pcm = pcm[take.size:]
            ts = minute * 60 + filled / self.sr
            if filled >= self._per_min:
                self._finish(room_id)

    def close(self) -> None:
        for room_id in list(self._cur):
            self._finish(room_id)

    def _minute(self, room_id: int, minute: int) -> Optional[np.ndarray]:
        cur = self._cur.get(room_id)
        if cur is not None and cur[0] == minute:
            return cur[1][:cur[2]]
        path = _minute_path(self.root, room_id, minute)
        if not path.exists():
            return None
        try:
            data, _ = sf.read(str(path), dtype="int16")
            return data
        except Exception:  # noqa: BLE001
            return None

    def read(self, room_id: int, start_ts: float, end_ts: float) -> np.ndarray:
        """Return int16 samples for [start_ts, end_ts). Missing audio is silence."""
        n = max(0, int(round((end_ts - start_ts) * self.sr)))
        out = np.zeros(n, dtype=np.int16)
        for minute in range(int(start_ts // 60), int((end_ts - 1e-9) // 60) + 1):
            data = self._minute(room_id, minute)
            if data is None:
                continue
            file_start = minute * 60
            src0 = max(0, int(round((start_ts - file_start) * self.sr)))
            dst0 = max(0, int(round((file_start - start_ts) * self.sr)))
            k = min(data.size - src0, n - dst0)
            if k > 0:
                out[dst0:dst0 + k] = data[src0:src0 + k]
        return out

    def prune(self, now: Optional[float] = None, max_used: float = 0.80) -> int:
        """Delete audio older than the retention window, then, if the disk is
        still more than `max_used` full, the oldest audio until it is not.
        Tagged clips live elsewhere and are never touched. Returns files removed."""
        now = time.time() if now is None else now
        cutoff_min = int((now - self.retention_hours * 3600) // 60)
        if not self.root.exists():
            return 0
        files: list[tuple[int, Path]] = []
        for room_dir in self.root.iterdir():
            if not room_dir.is_dir():
                continue
            for day_dir in room_dir.iterdir():
                for f in day_dir.glob("*.flac"):
                    try:
                        t = dt.datetime.strptime(day_dir.name + f.stem, "%Y%m%d%H%M").replace(
                            tzinfo=dt.timezone.utc)
                    except ValueError:
                        continue
                    files.append((int(t.timestamp() // 60), f))
        files.sort(key=lambda x: x[0])
        removed = 0
        for minute, f in files:
            too_old = minute < cutoff_min
            if not too_old and self._used_fraction() <= max_used:
                break
            f.unlink(missing_ok=True)
            removed += 1
        for room_dir in self.root.iterdir():
            if room_dir.is_dir():
                for day_dir in room_dir.iterdir():
                    if day_dir.is_dir() and not any(day_dir.iterdir()):
                        shutil.rmtree(day_dir, ignore_errors=True)
        return removed

    def _used_fraction(self) -> float:
        u = shutil.disk_usage(self.root)
        return u.used / u.total if u.total else 0.0


def wav_bytes(pcm: np.ndarray, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, pcm, sample_rate, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def save_flac(path: Path, pcm: np.ndarray, sample_rate: int = 16000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), pcm, sample_rate, format="FLAC", subtype="PCM_16")
