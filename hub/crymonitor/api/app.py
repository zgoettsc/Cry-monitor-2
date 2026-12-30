"""HTTP API used by the iPhone app (and any future Android/web client)."""

from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

import soundfile as sf
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, or_
from sqlalchemy.orm import Session

from .. import config
from ..audio.store import save_flac, wav_bytes
from ..config import CLASSES, VERSION, settings
from ..db import (Event, Invite, Label, ModelVersion, Node, PushDevice, Room, TracePoint, User,
                  UserRoomPrefs, ensure_hub_id, get_db, get_setting, now_ts, session, set_setting)
from ..detect import levels
from ..detect import train as trainer
from ..detect.alerts import merged_class_rules
from ..detect.second_ear import SETTLED_KEY, SecondEar, forget_key, save_key
from . import auth
from .auth import current_user, owner

MAX_AUDIO_SECONDS = 180
log = logging.getLogger(__name__)


# ---------- request bodies ----------

class LoginIn(BaseModel):
    id_token: str
    invite_code: Optional[str] = None
    timezone: Optional[str] = None

class RoomIn(BaseModel):
    name: Optional[str] = None
    shadow_mode: Optional[bool] = None
    only_asleep: Optional[bool] = None      # alert only while the sound machine is on
    alert_classes: Optional[list[str]] = None
    sensitivity: Optional[float] = Field(default=None, ge=0, le=1)

class PrefsIn(BaseModel):
    enabled: Optional[bool] = None
    sensitivity: Optional[float] = Field(default=None, ge=0, le=1)
    use_room_sensitivity: bool = False
    min_duration_s: Optional[int] = Field(default=None, ge=1, le=600)
    tone: Optional[str] = None
    critical: Optional[bool] = None
    schedules: Optional[list[dict]] = None
    realert_minutes: Optional[int] = Field(default=None, ge=1, le=120)
    # {"talking": {"enabled": true, "start": "19:00", "end": "07:00"}}; no start/end = all day
    class_rules: Optional[dict[str, dict]] = None

class LabelIn(BaseModel):
    start_ts: float
    end_ts: float
    cls: str

class SettleIn(BaseModel):
    cls: str = Field(pattern=f"^({'|'.join(CLASSES)})$")


class MySettingsIn(BaseModel):
    # Minutes a room may be offline or silent before this person is told. 0 = never.
    health_alert_minutes: int = Field(30, ge=0, le=240)


class ReviewIn(BaseModel):
    correct: bool
    cls: Optional[str] = None   # the right class when correct is False

class NodeIn(BaseModel):
    room_id: Optional[int] = None

class PushIn(BaseModel):
    token: str
    platform: str = "ios"
    sandbox: bool = False

class ApnsIn(BaseModel):
    key_p8: str
    key_id: str
    team_id: str

class LevelsIn(BaseModel):
    trigger_db: Optional[float] = Field(None, ge=3, le=12)
    hide_below_db: Optional[float] = Field(None, ge=0, le=15)


class AnswerManyIn(BaseModel):
    ids: list[int]
    cls: Optional[str] = None


class ReviewClearIn(BaseModel):
    older_than_hours: float = Field(24, ge=0, le=24 * 365)


class RemoteIn(BaseModel):
    tunnel_token: str
    public_url: str

class SecondEarKeyIn(BaseModel):
    api_key: str = Field(min_length=20, max_length=400)


class MeIn(BaseModel):
    name: Optional[str] = None
    timezone: Optional[str] = None


def diagnostics_started() -> float:
    from .. import diagnostics
    return diagnostics.STARTED


def _room(db: Session, room_id: int) -> Room:
    room = db.get(Room, room_id)
    if room is None:
        raise HTTPException(404, "Room not found")
    return room


# A sound asks to be reviewed only when a person's answer is worth their time:
# it alerted or would have, someone flagged it, the hub guessed a kind that can
# alert, the hub was unsure, or it went on for a while. Short sounds the hub is
# confident about (a cough, a bump) stay in the list with their Tag button but
# do not ask. Everything from before a room's "cleared" time has been waved off.
REVIEW_UNSURE_BELOW = 0.6
REVIEW_LONG_SECONDS = 10.0
REVIEW_KINDS = ("cry", "scream", "calling")


def _levels_setting(db: Session, room_id: int) -> dict:
    """A room's two loudness settings. trigger_db: how far above the sound machine
    a sound must be to start a clip. hide_below_db: quieter untagged sounds are
    kept but left out of the list and the review count (0 = show everything)."""
    stored = get_setting(db, f"levels:{room_id}") or {}
    return {"trigger_db": float(stored.get("trigger_db", levels.DEFAULT_TRIGGER_DB)),
            "hide_below_db": float(stored.get("hide_below_db", 0.0))}


def _matters(e) -> bool:
    return bool(e.flagged or e.would_alert or e.alerted or e.cls in REVIEW_KINDS)


def _review_cleared(db: Session, room_id: int) -> float:
    return float(get_setting(db, f"review_cleared:{room_id}", 0) or 0)


