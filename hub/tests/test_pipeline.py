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


def _tag_nights(pipe, clock, rng, kinds, nights=2, per_night=3):
    """Tag `per_night` x 8 s of each (sound, class) pair on each of `nights` nights."""
    from crymonitor.audio.store import save_flac
    with session() as s:
        for _ in range(nights):
            for make, cls in kinds:
                for _ in range(per_night):
                    start = clock.t
                    audio = sound_machine(8, rng) + make(8)
                    feed(pipe, clock, 1, audio)
                    path = pipe.store.root / f"lab{start}.flac"
                    save_flac(path, (audio * 32767).astype(np.int16), SR)
                    s.add(Label(room_id=1, start_ts=start, end_ts=start + 8, cls=cls, audio_path=str(path)))
                    feed(pipe, clock, 1, sound_machine(6, rng))
            clock.t += 86400
        s.commit()


def _hear(pipe, clock, pusher, rng, sound):
    pusher.sent.clear()
    with session() as s:
        s.query(Event).delete(); s.commit()
    feed(pipe, clock, 1, sound_machine(30, rng))
    feed(pipe, clock, 1, sound_machine(20, rng) + sound)
    feed(pipe, clock, 1, sound_machine(15, rng))
    return _events()[-1]


def chatter(seconds):
    """A harmonic voice the general model mistakes for crying, at another pitch."""
    return 2.5 * cry(seconds, f0=900.0)     # clearly above the sound machine, as real talking is


def test_tags_without_any_cry_can_never_switch_off_cry_detection(hub):
    """A room tagged only with talking and snoring must still alert on a cry."""
    pipe, clock, pusher = hub
    _setup(pipe)
    rng = np.random.default_rng(6)
    feed(pipe, clock, 1, sound_machine(60, rng))
    _tag_nights(pipe, clock, rng, ((chatter, "talking"), (snore, "snore")))
    result = trainer.train_room(1, pipe.embedder)
    assert result and result["version"] == 1 and result["nights"] == 2
    pipe.refresh()
    ev = _hear(pipe, clock, pusher, rng, cry(20))
    assert ev.would_alert and len(pusher.sent) >= 1


def test_room_model_quiets_a_false_alarm_once_it_has_real_cries(hub):
    """With cries tagged on two nights, the room's model may overrule the general one."""
    pipe, clock, pusher = hub
    _setup(pipe)
    rng = np.random.default_rng(6)
    feed(pipe, clock, 1, sound_machine(60, rng))
    # Enough cries that, once their pauses are set aside, 30 seconds of real crying remain.
    _tag_nights(pipe, clock, rng, ((chatter, "talking"), (snore, "snore"), (cry, "cry")), per_night=6)
    result = trainer.train_room(1, pipe.embedder)
    assert result and result["accuracy"] > 0.9
    pipe.refresh()
    ev = _hear(pipe, clock, pusher, rng, chatter(20))
    assert ev.cls == "talking" and not ev.would_alert and pusher.sent == []
    ev = _hear(pipe, clock, pusher, rng, cry(20))
    assert ev.cls == "cry" and ev.would_alert and len(pusher.sent) >= 1


def test_cries_from_one_night_are_not_yet_enough_to_overrule(hub):
    pipe, clock, pusher = hub
    _setup(pipe)
    rng = np.random.default_rng(6)
    feed(pipe, clock, 1, sound_machine(60, rng))
    _tag_nights(pipe, clock, rng, ((chatter, "talking"), (snore, "snore"), (cry, "cry")), nights=1)
    assert trainer.train_room(1, pipe.embedder)
    pipe.refresh()
    ev = _hear(pipe, clock, pusher, rng, chatter(20))
    assert ev.would_alert          # still treated as a possible cry: the safety net holds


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


def _attach_monitor(pipe, clock):
    from crymonitor import protocol
    from crymonitor.db import Node
    pipe.on_heartbeat(protocol.parse(protocol.build_heartbeat("wren-abc123", -50, 5, "2.0.0")), "10.0.0.9")
    pipe.refresh()
    with session() as s:
        s.get(Node, "wren-abc123").room_id = 1
        s.commit()
    pipe.refresh()


