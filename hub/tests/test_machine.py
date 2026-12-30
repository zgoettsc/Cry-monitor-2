"""The sound machine is on only while the children sleep. The hub must know
which state a room is in, switch within seconds, never take a voice for the
machine, and ask for review only about sounds from when it was on."""
import numpy as np

from crymonitor.audio.features import MelBands
from crymonitor.audio.machine import MachineTracker, describe, two_backgrounds, was_on
from crymonitor.config import CLASSES
from crymonitor.detect.train import pick_profile, thin
from crymonitor.protocol import build_heartbeat, parse

from .conftest import SR, cry, sound_machine
from .conftest import feed as push

MEL = MelBands(SR)


def windows(x):
    return [MEL.frames_db(x[i:i + SR]).mean(axis=0) for i in range(0, x.size - SR + 1, SR // 2)]


def level(x):
    return float(20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9))


def both(rng):
    on, off = sound_machine(30, rng, 0.05), sound_machine(30, rng, 0.002)
    return MachineTracker(on=describe(np.stack(windows(on)), level(on)),
                          off=describe(np.stack(windows(off)), level(off)))


def feed(t, x, voice=False):
    """[(seconds, state)] for each switch reported."""
    return [((i + 2) / 2, s) for i, b in enumerate(windows(x)) if (s := t.update(b, level(x), voice))]


def test_switches_are_seen_within_seconds():
    rng = np.random.default_rng(3)
    t = both(rng)
    x = np.concatenate([sound_machine(30, rng, 0.05), sound_machine(40, rng, 0.002), sound_machine(30, rng, 0.05)])
    got = feed(t, x)
    assert [s for _, s in got] == ["on", "off", "on"]
    assert got[1][0] - 30 <= 4 and got[2][0] - 70 <= 8


def test_crying_with_the_machine_off_is_not_the_machine_and_does_not_hide_it():
    rng = np.random.default_rng(4)
    t = both(rng)
    feed(t, sound_machine(20, rng, 0.002))
    assert t.is_on is False
    loud = sound_machine(60, rng, 0.002) + cry(60, level=0.2)
    assert feed(t, loud, voice=True) == [] and t.is_on is False
    assert feed(t, loud, voice=False) == [] and t.is_on is False      # even if it was misheard as "other"


def test_crying_over_the_machine_does_not_look_like_off():
    rng = np.random.default_rng(5)
    t = both(rng)
    feed(t, sound_machine(20, rng, 0.05))
    assert t.is_on is True
    assert feed(t, sound_machine(60, rng, 0.05) + cry(60, level=0.2), voice=True) == [] and t.is_on is True


def test_backgrounds_are_learned_from_nothing_and_from_past_audio():
    rng = np.random.default_rng(6)
    t = MachineTracker()
    for lev in (0.002, 0.05):
        for _ in range(5):
            feed(t, sound_machine(31, rng, lev))
            t.settle()
    assert t.knows_both() and t.is_on is True
    again = MachineTracker.from_json(t.to_json())
    assert again.knows_both() and abs(again.on.dbfs - t.on.dbfs) < 0.2
    past = [describe(np.stack(windows(x)), level(x)) for lev in [0.05] * 8 + [0.002] * 12
            for x in [sound_machine(5, rng, lev * rng.uniform(0.9, 1.1))]]
    on, off = two_backgrounds(past)
    assert on.dbfs - off.dbfs > 20
    assert two_backgrounds(past[:8]) is None                          # one steady level: nothing to split


def test_past_sounds_are_placed_by_their_quiet_moments():
    assert was_on([-22.0] * 60 + [-5.0] * 60, -22, -50) is True
    assert was_on([-50.0] * 60 + [-5.0] * 60, -22, -50) is False
    assert was_on([-22.0] * 5, -22, -50) is None


def test_hub_uses_the_right_background_at_once_and_does_not_log_the_machine(hub):
    from crymonitor.db import Event, session
    from crymonitor.db import Room
    pipe, clock, _ = hub
    with session() as s:
        s.add(Room(id=1, name="Bedroom"))
        s.commit()
    pipe.refresh()
    room_id = 1

    def feeder(x):
        push(pipe, clock, room_id, x)
    rng = np.random.default_rng(8)
    st = pipe.rooms[room_id]
    t = both(rng)
    st.machine.on, st.machine.off = t.on, t.off
    feeder(sound_machine(40, rng, 0.002))
    feeder(sound_machine(40, rng, 0.05))
    feeder(sound_machine(20, rng, 0.05) + cry(20, level=0.2))
    feeder(sound_machine(40, rng, 0.05))
    feeder(sound_machine(40, rng, 0.002))
    with session() as s:
        evs = s.query(Event).filter(Event.end_ts > Event.start_ts).all()
    assert len(evs) == 1 and evs[0].cls == "cry" and evs[0].machine_on is True
    assert st.machine.is_on is False
    # The quiet room is judged against itself, so a faint cry is heard straight away.
    feeder(sound_machine(6, rng, 0.002) + cry(6, level=0.01))
    assert st.event is not None


def test_training_picks_the_background_a_tag_was_recorded_over():
    rng = np.random.default_rng(9)
    t = both(rng)
    on, off = t.on.top, t.off.top
    night = MEL.frames_db(sound_machine(10, rng, 0.05) + cry(10, level=0.2))
    day = MEL.frames_db(sound_machine(10, rng, 0.002) + cry(10, level=0.2))
    assert pick_profile(night, [on, off]) is on and pick_profile(day, [on, off]) is off
    assert len(thin(list(range(600)), 50)) == 50 and thin([1, 2], 50) == [1, 2]


def test_check_in_carries_mics_and_restart_reason_and_old_monitors_still_work():
    old = parse(build_heartbeat("wren-a", -60, 9, "2.0.13"))
    new = parse(build_heartbeat("wren-a", -60, 9, "2.0.14", more=(1, 2, 8)))
    assert old.mics_ok is None and (new.mics_ok, new.mics_fitted, new.restart_reason) == (1, 2, 8)
    assert old.fw_version == "2.0.13" and new.fw_version == "2.0.14"


def test_looking_back_finds_both_states_and_places_old_sounds(hub):
    from crymonitor.db import Event, Room, TracePoint, session
    pipe, clock, _ = hub
    with session() as s:
        s.add(Room(id=1, name="Bedroom"))
        s.commit()
    pipe.refresh()
    rng = np.random.default_rng(11)
    t0 = clock.t
    for lev in (0.002, 0.05, 0.002):                       # ten minutes each: off, on, off
        x = sound_machine(600, rng, lev)
        pipe.store.append(1, (x * 32767).astype(np.int16), clock.t)
        with session() as s:
            for i in range(600):
                s.add(TracePoint(room_id=1, ts=int(clock.t) + i, dbfs=level(x), novelty=0.0))
            s.commit()
        clock.t += 600
    clock.t += 61
    with session() as s:
        for at in (300, 900, 1500):
            s.add(Event(room_id=1, start_ts=t0 + at, end_ts=t0 + at + 5, cls="cry", confidence=0.9))
        s.commit()
    found = pipe.find_backgrounds(1, hours=0.52, every_min=1)
    assert found and found[0].dbfs - found[1].dbfs > 20
    pipe.rooms[1].machine.on, pipe.rooms[1].machine.off = found
    assert pipe.mark_past_events(1) == 3
    with session() as s:
        assert [e.machine_on for e in s.query(Event).order_by(Event.start_ts)] == [False, True, False]
    assert pipe.mark_past_events(1) == 0


def test_an_older_database_gains_the_new_column(tmp_path):
    import sqlite3
    from crymonitor import db as dbmod
    url = tmp_path / "old.db"
    dbmod.init_db(f"sqlite:///{url}")
    con = sqlite3.connect(url)
    con.execute("ALTER TABLE events DROP COLUMN machine_on")
    con.execute("INSERT INTO rooms (id,name,shadow_mode,alert_classes,sensitivity,model_version,created_at) VALUES (1,'a',1,'[]',0.5,0,0)")
    con.commit(); con.close()
    dbmod.init_db(f"sqlite:///{url}")
    with dbmod.session() as s:
        s.add(dbmod.Event(room_id=1, start_ts=1, end_ts=2, machine_on=False))
        s.commit()
        assert s.query(dbmod.Event).one().machine_on is False


def test_a_room_model_must_prove_itself_on_unseen_nights():
    """Plenty of examples is not enough. A model that misses the crying on a new
    night gets no say; one that catches it does; an older saved model does not."""
    from crymonitor.detect.classifier import Head, with_safety_net
    from crymonitor.detect.train import _fit_head, prove
    rng = np.random.default_rng(12)
    cry_i, talk = CLASSES.index("cry"), CLASSES.index("talking")
    y = np.array(([cry_i] * 40 + [talk] * 40) * 2)
    nights = np.repeat([1, 2], 80)
    general = np.full((160, len(CLASSES)), 0.01)
    general[y == cry_i, cry_i], general[y == talk, talk] = 0.8, 0.8

    same = rng.normal(size=(160, 8)); same[y == cry_i, 0] += 8           # crying looks alike every night
    differs = rng.normal(size=(160, 8))                                   # each night's crying looks new
    differs[(y == cry_i) & (nights == 1), 0] += 8
    differs[(y == cry_i) & (nights == 2), 0] -= 8
    good, seen = prove(same, y, nights, general)
    assert good[cry_i] and seen["room"]["recall"] > 0.9
    bad, seen = prove(differs, y, nights, general)
    assert not bad[cry_i] and seen["room"]["recall"] < 0.6 and seen["together"]["recall"] == 1.0

    head = _fit_head(differs, y, nights)
    assert head.counts[cry_i] >= 30 and head.nights[cry_i] == 2 and not head.earned("cry")
    quiet = np.full(len(CLASSES), 0.0); quiet[talk] = 1.0
    assert with_safety_net(head, quiet, general[0])[cry_i] >= 0.8        # the general model still decides


def test_calling_out_is_protected_too():
    from crymonitor.detect.classifier import Head, with_safety_net
    n = len(CLASSES)
    call, bg = CLASSES.index("calling"), CLASSES.index("background")
    head = Head(np.zeros((1, n)), np.zeros(n), np.zeros(1), np.ones(1))
    room, general = np.zeros(n), np.zeros(n)
    room[bg], general[call], general[bg] = 1.0, 0.7, 0.3
    assert with_safety_net(head, room, general)[call] == 0.7


def test_a_deaf_general_model_does_not_hold_back_a_proven_room_model():
    from crymonitor.detect.classifier import Head, with_safety_net
    n = len(CLASSES)
    c, t = CLASSES.index("cry"), CLASSES.index("talking")
    head = Head(np.zeros((1, n)), np.zeros(n), np.zeros(1), np.ones(1), counts=np.full(n, 99),
                nights=np.full(n, 5), proven=np.ones(n, dtype=bool))
    room, general = np.zeros(n), np.zeros(n)
    room[c], room[t], general[t] = 0.8, 0.2, 1.0
    assert abs(with_safety_net(head, room, general)[c] - 0.8) < 1e-9
    room[c], room[t], general[c], general[t] = 0.1, 0.9, 0.9, 0.1
    assert with_safety_net(head, room, general)[c] < 0.4             # it can still quiet a false alarm


def _sounds(rng, n, d=16):
    """Half cries (all alike in one direction), half talking."""
    cry_i, talk = CLASSES.index("cry"), CLASSES.index("talking")
    y = np.array(([cry_i] * (n // 2) + [talk] * (n // 2)))
    X = rng.normal(size=(n, d))
    X[y == cry_i, 0] += 6
    return X, y


def test_one_room_learns_from_the_other():
    """A room with hardly any cries is judged by what a cry is in the other,
    and the numbers reported are this room's own."""
    from crymonitor.detect.train import _fit_head, prove
    rng = np.random.default_rng(3)
    X, y = _sounds(rng, 160)
    nights = np.tile([1, 2], 80)
    mine = np.zeros(160, dtype=bool); mine[:4] = True; mine[80:120] = True   # 4 cries, 40 talking
    general = np.full((160, len(CLASSES)), 1.0 / len(CLASSES)) * 0.1
    proven, seen = prove(X, y, nights, general, np.arange(160), mine)
    assert proven[CLASSES.index("cry")]
    assert seen["by_kind"]["cry"] == {"heard": 4, "of": 4} and seen["together"]["false"] <= 4   # of 40
    # The other room's cries do not count if this room's own are missed.
    odd = X.copy(); here = np.zeros(160, dtype=bool); here[:20] = True; odd[:20, 0] -= 6
    proven, _ = prove(odd, y, nights, general, np.arange(160), here)
    assert not proven[CLASSES.index("cry")]
    head = _fit_head(X, y, nights, np.arange(160))
    assert abs(head.probs(X).sum(axis=1) - 1).max() < 1e-9


def test_saved_model_keeps_its_yes_or_no_question(tmp_path):
    from crymonitor.detect.classifier import Head
    from crymonitor.detect.train import _fit_head
    X, y = _sounds(np.random.default_rng(4), 80)
    head = _fit_head(X, y)
    head.save(tmp_path / "m.npz")
    again = Head.load(tmp_path / "m.npz")
    assert head.gate is not None and np.allclose(head.probs(X), again.probs(X))
    only_talk = _fit_head(X[40:], np.where(np.arange(40) < 20, CLASSES.index("talking"), CLASSES.index("cough")))
    only_talk.save(tmp_path / "n.npz")
    assert Head.load(tmp_path / "n.npz").gate is None       # nothing to alert for has been tagged yet


def test_a_daytime_fan_never_takes_the_place_of_the_sound_machine():
    rng = np.random.default_rng(21)
    t = both(rng)
    real = t.on.dbfs
    feed(t, sound_machine(20, rng, 0.002))
    fan = sound_machine(31, rng, 0.02)                    # steady, 8 dB below the machine
    for _ in range(60):                                   # five hours of it by day
        feed(t, fan)
        t.settle(night=False)
    assert abs(t.on.dbfs - real) < 0.5 and t.is_on is False
    for _ in range(12):                                   # an hour by night is not enough either
        feed(t, fan)
        t.settle(night=True)
    assert abs(t.on.dbfs - real) < 0.5
    assert [s for _, s in feed(t, sound_machine(20, rng, 0.05))] == ["on"]      # the real one is still known
    for _ in range(30):                                   # turned down for good: learned within a night
        feed(t, fan)
        t.settle(night=True)
    assert t.on.dbfs < real - 5


def test_a_damaged_machine_level_is_found_again_from_past_audio(hub):
    from crymonitor.db import Room, get_setting, session, set_setting
    pipe, clock, _ = hub
    rng = np.random.default_rng(22)
    good = both(rng)
    bad = MachineTracker(on=describe(np.stack(windows(sound_machine(30, rng, 0.02))), -34.0), off=good.off)
    with session() as s:
        s.add(Room(id=1, name="Bedroom"))
        set_setting(s, "machine:1", bad.to_json())
        s.commit()
    pipe.refresh()
    for lev, mins in ((0.002, 180), (0.05, 300), (0.02, 60)):        # quiet, a night of the machine, a fan
        pcm = (np.clip(sound_machine(900, rng, lev), -1, 1) * 32767).astype(np.int16)
        for _ in range(mins // 15):
            pipe.store.append(1, pcm, clock.t)
            clock.t += 900
    pipe._learn_from_the_past()
    on = pipe.rooms[1].machine.on
    assert abs(float(np.mean(on.typical - good.on.typical))) < 1.5
    with session() as s:
        assert get_setting(s, "machine_rules:1", 0) == 2


def test_alerts_wait_for_the_machine_only_when_asked_to(hub):
    """Off: alerts as always. On: silent while the machine is known to be off,
    alerting with it on or when Wren cannot tell, and a word if it stops at night."""
    from crymonitor.db import session, set_setting
    from .test_pipeline import _setup
    pipe, clock, pusher = hub
    _setup(pipe)
    st, t = pipe.rooms[1], both(np.random.default_rng(31))
    st.machine.on, st.machine.off = t.on, t.off

    def hears(level, seed):
        rng = np.random.default_rng(seed)
        push(pipe, clock, 1, sound_machine(40, rng, level))
        clock.t += 120
        pusher.sent.clear()
        push(pipe, clock, 1, sound_machine(20, rng, level) + cry(20, level=0.3))
        push(pipe, clock, 1, sound_machine(20, rng, level))
        return [a.body for _, a in pusher.sent if a.event_id]
    assert hears(0.002, 1) and st.machine.is_on is False
    with session() as s:
        set_setting(s, "only_asleep:1", True)
        s.commit()
    pipe.refresh()
    assert hears(0.002, 2) == [] and pipe.live_status(1)["alerts_paused"]
    assert hears(0.05, 3) and st.machine.is_on is True and not pipe.live_status(1)["alerts_paused"]
    pusher.sent.clear()
    push(pipe, clock, 1, sound_machine(20, np.random.default_rng(4), 0.002))       # 2 am: it stops
    assert ["alerts are paused" in a.body for _, a in pusher.sent] == [True]
    st.machine.is_on = None
    assert not pipe.live_status(1)["alerts_paused"]


def test_old_tags_keep_the_levels_of_their_own_monitor(hub, tmp_path):
    """A swapped monitor hears the machine at another level. Its levels are
    learned the first night, and tags made on the old one are still measured
    against the old ones."""
    from types import SimpleNamespace as NS

    import soundfile as sf
    from crymonitor.db import Node, Room, get_setting, session, set_setting
    from crymonitor.detect.train import build_dataset
    pipe, clock, _ = hub
    rng = np.random.default_rng(41)
    old = both(rng)
    with session() as s:
        s.add(Room(id=1, name="Bedroom"))
        s.flush()
        s.add(Node(id="old", room_id=1))
        s.add(Node(id="new"))
        set_setting(s, "machine:1", old.to_json())
        s.commit()
    pipe.refresh()
    st = pipe.rooms[1]
    feed(st.machine, sound_machine(62, rng, 0.05))
    st.machine.settle()
    assert not st.machine.fresh                                  # the same monitor: nothing to relearn
    with session() as s:
        s.get(Node, "old").room_id, s.get(Node, "new").room_id = None, 1
        s.commit()
    clock.t += 1000
    pipe.refresh()
    assert st.machine.fresh
    swapped = clock.t
    for _ in range(4):                                           # twenty minutes of the first night
        clock.t += 300
        feed(st.machine, sound_machine(31, rng, 0.015))
        st.machine.settle(night=True)
    assert st.machine.on.dbfs < old.on.dbfs - 8 and not st.machine.fresh
    pipe._save_machine(st)
    with session() as s:
        history, now = get_setting(s, "machine_history:1"), get_setting(s, "machine:1")
    # Six seconds of crying, then six of only the old, louder machine.
    x = sound_machine(12, rng, 0.05)
    x[:6 * SR] += cry(6, level=0.4)
    sf.write(tmp_path / "t.wav", x, SR)
    emb = NS(run=lambda w: (np.zeros(1024), np.zeros(4)))

    def kinds(at, past):
        _, y, _ = build_dataset([NS(cls="cry", audio_path=str(tmp_path / "t.wav"), start_ts=at)], emb,
                                profiles=[np.array(now[k]["top"]) for k in ("on", "off")], history=past)
        return [CLASSES[i] for i in y]
    assert "background" in kinds(swapped - 500, history)         # the pause is still seen as a pause
    assert "background" not in kinds(swapped - 500, None)        # what used to happen: all of it "crying"
