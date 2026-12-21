"""Ring-buffer window-assembler tests."""

from __future__ import annotations

import numpy as np

from crymonitor.audio.ring_buffer import RingBuffer


def _pcm(n: int, value: int = 0) -> bytes:
    return np.full(n, value, dtype=np.int16).tobytes()


def test_emits_window_after_enough_chunks():
    rb = RingBuffer(
        room_id="r",
        sample_rate=16000,
        window_samples=16000,          # 1 sec
        hop_samples=8000,              # 500ms hop
        expected_chunk_samples=1600,   # 100ms chunks
    )
    # 10 chunks of 1600 samples each == 16000 samples == one window.
    emitted: list = []
    for i in range(10):
        emitted.extend(rb.feed(seq=i, timestamp_ms=i * 100, pcm=_pcm(1600, 1), recv_ts=0.0))
    assert len(emitted) == 1
    assert emitted[0].samples.shape[0] == 16000
    assert emitted[0].samples.dtype == np.float32


def test_hop_advances_correctly():
    rb = RingBuffer("r", 16000, 16000, 8000, 1600)
    emitted: list = []
    # Feed enough for 3 windows (1s + 0.5s + 0.5s = 2s of audio -> 3 overlapping windows)
    for i in range(20):
        emitted.extend(rb.feed(i, i * 100, _pcm(1600, 2), 0.0))
    # With 500ms hop, windows emit at 1s, 1.5s, and 2s marks.
    assert len(emitted) == 3


def test_gap_is_padded_with_silence():
    rb = RingBuffer("r", 16000, 16000, 8000, 1600)
    emitted: list = []
    for i in range(5):
        emitted.extend(rb.feed(i, i * 100, _pcm(1600, 100), 0.0))
    # Drop 3 packets (seq 5, 6, 7) then resume at 8.
    emitted.extend(rb.feed(8, 800, _pcm(1600, 100), 0.0))
    for i in range(9, 12):
        emitted.extend(rb.feed(i, i * 100, _pcm(1600, 100), 0.0))
    # With silence padding, we should still have emitted at least one window.
    assert len(emitted) >= 1