def needs_review_filter(db: Session, room_id: int):
    return and_(Event.room_id == room_id, Event.reviewed_correct.is_(None), Event.end_ts > Event.start_ts,
                Event.start_ts >= _review_cleared(db, room_id),
                # The children sleep only with the sound machine on. Sounds from
                # when it was known to be off stay in the list but do not ask,
                # unless someone pressed "Not a cry" on them.
                or_(Event.machine_on.is_(None), Event.machine_on.is_(True), Event.flagged.is_(True)),
                or_(Event.flagged.is_(True), Event.would_alert.is_(True), Event.alerted.is_(True),
                    Event.cls.in_(REVIEW_KINDS),
                    # ...and, unless it is quieter than the room's "hide below" level:
                    and_(Event.peak_novelty >= _levels_setting(db, room_id)["hide_below_db"],
                         or_(Event.confidence < REVIEW_UNSURE_BELOW,
                             (Event.end_ts - Event.start_ts) >= REVIEW_LONG_SECONDS))))


def _room_out(r: Room, db: Session, pipeline=None) -> dict:
    nodes = db.query(Node).filter(Node.room_id == r.id).all()
    online = any(now_ts() - n.last_seen < settings.node_offline_seconds for n in nodes)
    pending = db.query(Event).filter(needs_review_filter(db, r.id)).count()
    live = pipeline.live_status(r.id) if pipeline is not None else {"novelty": 0.0, "active": None}
    health = pipeline.health(r.id) if pipeline is not None else {"state": "ok", "since": None}
    active_id = live["active"]["event_id"] if live["active"] else -1
    last = db.query(Event).filter(Event.room_id == r.id, Event.end_ts > Event.start_ts,
                                  Event.id != active_id).order_by(Event.start_ts.desc()).first()
    recent = db.query(TracePoint.novelty).filter(TracePoint.room_id == r.id).order_by(
        TracePoint.ts.desc()).limit(27).all()
    return {"novelty": live["novelty"], "active": live["active"], "machine_on": live.get("machine_on"),
            "only_asleep": bool(get_setting(db, f"only_asleep:{r.id}", False)),
            "alerts_paused": bool(live.get("alerts_paused")),
            "last_event": None if last is None else {"cls": last.cls, "start_ts": last.start_ts,
                                                     "end_ts": last.end_ts, "alerted": last.alerted},
            "recent": [round(float(x[0]), 1) for x in reversed(recent)],
            "id": r.id, "name": r.name, "shadow_mode": r.shadow_mode, "alert_classes": r.alert_classes,
            "sensitivity": r.sensitivity, "model_version": r.model_version,
            "has_baseline": r.baseline is not None, "baseline_at": r.baseline_at,
            "online": online or health["state"] in ("ok", "silent"),
            "health": health["state"], "health_since": health["since"],
            "nodes": [n.id for n in nodes], "unreviewed": pending}


def _events_out(db: Session, events: list) -> list[dict]:
    """Events with the tag a person gave them (the newest tag covering each one)."""
    if not events:
        return []
    room_ids = {e.room_id for e in events}
    lo, hi = min(e.start_ts for e in events) - 600, max(e.end_ts for e in events) + 600
    labels = db.query(Label).filter(Label.room_id.in_(room_ids), Label.end_ts >= lo,
                                    Label.start_ts <= hi).order_by(Label.created_at).all()
    hide = {rid: _levels_setting(db, rid)["hide_below_db"] for rid in room_ids}
    out = []
    for e in events:
        tag = None
        for lab in labels:      # oldest first, so the newest match wins
            if lab.room_id == e.room_id and (lab.event_id == e.id or (
                    lab.start_ts <= e.start_ts + 0.5 and lab.end_ts >= e.end_ts - 0.5)):
                tag = lab.cls
        row = _event_out(e, tag)
        # "quiet": below the room's hide level, untagged, and not a kind that matters.
        # The app leaves these out of its list unless asked to show them.
        row["quiet"] = bool(tag is None and e.reviewed_correct is None and not _matters(e)
                            and e.peak_novelty < hide[e.room_id])
        out.append(row)
    return out


def _node_out(n: Node, pipeline=None) -> dict:
    ok, fitted = (getattr(pipeline, "node_mics", None) or {}).get(n.id, (None, None))
    return {"mics_ok": ok, "mics_fitted": fitted,
            "id": n.id, "room_id": n.room_id, "fw_version": n.fw_version, "ip": n.ip, "rssi": n.rssi,
            "last_seen": n.last_seen, "online": now_ts() - n.last_seen < settings.node_offline_seconds}


def _event_out(e: Event, label_cls: Optional[str] = None) -> dict:
    return {"label_cls": label_cls, "id": e.id, "room_id": e.room_id, "start_ts": e.start_ts, "end_ts": e.end_ts, "cls": e.cls,
            "confidence": e.confidence, "probs": e.probs, "peak_dbfs": e.peak_dbfs,
            "peak_novelty": e.peak_novelty, "would_alert": e.would_alert, "alerted": e.alerted,
            "suppressed": e.suppressed, "machine_on": e.machine_on, "reviewed_correct": e.reviewed_correct, "flagged": e.flagged}


def _label_out(l: Label) -> dict:
    return {"id": l.id, "room_id": l.room_id, "start_ts": l.start_ts, "end_ts": l.end_ts, "cls": l.cls,
            "event_id": l.event_id, "created_at": l.created_at}


def _prefs(db: Session, user: User, room_id: int) -> UserRoomPrefs:
    p = db.get(UserRoomPrefs, (user.id, room_id))
    if p is None:
        p = UserRoomPrefs(user_id=user.id, room_id=room_id)
        db.add(p)
        db.commit()
    return p