def test_room_health_tells_offline_and_silent_from_quiet(hub):
    pipe, clock, pusher = hub
    _setup(pipe, shadow=True)                       # learning mode: sound alerts are off
    assert pipe.health(1)["state"] == "no_monitor"
    _attach_monitor(pipe, clock)
    rng = np.random.default_rng(8)
    st = pipe.rooms[1]

    feed(pipe, clock, 1, sound_machine(30, rng))
    st.last_audio_ts = clock.t
    assert pipe.health(1)["state"] == "ok"

    # The microphone wire comes loose: packets still arrive, every sample is zero.
    feed(pipe, clock, 1, np.zeros(20 * SR, dtype=np.float32))
    st.last_audio_ts = clock.t
    h = pipe.health(1)
    assert h["state"] == "silent" and clock.t - h["since"] >= 15

    # Told after the delay this person chose (30 minutes by default), once, even in learning mode.
    pipe._health_alerts(clock.t + 29 * 60)
    assert pusher.sent == []
    st.last_audio_ts = clock.t + 31 * 60 - 1         # still sending (zeros) at that time
    pipe._health_alerts(clock.t + 31 * 60)
    assert len(pusher.sent) == 1 and "silent" in pusher.sent[0][1].body.lower()
    pipe._health_alerts(clock.t + 32 * 60)
    assert len(pusher.sent) == 1

    # Sound returns, then the monitor drops off the network.
    feed(pipe, clock, 1, sound_machine(10, rng))
    st.last_audio_ts = clock.t
    assert pipe.health(1)["state"] == "ok"
    clock.t += 200
    assert pipe.health(1)["state"] == "offline"


def test_old_audio_is_dropped_when_the_card_fills(hub, monkeypatch):
    pipe, clock, _ = hub
    store = pipe.store
    for minute in range(5):
        store.append(1, np.ones(SR * 60, dtype=np.int16), 1_700_000_000 - (1_700_000_000 % 60) + minute * 60)
    store.close()
    files = sorted(store.root.rglob("*.flac"))
    assert len(files) == 5
    now = 1_700_000_000 + 3600
    used = iter([0.95, 0.95, 0.5])                   # over the limit until two files are gone
    monkeypatch.setattr(store, "_used_fraction", lambda: next(used, 0.5))
    assert store.prune(now) >= 1
    left = sorted(store.root.rglob("*.flac"))
    assert 0 < len(left) < 5 and left[-1] == files[-1]      # the newest audio survives


def _set_rules(pipe, rules):
    from crymonitor.db import set_setting
    with session() as s:
        set_setting(s, "class_rules:1:1", rules)
        s.commit()
    pipe.refresh()


def test_each_sound_type_has_its_own_alert_hours(hub):
    """The test clock reads 2:00 am in the user's time zone."""
    pipe, clock, pusher = hub
    _setup(pipe)
    rng = np.random.default_rng(11)
    feed(pipe, clock, 1, sound_machine(60, rng))

    # Crying set to alert only during the day: at 2 am it must stay silent.
    _set_rules(pipe, {"cry": {"enabled": True, "start": "09:00", "end": "17:00"}})
    ev = _hear(pipe, clock, pusher, rng, cry(20))
    assert not ev.would_alert and pusher.sent == []

    # Crying set to alert from bedtime to morning: at 2 am it alerts.
    _set_rules(pipe, {"cry": {"enabled": True, "start": "19:00", "end": "07:00"}})
    ev = _hear(pipe, clock, pusher, rng, cry(20))
    assert ev.would_alert and len(pusher.sent) >= 1

    # Switched off entirely: silent at any hour.
    _set_rules(pipe, {"cry": {"enabled": False}})
    ev = _hear(pipe, clock, pusher, rng, cry(20))
    assert not ev.would_alert and pusher.sent == []


def test_shouting_counts_as_calling_out_in_the_general_model():
    from crymonitor.config import CLASSES
    from crymonitor.detect.classifier import FallbackMapper
    names = ["Speech", "Shout", "Children shouting", "Screaming", "Baby cry, infant cry", "White noise"]
    m = FallbackMapper(names)
    assert CLASSES[int(np.argmax(m.probs(np.array([0.2, 0.8, 0.1, 0.0, 0.0, 0.0]))))] == "calling"
    assert CLASSES[int(np.argmax(m.probs(np.array([0.1, 0.1, 0.0, 0.9, 0.0, 0.0]))))] == "scream"


