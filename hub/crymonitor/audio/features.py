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
    _steady: int = field(default=0, repr=False)

    def update(self, bands_db: np.ndarray, flux: float, novelty: float, frozen: bool = False) -> None:
        """`frozen` (an event is in progress) blocks ordinary learning so a cry is
        never absorbed, but a long *steady* sound is still adopted as background."""
        if self.bands_db is None:
            self.bands_db = bands_db.copy()
            return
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

    def calibrate(self, frames_db: np.ndarray) -> None:
        """Set the baseline outright from a stretch of sound-machine-only audio."""
        self.bands_db = np.median(frames_db, axis=0)
        self._steady = 0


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

    def process(self, samples: np.ndarray, frozen: bool = False) -> WindowFeatures:
        frames = self.mel.frames_db(samples)
        bands = frames.mean(axis=0)
        # Window-to-window change. Steady noise barely moves; voices swing by several dB.
        flux = 0.0 if self._prev is None else float(np.mean(np.abs(bands - self._prev)))
        self._prev = bands
        nov = self.novelty_of(bands)
        self.baseline.update(bands, flux, nov, frozen)
        return WindowFeatures(dbfs=dbfs(samples), novelty=nov, bands_db=bands, flux=flux)