def _prefs_out(p: UserRoomPrefs, db: Optional[Session] = None, room: Optional[Room] = None) -> dict:
    out = {"enabled": p.enabled, "sensitivity": p.sensitivity, "min_duration_s": p.min_duration_s,
           "tone": p.tone, "critical": p.critical, "schedules": p.schedules,
           "realert_minutes": p.realert_minutes, "snooze_until": p.snooze_until}
    if db is not None and room is not None:
        stored = get_setting(db, f"class_rules:{p.user_id}:{p.room_id}")
        out["class_rules"] = merged_class_rules(stored, room.alert_classes)
    return out


def create_app(pipeline=None) -> FastAPI:
    """Build the API. `pipeline` is the live Pipeline (None in some tests)."""
    app = FastAPI(title="Wren hub", version=VERSION)
    train_lock = threading.Lock()
    ear = SecondEar()
    app.state.second_ear = ear

    def hub_info(db: Session) -> dict:
        hub_id = ensure_hub_id(db)
        return {"id": hub_id, "name": get_setting(db, "hub_name", "Wren hub"), "version": VERSION,
                "claimed": db.query(User).count() > 0,
                "remote_url": get_setting(db, "remote_url"), "classes": list(CLASSES),
                "hostname": socket.gethostname()}

    def add_label(db: Session, room_id: int, start: float, end: float, cls: str,
                  user: User, event_id: Optional[int] = None, train: bool = True) -> Label:
        if cls not in CLASSES:
            raise HTTPException(422, f"Unknown class '{cls}'")
        if not (0 < end - start <= 600):
            raise HTTPException(422, "A tag must be between 0 and 10 minutes long")
        lab = Label(room_id=room_id, start_ts=start, end_ts=end, cls=cls, user_id=user.id, event_id=event_id)
        db.add(lab)
        db.flush()
        if pipeline is not None:
            pcm = pipeline.store.read(room_id, start, end)
            if pcm.any():
                path = settings.labeled_dir / str(room_id) / f"{lab.id}.flac"
                save_flac(path, pcm, settings.sample_rate)
                lab.audio_path = str(path)
        else:
            pcm = None
        # Any event fully inside the tagged span is now reviewed.
        for ev in db.query(Event).filter(Event.room_id == room_id, Event.start_ts >= start - 0.5,
                                         Event.end_ts <= end + 0.5).all():
            ev.reviewed_correct = ev.cls == cls
        db.commit()
        # "That's just the sound machine" should take effect now, not after training.
        # Only after the commit above: the pipeline saves the profile through its
        # own database connection, which would otherwise wait on this one forever.
        if cls == "background" and pcm is not None and pcm.any():
            pipeline.set_background(room_id, pcm)
        if train:
            maybe_train(room_id)
        return lab

    def run_training(room_id: int) -> Optional[dict]:
        if pipeline is None or pipeline.embedder is None:
            return None
        with train_lock:
            class _Locked:
                def run(self, w):
                    return pipeline.embed(w)
            return trainer.train_room(room_id, _Locked(), pipeline.class_names)

    def maybe_train(room_id: int) -> None:
        if trainer.untrained_label_count(room_id) >= settings.auto_train_new_labels:
            threading.Thread(target=run_training, args=(room_id,), daemon=True).start()

    def retrain_after_update() -> None:
        """When the way models are trained changes, refit each room that has one."""
        for _ in range(60):                      # let the look-back find on and off first
            if pipeline is None or getattr(pipeline, "looked_back", True):
                break
            time.sleep(5)
        with session() as db:
            rooms = [r.id for r in db.query(Room).all() if r.model_version > 0
                     and get_setting(db, f"trained_rules:{r.id}", 0) != trainer.TRAINING_RULES]
        for rid in rooms:
            try:
                run_training(rid)
                with session() as db:
                    set_setting(db, f"trained_rules:{rid}", trainer.TRAINING_RULES)
                    db.commit()
            except Exception:  # noqa: BLE001
                log.exception("could not retrain room %s", rid)

    app.state.retrain_after_update = retrain_after_update

    # ---------- hub + sign-in ----------

    @app.get("/", response_class=HTMLResponse)
    def home(db: Session = Depends(get_db)):
        h = hub_info(db)
        state = "paired" if h["claimed"] else "waiting to be paired from the Wren app"
        return f"<html><body style='font-family:system-ui;margin:3em'><h1>{h['name']}</h1>" \
               f"<p>Version {h['version']} &middot; {state}.</p></body></html>"

    @app.get("/hub")
    def hub(db: Session = Depends(get_db)):
        return hub_info(db)

    @app.post("/auth/login")
    def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
        claims = auth.verifier(body.id_token)
        uid, email = claims.get("sub") or claims.get("user_id"), claims.get("email", "")
        if not uid:
            raise HTTPException(401, "Sign-in token has no user id")
        user = db.query(User).filter(User.google_sub == uid).one_or_none()
        if user is None:
            if db.query(User).count() == 0:
                # First person to pair becomes the owner, and only from the home network.
                if auth.is_remote(request):
                    raise HTTPException(403, "Pair the hub from your home WiFi first")
                role = "owner"
            else:
                inv = db.get(Invite, (body.invite_code or "").upper())
                if inv is None or inv.used_by is not None or inv.expires_at < now_ts():
                    raise HTTPException(403, "This hub already has an owner. Ask them for an invite code.")
                role = "member"
            user = User(google_sub=uid, email=email, name=claims.get("name", ""), role=role)
            db.add(user)
            db.flush()
            if role == "member":
                inv.used_by = user.id
        if body.timezone:
            user.timezone = body.timezone
        db.commit()
        return {"token": auth.issue_session(user), "user": _user_out(user), "hub": hub_info(db)}

    def _user_out(u: User) -> dict:
        return {"id": u.id, "email": u.email, "name": u.name, "role": u.role, "timezone": u.timezone}

    @app.get("/me")
    def me(user: User = Depends(current_user)):
        return _user_out(user)

    @app.patch("/me")
    def me_update(body: MeIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
        u = db.get(User, user.id)
        if body.name is not None: u.name = body.name
        if body.timezone is not None: u.timezone = body.timezone
        db.commit()
        return _user_out(u)

    @app.post("/me/push")
    def register_push(body: PushIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
        dev = db.query(PushDevice).filter(PushDevice.token == body.token).one_or_none()
        if dev is None:
            dev = PushDevice(token=body.token)
            db.add(dev)
        dev.user_id, dev.platform, dev.sandbox, dev.updated_at = user.id, body.platform, body.sandbox, now_ts()
        db.commit()
        return {"ok": True}

    @app.post("/invites")
    def invite(user: User = Depends(owner), db: Session = Depends(get_db)):
        code = secrets.token_hex(3).upper()
        db.add(Invite(code=code, created_by=user.id, expires_at=now_ts() + 7 * 86400))
        db.commit()
        return {"code": code, "expires_at": now_ts() + 7 * 86400}

    @app.get("/users")
    def users(_: User = Depends(current_user), db: Session = Depends(get_db)):
        return [_user_out(u) for u in db.query(User).all()]

    # ---------- rooms + nodes ----------

    @app.get("/rooms")
    def rooms(_: User = Depends(current_user), db: Session = Depends(get_db)):
        return [_room_out(r, db, pipeline) for r in db.query(Room).order_by(Room.id).all()]

    @app.post("/rooms")
    def room_create(body: RoomIn, _: User = Depends(owner), db: Session = Depends(get_db)):
        if not body.name:
            raise HTTPException(422, "A room needs a name")
        r = Room(name=body.name)
        db.add(r)
        db.commit()
        return _room_out(r, db, pipeline)

    @app.patch("/rooms/{room_id}")
    def room_update(room_id: int, body: RoomIn, _: User = Depends(owner), db: Session = Depends(get_db)):
        r = _room(db, room_id)
        if body.name is not None: r.name = body.name
        if body.shadow_mode is not None: r.shadow_mode = body.shadow_mode
        if body.sensitivity is not None: r.sensitivity = body.sensitivity
        if body.alert_classes is not None:
            bad = [c for c in body.alert_classes if c not in CLASSES]
            if bad:
                raise HTTPException(422, f"Unknown classes: {bad}")
            r.alert_classes = body.alert_classes
        if body.only_asleep is not None:
            set_setting(db, f"only_asleep:{room_id}", body.only_asleep)
        db.commit()
        if pipeline is not None:
            pipeline.refresh()
        return _room_out(r, db, pipeline)

    @app.delete("/rooms/{room_id}")
    def room_delete(room_id: int, _: User = Depends(owner), db: Session = Depends(get_db)):
        db.delete(_room(db, room_id))
        db.commit()
        return {"ok": True}

    @app.post("/rooms/{room_id}/calibrate")
    def calibrate(room_id: int, _: User = Depends(current_user), db: Session = Depends(get_db)):
        _room(db, room_id)
        if pipeline is None:
            raise HTTPException(503, "Listening service is not running")
        pipeline.calibrate(room_id)
        return {"ok": True, "seconds": 20}

    @app.get("/rooms/{room_id}/prefs")
    def prefs_get(room_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
        room = _room(db, room_id)
        return _prefs_out(_prefs(db, user, room_id), db, room)

    @app.put("/rooms/{room_id}/prefs")
    def prefs_put(room_id: int, body: PrefsIn, user: User = Depends(current_user),
                  db: Session = Depends(get_db)):
        room = _room(db, room_id)
        p = _prefs(db, user, room_id)
        for k in ("enabled", "min_duration_s", "tone", "critical", "schedules", "realert_minutes", "sensitivity"):
            v = getattr(body, k)
            if v is not None:
                setattr(p, k, v)
        if body.use_room_sensitivity:
            p.sensitivity = None
        if body.class_rules is not None:
            clean = {}
            for cls, r in body.class_rules.items():
                if cls not in CLASSES or not isinstance(r, dict):
                    continue
                start, end = r.get("start") or None, r.get("end") or None
                for t in (start, end):
                    if t is not None and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
                        raise HTTPException(422, "Times look like 19:00")
                seconds = r.get("seconds")
                if seconds is not None and not (isinstance(seconds, (int, float)) and 1 <= seconds <= 120):
                    raise HTTPException(422, "A sound's alert time is 1 to 120 seconds")
                clean[cls] = {"enabled": bool(r.get("enabled")), "start": start if end else None,
                              "end": end if start else None}
                if seconds is not None:
                    clean[cls]["seconds"] = int(seconds)
            set_setting(db, f"class_rules:{user.id}:{room_id}", clean)
        db.commit()
        if pipeline is not None:
            pipeline.refresh()
        return _prefs_out(p, db, room)

    @app.post("/rooms/{room_id}/snooze")
    def snooze(room_id: int, minutes: int = Query(ge=0, le=720), user: User = Depends(current_user),
               db: Session = Depends(get_db)):
        p = _prefs(db, user, room_id)
        p.snooze_until = now_ts() + minutes * 60 if minutes else 0.0
        db.commit()
        return _prefs_out(p)

    @app.get("/nodes")
    def nodes(_: User = Depends(current_user), db: Session = Depends(get_db)):
        return [_node_out(n, pipeline) for n in db.query(Node).order_by(Node.first_seen).all()]

    @app.patch("/nodes/{node_id}")
    def node_update(node_id: str, body: NodeIn, _: User = Depends(owner), db: Session = Depends(get_db)):
        n = db.get(Node, node_id)
        if n is None:
            raise HTTPException(404, "Monitor not found")
        if body.room_id is not None:
            _room(db, body.room_id)
        n.room_id = body.room_id
        db.commit()
        if pipeline is not None:
            pipeline.refresh()
        return _node_out(n, pipeline)

    @app.delete("/nodes/{node_id}")
    def node_delete(node_id: str, _: User = Depends(owner), db: Session = Depends(get_db)):
        n = db.get(Node, node_id)
        if n:
            db.delete(n)
            db.commit()
        return {"ok": True}

    # ---------- timeline, audio, events, tags ----------

    @app.get("/rooms/{room_id}/timeline")
    def timeline(room_id: int, start: float, end: float, points: int = Query(600, ge=10, le=3000),
                 _: User = Depends(current_user), db: Session = Depends(get_db)):
        """The sound tracing graph: level and above-baseline novelty over time,
        thinned to about `points` samples, plus the events and tags in range."""
        _room(db, room_id)
        if end <= start or end - start > 3 * 86400:
            raise HTTPException(422, "Bad time range")
        rows = db.query(TracePoint).filter(TracePoint.room_id == room_id, TracePoint.ts >= int(start),
                                           TracePoint.ts < int(end)).order_by(TracePoint.ts).all()
        step = max(1, int((end - start) // points))
        out: list[dict] = []
        bucket: list[TracePoint] = []
        for r in rows + [None]:  # type: ignore[list-item]
            if r is not None and (not bucket or r.ts // step == bucket[0].ts // step):
                bucket.append(r)
                continue
            if bucket:
                top = max(bucket, key=lambda b: b.novelty)
                out.append({"ts": (bucket[0].ts // step) * step,
                            "dbfs": max(b.dbfs for b in bucket), "novelty": top.novelty,
                            "cls": top.cls, "p": top.p})
            bucket = [r] if r is not None else []
        events = db.query(Event).filter(Event.room_id == room_id, Event.end_ts >= start,
                                        Event.start_ts <= end).order_by(Event.start_ts).all()
        labels = db.query(Label).filter(Label.room_id == room_id, Label.end_ts >= start,
                                        Label.start_ts <= end).order_by(Label.start_ts).all()
        return {"step": step, "points": out, "events": _events_out(db, list(events)),
                "labels": [_label_out(l) for l in labels]}

    @app.get("/rooms/{room_id}/audio")
    def audio(room_id: int, start: float, end: float, _: User = Depends(current_user),
              db: Session = Depends(get_db)):
        _room(db, room_id)
        if pipeline is None:
            raise HTTPException(503, "Listening service is not running")
        if not (0 < end - start <= MAX_AUDIO_SECONDS):
            raise HTTPException(422, f"Audio requests are limited to {MAX_AUDIO_SECONDS} seconds")
        pcm = pipeline.store.read(room_id, start, end)
        if not pcm.any():
            raise HTTPException(404, "That audio is no longer stored")
        return Response(wav_bytes(pcm, settings.sample_rate), media_type="audio/wav")

    @app.get("/rooms/{room_id}/events")
    def events(room_id: int, unreviewed: bool = False, limit: int = Query(100, le=500),
               before: Optional[float] = None, _: User = Depends(current_user),
               db: Session = Depends(get_db)):
        q = db.query(Event).filter(Event.room_id == room_id, Event.end_ts > Event.start_ts)
        if before:
            q = q.filter(Event.start_ts < before)
        if unreviewed:
            # Review queue, most important first: false alarms someone flagged,
            # then anything that alerted or would have, then guesses of crying,
            # screaming or calling out, then the rest. Newest first within each.
            q = q.filter(needs_review_filter(db, room_id)).order_by(
                Event.flagged.desc(),
                case((or_(Event.alerted.is_(True), Event.would_alert.is_(True)), 0), else_=1),
                case((Event.cls.in_(REVIEW_KINDS), 0), else_=1),
                Event.start_ts.desc())
        else:
            q = q.order_by(Event.start_ts.desc())
        return _events_out(db, q.limit(limit).all())

    @app.post("/events/{event_id}/review")
    def review(event_id: int, body: ReviewIn, user: User = Depends(current_user),
               db: Session = Depends(get_db)):
        ev = db.get(Event, event_id)
        if ev is None:
            raise HTTPException(404, "Event not found")
        cls = ev.cls if body.correct else body.cls
        if cls is None:
            raise HTTPException(422, "Say what it actually was")
        end = min(ev.end_ts, ev.start_ts + 600)
        lab = add_label(db, ev.room_id, ev.start_ts, end, cls, user, event_id=ev.id)
        ev.reviewed_correct = body.correct
        db.commit()
        return {"event": _events_out(db, [ev])[0], "label": _label_out(lab)}

    @app.post("/rooms/{room_id}/events/answer")
    def answer_many(room_id: int, body: AnswerManyIn, user: User = Depends(current_user),
                    db: Session = Depends(get_db)):
        """Answer several sounds in one go. With no kind given, each is confirmed
        as what the hub guessed; with a kind, each is tagged as that."""
        _room(db, room_id)
        if body.cls is not None and body.cls not in CLASSES:
            raise HTTPException(422, f"Unknown class '{body.cls}'")
        done = []
        for ev in db.query(Event).filter(Event.room_id == room_id, Event.id.in_(body.ids[:200]),
                                         Event.end_ts > Event.start_ts).order_by(Event.start_ts).all():
            if body.cls is None and ev.reviewed_correct is not None:
                continue                     # already answered; confirming must not overwrite a tag
            cls = body.cls or ev.cls
            add_label(db, room_id, ev.start_ts, min(ev.end_ts, ev.start_ts + 600), cls, user,
                      event_id=ev.id, train=False)
            ev.reviewed_correct = cls == ev.cls
            done.append(ev)
        db.commit()
        if done:
            maybe_train(room_id)
        return {"events": _events_out(db, done), "unreviewed": _room_out(_room(db, room_id), db, pipeline)["unreviewed"]}

    def _levels_out(db: Session, room_id: int, tz: str) -> dict:
        """Per-kind loudness from this room's tags. Each tag's two numbers are
        worked out once from the per-second graph and kept, because the graph
        itself is only stored for a month."""
        # label id -> [peak, steady], or [] when it is left out: measured against a
        # wrong profile, or made with the sound machine off (a different background).
        st = pipeline.rooms.get(room_id) if pipeline is not None else None
        split = bool(st and st.machine.knows_both())
        key = f"label_levels{3 if split else 2}:{room_id}"
        cache = dict(get_setting(db, key) or {})
        labs = db.query(Label).filter(Label.room_id == room_id).all()
        live = {str(l.id) for l in labs}
        changed = any(k not in live for k in cache)
        cache = {k: v for k, v in cache.items() if k in live}
        clips, left_out = [], 0
        for lab in labs:
            got = cache.get(str(lab.id))
            if got is None:
                lo, hi = int(lab.start_ts), int(lab.end_ts)
                rows = db.query(TracePoint.ts, TracePoint.novelty).filter(
                    TracePoint.room_id == room_id, TracePoint.ts >= lo - levels.FLOOR_WINDOW_S,
                    TracePoint.ts <= hi + levels.FLOOR_WINDOW_S).all()
                pair = levels.clip_levels([float(n) for t, n in rows if lo <= t <= hi])
                if pair is None:
                    continue
                got = list(pair) if levels.reference_ok([float(n) for _, n in rows]) else []
                if split and pipeline.machine_was_on(db, room_id, lo, hi) is False:
                    got = []
                cache[str(lab.id)] = got
                changed = True
            if not got:
                left_out += 1
                continue
            clips.append((lab.cls, got[0], got[1], levels.night_of(lab.start_ts, tz)))
        if changed:
            set_setting(db, key, cache)
            db.commit()
        return {**levels.summarize(clips), **_levels_setting(db, room_id),
                "default_trigger_db": levels.DEFAULT_TRIGGER_DB, "left_out": left_out}

    @app.get("/rooms/{room_id}/levels")
    def room_levels(room_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
        _room(db, room_id)
        return _levels_out(db, room_id, user.timezone)

    @app.put("/rooms/{room_id}/levels")
    def room_levels_set(room_id: int, body: LevelsIn, user: User = Depends(owner),
                        db: Session = Depends(get_db)):
        """Change where clips start, or which quiet sounds are left out of the
        list. Both are plain settings: put the old number back to undo. Hiding
        deletes nothing; the trigger only affects sounds from now on."""
        _room(db, room_id)
        now = _levels_setting(db, room_id)
        if body.trigger_db is not None:
            now["trigger_db"] = round(body.trigger_db * 2) / 2
        if body.hide_below_db is not None:
            now["hide_below_db"] = round(body.hide_below_db * 2) / 2
        set_setting(db, f"levels:{room_id}", now)
        db.commit()
        if pipeline is not None:
            pipeline.refresh()
        return _levels_out(db, room_id, user.timezone)

    @app.post("/rooms/{room_id}/review/clear")
    def review_clear(room_id: int, body: ReviewClearIn, _: User = Depends(current_user),
                     db: Session = Depends(get_db)):
        """Wave off the backlog: sounds older than this stop asking to be reviewed.
        Nothing is deleted; they stay in the list and can still be played and tagged."""
        room = _room(db, room_id)
        before = now_ts() - body.older_than_hours * 3600
        set_setting(db, f"review_cleared:{room_id}", max(before, _review_cleared(db, room_id)))
        db.commit()
        return {"unreviewed": _room_out(room, db, pipeline)["unreviewed"]}

    @app.post("/events/{event_id}/reset")
    def reset(event_id: int, _: User = Depends(current_user), db: Session = Depends(get_db)):
        """Undo a tag: remove the tags made on this sound and put it back up for review."""
        ev = db.get(Event, event_id)
        if ev is None:
            raise HTTPException(404, "Event not found")
        for lab in db.query(Label).filter(Label.room_id == ev.room_id, Label.start_ts >= ev.start_ts - 0.5,
                                          Label.end_ts <= ev.end_ts + 0.5).all():
            if lab.audio_path:
                Path(lab.audio_path).unlink(missing_ok=True)
            db.delete(lab)
        ev.reviewed_correct = None
        db.commit()
        return _events_out(db, [ev])[0]

    @app.post("/events/{event_id}/not-alert")
    def not_alert(event_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
        """"Not a cry" on the lock screen: stop repeats and put it first in review."""
        ev = db.get(Event, event_id)
        if ev is None:
            raise HTTPException(404, "Event not found")
        ev.flagged = True
        db.commit()
        if pipeline is not None:
            pipeline.mute_event(event_id, user.id)
        return _event_out(ev)

    @app.get("/rooms/{room_id}/labels")
    def labels(room_id: int, limit: int = Query(200, le=1000), _: User = Depends(current_user),
               db: Session = Depends(get_db)):
        q = db.query(Label).filter(Label.room_id == room_id).order_by(Label.start_ts.desc())
        return [_label_out(l) for l in q.limit(limit).all()]

    @app.post("/rooms/{room_id}/labels")
    def label_create(room_id: int, body: LabelIn, user: User = Depends(current_user),
                     db: Session = Depends(get_db)):
        _room(db, room_id)
        return _label_out(add_label(db, room_id, body.start_ts, body.end_ts, body.cls, user))

    @app.delete("/labels/{label_id}")
    def label_delete(label_id: int, _: User = Depends(current_user), db: Session = Depends(get_db)):
        lab = db.get(Label, label_id)
        if lab:
            if lab.audio_path:
                Path(lab.audio_path).unlink(missing_ok=True)
            db.delete(lab)
            db.commit()
        return {"ok": True}

    # ---------- model ----------

    @app.get("/rooms/{room_id}/model")
    def model(room_id: int, _: User = Depends(current_user), db: Session = Depends(get_db)):
        r = _room(db, room_id)
        mv = db.query(ModelVersion).filter(ModelVersion.room_id == room_id).order_by(
            ModelVersion.version.desc()).first()
        counts: dict[str, int] = {}
        for lab in db.query(Label).filter(Label.room_id == room_id).all():
            counts[lab.cls] = counts.get(lab.cls, 0) + 1
        reviewed = db.query(Event).filter(Event.room_id == room_id, Event.reviewed_correct.isnot(None))
        return {"version": r.model_version, "trained_at": mv.created_at if mv else None,
                "metrics": mv.metrics if mv else None, "labels": counts,
                "labels_needed": max(0, trainer.MIN_LABELS - sum(counts.values())),
                "reviewed": reviewed.count(),
                "reviewed_correct": reviewed.filter(Event.reviewed_correct.is_(True)).count()}

    @app.post("/rooms/{room_id}/train")
    def train(room_id: int, _: User = Depends(current_user), db: Session = Depends(get_db)):
        _room(db, room_id)
        result = run_training(room_id)
        if result is None:
            raise HTTPException(409, f"Need at least {trainer.MIN_LABELS} tags of at least two kinds first")
        return result

    # ---------- live listen ----------

    @app.websocket("/rooms/{room_id}/live")
    async def live(ws: WebSocket, room_id: int):
        """Raw 16 kHz mono int16 PCM, one binary frame per network packet."""
        with session() as db:
            try:
                auth._user_from_token(ws.query_params.get("token"), db)
            except HTTPException:
                await ws.close(code=4401)
                return
        await ws.accept()
        if pipeline is None:
            await ws.close(code=1011)
            return
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        pipeline.live_subscribe(room_id, q)
        try:
            while True:
                await ws.send_bytes(await q.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            pipeline.live_unsubscribe(room_id, q)

    # ---------- system ----------

    @app.get("/system")
    def system(_: User = Depends(current_user), db: Session = Depends(get_db)):
        usage = shutil.disk_usage(settings.data_dir)
        pusher = getattr(pipeline, "pusher", None)
        return {**hub_info(db), "disk_free_gb": round(usage.free / 1e9, 1),
                "disk_total_gb": round(usage.total / 1e9, 1),
                "push_configured": bool(pusher and getattr(pusher, "configured", lambda: False)()),
                "model_ready": bool(pipeline and pipeline.embedder is not None),
                "audio_retention_hours": settings.audio_retention_hours,
                "started_at": diagnostics_started(),
                "firmware_version": _fw_version()}

    @app.get("/system/export-tags")
    def export_tags(user: User = Depends(owner)):
        """Every tagged clip in one file, for the owner to share where they choose."""
        from starlette.background import BackgroundTask

        from .. import export
        path = export.build(pipeline, user.timezone)
        return FileResponse(path, media_type="application/zip", filename="wren-tagged-clips.zip",
                            background=BackgroundTask(lambda: path.unlink(missing_ok=True)))

    # A second opinion from an outside AI. Owner only, off until a key is entered.
    @app.get("/system/second-ear")
    def second_ear(_: User = Depends(owner)):
        return ear.status()

    @app.put("/system/second-ear/key")
    def second_ear_key(body: SecondEarKeyIn, _: User = Depends(owner)):
        save_key(body.api_key)
        return ear.status()

    @app.delete("/system/second-ear/key")
    def second_ear_forget(_: User = Depends(owner)):
        ear.stop()
        forget_key()
        return ear.status()

    @app.post("/system/second-ear/start")
    def second_ear_start(_: User = Depends(owner)):
        if not ear.start():
            raise HTTPException(409, "Already running, or no key has been entered")
        return ear.status()

    @app.post("/system/second-ear/settle/{label_id}")
    def second_ear_settle(label_id: int, body: SettleIn, _: User = Depends(owner), db: Session = Depends(get_db)):
        """The person listened again: keep the tag or correct it. Their answer is
        final. Once none are left, the rooms learn from any corrections."""
        lab = db.get(Label, label_id)
        if lab is None:
            raise HTTPException(404, "That tag is gone")
        if lab.cls != body.cls:
            lab.cls, lab.trained_version = body.cls, 0
            for ev in db.query(Event).filter(Event.room_id == lab.room_id, Event.start_ts >= lab.start_ts - 0.5,
                                             Event.end_ts <= lab.end_ts + 0.5).all():
                ev.reviewed_correct = ev.cls == body.cls
        set_setting(db, SETTLED_KEY, sorted(set(get_setting(db, SETTLED_KEY) or []) | {label_id}))
        db.commit()
        if not ear.disagreements(db) and db.query(Label).filter(Label.trained_version == 0).count():
            rooms = [r.id for r in db.query(Room).filter(Room.model_version > 0).all()]
            threading.Thread(target=lambda: [run_training(r) for r in rooms], daemon=True).start()
        return ear.status()

    @app.get("/labels/{label_id}/audio")
    def label_audio(label_id: int, _: User = Depends(current_user), db: Session = Depends(get_db)):
        """The tag's own copy of the sound, which outlives the rolling recording."""
        lab = db.get(Label, label_id)
        if lab is None or not lab.audio_path or not Path(lab.audio_path).exists():
            raise HTTPException(404, "That audio is no longer stored")
        pcm, rate = sf.read(lab.audio_path, dtype="int16")
        return Response(wav_bytes(pcm, rate), media_type="audio/wav")

    @app.post("/system/second-ear/stop")
    def second_ear_stop(_: User = Depends(owner)):
        ear.stop()
        return ear.status()

    @app.get("/me/settings")
    def my_settings(user: User = Depends(current_user), db: Session = Depends(get_db)):
        return {"health_alert_minutes": int(get_setting(db, f"health_minutes:{user.id}", 30) or 0)}

    @app.put("/me/settings")
    def my_settings_update(body: MySettingsIn, user: User = Depends(current_user),
                           db: Session = Depends(get_db)):
        set_setting(db, f"health_minutes:{user.id}", body.health_alert_minutes)
        db.commit()
        return {"health_alert_minutes": body.health_alert_minutes}

    @app.get("/system/diagnostics")
    def diagnostics_report(_: User = Depends(owner), db: Session = Depends(get_db)):
        from .. import diagnostics
        return {"text": diagnostics.build(db, pipeline)}

    @app.put("/system/apns")
    def apns(body: ApnsIn, _: User = Depends(owner)):
        pusher = getattr(pipeline, "pusher", None)
        if pusher is None or not hasattr(pusher, "configure"):
            raise HTTPException(503, "Push service is not running")
        pusher.configure(body.key_p8, body.key_id, body.team_id)
        return {"ok": True}

    @app.post("/system/test-push")
    def test_push(user: User = Depends(current_user), db: Session = Depends(get_db)):
        from ..push.base import Alert
        pusher = getattr(pipeline, "pusher", None)
        sent = 0
        for dev in db.query(PushDevice).filter(PushDevice.user_id == user.id).all():
            if pusher and pusher.send(dev.platform, dev.token, dev.sandbox,
                                      Alert("Wren", "Test alert. Alerts are working.", 0, 0)):
                sent += 1
        return {"sent": sent}

    @app.put("/system/remote")
    def remote(body: RemoteIn, _: User = Depends(owner), db: Session = Depends(get_db)):
        """Turn on away-from-home access with a Cloudflare tunnel token."""
        try:
            # The token goes in on standard input, never as part of the command:
            # commands run this way are written to the hub's log.
            subprocess.run(["sudo", "-n", "/usr/local/bin/wren-remote"], input=body.tunnel_token.strip() + "\n",
                           text=True, check=True, capture_output=True, timeout=120)
        except (subprocess.SubprocessError, FileNotFoundError) as e:
            raise HTTPException(500, f"Could not start remote access: {e}") from e
        set_setting(db, "remote_url", body.public_url.rstrip("/"))
        db.commit()
        return hub_info(db)

    @app.post("/system/update")
    def update(_: User = Depends(owner)):
        try:
            subprocess.Popen(["sudo", "-n", "/usr/local/bin/wren-update"])
        except FileNotFoundError as e:
            raise HTTPException(500, "Updater is not installed on this hub") from e
        return {"ok": True, "note": "The hub will restart in a minute or two"}

    # ---------- firmware for the monitors (no sign-in: they are on the home network) ----------

    def _fw_version() -> Optional[str]:
        f = settings.firmware_dir / "version.txt"
        return f.read_text().strip() if f.exists() else None

    @app.get("/firmware/manifest")
    def fw_manifest():
        return {"version": _fw_version(), "path": "/firmware/node.bin"}

    @app.get("/firmware/node.bin")
    def fw_bin():
        f = settings.firmware_dir / "node.bin"
        if not f.exists():
            raise HTTPException(404, "No firmware available")
        return FileResponse(f, media_type="application/octet-stream")

    return app
