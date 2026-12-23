"""Unit tests: wire protocol, audio store, schedules, alert decisions."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import numpy as np

from crymonitor import protocol
from crymonitor.audio.store import RollingAudioStore
from crymonitor.db import UserRoomPrefs
from crymonitor.detect.alerts import alert_probability_threshold, in_schedule, should_notify
from crymonitor.push.base import Alert, ApnsSender


def test_protocol_round_trip():
    pcm = np.arange(480, dtype=np.int16).tobytes()
    pkt = protocol.parse(protocol.build_audio(7, 1234, "wren-a1b2c3", pcm))
    assert isinstance(pkt, protocol.AudioPacket)
    assert (pkt.seq, pkt.timestamp_ms, pkt.pcm) == (7, 1234, pcm)
    assert pkt.node_hash == protocol.fnv1a_32("wren-a1b2c3")
    hb = protocol.parse(protocol.build_heartbeat("wren-a1b2c3", -55, 99, "2.0.0"))
    assert isinstance(hb, protocol.Heartbeat)
    assert (hb.node_id, hb.rssi, hb.uptime_s, hb.fw_version) == ("wren-a1b2c3", -55, 99, "2.0.0")


def test_protocol_rejects_garbage():
    assert protocol.parse(b"") is None
    assert protocol.parse(b"\x00" * 64) is None
    assert protocol.parse(protocol.build_audio(1, 1, "n", b"\x00" * 20)[:-3]) is None


def test_store_round_trip_across_minutes(tmp_path):
    st = RollingAudioStore(tmp_path, 16000, 36)
    t0 = 1_800_000_030.0                      # 30 s into a minute
    data = (np.arange(16000 * 50) % 30000).astype(np.int16)   # 50 s -> crosses the minute
    for i in range(0, data.size, 480):
        st.append(1, data[i:i + 480], t0 + i / 16000)
    got = st.read(1, t0 + 10, t0 + 45)
    assert np.array_equal(got, data[16000 * 10:16000 * 45])
    st.close()                                # everything on disk now
    st2 = RollingAudioStore(tmp_path, 16000, 36)
    assert np.array_equal(st2.read(1, t0 + 10, t0 + 45), data[16000 * 10:16000 * 45])
    assert not st2.read(1, t0 + 500, t0 + 510).any()          # missing audio is silence


def test_store_prunes_old_audio(tmp_path):
    st = RollingAudioStore(tmp_path, 16000, 1)
    st.append(1, np.ones(16000, dtype=np.int16), 1_800_000_000.0)
    st.close()
    assert st.prune(now=1_800_000_000.0 + 1800) == 0
    assert st.prune(now=1_800_000_000.0 + 2 * 3600) == 1
    assert not st.read(1, 1_800_000_000.0, 1_800_000_001.0).any()


def _at(day: int, hh: int, mm: int = 0) -> dt.datetime:
    # 2026-12-21 is a Monday (weekday 0).
    return dt.datetime(2026, 12, 21 + day, hh, mm, tzinfo=ZoneInfo("America/Chicago"))


def test_schedule_windows():
    assert in_schedule([], _at(0, 3))
    night = [{"days": [0, 1, 2, 3, 4], "start": "19:00", "end": "07:00"}]
    assert in_schedule(night, _at(0, 22))            # Monday night
    assert in_schedule(night, _at(1, 3))             # early Tuesday, window started Monday
    assert not in_schedule(night, _at(0, 12))        # Monday noon
    assert in_schedule(night, _at(5, 3))             # early Saturday, started Friday
    assert not in_schedule(night, _at(5, 22))        # Saturday night not included
    nap = [{"days": [5, 6], "start": "13:00", "end": "15:00"}]
    assert in_schedule(nap, _at(5, 14)) and not in_schedule(nap, _at(0, 14))


def _prefs(**kw) -> UserRoomPrefs:
    base = dict(user_id=1, room_id=1, enabled=True, sensitivity=None, min_duration_s=10, tone="default",
                critical=False, schedules=[], realert_minutes=5, snooze_until=0.0)
    base.update(kw)
    return UserRoomPrefs(**base)


def test_should_notify_rules():
    now = _at(0, 22).timestamp()
    t = round(alert_probability_threshold(0.5), 3)
    args = dict(room_sensitivity=0.5, shadow_mode=False, now=now, tz="America/Chicago", last_sent=None)
    assert should_notify(_prefs(), alert_seconds_at={t: 12.0}, **args).notify
    assert should_notify(_prefs(), alert_seconds_at={t: 4.0}, **args).reason == "too_short"
    assert should_notify(_prefs(enabled=False), alert_seconds_at={t: 12.0}, **args).reason == "disabled"
    assert should_notify(_prefs(snooze_until=now + 60), alert_seconds_at={t: 12.0}, **args).reason == "snoozed"
    day_only = [{"days": list(range(7)), "start": "08:00", "end": "18:00"}]
    assert should_notify(_prefs(schedules=day_only), alert_seconds_at={t: 12.0}, **args).reason == "outside_schedule"
    args["shadow_mode"] = True
    assert should_notify(_prefs(), alert_seconds_at={t: 12.0}, **args).reason == "shadow_mode"
    args["shadow_mode"], args["last_sent"] = False, now - 60
    assert should_notify(_prefs(), alert_seconds_at={t: 12.0}, **args).reason == "already_sent"
    args["last_sent"] = now - 600
    assert should_notify(_prefs(), alert_seconds_at={t: 700.0}, **args).notify       # re-alert


def test_higher_sensitivity_needs_less_certainty():
    assert alert_probability_threshold(1.0) < alert_probability_threshold(0.5) < alert_probability_threshold(0.0)
    lo, hi = round(alert_probability_threshold(0.0), 3), round(alert_probability_threshold(1.0), 3)
    secs = {lo: 0.0, hi: 30.0}      # only weakly-confident cry seconds
    now = _at(0, 22).timestamp()
    args = dict(room_sensitivity=0.5, shadow_mode=False, alert_seconds_at=secs, now=now,
                tz="America/Chicago", last_sent=None)
    assert should_notify(_prefs(sensitivity=1.0), **args).notify
    assert not should_notify(_prefs(sensitivity=0.0), **args).notify


def test_apns_payload_shapes(tmp_path):
    a = ApnsSender(tmp_path)
    assert not a.configured()
    p = a.payload(Alert("Room", "Cry", 1, 2, tone="chime", critical=False))
    assert p["aps"]["sound"] == "chime.wav" and p["aps"]["interruption-level"] == "time-sensitive"
    p = a.payload(Alert("Room", "Cry", 1, 2, critical=True))
    assert p["aps"]["sound"] == {"critical": 1, "name": "default", "volume": 1.0}
    assert p["event_id"] == 2


def _feed(fx, audio, sr=16000, hop=0.5, win=1.0):
    """Run audio through the feature extractor the way the pipeline does."""
    out = []
    step, size = int(sr * hop), int(sr * win)
    for i in range(0, len(audio) - size + 1, step):
        out.append(fx.process(audio[i:i + size]).novelty)
    return out


def test_wavering_sound_machine_is_absorbed():
    """A real sound machine swells and fades; it must still become background."""
    from crymonitor.audio.features import FeatureExtractor
    from tests.conftest import sound_machine
    rng = np.random.default_rng(3)
    sr = 16000
    quiet = sound_machine(10, rng, level=0.002)
    t = np.arange(90 * sr) / sr
    swell = 10 ** ((3.0 * np.sin(2 * np.pi * 0.3 * t)) / 20)      # +/- 3 dB about three times a second
    machine = sound_machine(90, rng, level=0.05) * swell
    fx = FeatureExtractor(sr)
    _feed(fx, quiet)
    nov = _feed(fx, machine)
    assert max(nov[:20]) > 10                      # it is clearly a new sound at first
    assert max(nov[-40:]) < 4.0, max(nov[-40:])    # after a minute it no longer opens events


def test_crying_over_the_sound_machine_is_not_absorbed():
    """Cries come with gaps for breath, so the room's floor stays at the machine."""
    from crymonitor.audio.features import FeatureExtractor
    from tests.conftest import cry, sound_machine
    rng = np.random.default_rng(4)
    sr = 16000
    fx = FeatureExtractor(sr)
    _feed(fx, sound_machine(60, rng, level=0.02))
    total = 90
    mix = sound_machine(total, rng, level=0.02)
    burst, gap = int(1.4 * sr), int(0.7 * sr)
    i = 0
    while i + burst < len(mix):
        mix[i:i + burst] += cry(1.4, level=0.2)[:burst]
        i += burst + gap
    nov = _feed(fx, mix)
    assert max(nov[-20:]) > 8.0, max(nov[-20:])    # still stands well clear after 90 s of crying