def test_sounds_left_unfinished_by_a_power_cut_are_removed(hub):
    pipe, clock, _ = hub
    _setup(pipe)
    with session() as s:
        s.add(Event(room_id=1, start_ts=clock.t - 100, end_ts=clock.t - 98))                 # never closed
        s.add(Event(room_id=1, start_ts=clock.t - 50, end_ts=clock.t - 40, cls="cough",
                    confidence=0.7, peak_novelty=12.0))                                     # a real one
        s.commit()
    assert pipe.drop_unfinished_events() == 1
    assert [e.cls for e in _events()] == ["cough"]


def test_pauses_inside_a_tag_are_not_taught_as_the_tagged_sound(hub, tmp_path):
    """Cry, 4 s of only the sound machine, cry: all tagged "cry" as one sound."""
    from crymonitor.audio.features import FeatureExtractor
    from crymonitor.audio.store import save_flac
    from crymonitor.config import CLASSES
    pipe, clock, _ = hub
    rng = np.random.default_rng(21)
    fx = FeatureExtractor(SR)
    machine = sound_machine(40, rng)
    for i in range(0, machine.size - SR + 1, SR // 2):
        fx.process(machine[i:i + SR])
    profile = fx.baseline.bands_db.tolist()

    audio = np.concatenate([sound_machine(4, rng) + cry(4), sound_machine(4, rng), sound_machine(4, rng) + cry(4)])
    path = tmp_path / "tag.flac"
    save_flac(path, (audio * 32767).astype(np.int16), SR)
    lab = Label(room_id=1, start_ts=clock.t, end_ts=clock.t + 12, cls="cry", audio_path=str(path))

    cry_i, bg_i = CLASSES.index("cry"), CLASSES.index("background")
    _, y_plain, _ = trainer.build_dataset([lab], pipe.embedder)
    assert set(y_plain) == {cry_i}                               # without a profile: the whole tag is "cry"

    _, y, _ = trainer.build_dataset([lab], pipe.embedder, baseline=profile)
    assert (y == bg_i).sum() >= 2                                # the pause became sound-machine examples
    assert (y == cry_i).sum() >= 5 and (y == cry_i).sum() < len(y_plain)

    # A "sound machine" tag is used whole, and a faint tag that never rises is kept as tagged.
    quiet = tmp_path / "quiet.flac"
    save_flac(quiet, (sound_machine(6, rng) * 32767).astype(np.int16), SR)
    faint = Label(room_id=1, start_ts=clock.t, end_ts=clock.t + 6, cls="whimper", audio_path=str(quiet))
    _, y2, _ = trainer.build_dataset([faint], pipe.embedder, baseline=profile)
    assert set(y2) == {CLASSES.index("whimper")}


def _calls(pipe, clock, rng, n, gap):
    """n short bursts with `gap` seconds of only the sound machine between them."""
    for _ in range(n):
        feed(pipe, clock, 1, sound_machine(4, rng) + np.pad(cry(1.2, level=0.15), (SR, SR * 4 - SR - int(1.2 * SR))))
        feed(pipe, clock, 1, sound_machine(gap, rng))


def test_short_calls_close_together_add_up_to_one_alert(hub):
    """"Daddy! ... Daddy! ... Daddy!" is several short sounds. Each is too short
    to alert; together, within a minute, they must. One alert, not one per call."""
    pipe, clock, pusher = hub
    _setup(pipe)
    rng = np.random.default_rng(21)
    _set_rules(pipe, {"cry": {"enabled": True, "seconds": 4}})
    feed(pipe, clock, 1, sound_machine(60, rng))
    _calls(pipe, clock, rng, 1, 90)
    assert pusher.sent == []                              # a single short one: nothing
    _calls(pipe, clock, rng, 2, 90)
    assert pusher.sent == []                              # short ones far apart: nothing
    _calls(pipe, clock, rng, 5, 5)
    assert len(_events()) == 8 and len(pusher.sent) == 1  # a run of them: one alert


def test_a_long_cry_still_needs_its_own_time(hub):
    pipe, clock, pusher = hub
    _setup(pipe)                                          # "alert after" 5 seconds
    rng = np.random.default_rng(22)
    feed(pipe, clock, 1, sound_machine(60, rng))
    feed(pipe, clock, 1, sound_machine(6, rng) + np.pad(cry(3), (SR, 2 * SR)))
    feed(pipe, clock, 1, sound_machine(70, rng))
    assert pusher.sent == []
    feed(pipe, clock, 1, sound_machine(20, rng) + cry(20))
    assert len(pusher.sent) == 1
