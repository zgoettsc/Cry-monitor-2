"""Database schema (SQLite via SQLAlchemy). Fresh v2 schema, no legacy columns."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Iterator, Optional

from sqlalchemy import (Boolean, Float, ForeignKey, Integer, String, Text, create_engine, event)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.types import TypeDecorator

from .config import DEFAULT_ALERT_CLASSES, settings


def now_ts() -> float:
    return dt.datetime.now(dt.timezone.utc).timestamp()


class JSONText(TypeDecorator):
    """JSON stored as TEXT."""
    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect) -> Optional[str]:
        return None if value is None else json.dumps(value)

    def process_result_value(self, value: Optional[str], dialect) -> Any:
        return None if value is None else json.loads(value)


class Base(DeclarativeBase):
    pass


class Setting(Base):
    """Hub-wide key/value settings (hub name, remote URL, ...)."""
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONText)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    google_sub: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(120), default="")
    role: Mapped[str] = mapped_column(String(16), default="member")  # owner | member
    timezone: Mapped[str] = mapped_column(String(64), default="America/Chicago")
    created_at: Mapped[float] = mapped_column(Float, default=now_ts)


class PushDevice(Base):
    """A phone that receives alerts. platform is 'ios' today; 'android' later."""
    __tablename__ = "push_devices"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    platform: Mapped[str] = mapped_column(String(16), default="ios")
    token: Mapped[str] = mapped_column(String(255), unique=True)
    sandbox: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[float] = mapped_column(Float, default=now_ts)


class Invite(Base):
    __tablename__ = "invites"
    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    expires_at: Mapped[float] = mapped_column(Float)
    used_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True)


class Room(Base):
    __tablename__ = "rooms"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    # Shadow mode: detect and log, but never notify. On until the model is trusted.
    shadow_mode: Mapped[bool] = mapped_column(Boolean, default=True)
    alert_classes: Mapped[list] = mapped_column(JSONText, default=lambda: list(DEFAULT_ALERT_CLASSES))
    # 0..1; higher = more sensitive (lower thresholds). Per-user overrides in UserRoomPrefs.
    sensitivity: Mapped[float] = mapped_column(Float, default=0.5)
    # Learned sound-machine spectrum (per-band dB) so it survives restarts.
    baseline: Mapped[Optional[list]] = mapped_column(JSONText, nullable=True)
    baseline_at: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    model_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float, default=now_ts)


class Node(Base):
    """A plug-in microphone unit. id is derived from its MAC ("wren-a1b2c3")."""
    __tablename__ = "nodes"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    room_id: Mapped[Optional[int]] = mapped_column(ForeignKey("rooms.id", ondelete="SET NULL"), nullable=True)
    fw_version: Mapped[str] = mapped_column(String(16), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    rssi: Mapped[int] = mapped_column(Integer, default=0)
    last_seen: Mapped[float] = mapped_column(Float, default=0.0)
    first_seen: Mapped[float] = mapped_column(Float, default=now_ts)


class UserRoomPrefs(Base):
    """One person's alert settings for one room."""
    __tablename__ = "user_room_prefs"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    sensitivity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # None = room default
    min_duration_s: Mapped[int] = mapped_column(Integer, default=10)
    tone: Mapped[str] = mapped_column(String(64), default="default")
    critical: Mapped[bool] = mapped_column(Boolean, default=False)  # break through silent/Focus
    # [{"days":[0..6] (Mon=0), "start":"19:00", "end":"07:00"}]; empty = always on.
    schedules: Mapped[list] = mapped_column(JSONText, default=list)
    realert_minutes: Mapped[int] = mapped_column(Integer, default=5)
    snooze_until: Mapped[float] = mapped_column(Float, default=0.0)


class TracePoint(Base):
    """One second of the sound tracing graph."""
    __tablename__ = "trace"
    room_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[int] = mapped_column(Integer, primary_key=True)  # epoch seconds
    dbfs: Mapped[float] = mapped_column(Float)
    novelty: Mapped[float] = mapped_column(Float)   # dB above the sound-machine baseline
    cls: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    p: Mapped[Optional[float]] = mapped_column(Float, nullable=True)


