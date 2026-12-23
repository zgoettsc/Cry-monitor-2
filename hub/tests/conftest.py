"""Shared fixtures: an in-memory hub with synthetic audio and a fake sound model."""

from __future__ import annotations

import numpy as np
import pytest

from crymonitor import db as dbmod
from crymonitor.audio.features import MelBands
from crymonitor.audio.store import RollingAudioStore
from crymonitor.config import CLASSES, settings
from crymonitor.pipeline import Pipeline

SR = 16000


def sound_machine(seconds: float, rng: np.random.Generator, level: float = 0.05) -> np.ndarray:
    """Pink-ish steady noise, like a sound machine."""
    n = int(seconds * SR)
    spec = np.fft.rfft(rng.standard_normal(n))
    spec /= np.sqrt(np.arange(1, spec.size + 1))
    x = np.fft.irfft(spec, n)
    return (x / x.std() * level).astype(np.float32)


def cry(seconds: float, f0: float = 450.0, level: float = 0.08) -> np.ndarray:
    """Harmonic wail with a breath gap each ~1.4 s."""
    t = np.arange(int(seconds * SR)) / SR
    f = f0 * (1 + 0.08 * np.sin(2 * np.pi * 0.7 * t))
    phase = 2 * np.pi * np.cumsum(f) / SR
    x = sum(np.sin(k * phase) / k for k in range(1, 7))
    env = (np.sin(2 * np.pi * t / 1.4) > -0.6).astype(float)
    return (x * env * level).astype(np.float32)


def snore(seconds: float, level: float = 0.06) -> np.ndarray:
    """Low rumbling bursts."""
    rng = np.random.default_rng(7)
    t = np.arange(int(seconds * SR)) / SR
    x = np.sin(2 * np.pi * 110 * t) + 0.6 * np.sin(2 * np.pi * 300 * t) + 0.3 * rng.standard_normal(t.size)
    env = (np.sin(2 * np.pi * t / 3.0) > 0.2).astype(float)
    return (x * env * level).astype(np.float32)


class FakeEmbedder:
    """Stands in for YAMNet: embedding = band energies tiled to 1024 numbers;
    scores light up 'Baby cry' for harmonic mid-band sound, 'Snoring' for low."""

    class_names = ["Speech", "Baby cry, infant cry", "Snoring", "White noise"]

    def __init__(self) -> None:
        self.mel = MelBands(SR)

    def run(self, waveform):
        bands = self.mel.frames_db(waveform).mean(axis=0)
        emb = np.tile(bands, 32)
        spec = np.abs(np.fft.rfft(waveform))
        f = np.fft.rfftfreq(waveform.size, 1 / SR)
        low = spec[(f > 80) & (f < 350)].max()
        mid = spec[(f > 380) & (f < 3000)].max()
        scores = np.zeros(4)
        if mid > low:
            scores[1] = 0.9
        else:
            scores[2] = 0.9
        return emb, scores


class FakePusher:
    def __init__(self) -> None:
        self.sent = []

    def configured(self) -> bool:
        return True

    def send(self, platform, token, sandbox, alert) -> bool:
        self.sent.append((token, alert))
        return True


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture()
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    settings.ensure_dirs()
    # A real database file, as on the hub: an in-memory one shares a single
    # connection and so can never show two writers blocking each other.
    dbmod.init_db(f"sqlite:///{tmp_path / 'hub.db'}")
    clock, pusher, emb = Clock(), FakePusher(), FakeEmbedder()
    store = RollingAudioStore(settings.audio_dir, SR, 36)
    pipe = Pipeline(emb, emb.class_names, pusher, store=store, clock=clock)
    return pipe, clock, pusher


def feed(pipe: Pipeline, clock: Clock, room_id: int, audio: np.ndarray) -> None:
    """Push audio through the analysis path in 0.5 s hops, advancing the clock."""
    win, hop = settings.window_samples, settings.hop_samples
    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
    start = clock.t
    pipe.store.append(room_id, pcm, start)
    for i in range(0, audio.size - win + 1, hop):
        clock.t = start + (i + win) / SR
        pipe.process_window(room_id, audio[i:i + win], clock.t)
    clock.t = start + audio.size / SR