def test_hub_announces_every_address():
    """WiFi and cable can both be up; the announcement must carry both."""
    import socket
    from crymonitor import main
    info = main._service_info(["192.168.1.20", "192.168.1.31"], "abc123", True)
    assert [socket.inet_ntoa(a) for a in info.addresses] == ["192.168.1.20", "192.168.1.31"]
    assert info.server == "wren-abc123.local."


def _drop_packets(audio, rng, share, sr=16000):
    """Zero out 100 ms chunks the way the hub fills packets lost on weak WiFi."""
    out = audio.copy()
    chunk = sr // 10
    for i in range(0, out.size - chunk, chunk):
        if rng.random() < share:
            out[i:i + chunk] = 0
    return out


def test_dropped_audio_does_not_drag_the_profile_to_silence():
    """Weak WiFi loses packets; the gaps are silence and must teach nothing."""
    from crymonitor.audio.features import FeatureExtractor
    from tests.conftest import sound_machine
    rng = np.random.default_rng(5)
    sr = 16000
    fx = FeatureExtractor(sr)
    _feed(fx, sound_machine(60, rng, level=0.03))
    clean = float(fx.baseline.bands_db.mean())
    nov = _feed(fx, _drop_packets(sound_machine(180, rng, level=0.03), rng, 0.3))
    assert abs(float(fx.baseline.bands_db.mean()) - clean) < 3.0
    assert max(nov[-60:]) < 4.0, max(nov[-60:])    # the machine itself still opens no events


def test_profile_learned_from_silence_is_thrown_out():
    """A hub that already learned silence (older version) recovers by itself."""
    from crymonitor.audio.features import Baseline, FeatureExtractor
    from tests.conftest import sound_machine
    rng = np.random.default_rng(6)
    sr = 16000
    fx = FeatureExtractor(sr, Baseline(bands_db=np.full(32, -110.0)))
    nov = _feed(fx, _drop_packets(sound_machine(90, rng, level=0.03), rng, 0.2))
    assert float(fx.baseline.bands_db.mean()) > -90
    assert max(nov[-40:]) < 4.0, max(nov[-40:])

