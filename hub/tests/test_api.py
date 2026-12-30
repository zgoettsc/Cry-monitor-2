"""API flow: pair, add a room, attach a monitor, graph, tag, review, train."""

from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient

from crymonitor import protocol
from crymonitor.api import auth
from crymonitor.api.app import create_app
from crymonitor.config import settings
from crymonitor.db import Event, session

from .conftest import cry, feed, snore, sound_machine


@pytest.fixture()
def api(hub, monkeypatch):
    pipe, clock, pusher = hub
    monkeypatch.setattr(auth, "verifier", lambda tok: {"sub": tok, "email": f"{tok}@x.com", "name": tok})
    monkeypatch.setattr(settings, "auto_train_new_labels", 10_000)
    return TestClient(create_app(pipe)), pipe, clock, pusher


def _login(c, who="dad", **extra):
    r = c.post("/auth/login", json={"id_token": who, **extra})
    return r


def test_pairing_and_invites(api):
    c, *_ = api
    assert c.get("/hub").json()["claimed"] is False
    assert c.get("/rooms").status_code == 401
    r = _login(c)
    assert r.status_code == 200 and r.json()["user"]["role"] == "owner"
    owner = {"Authorization": f"Bearer {r.json()['token']}"}
    assert c.get("/hub").json()["claimed"] is True
    assert _login(c, "stranger").status_code == 403                 # needs an invite
    code = c.post("/invites", headers=owner).json()["code"]
    r2 = _login(c, "mom", invite_code=code)
    assert r2.json()["user"]["role"] == "member"
    assert _login(c, "third", invite_code=code).status_code == 403  # single use
    member = {"Authorization": f"Bearer {r2.json()['token']}"}
    assert c.post("/rooms", json={"name": "x"}, headers=member).status_code == 403
    assert _login(c).json()["user"]["role"] == "owner"              # signing in again works


def test_first_pairing_must_be_on_home_network(api):
    c, *_ = api
    r = c.post("/auth/login", json={"id_token": "dad"}, headers={"CF-Connecting-IP": "1.2.3.4"})
    assert r.status_code == 403


