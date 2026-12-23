"""Per-room ring buffer + 1-second sliding window assembler.

Firmware sends ~100ms PCM chunks over UDP. We need 1-second windows with
500ms hop (50% overlap) for ML inference. This module owns that reassembly
and yields windows as they become ready.

Packet loss handling: if a sequence gap is detected we pad with zeros so
timing stays consistent rather than letting windows drift. For a family
monitor, dropping 100ms of audio into silence is fine — the overlapping
windows mean the next one catches up.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass

import numpy as np

log = logging.getLogger(__name__)


@dataclass
class AudioWindow:
    """A fixed-size PCM window ready for inference."""

    room_id: str
    samples: np.ndarray        # float32 in [-1, 1]
    start_timestamp_ms: int    # ESP32-side timestamp (monotonic since boot)
    server_recv_ts: float      # server wall-clock time (time.time())


class RingBuffer:
    """Assembles 100ms UDP chunks into overlapping inference windows.

    Each room has one RingBuffer. Call `feed()` for each incoming audio
    packet; it yields 0 or more windows depending on how much new audio
    has been buffered.
    """

    def __init__(
        self,
        room_id: str,
        sample_rate: int,
        window_samples: int,
        hop_samples: int,
        expected_chunk_samples: int,
    ) -> None:
        self.room_id = room_id
        self.sample_rate = sample_rate
        self.window_samples = window_samples
        self.hop_samples = hop_samples
        self.expected_chunk_samples = expected_chunk_samples
        self._buf = np.zeros(window_samples * 4, dtype=np.int16)  # 4s circular
        self._write_pos = 0          # how many int16 samples ever written
        self._last_emit_pos = 0      # write_pos at last window emission
        self._last_seq: int | None = None
        self._last_timestamp_ms = 0
        self.got_chunks = 0          # packets received since the hub started
        self.lost_chunks = 0         # packets that never arrived (filled with silence)

    def feed(self, seq: int, timestamp_ms: int, pcm: bytes, recv_ts: float) -> list[AudioWindow]:
        """Add one incoming packet. Return any ready windows."""
        samples = np.frombuffer(pcm, dtype=np.int16)

        # Handle sequence gaps by inserting silence padding so timing is stable.
        if self._last_seq is not None:
            gap = seq - self._last_seq - 1
            if gap > 0 and gap < 50:  # tolerate up to ~5s of loss; beyond that, resync
                pad = np.zeros(gap * self.expected_chunk_samples, dtype=np.int16)
                self._write(pad)
                self.lost_chunks += gap
            elif gap >= 50:
                log.warning("Massive packet gap in room %s (gap=%d); resyncing", self.room_id, gap)
                self._last_emit_pos = self._write_pos  # drop old context

        self._write(samples)
        self.got_chunks += 1
        self._last_seq = seq
        self._last_timestamp_ms = timestamp_ms

        return self._drain_windows(recv_ts)

    def _write(self, samples: np.ndarray) -> None:
        n = len(samples)
        buf_len = len(self._buf)
        # Grow buffer if a burst of padding would overflow it.
        if n + (self._write_pos - self._last_emit_pos) > buf_len:
            new_len = max(buf_len * 2, buf_len + n)
            new = np.zeros(new_len, dtype=np.int16)
            # Preserve the tail (the last `window_samples` samples worth)
            preserved = self._buf[-(self._write_pos % buf_len):] if self._write_pos < buf_len else self._buf
            new[: len(preserved)] = preserved
            self._buf = new
            buf_len = new_len
        start = self._write_pos % buf_len
        end = start + n
        if end <= buf_len:
            self._buf[start:end] = samples
        else:
            first = buf_len - start
            self._buf[start:] = samples[:first]
            self._buf[: end - buf_len] = samples[first:]
        self._write_pos += n

    def _drain_windows(self, recv_ts: float) -> list[AudioWindow]:
        out: list[AudioWindow] = []
        while self._write_pos - self._last_emit_pos >= self.window_samples:
            # The window we want is the LAST `window_samples` ending at
            # `self._last_emit_pos + window_samples`.
            end_pos = self._last_emit_pos + self.window_samples
            buf_len = len(self._buf)
            start = (end_pos - self.window_samples) % buf_len
            end = end_pos % buf_len
            if start < end:
                frame = self._buf[start:end].copy()
            else:
                frame = np.concatenate((self._buf[start:], self._buf[:end]))
            float_frame = frame.astype(np.float32) / 32768.0
            out.append(
                AudioWindow(
                    room_id=self.room_id,
                    samples=float_frame,
                    start_timestamp_ms=self._last_timestamp_ms,
                    server_recv_ts=recv_ts,
                )
            )
            self._last_emit_pos += self.hop_samples
        return out
