"""End-to-end detection on synthetic audio."""

from __future__ import annotations

import numpy as np

from crymonitor.db import Event, Label, PushDevice, Room, TracePoint, User, UserRoomPrefs, session
from crymonitor.detect import train as trainer

from .conftest import SR, cry, feed, snore, sound_machine


def _setup(pipe, shadow=False):
    with session() as s:
        s.add(Room(id=1, name="Bedroom", shadow_mode=shadow))
        s.add(User(id=1, google_sub="u1", email="a@b.c", role="owner"))
        s.flush()
        s.add(PushDevice(user_id=1, token="tok"))
        s.add(UserRoomPrefs(user_id=1, room_id=1, min_duration_s=5))
        s.commit()
    pipe.refresh()


def _events():
    with session() as s:
        return s.query(Event).order_by(Event.start_ts).all()


def test_sound_machine_alone_never_triggers(hub):
    pipe, clock, pusher = hub
    _setup(pipe)
    feed(pipe, clock, 1, sound_machine(120, np.random.default_rng(0)))
    assert _events() == []
    assert pusher.sent == []
    with session() as s:
        assert s.query(TracePoint).count() > 100          # the graph still records


def test_cry_over_sound_machine_alerts_once(hub):
    pipe, clock, pusher = hub
    _setup(pipe)
    rng = np.random.default_rng(1)
    feed(pipe, clock, 1, sound_machine(60, rng))
    feed(pipe, clock, 1, sound_machine(20, rng) + cry(20))
    feed(pipe, clock, 1, sound_machine(15, rng))
    evs = _events()
    assert len(evs) == 1
    ev = evs[0]
    assert ev.cls == "cry" and ev.alerted and ev.would_alert
    assert 15 <= ev.end_ts - ev.start_ts <= 24
    assert len(pusher.sent) == 1                           # not one per half-second
    assert pusher.sent[0][1].body.startswith("Crying for ")


def test_short_cry_is_logged_but_does_not_alert(hub):
    pipe, clock, pusher = hub
    _setup(pipe)
    rng = np.random.default_rng(2)
    feed(pipe, clock, 1, sound_machine(60, rng))
    feed(pipe, clock, 1, sound_machine(3, rng) + cry(3))
    feed(pipe, clock, 1, sound_machine(15, rng))
    evs = _events()
    assert len(evs) == 1 and not evs[0].alerted and not evs[0].would_alert
    assert pusher.sent == []


def test_snore_is_logged_not_alerted(hub):
    pipe, clock, pusher = hub
    _setup(pipe)
    rng = np.random.default_rng(3)
    feed(pipe, clock, 1, sound_machine(60, rng))
    feed(pipe, clock, 1, sound_machine(30, rng) + snore(30, level=0.3))
    feed(pipe, clock, 1, sound_machine(15, rng))
    evs = _events()
    assert evs and all(e.cls == "snore" for e in evs)
    assert pusher.sent == []


def test_shadow_mode_records_would_alert_without_notifying(hub):
    pipe, clock, pusher = hub
    _setup(pipe, shadow=True)
    rng = np.random.default_rng(4)
    feed(pipe, clock, 1, sound_machine(60, rng))
    feed(pipe, clock, 1, sound_machine(20, rng) + cry(20))
    feed(pipe, clock, 1, sound_machine(15, rng))
    ev = _events()[0]
    assert ev.would_alert and not ev.alerted and ev.suppressed == "shadow_mode"
    assert pusher.sent == []


def test_louder_sound_machine_becomes_the_new_baseline(hub):
    pipe, clock, pusher = hub
    _setup(pipe)
    rng = np.random.default_rng(5)
    feed(pipe, clock, 1, sound_machine(60, rng, level=0.02))
    feed(pipe, clock, 1, sound_machine(180, rng, level=0.08))   # volume turned up
    n_before = len(_events())
    feed(pipe, clock, 1, sound_machine(120, rng, level=0.08))
    assert len(_events()) == n_before                          # adapted: no new events
    assert pusher.sent == []
    feed(pipe, clock, 1, sound_machine(20, rng, level=0.08) + cry(20, level=0.15))
    feed(pipe, clock, 1, sound_machine(15, rng, level=0.08))
    assert _events()[-1].cls == "cry"                           # and still hears a cry


def test_training_on_tags_overrides_the_fallback(hub):
    pipe, clock, pusher = hub
    _setup(pipe)
    rng = np.random.default_rng(6)
    feed(pipe, clock, 1, sound_machine(60, rng))
    # Two "nights" of tagged audio: this family's harmonic sound is *talking*, not crying.
    with session() as s:
        for night in range(2):
            for kind, cls in ((cry, "talking"), (snore, "snore")):
                for _ in range(3):
                    start = clock.t
                    audio = sound_machine(8, rng) + kind(8)
                    feed(pipe, clock, 1, audio)
                    path = pipe.store.root / f"lab{start}.flac"
                    from crymonitor.audio.store import save_flac
                    save_flac(path, (audio * 32767).astype(np.int16), SR)
                    s.add(Label(room_id=1, start_ts=start, end_ts=start + 8, cls=cls, audio_path=str(path)))
                    feed(pipe, clock, 1, sound_machine(6, rng))
            clock.t += 86400
        s.commit()
    result = trainer.train_room(1, pipe.embedder)
    assert result and result["version"] == 1 and result["nights"] == 2
    assert result["accuracy"] > 0.9
    pipe.refresh()
    pusher.sent.clear()
    with session() as s:
        s.query(Event).delete(); s.commit()
    feed(pipe, clock, 1, sound_machine(30, rng))
    feed(pipe, clock, 1, sound_machine(20, rng) + cry(20))
    feed(pipe, clock, 1, sound_machine(15, rng))
    ev = _events()[-1]
    assert ev.cls == "talking" and not ev.would_alert
    assert pusher.sent == []


def test_alert_wording():
    from crymonitor.pipeline import alert_text
    assert alert_text("cry", 20.4, repeat=False) == "Crying for 20 seconds"
    assert alert_text("scream", 5, repeat=False) == "Screaming for 5 seconds"
    assert alert_text("cry", 300, repeat=True) == "Still crying, 5 minutes in"
    assert alert_text("cry", 70, repeat=True) == "Still crying, 1 minute in"


def test_live_status_and_repeat_alerts_and_not_a_cry(hub):
    pipe, clock, pusher = hub
    _setup(pipe)
    with session() as s:
        p = s.get(UserRoomPrefs, (1, 1))
        p.realert_minutes = 1
        s.commit()
    rng = np.random.default_rng(8)
    feed(pipe, clock, 1, sound_machine(60, rng))
    assert pipe.live_status(1)["active"] is None
    feed(pipe, clock, 1, sound_machine(20, rng) + cry(20))
    live = pipe.live_status(1)
    assert live["active"]["cls"] == "cry" and live["active"]["alerted"] and live["novelty"] > 4
    assert len(pusher.sent) == 1
    feed(pipe, clock, 1, sound_machine(70, rng) + cry(70))        # still going: one repeat
    assert len(pusher.sent) == 2
    assert pusher.sent[1][1].body.startswith("Still crying, ")
    pipe.mute_event(live["active"]["event_id"], 1)                # "Not a cry" pressed
    feed(pipe, clock, 1, sound_machine(90, rng) + cry(90))
    assert len(pusher.sent) == 2                                  # no more repeats
    feed(pipe, clock, 1, sound_machine(15, rng))
    assert pipe.live_status(1)["active"] is None
