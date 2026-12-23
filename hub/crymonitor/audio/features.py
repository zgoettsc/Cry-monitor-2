"""Spectral features and the sound-machine baseline.

The monitor and the sound machine both sit still, so the room's steady sound
has a stable spectrum. We learn that spectrum per room (the "baseline") and
score every window by how far it rises above it (the "novelty", in dB). A cry
over a sound machine is a large novelty in the 300 Hz - 5 kHz bands even when
the overall loudness barely moves.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from collections import deque

import numpy as np

N_BANDS = 32
F_MIN, F_MAX = 100.0, 7500.0
# Bands that matter for voices; novelty is measured here.
VOICE_LO, VOICE_HI = 250.0, 5500.0


def _mel(f: np.ndarray | float) -> np.ndarray | float:
    return 2595.0 * np.log10(1.0 + np.asarray(f) / 700.0)


def _inv_mel(m: np.ndarray) -> np.ndarray:
    return 700.0 * (10.0 ** (m / 2595.0) - 1.0)


class MelBands:
    """Log-mel band energies (dB) for a fixed window length."""

    def __init__(self, sample_rate: int = 16000, n_fft: int = 1024) -> None:
        self.sr, self.n_fft = sample_rate, n_fft
        edges = _inv_mel(np.linspace(_mel(F_MIN), _mel(F_MAX), N_BANDS + 2))
        freqs = np.fft.rfftfreq(n_fft, 1.0 / sample_rate)
        fb = np.zeros((N_BANDS, freqs.size))
        for i in range(N_BANDS):
            lo, mid, hi = edges[i], edges[i + 1], edges[i + 2]
            up = (freqs - lo) / max(mid - lo, 1e-9)
            down = (hi - freqs) / max(hi - mid, 1e-9)
            fb[i] = np.clip(np.minimum(up, down), 0.0, None)
        self._fb = fb
        self.centers = edges[1:-1]
        self.voice_mask = (self.centers >= VOICE_LO) & (self.centers <= VOICE_HI)
        self._win = np.hanning(n_fft)

    def frames_db(self, samples: np.ndarray) -> np.ndarray:
        """Return [n_frames, N_BANDS] band energies in dB (hop = n_fft/2)."""
        hop = self.n_fft // 2
        if samples.size < self.n_fft:
            samples = np.pad(samples, (0, self.n_fft - samples.size))
        n = 1 + (samples.size - self.n_fft) // hop
        idx = np.arange(self.n_fft)[None, :] + hop * np.arange(n)[:, None]
        spec = np.abs(np.fft.rfft(samples[idx] * self._win, axis=1)) ** 2
        return 10.0 * np.log10(spec @ self._fb.T + 1e-12)

    def heard_frames_db(self, samples: np.ndarray) -> np.ndarray:
        """frames_db without the frames that are missing audio. A dropped
        network packet is filled with exact zeros, which a real microphone
        never produces, so a frame that is mostly zeros is a gap, not quiet."""
        frames = self.frames_db(samples)
        hop = self.n_fft // 2
        if samples.size < self.n_fft:
            samples = np.pad(samples, (0, self.n_fft - samples.size))
        idx = np.arange(self.n_fft)[None, :] + hop * np.arange(frames.shape[0])[:, None]
        missing = (samples[idx] == 0).mean(axis=1) > 0.5
        return frames[~missing]


def dbfs(samples: np.ndarray) -> float:
    if samples.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))
    return -120.0 if rms < 1e-6 else float(20.0 * np.log10(rms))


@dataclass
class WindowFeatures:
    dbfs: float
    novelty: float            # dB above baseline in the voice bands (0 = nothing new)
    bands_db: np.ndarray      # mean band energies of this window
    flux: float               # window-to-window spectral change (dB); low = steady noise


# A profile this low can only have been learned from zero-filled gaps.
POISONED_DB = -100.0


@dataclass
class Baseline:
    """Tracks one room's steady background spectrum.

    Rules:
      - Quiet-relative-to-baseline windows pull the baseline toward them
        quickly (the room got quieter, or we are just listening to the machine).
      - Louder windows pull it up very slowly, so a cry is not absorbed.
      - If something louder has been *steady* (low flux) for a while, it is a
        new background (sound machine switched on / volume changed), so adopt it.
    """

    bands_db: Optional[np.ndarray] = None
    fast: float = 0.10          # per-window blend when at/below baseline
    slow: float = 0.0015        # per-window blend when above baseline
    steady_flux_db: float = 1.5
    steady_windows_to_adopt: int = 40   # 20 s of steady louder sound at 0.5 s hop
    floor_windows: int = 60             # 30 s of history for the "quietest level held" test
    floor_lift_db: float = 3.0          # how far the floor must rise before it is the new background
    _steady: int = field(default=0, repr=False)
    _hist: deque = field(default_factory=lambda: deque(maxlen=60), repr=False)
    _calm: deque = field(default_factory=lambda: deque(maxlen=60), repr=False)

    def update(self, bands_db: np.ndarray, flux: float, novelty: float, frozen: bool = False,
               allow_adopt: bool = True) -> None:
        """`frozen` (an event is in progress) blocks ordinary learning so a cry is
        never absorbed, but a long steady or floor-raising sound is still adopted
        as background, unless `allow_adopt` is False (the event sounds like a
        voice, so it must never become background however long it lasts)."""
        if self.bands_db is None or float(np.mean(self.bands_db)) < POISONED_DB:
            # Nothing learned yet, or a profile learned from dropped audio
            # (silence) by an older version: start again from what is heard now.
            self.bands_db = bands_db.copy()
            self._hist.clear()
            self._calm.clear()
            return
        if self._adopt_raised_floor(bands_db, allow_adopt):
            return
        if not frozen and self._follow_calm(bands_db):
            return
        # The strict test below still applies to voice-like events: a sound that
        # barely changes from one half second to the next is never a voice.
        if novelty > 3.0 and flux < self.steady_flux_db:
            self._steady += 1
        else:
            self._steady = max(0, self._steady - 2)
        if self._steady >= self.steady_windows_to_adopt:
            rate = np.full_like(bands_db, 0.25)
        elif frozen:
            return
        else:
            rate = np.where(bands_db <= self.bands_db, self.fast, self.slow)
        self.bands_db = self.bands_db + rate * (bands_db - self.bands_db)

    def _follow_calm(self, bands_db: np.ndarray) -> bool:
        """With no event open, sit near the top of what the background itself
        does (its 85th percentile over the last 30 s), so a machine that swells
        and fades does not poke above the baseline on every swell."""
        self._calm.append(bands_db)
        if len(self._calm) < self._calm.maxlen:
            return False
        calm = np.stack(self._calm)
        low = np.percentile(calm, 20, axis=0)
        target = low + np.minimum(np.percentile(calm, 85, axis=0) - low, 6.0)
        self.bands_db = self.bands_db + 0.10 * (target - self.bands_db)
        return True

    def _adopt_raised_floor(self, bands_db: np.ndarray, allow: bool = True) -> bool:
        """A real sound machine wavers too much for the 'steady' test above, so
        also watch the quietest level the room has held over the last 30 s.
        A machine lifts that floor and keeps it up; a cry does not, because of
        the gaps between cries. When the floor is well above the baseline, the
        baseline follows it. Returns True if it adopted on this window."""
        if self._hist.maxlen != self.floor_windows:
            self._hist = deque(self._hist, maxlen=self.floor_windows)
        self._hist.append(bands_db)
        if not allow or len(self._hist) < self.floor_windows:
            return False
        hist = np.stack(self._hist)
        floor = np.percentile(hist, 20, axis=0)
        lift = floor - self.bands_db
        if np.sort(lift)[-4:].mean() < self.floor_lift_db:
            return False
        # Aim near the top of the machine's own swell, but never more than 6 dB
        # above the floor, so something loud on top of it cannot drag it up.
        target = floor + np.minimum(np.percentile(hist, 85, axis=0) - floor, 6.0)
        self.bands_db = np.where(target > self.bands_db,
                                 self.bands_db + 0.25 * (target - self.bands_db), self.bands_db)
        return True

    def calibrate(self, frames_db: np.ndarray) -> None:
        """Set the baseline outright from a stretch of sound-machine-only audio."""
        self.bands_db = np.median(frames_db, axis=0)
        self._steady = 0
        self._hist.clear()
        self._calm.clear()


class FeatureExtractor:
    """Per-room feature computation with its own baseline."""

    def __init__(self, sample_rate: int = 16000, baseline: Optional[Baseline] = None) -> None:
        self.mel = MelBands(sample_rate)
        self.baseline = baseline or Baseline()
        self._prev: Optional[np.ndarray] = None

    def novelty_of(self, bands_db: np.ndarray) -> float:
        if self.baseline.bands_db is None:
            return 0.0
        diff = bands_db - self.baseline.bands_db
        # Broad: a cry lights up many voice bands (80th percentile).
        broad = np.percentile(diff[self.mel.voice_mask], 80)
        # Narrow: snores, moans and hums raise only a few bands, often low ones.
        narrow = np.sort(diff)[-4:].mean() - 3.0
        return float(max(0.0, broad, narrow))

    def process(self, samples: np.ndarray, frozen: bool = False, allow_adopt: bool = True) -> WindowFeatures:
        all_frames = self.mel.frames_db(samples)
        frames = self.mel.heard_frames_db(samples)
        if frames.shape[0] * 2 < all_frames.shape[0]:
            # Most of this window never arrived. Judge it by what did, but
            # learn nothing from it and do not let it count as a change.
            if frames.shape[0] == 0:
                bands = self._prev if self._prev is not None else all_frames.mean(axis=0)
                return WindowFeatures(dbfs=dbfs(samples), novelty=0.0, bands_db=bands, flux=0.0)
            bands = frames.mean(axis=0)
            return WindowFeatures(dbfs=dbfs(samples), novelty=self.novelty_of(bands), bands_db=bands, flux=0.0)
        bands = frames.mean(axis=0)
        # Window-to-window change. Steady noise barely moves; voices swing by several dB.
        flux = 0.0 if self._prev is None else float(np.mean(np.abs(bands - self._prev)))
        self._prev = bands
        nov = self.novelty_of(bands)
        self.baseline.update(bands, flux, nov, frozen, allow_adopt)
        return WindowFeatures(dbfs=dbfs(samples), novelty=nov, bands_db=bands, flux=flux)