class Event(Base):
    """A stretch of sound that rose above the baseline."""
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), index=True)
    start_ts: Mapped[float] = mapped_column(Float, index=True)
    end_ts: Mapped[float] = mapped_column(Float)
    peak_dbfs: Mapped[float] = mapped_column(Float, default=-120.0)
    peak_novelty: Mapped[float] = mapped_column(Float, default=0.0)
    cls: Mapped[str] = mapped_column(String(16), default="other")
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    probs: Mapped[dict] = mapped_column(JSONText, default=dict)
    would_alert: Mapped[bool] = mapped_column(Boolean, default=False)
    alerted: Mapped[bool] = mapped_column(Boolean, default=False)
    suppressed: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    # None = not reviewed; True = model was right; False = corrected by a label.
    reviewed_correct: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    # Someone pressed "Not a cry" on the alert: a false alarm to sort out at review.
    flagged: Mapped[bool] = mapped_column(Boolean, default=False)
    audio_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    # Was the sound machine running? None = not known.
    machine_on: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)


class Label(Base):
    """A human tag over a time span. The only source of training truth."""
    __tablename__ = "labels"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), index=True)
    start_ts: Mapped[float] = mapped_column(Float)
    end_ts: Mapped[float] = mapped_column(Float)
    cls: Mapped[str] = mapped_column(String(16))
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True)
    event_id: Mapped[Optional[int]] = mapped_column(ForeignKey("events.id", ondelete="SET NULL"), nullable=True)
    audio_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    created_at: Mapped[float] = mapped_column(Float, default=now_ts)
    trained_version: Mapped[int] = mapped_column(Integer, default=0)


class ModelVersion(Base):
    __tablename__ = "model_versions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    path: Mapped[str] = mapped_column(String(512))
    n_labels: Mapped[int] = mapped_column(Integer)
    metrics: Mapped[dict] = mapped_column(JSONText, default=dict)
    created_at: Mapped[float] = mapped_column(Float, default=now_ts)


_engine = None
_Session: Optional[sessionmaker] = None


def init_db(url: Optional[str] = None) -> None:
    """Create the engine and tables. Call once at startup (tests pass a URL)."""
    global _engine, _Session
    if url is None:
        settings.ensure_dirs()
        url = f"sqlite:///{settings.db_path}"
    kwargs: dict = {"connect_args": {"check_same_thread": False}}
    if url.endswith(":memory:") or url == "sqlite://":
        from sqlalchemy.pool import StaticPool
        kwargs["poolclass"] = StaticPool
    _engine = create_engine(url, **kwargs)

    @event.listens_for(_engine, "connect")
    def _pragmas(conn, _rec):  # WAL so the API can read while the pipeline writes
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    Base.metadata.create_all(_engine)
    # Columns added since a hub's database was first made (create_all only adds tables).
    with _engine.begin() as conn:
        have = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(events)")}
        if "machine_on" not in have:
            conn.exec_driver_sql("ALTER TABLE events ADD COLUMN machine_on BOOLEAN")
    _Session = sessionmaker(bind=_engine, expire_on_commit=False)


def session() -> Session:
    if _Session is None:
        init_db()
    return _Session()  # type: ignore[misc]


def get_db() -> Iterator[Session]:
    """FastAPI dependency."""
    s = session()
    try:
        yield s
    finally:
        s.close()


def get_setting(s: Session, key: str, default: Any = None) -> Any:
    row = s.get(Setting, key)
    return default if row is None else row.value


def set_setting(s: Session, key: str, value: Any) -> None:
    row = s.get(Setting, key)
    if row is None:
        s.add(Setting(key=key, value=value))
    else:
        row.value = value


def ensure_hub_id(s: Session) -> str:
    """Stable random id for this hub, created on first use."""
    import secrets
    hub_id = get_setting(s, "hub_id")
    if hub_id is None:
        hub_id = secrets.token_hex(4)
        set_setting(s, "hub_id", hub_id)
        s.commit()
    return hub_id
