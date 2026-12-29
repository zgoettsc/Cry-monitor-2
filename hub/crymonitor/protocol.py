"""UDP wire format shared with firmware/src/main.cpp.

Audio packet (little-endian):
  u32 magic "CRM2" | u32 seq | u64 ms since boot | u32 samples | u32 node_hash | i16[samples]
Heartbeat packet:
  u32 magic^0x80000000 | u32 node_hash | char node_id[32] | i32 rssi | u32 uptime_s | char fw[16]
  then, from monitors that have it: u8 mics delivering | u8 mics fitted | u8 last restart reason | u8 0

node_hash is FNV-1a of the node id ("wren-a1b2c3"), so audio packets stay small.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Optional, Union

AUDIO_MAGIC = 0x43524D32
HEARTBEAT_MAGIC = AUDIO_MAGIC ^ 0x80000000
# The hub answers every check-in with this, so a monitor can tell it is being heard.
ACK = struct.pack("<I", AUDIO_MAGIC ^ 0x40000000)
_AUDIO = struct.Struct("<IIQII")
_HEART = struct.Struct("<II32siI16s")
_HEART_MORE = struct.Struct("<BBBB")
# Why a monitor last started, as it reports it (see RestartReason in the firmware).
RESTART_REASONS = {1: "power was connected", 2: "a software update", 3: "the hub stopped answering",
                   4: "WiFi was lost", 5: "the microphone stalled", 6: "a program crash",
                   7: "the program hung", 8: "the power supply dipped", 9: "WiFi setup was reset"}


@dataclass
class AudioPacket:
    seq: int
    timestamp_ms: int
    node_hash: int
    pcm: bytes


@dataclass
class Heartbeat:
    node_hash: int
    node_id: str
    rssi: int
    uptime_s: int
    fw_version: str
    mics_ok: Optional[int] = None       # microphones delivering sound now (None = an older monitor)
    mics_fitted: Optional[int] = None   # microphones this monitor has ever heard from
    restart_reason: Optional[int] = None


def fnv1a_32(s: str) -> int:
    h = 0x811C9DC5
    for ch in s.encode():
        h = ((h ^ ch) * 0x01000193) & 0xFFFFFFFF
    return h


def _cstr(b: bytes) -> str:
    return b.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def parse(packet: bytes) -> Optional[Union[AudioPacket, Heartbeat]]:
    """Parse a datagram; malformed packets return None (never raise)."""
    if len(packet) < 4:
        return None
    magic = struct.unpack_from("<I", packet)[0]
    if magic == AUDIO_MAGIC and len(packet) >= _AUDIO.size:
        _, seq, ts, n, h = _AUDIO.unpack_from(packet)
        pcm = packet[_AUDIO.size:_AUDIO.size + n * 2]
        return AudioPacket(seq, ts, h, pcm) if len(pcm) == n * 2 and n > 0 else None
    if magic == HEARTBEAT_MAGIC and len(packet) >= _HEART.size:
        _, h, nid, rssi, up, fw = _HEART.unpack_from(packet)
        hb = Heartbeat(h, _cstr(nid), rssi, up, _cstr(fw))
        if len(packet) >= _HEART.size + _HEART_MORE.size:
            hb.mics_ok, hb.mics_fitted, hb.restart_reason, _ = _HEART_MORE.unpack_from(packet, _HEART.size)
        return hb
    return None


def build_audio(seq: int, ts_ms: int, node_id: str, pcm: bytes) -> bytes:
    return _AUDIO.pack(AUDIO_MAGIC, seq, ts_ms, len(pcm) // 2, fnv1a_32(node_id)) + pcm


def build_heartbeat(node_id: str, rssi: int, uptime_s: int, fw: str,
                    more: Optional[tuple[int, int, int]] = None) -> bytes:
    out = _HEART.pack(HEARTBEAT_MAGIC, fnv1a_32(node_id), node_id.encode()[:31], rssi, uptime_s,
                      fw.encode()[:15])
    return out if more is None else out + _HEART_MORE.pack(*more, 0)
