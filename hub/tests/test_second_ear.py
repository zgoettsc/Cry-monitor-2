"""The export and the outside second opinion: only tagged clips, no names, no
key leaks, answers never become tags, and a refusal stops it with a reason."""
import io
import json
import time
import zipfile

import numpy as np

from crymonitor.audio.store import save_flac
from crymonitor.config import settings
from crymonitor.db import Label, Room, session
from crymonitor.detect import second_ear as se

from .conftest import SR, cry, sound_machine
from .test_api import _login, api  # noqa: F401


def _tags():
    rng = np.random.default_rng(1)
    with session() as s:
        s.add(Room(id=1, name="Hugh's secret room"))
        s.flush()
        for i, kind in enumerate(["cry", "calling", "talking", "background"]):
            path = settings.labeled_dir / "1" / f"{i + 1}.flac"
            x = sound_machine(40 if i == 2 else 3, rng)
            if kind == "cry":
                x = x + cry(3)
            save_flac(path, (np.clip(x, -1, 1) * 32767).astype(np.int16), SR)
            s.add(Label(id=i + 1, room_id=1, start_ts=1_800_000_000 + i * 100, end_ts=1_800_000_003 + i * 100,
                        cls=kind, audio_path=str(path)))
        s.commit()


def test_export_holds_only_tagged_clips_and_no_names(api):  # noqa: F811
    c, *_ = api
    h = {"Authorization": f"Bearer {_login(c).json()['token']}"}
    _tags()
    r = c.get("/system/export-tags", headers=h)
    assert r.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert len([n for n in z.namelist() if n.startswith("clips/")]) == 4
    text = z.read("clips.json").decode()
    assert "Hugh" not in text
    clips = json.loads(text)["clips"]
    assert [k["kind"] for k in clips] == ["cry", "calling", "talking", "background"] and clips[0]["night"] == 1
    assert c.get("/system/export-tags").status_code == 401


def test_second_opinion_is_blind_marked_and_never_retags(api):  # noqa: F811
    c, *_ = api
    h = {"Authorization": f"Bearer {_login(c).json()['token']}"}
    _tags()
    ear = c.app.state.second_ear
    assert c.post("/system/second-ear/start", headers=h).status_code == 409        # nothing without a key
    key = "sk-test-abcdefghijklmnopqrstuvwxyz"
    got = c.put("/system/second-ear/key", json={"api_key": key}, headers=h)
    assert got.json()["has_key"] and got.json()["waiting"] == 4 and key not in got.text
    assert (se.key_path().stat().st_mode & 0o777) == 0o600
    heard = []

    def fake(wav, k):
        assert k == key and wav[:4] == b"RIFF" and len(wav) <= 44 + se.MAX_SECONDS * SR * 2 + 100
        heard.append(wav)
        return {"kind": "cry", "sure": 0.9, "heard": "a child"}
    ear.ask = fake
    c.post("/system/second-ear/start", headers=h)
    for _ in range(100):
        st = c.get("/system/second-ear", headers=h).json()
        if not st["running"]:
            break
        time.sleep(0.05)
    r = st["result"]
    assert len(heard) == 4 and st["waiting"] == 0
    assert (r["same"], r["alert_caught"], r["alert_missed"], r["alert_false"]) == (1, 2, 0, 2)
    with session() as s:
        assert [l.cls for l in s.query(Label).order_by(Label.id)] == ["cry", "calling", "talking", "background"]
    assert "Hugh" not in se.ASK and "Simon" not in se.ASK
    assert "SECOND OPINION" in c.get("/system/diagnostics", headers=h).json()["text"]
    assert c.request("DELETE", "/system/second-ear/key", headers=h).json()["has_key"] is False


def test_a_refused_key_stops_with_a_reason(api):  # noqa: F811
    c, *_ = api
    _login(c)
    _tags()
    se.save_key("sk-bad-abcdefghijklmnopqrstuvwxyz")

    def refuse(wav, k):
        raise se.Refused("OpenAI did not accept the key.")
    ear = se.SecondEar(ask=refuse)
    ear.run()
    st = ear.status()
    assert not st["running"] and st["message"] == "OpenAI did not accept the key." and st["result"] is None


def test_request_shape_and_answer_reading(monkeypatch):
    import httpx
    sent = {}

    class R:
        status_code = 200

        def json(self):
            return {"output": [{"type": "reasoning"}, {"type": "message", "content": [
                {"type": "output_text", "text": '{"kind":"calling","sure":0.8,"heard":"Daddy"}'}]}]}

    def post(url, headers, json, timeout):
        sent.update(url=url, body=json, auth=headers["Authorization"])
        return R()
    monkeypatch.setattr(httpx, "post", post)
    assert se.ask_openai(b"RIFFxx", "k")["kind"] == "calling"
    part = sent["body"]["input"][0]["content"][0]
    assert part["type"] == "input_audio" and part["audio_url"].startswith("data:audio/wav;base64,")
    assert sent["body"]["store"] is False and sent["body"]["text"]["format"]["strict"] is True


def test_keys_are_hidden_in_reports():
    from crymonitor.diagnostics import scrub
    assert "sk-" not in scrub("key sk-proj-abcdefghijklmnopqrstuvwxyz1234")


def test_a_second_listen_settles_where_they_differ(api):  # noqa: F811
    """Only alert-or-not differences are asked about; the person's answer is
    kept, changes the tag only if they change it, and is not asked again."""
    from crymonitor.db import set_setting
    c, *_ = api
    h = {"Authorization": f"Bearer {_login(c).json()['token']}"}
    _tags()
    with session() as s:
        set_setting(s, se.RESULTS_KEY, {"1": {"kind": "scream", "sure": 1, "heard": ""},        # both alert: fine
                                        "2": {"kind": "talking", "sure": 1, "heard": "a chat"},
                                        "3": {"kind": "calling", "sure": 1, "heard": "Daddy"}})
        s.query(Label).update({Label.trained_version: 1})
        s.commit()
    def left():
        return [d["id"] for d in c.get("/system/second-ear", headers=h).json()["disagreements"]]
    assert left() == [2, 3]
    audio = c.get("/labels/3/audio", headers=h)
    assert audio.status_code == 200 and audio.content[:4] == b"RIFF"
    assert c.get("/labels/3/audio").status_code == 401
    assert c.post("/system/second-ear/settle/2", json={"cls": "calling"}, headers=h).status_code == 200    # kept
    assert left() == [3]
    assert c.post("/system/second-ear/settle/3", json={"cls": "nonsense"}, headers=h).status_code == 422
    c.post("/system/second-ear/settle/3", json={"cls": "calling"}, headers=h)
    assert left() == []
    with session() as s:
        two, three = s.get(Label, 2), s.get(Label, 3)
        assert (two.cls, two.trained_version) == ("calling", 1) and (three.cls, three.trained_version) == ("calling", 0)