def test_full_flow(api):
    c, pipe, clock, pusher = api
    h = {"Authorization": f"Bearer {_login(c).json()['token']}"}
    room = c.post("/rooms", json={"name": "Bedroom"}, headers=h).json()
    rid = room["id"]
    assert room["shadow_mode"] is True and room["alert_classes"] == ["cry", "scream", "calling"]

    # A monitor shows up on the network, unassigned, then gets attached to the room.
    pipe.on_heartbeat(protocol.parse(protocol.build_heartbeat("wren-abc123", -50, 5, "2.0.0")), "10.0.0.9")
    pipe.refresh()
    nodes = c.get("/nodes", headers=h).json()
    assert nodes[0]["id"] == "wren-abc123" and nodes[0]["room_id"] is None and nodes[0]["online"]
    assert c.patch("/nodes/wren-abc123", json={"room_id": rid}, headers=h).json()["room_id"] == rid

    # Real packets flow through the UDP entry point into the store.
    pcm = (sound_machine(1, np.random.default_rng(0)) * 32767).astype(np.int16)
    for i in range(0, pcm.size, 480):
        clock.t += 0.03
        pipe.on_audio(protocol.parse(protocol.build_audio(i // 480, i, "wren-abc123", pcm[i:i + 480].tobytes())))
    assert pipe.store.read(rid, clock.t - 0.9, clock.t - 0.1).any()

    # Turn off shadow mode, set alert prefs.
    assert c.patch(f"/rooms/{rid}", json={"shadow_mode": False}, headers=h).json()["shadow_mode"] is False
    prefs = c.put(f"/rooms/{rid}/prefs", json={"min_duration_s": 5, "tone": "chime",
                  "schedules": [{"days": [0, 1, 2, 3, 4, 5, 6], "start": "00:00", "end": "23:59"}]},
                  headers=h).json()
    assert prefs["tone"] == "chime"
    c.post("/me/push", json={"token": "abc", "sandbox": True}, headers=h)
    pipe.refresh()

    rng = np.random.default_rng(1)
    t0 = clock.t
    feed(pipe, clock, rid, sound_machine(60, rng))
    feed(pipe, clock, rid, sound_machine(20, rng) + cry(20))
    feed(pipe, clock, rid, sound_machine(20, rng))
    feed(pipe, clock, rid, sound_machine(15, rng) + snore(15, level=0.3))
    feed(pipe, clock, rid, sound_machine(20, rng))
    assert len(pusher.sent) == 1 and pusher.sent[0][1].tone == "chime"

    tl = c.get(f"/rooms/{rid}/timeline", params={"start": t0, "end": clock.t, "points": 100}, headers=h).json()
    assert 50 <= len(tl["points"]) <= 140
    assert [e["cls"] for e in tl["events"]] == ["cry", "snore"]
    peak = max(tl["points"], key=lambda p: p["novelty"])
    assert tl["events"][0]["start_ts"] - 2 <= peak["ts"] <= tl["events"][1]["end_ts"] + 2

    ev_cry, ev_snore = tl["events"]
    wav = c.get(f"/rooms/{rid}/audio", params={"start": ev_cry["start_ts"], "end": ev_cry["end_ts"]}, headers=h)
    assert wav.status_code == 200 and wav.content[:4] == b"RIFF"
    assert c.get(f"/rooms/{rid}/audio", params={"start": t0, "end": t0 + 999}, headers=h).status_code == 422

    rooms = c.get("/rooms", headers=h).json()
    assert rooms[0]["active"] is None and rooms[0]["last_event"]["cls"] == "snore"
    assert len(rooms[0]["recent"]) == 27

    queue = c.get(f"/rooms/{rid}/events", params={"unreviewed": True}, headers=h).json()
    assert queue[0]["id"] == ev_cry["id"]                           # would-alert first
    assert c.post(f"/events/{ev_snore['id']}/not-alert", headers=h).json()["flagged"] is True
    queue = c.get(f"/rooms/{rid}/events", params={"unreviewed": True}, headers=h).json()
    assert queue[0]["id"] == ev_snore["id"]                         # flagged false alarms come first
    r = c.post(f"/events/{ev_cry['id']}/review", json={"correct": True}, headers=h).json()
    assert r["event"]["reviewed_correct"] is True and r["label"]["cls"] == "cry"
    # Undo the tag, check it is back up for review, then tag it again.
    undone = c.post(f"/events/{ev_cry['id']}/reset", headers=h).json()
    assert undone["reviewed_correct"] is None and undone["label_cls"] is None
    assert all(l["start_ts"] != ev_cry["start_ts"] for l in c.get(f"/rooms/{rid}/labels", headers=h).json())
    r = c.post(f"/events/{ev_cry['id']}/review", json={"correct": True}, headers=h).json()
    assert r["event"]["reviewed_correct"] is True

    # Per-type alert rules: defaults, then talking only after bedtime.
    rules = c.get(f"/rooms/{rid}/prefs", headers=h).json()["class_rules"]
    assert rules["cry"] == {"enabled": True, "start": None, "end": None, "seconds": None}
    assert rules["calling"]["enabled"] and not rules["talking"]["enabled"] and "background" not in rules
    put = c.put(f"/rooms/{rid}/prefs", headers=h, json={"class_rules": {
        "talking": {"enabled": True, "start": "19:00", "end": "07:00"}}}).json()
    assert put["class_rules"]["talking"] == {"enabled": True, "start": "19:00", "end": "07:00", "seconds": None}
    assert put["class_rules"]["cry"]["enabled"]                     # untouched types keep their default
    assert put["class_rules"]["calling"]["seconds"] == 3            # a call is short, so it alerts sooner
    put = c.put(f"/rooms/{rid}/prefs", headers=h, json={"class_rules": {
        "calling": {"enabled": True, "seconds": 2}}}).json()
    assert put["class_rules"]["calling"]["seconds"] == 2
    assert c.put(f"/rooms/{rid}/prefs", headers=h, json={"class_rules": {
        "calling": {"enabled": True, "seconds": 0}}}).status_code == 422
    assert c.put(f"/rooms/{rid}/prefs", headers=h, json={"class_rules": {
        "talking": {"enabled": True, "start": "7pm", "end": "07:00"}}}).status_code == 422
    r = c.post(f"/events/{ev_snore['id']}/review", json={"correct": False, "cls": "moan"}, headers=h).json()
    assert r["event"]["reviewed_correct"] is False and r["label"]["cls"] == "moan"
    assert r["event"]["cls"] == "snore" and r["event"]["label_cls"] == "moan"   # the list shows the person's tag
    listed = {e["id"]: e["label_cls"] for e in c.get(f"/rooms/{rid}/events", headers=h).json()}
    assert listed[ev_snore["id"]] == "moan" and listed[ev_cry["id"]] == "cry"
    assert c.get(f"/rooms/{rid}/events", params={"unreviewed": True}, headers=h).json() == []

    # Drag-to-tag a span by hand; bad classes are refused.
    before = pipe.rooms[rid].fx.baseline.bands_db.copy()
    lab = c.post(f"/rooms/{rid}/labels", json={"start_ts": t0 + 5, "end_ts": t0 + 15, "cls": "background"}, headers=h)
    assert lab.status_code == 200
    # Tagging a stretch as the sound machine sets the room's background from it at once.
    assert not np.allclose(before, pipe.rooms[rid].fx.baseline.bands_db)
    assert c.post(f"/rooms/{rid}/labels", json={"start_ts": t0, "end_ts": t0 + 5, "cls": "dog"}, headers=h).status_code == 422
    m = c.get(f"/rooms/{rid}/model", headers=h).json()
    assert m["labels"] == {"cry": 1, "moan": 1, "background": 1} and m["labels_needed"] == 5
    assert c.post(f"/rooms/{rid}/train", headers=h).status_code == 409   # not enough yet

    for i in range(6):
        c.post(f"/rooms/{rid}/labels", json={"start_ts": t0 + 20 + i * 4, "end_ts": t0 + 24 + i * 4,
                                             "cls": "background"}, headers=h)
    out = c.post(f"/rooms/{rid}/train", headers=h)
    assert out.status_code == 200 and out.json()["version"] == 1
    assert c.get(f"/rooms/{rid}/model", headers=h).json()["version"] == 1

    sysinfo = c.get("/system", headers=h).json()
    assert sysinfo["push_configured"] and sysinfo["model_ready"]
    assert c.get("/rooms", headers=h).json()[0]["health"] in ("ok", "offline", "silent")
    assert c.get("/me/settings", headers=h).json() == {"health_alert_minutes": 30}
    assert c.put("/me/settings", json={"health_alert_minutes": 5}, headers=h).status_code == 200
    assert c.get("/me/settings", headers=h).json() == {"health_alert_minutes": 5}
    assert sysinfo["started_at"] > 0
    report = c.get("/system/diagnostics", headers=h).json()["text"]
    assert "WREN DIAGNOSTICS" in report and "ROOM " in report and "your tags:" in report
    assert "@x.com" not in report                                    # no account details
    assert c.get("/system/diagnostics").status_code == 401
    assert c.post(f"/rooms/{rid}/snooze", params={"minutes": 30}, headers=h).json()["snooze_until"] > 0


def test_live_listen_requires_sign_in(api):
    c, pipe, *_ = api
    with pytest.raises(Exception):
        with c.websocket_connect("/rooms/1/live?token=bad"):
            pass


def test_review_pile_only_asks_what_matters(api):
    """Short sounds the hub is sure of do not ask for review; answering many at
    once and waving off the backlog both work, and nothing is deleted."""
    c, pipe, clock, _ = api
    h = {"Authorization": f"Bearer {_login(c).json()['token']}"}
    rid = c.post("/rooms", json={"name": "Bedroom"}, headers=h).json()["id"]
    import time
    now = time.time()     # "older than a day" is measured against the real clock
    rows = [  # (age s, length s, kind, confidence, would_alert)
        (7200, 2, "cough", 0.9, False),     # sure, short: does not ask
        (7100, 2, "other", 0.4, False),     # unsure: asks
        (7000, 30, "talking", 0.9, False),  # long: asks
        (6900, 3, "cry", 0.9, True),        # can alert: asks
        (90000, 3, "cry", 0.9, True),       # yesterday's backlog: asks until cleared
    ]
    with session() as s:
        for age, length, kind, conf, would in rows:
            s.add(Event(room_id=rid, start_ts=now - age, end_ts=now - age + length, cls=kind,
                        confidence=conf, would_alert=would))
        s.commit()

    def room():
        return next(r for r in c.get("/rooms", headers=h).json() if r["id"] == rid)

    assert room()["unreviewed"] == 4
    queue = c.get(f"/rooms/{rid}/events", params={"unreviewed": True}, headers=h).json()
    assert sorted(e["cls"] for e in queue) == ["cry", "cry", "other", "talking"]
    assert [e["cls"] for e in queue][:2] == ["cry", "cry"]            # the kinds that matter come first...
    assert queue[0]["start_ts"] > queue[1]["start_ts"]                # ...newest first
    assert [e["cls"] for e in queue][2:] == ["talking", "other"]      # then the rest, newest first
    everything = c.get(f"/rooms/{rid}/events", headers=h).json()
    assert len(everything) == 5

    # Wave off everything older than a day: the old cry stops asking but is still listed.
    assert c.post(f"/rooms/{rid}/review/clear", json={"older_than_hours": 24}, headers=h).json()["unreviewed"] == 3
    assert len(c.get(f"/rooms/{rid}/events", headers=h).json()) == 5

    # Confirm two as guessed in one go.
    by = {e["cls"]: e for e in everything if now - e["start_ts"] < 8000}
    out = c.post(f"/rooms/{rid}/events/answer", json={"ids": [by["talking"]["id"], by["cough"]["id"]]},
                 headers=h).json()
    assert {e["label_cls"] for e in out["events"]} == {"talking", "cough"}
    assert all(e["reviewed_correct"] is True for e in out["events"]) and out["unreviewed"] == 2
    # Tag two as one kind; confirming again must not overwrite that.
    out = c.post(f"/rooms/{rid}/events/answer", json={"ids": [by["other"]["id"], by["cry"]["id"]], "cls": "whimper"},
                 headers=h).json()
    assert {e["label_cls"] for e in out["events"]} == {"whimper"} and out["unreviewed"] == 0
    again = c.post(f"/rooms/{rid}/events/answer", json={"ids": [by["other"]["id"]]}, headers=h).json()
    assert again["events"] == []
    assert c.post(f"/rooms/{rid}/events/answer", json={"ids": [1], "cls": "nope"}, headers=h).status_code == 422


def test_learned_levels_and_the_two_undoable_settings(api):
    """Per-kind loudness comes from the tags; a suggestion appears only with
    enough crying across enough nights; hiding and the trigger are plain
    settings that can be put back."""
    import time
    from crymonitor.db import Label, TracePoint
    from crymonitor.detect import levels as lv
    c, pipe, clock, _ = api
    h = {"Authorization": f"Bearer {_login(c).json()['token']}"}
    rid = c.post("/rooms", json={"name": "Bedroom"}, headers=h).json()["id"]
    base = int(time.time()) - 10 * 86400

    def tag(s, kind, night, at, shape):
        t0 = base + night * 86400 + at
        for i, n in enumerate(shape):
            s.merge(TracePoint(room_id=rid, ts=t0 + i, dbfs=-30.0, novelty=n))
        s.add(Label(room_id=rid, start_ts=t0, end_ts=t0 + len(shape) - 1, cls=kind))

    with session() as s:
        for night in range(5):
            for k in range(4):                      # 20 cries over 5 nights; the quietest sits at 9 dB
                tag(s, "cry", night, 100 * k, [2, 9 + k, 9 + k, 16, 9 + k, 1])
            tag(s, "cough", night, 900, [6, 5, 1])
        s.commit()

    got = c.get(f"/rooms/{rid}/levels", headers=h).json()
    cry = next(k for k in got["kinds"] if k["cls"] == "cry")
    assert got["kinds"][0]["cls"] == "cry"                  # kinds that can alert come first
    assert cry == {"cls": "cry", "count": 20, "quietest": 9.0, "typical": 10.5, "loudest": 16.0}
    assert got["suggestion"]["ready"] and got["suggestion"]["safe_db"] == 6.0      # 9 dB less a 3 dB margin
    assert got["trigger_db"] == 4.0 and got["hide_below_db"] == 0.0

    # The sound machine is the reference, so it is not a row. A tag made while the
    # room's profile was wrong (nothing near 0 dB for half an hour around it) is left out.
    with session() as s:
        tag(s, "background", 0, 5000, [0, 0, 1])
        bad = base + 7 * 86400
        for i in range(1200):
            s.merge(TracePoint(room_id=rid, ts=bad + i, dbfs=-30.0, novelty=40.0 + (i % 7)))
        s.add(Label(room_id=rid, start_ts=bad + 600, end_ts=bad + 610, cls="talking"))
        s.commit()
    again = c.get(f"/rooms/{rid}/levels", headers=h).json()
    assert {k["cls"] for k in again["kinds"]} == {"cry", "cough"} and again["left_out"] == 1
    assert lv.reference_ok([0.0] * 500 + [30.0] * 500) and not lv.reference_ok([25.0] * 1000)

    # Too little to go on: no suggestion.
    few = lv.summarize([("cry", 12.0, 9.0, "n1")] * 19 + [("cry", 12.0, 9.0, "n2")])
    assert not few["suggestion"]["ready"] and few["suggestion"]["safe_db"] is None

    # Hide quiet sounds: a quiet cough drops out of the list and the count, a quiet cry never does.
    now = time.time()
    with session() as s:
        s.add(Event(room_id=rid, start_ts=now - 50, end_ts=now - 30, cls="cough", confidence=0.9, peak_novelty=5.0))
        s.add(Event(room_id=rid, start_ts=now - 20, end_ts=now - 18, cls="cry", confidence=0.9, peak_novelty=5.0))
        s.commit()
    room = lambda: next(r for r in c.get("/rooms", headers=h).json() if r["id"] == rid)   # noqa: E731
    assert room()["unreviewed"] == 2
    assert c.put(f"/rooms/{rid}/levels", json={"hide_below_db": 6}, headers=h).json()["hide_below_db"] == 6.0
    evs = {e["cls"]: e for e in c.get(f"/rooms/{rid}/events", headers=h).json()}
    assert evs["cough"]["quiet"] is True and evs["cry"]["quiet"] is False and room()["unreviewed"] == 1
    c.put(f"/rooms/{rid}/levels", json={"hide_below_db": 0}, headers=h)                   # undo
    assert room()["unreviewed"] == 2

    # Raise the trigger, check the pipeline took it, and put it back.
    assert c.put(f"/rooms/{rid}/levels", json={"trigger_db": 6.2}, headers=h).json()["trigger_db"] == 6.0
    assert pipe.rooms[rid].open_db == 6.0
    c.put(f"/rooms/{rid}/levels", json={"trigger_db": 4}, headers=h)
    assert pipe.rooms[rid].open_db == 4.0
    assert c.put(f"/rooms/{rid}/levels", json={"trigger_db": 20}, headers=h).status_code == 422


def test_only_sounds_from_when_the_machine_was_on_ask_for_review(api):
    import time
    c, pipe, clock, _ = api
    h = {"Authorization": f"Bearer {_login(c).json()['token']}"}
    rid = c.post("/rooms", json={"name": "Bedroom"}, headers=h).json()["id"]
    now = time.time()
    with session() as s:
        for i, (on, alerted) in enumerate([(True, False), (False, False), (None, False), (False, True)]):
            s.add(Event(room_id=rid, start_ts=now - 100 * (i + 1), end_ts=now - 100 * (i + 1) + 5, cls="cry",
                        confidence=0.9, would_alert=True, machine_on=on, alerted=alerted))
        s.commit()
    room = next(r for r in c.get("/rooms", headers=h).json() if r["id"] == rid)
    assert room["unreviewed"] == 2 and "machine_on" in room
    asked = c.get(f"/rooms/{rid}/events", params={"unreviewed": True}, headers=h).json()
    assert sorted(str(e["machine_on"]) for e in asked) == ["None", "True"]     # not even one that alerted
    assert len(c.get(f"/rooms/{rid}/events", headers=h).json()) == 4         # daytime ones are still listed


def test_only_asleep_is_off_until_chosen_and_reaches_the_pipeline(api):
    c, pipe, *_ = api
    h = {"Authorization": f"Bearer {_login(c).json()['token']}"}
    room = c.post("/rooms", json={"name": "Bedroom"}, headers=h).json()
    assert room["only_asleep"] is False and room["alerts_paused"] is False
    c.patch(f"/rooms/{room['id']}", json={"shadow_mode": False}, headers=h)
    assert pipe.rooms[room["id"]].only_asleep is False
    got = c.patch(f"/rooms/{room['id']}", json={"only_asleep": True}, headers=h).json()
    assert got["only_asleep"] is True and pipe.rooms[room["id"]].only_asleep is True
    assert "alerts only with the machine on" in c.get("/system/diagnostics", headers=h).json()["text"]
    assert c.patch(f"/rooms/{room['id']}", json={"only_asleep": False}, headers=h).json()["only_asleep"] is False
