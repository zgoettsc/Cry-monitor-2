"""The listening pipeline: packets -> audio store -> features -> events -> alerts.

One `RoomState` per room. Audio arrives on the asyncio loop (cheap work only);
windows are handed to a single worker thread for the heavier analysis and
database writes.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from .audio.features import Baseline, FeatureExtractor
from .audio.machine import RULES as MACHINE_RULES
from .audio.machine import Background, MachineTracker, describe, two_backgrounds, was_on
from .audio.ring_buffer import RingBuffer
from .audio.store import RollingAudioStore
from .config import CLASSES, settings
from .db import (Event, Node, PushDevice, Room, TracePoint, User, UserRoomPrefs, get_setting, now_ts,
                 session, set_setting)
from .detect.alerts import (active_classes, alert_probability_threshold, local_time, merged_class_rules,
                            should_notify)
from .detect.classifier import Embedder, RoomClassifier
from .protocol import RESTART_REASONS, AudioPacket, Heartbeat, fnv1a_32
from .push.base import Alert, PushSender

log = logging.getLogger(__name__)

OPEN_NOVELTY_DB = 4.0      # dB above baseline that counts as "something is happening"
OPEN_WINDOWS = 2           # consecutive active windows to open an event (1 s)
CLOSE_GAP_S = 3.0          # quiet needed to close an event (cries have breaths)
MIN_EVENT_S = 1.0
SENS_STEPS = [round(alert_probability_threshold(s / 20), 3) for s in range(21)]


GERUNDS = {"cry": "Crying", "scream": "Screaming", "whimper": "Whimpering", "talking": "Talking",
           "moan": "Moaning", "breathing": "Loud breathing", "snore": "Snoring", "cough": "Coughing",
           "calling": "Calling out"}


def alert_text(cls: str, seconds: float, repeat: bool) -> str:
    """The line shown on the lock screen."""
    word = GERUNDS.get(cls, "Noise")
    if repeat:
        minutes = max(1, int(round(seconds / 60)))
        return f"Still {word.lower()}, {minutes} minute{'' if minutes == 1 else 's'} in"
    return f"{word} for {int(seconds)} seconds"


@dataclass
class OpenEvent:
    id: int
    start_ts: float
    last_active_ts: float
    probs_sum: np.ndarray
    n: int = 0
    peak_dbfs: float = -120.0
    peak_novelty: float = 0.0
    alert_seconds_at: dict = field(default_factory=lambda: {t: 0.0 for t in SENS_STEPS})
    # user_id -> how far this sound has got toward an alert for that person (1 = there).
    # Each type counts at its own pace: a second of calling out is worth more than one of crying.
    progress: dict = field(default_factory=dict)
    sent: dict = field(default_factory=dict)        # user_id -> last push ts
    pushed: set = field(default_factory=set)        # users who have had a real alert for this event
    muted: set = field(default_factory=set)         # users who pressed "Not a cry"
    cls: str = "other"
    would_alert: bool = False
    alerted: bool = False
    suppressed: Optional[str] = None


ADOPTABLE_CLASSES = ("other", "background")
VOICES = ("cry", "scream", "calling", "whimper", "talking", "moan")    # never taken for the machine starting


@dataclass
class RoomState:
    room_id: int
    ring: RingBuffer
    fx: FeatureExtractor
    clf: RoomClassifier
    next_ts: float = 0.0            # wall-clock time of the next sample to arrive
    active_run: int = 0
    event: Optional[OpenEvent] = None
    sec: int = 0                    # trace second being accumulated
    sec_rows: list = field(default_factory=list)
    alert_classes: tuple = ("cry", "scream")
    sensitivity: float = 0.5
    shadow: bool = True
    novelty: float = 0.0            # latest dB above the sound machine
    calibrating_until: float = 0.0
    calib_frames: list = field(default_factory=list)
    baseline_saved: float = 0.0
    last_audio_ts: float = 0.0      # when sound last arrived from this room's monitor
    silent_since: float = 0.0       # start of an unbroken run of exact-zero audio (0 = none)
    health_sent: set = field(default_factory=set)   # (user id, state, incident start) already notified
    # user_id -> (probability bar, time zone, per-type rules), reloaded with the room
    user_rules: dict = field(default_factory=dict)
    min_seconds: dict = field(default_factory=dict)    # user_id -> their "alert after" time for this room
    # Progress from sounds that have just ended, so that short calls with pauses
    # between them add up: user_id -> [(when, amount)].
    recent_progress: dict = field(default_factory=dict)
    last_alert: dict = field(default_factory=dict)     # user_id -> when this room last alerted them
    machine: MachineTracker = field(default_factory=MachineTracker)    # sound machine on or off
    only_asleep: bool = False       # alert only while the sound machine runs (per room, off unless chosen)
    open_db: float = OPEN_NOVELTY_DB   # dB above the sound machine that starts a clip (per room)


ADD_UP_S = 60.0                # separate sounds this close together count toward the same alert
ALERT_GAP_S = 60.0             # never two alerts for a room closer than this, however many sounds there are
SILENT_AFTER_S = 10.0          # this long of exact-zero audio means the microphone is not delivering
HEALTH_CHECK_EVERY_S = 15.0
HEALTH_TEXT = {"offline": "Monitor offline for {m} minutes. This room is not being listened to.",
               "silent": "Microphone silent for {m} minutes. Check the monitor in this room."}


class Pipeline:
    def __init__(self, embedder: Optional[Embedder], class_names: list[str],
                 pusher: Optional[PushSender], store: Optional[RollingAudioStore] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.embedder, self.class_names, self.pusher, self.clock = embedder, class_names, pusher, clock
        self.store = store or RollingAudioStore(settings.audio_dir, settings.sample_rate,
                                                settings.audio_retention_hours)
        self.rooms: dict[int, RoomState] = {}
        self._hash_to_node: dict[int, str] = {}
        self._node_room: dict[str, Optional[int]] = {}
        self._node_seen: dict[str, tuple[float, str, int, str]] = {}  # ts, ip, rssi, fw
        self._node_uptime: dict[str, int] = {}   # seconds each monitor says it has been running
        self.node_mics: dict[str, tuple[int, int]] = {}   # microphones (delivering, fitted)
        self._q: "queue.Queue" = queue.Queue(maxsize=400)
        self._embed_lock = threading.Lock()
        self._live: dict[int, set] = {}
        self._last_refresh = 0.0
        self._last_prune = 0.0
        self._last_health = 0.0
        self._started = clock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.looked_back = False                  # has the startup look at past audio finished?

    # ---------- configuration from the database ----------

    def refresh(self) -> None:
        """Reload rooms and node assignments (called every few seconds)."""
        with session() as s:
            for room in s.query(Room).all():
                st = self.rooms.get(room.id)
                if st is None:
                    base = Baseline(bands_db=np.array(room.baseline) if room.baseline else None)
                    st = RoomState(
                        room_id=room.id,
                        ring=RingBuffer(str(room.id), settings.sample_rate, settings.window_samples,
                                        settings.hop_samples,
                                        settings.sample_rate * settings.chunk_ms // 1000),
                        fx=FeatureExtractor(settings.sample_rate, base),
                        clf=RoomClassifier(room.id, self.embedder, self.class_names),
                        machine=MachineTracker.from_json(get_setting(s, f"machine:{room.id}")),
                    )
                    self.rooms[room.id] = st
                st.alert_classes = tuple(room.alert_classes or ())
                st.sensitivity, st.shadow = room.sensitivity, room.shadow_mode
                st.only_asleep = bool(get_setting(s, f"only_asleep:{room.id}", False))
                # How far above the sound machine a sound must be to start a clip.
                # A person can raise it per room; it only affects sounds from now on.
                want = float((get_setting(s, f"levels:{room.id}") or {}).get("trigger_db", OPEN_NOVELTY_DB))
                if want != st.open_db:
                    log.info("Room %s: clips now start at %.1f dB above the sound machine (was %.1f)",
                             room.id, want, st.open_db)
                    st.open_db = want
                st.clf.load_version(room.model_version)
                rules, seconds = {}, {}
                for user in s.query(User).all():
                    prefs = s.get(UserRoomPrefs, (user.id, room.id))
                    sens = prefs.sensitivity if prefs and prefs.sensitivity is not None else room.sensitivity
                    stored = get_setting(s, f"class_rules:{user.id}:{room.id}")
                    rules[user.id] = (alert_probability_threshold(sens), user.timezone,
                                      merged_class_rules(stored, room.alert_classes))
                    seconds[user.id] = prefs.min_duration_s if prefs else 10
                st.user_rules, st.min_seconds = rules, seconds
            live_ids = {r.id for r in s.query(Room.id).all()}
            for rid in list(self.rooms):
                if rid not in live_ids:
                    del self.rooms[rid]
            for node in s.query(Node).all():
                self._node_room[node.id] = node.room_id
                self._hash_to_node[fnv1a_32(node.id)] = node.id
            for rid, st in self.rooms.items():
                self._notice_new_monitor(s, st, sorted(n for n, r in self._node_room.items() if r == rid))
            # Persist what we have heard from nodes.
            for nid, (ts, ip, rssi, fw) in list(self._node_seen.items()):
                node = s.get(Node, nid)
                if node is None:
                    node = Node(id=nid)
                    s.add(node)
                    self._node_room[nid] = None
                node.last_seen, node.ip, node.rssi, node.fw_version = ts, ip, rssi, fw
            s.commit()
        self._last_refresh = self.clock()

    # ---------- packet entry points (asyncio thread) ----------

    def on_heartbeat(self, hb: Heartbeat, ip: str) -> None:
        self._hash_to_node[hb.node_hash] = hb.node_id
        now = self.clock()
        why = RESTART_REASONS.get(hb.restart_reason or 0)
        why = f"; it last started because {why}" if why else ""
        if hb.mics_ok is not None and hb.mics_fitted is not None:
            before = self.node_mics.get(hb.node_id)
            self.node_mics[hb.node_id] = (hb.mics_ok, hb.mics_fitted)
            if before != (hb.mics_ok, hb.mics_fitted) and hb.uptime_s > 20:
                level = log.warning if hb.mics_ok < hb.mics_fitted else log.info
                level("Monitor %s: %d of %d microphone(s) working", hb.node_id, hb.mics_ok, hb.mics_fitted)
        prev = self._node_seen.get(hb.node_id)
        prev_up = self._node_uptime.get(hb.node_id)
        # Write down every return and every restart: a room that goes unheard
        # must leave a record of when, for how long, and whether the monitor
        # itself restarted (its running time starts again from zero).
        if prev is None:
            log.info("Monitor %s checked in (running %ds, wifi %d dBm, software %s%s)",
                     hb.node_id, hb.uptime_s, hb.rssi, hb.fw_version, why)
        elif now - prev[0] > 30:
            log.warning("Monitor %s is back after %ds unheard (running %ds, wifi %d dBm, software %s%s)",
                        hb.node_id, int(now - prev[0]), hb.uptime_s, hb.rssi, hb.fw_version, why)
        elif prev_up is not None and hb.uptime_s + 5 < prev_up:
            log.warning("Monitor %s restarted (wifi %d dBm, software %s%s)", hb.node_id, hb.rssi,
                        hb.fw_version, why)
        self._node_uptime[hb.node_id] = hb.uptime_s
        self._node_seen[hb.node_id] = (now, ip, hb.rssi, hb.fw_version)

    def on_audio(self, pkt: AudioPacket) -> None:
        node_id = self._hash_to_node.get(pkt.node_hash)
        room_id = self._node_room.get(node_id) if node_id else None
        st = self.rooms.get(room_id) if room_id is not None else None
        if st is None:
            return
        now = self.clock()
        # Audio arriving proves the monitor is alive even when its small
        # check-in packets are being lost on weak WiFi.
        seen = self._node_seen.get(node_id)
        if seen is not None:
            self._node_seen[node_id] = (now, *seen[1:])
        st.last_audio_ts = now
        pcm = np.frombuffer(pkt.pcm, dtype=np.int16)
        dur = pcm.size / settings.sample_rate
        # Keep a continuous timeline; resync if the node's clock drifts or it restarts.
        if abs((now - dur) - st.next_ts) > 0.75:
            st.next_ts = now - dur
        ts = st.next_ts
        st.next_ts += dur
        self.store.append(st.room_id, pcm, ts)
        for q in self._live.get(st.room_id, ()):
            try:
                q.put_nowait(pkt.pcm)
            except Exception:  # noqa: BLE001 - slow listener; drop
                pass
        for win in st.ring.feed(pkt.seq, pkt.timestamp_ms, pkt.pcm, now):
            try:
                self._q.put_nowait((st.room_id, win.samples, st.next_ts))
            except queue.Full:
                log.warning("analysis is behind; dropping a window for room %s", st.room_id)

    # ---------- live listen ----------

    def live_subscribe(self, room_id: int, q) -> None:
        self._live.setdefault(room_id, set()).add(q)

    def live_unsubscribe(self, room_id: int, q) -> None:
        self._live.get(room_id, set()).discard(q)

    # ---------- analysis (worker thread) ----------

    def drop_unfinished_events(self) -> int:
        """A sound is written when it opens and filled in when it closes. If the
        hub stopped in between (a restart, a power cut), an empty shell is left
        behind: no type, no level, often no audio. Remove those."""
        with session() as s:
            n = s.query(Event).filter(Event.confidence == 0, Event.peak_novelty == 0,
                                      Event.reviewed_correct.is_(None)).delete()
            s.commit()
        return n

    def start(self) -> None:
        try:
            dropped = self.drop_unfinished_events()
            if dropped:
                log.info("Removed %d unfinished sound(s) left by the last shutdown", dropped)
        except Exception:  # noqa: BLE001
            log.exception("could not clear unfinished sounds")
        self._thread = threading.Thread(target=self._run, name="analysis", daemon=True)
        self._thread.start()
        threading.Thread(target=self._learn_from_the_past, name="look-back", daemon=True).start()

    # ---------- sound machine on or off ----------

    def _learn_from_the_past(self) -> None:
        """At startup, for rooms whose two backgrounds are not known yet: find
        them in the stored audio of the last two days, then mark which past
        sounds happened with the machine running."""
        for room_id in list(self.rooms):
            try:
                st = self.rooms.get(room_id)
                if st is None:
                    continue
                with session() as s:
                    stale = get_setting(s, f"machine_rules:{room_id}", 0) != MACHINE_RULES
                if stale or not st.machine.knows_both():
                    found = self.find_backgrounds(room_id, hours=72)
                    if found and (stale or not st.machine.knows_both()):
                        st.machine.on, st.machine.off = found
                        st.machine.is_on = None          # work it out again from what is heard now
                        self._save_machine(st)
                        log.info("Room %s: sound machine found in past audio: on about %.0f dBFS, off about %.0f dBFS",
                                 room_id, found[0].dbfs, found[1].dbfs)
                if stale:
                    with session() as s:
                        set_setting(s, f"machine_rules:{room_id}", MACHINE_RULES)
                        s.commit()
                if st.machine.knows_both():
                    n = self.mark_past_events(room_id)
                    if n:
                        log.info("Room %s: worked out machine on/off for %d past sounds", room_id, n)
            except Exception:  # noqa: BLE001
                log.exception("could not look back over room %s", room_id)
        self.looked_back = True

    def find_backgrounds(self, room_id: int, hours: float = 48, every_min: float = 15
                         ) -> Optional[tuple[Background, Background]]:
        mel = self.rooms[room_id].fx.mel
        win, hop = settings.window_samples, settings.hop_samples
        now, seen = self.clock(), []
        t = now - hours * 3600
        while t < now - 60 and not self._stop.is_set():
            pcm = self.store.read(room_id, t, t + 20)
            t += every_min * 60
            if np.count_nonzero(pcm) < pcm.size * 0.8:
                continue
            x = pcm.astype(np.float32) / 32768.0
            rows = np.stack([mel.frames_db(x[i:i + win]).mean(axis=0) for i in range(0, x.size - win + 1, hop)])
            if float(np.median(np.mean(np.abs(np.diff(rows, axis=0)), axis=1))) >= 3.0:
                continue                                    # someone was talking or playing
            seen.append(describe(rows, float(20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9))))
        return two_backgrounds(seen)

    def machine_was_on(self, s, room_id: int, start: float, end: float) -> Optional[bool]:
        st = self.rooms.get(room_id)
        if st is None or not st.machine.knows_both():
            return None
        rows = s.query(TracePoint.dbfs).filter(TracePoint.room_id == room_id, TracePoint.ts >= int(start) - 60,
                                               TracePoint.ts <= int(end) + 60).all()
        return was_on([float(r[0]) for r in rows], st.machine.on.dbfs, st.machine.off.dbfs)

    def mark_past_events(self, room_id: int) -> int:
        done = 0
        while not self._stop.is_set():
            with session() as s:
                last = get_setting(s, f"machine_marked:{room_id}", 0) or 0
                rows = s.query(Event).filter(Event.room_id == room_id, Event.id > last,
                                             Event.machine_on.is_(None), Event.end_ts > Event.start_ts
                                             ).order_by(Event.id).limit(100).all()
                if not rows:
                    return done
                for ev in rows:
                    ev.machine_on = self.machine_was_on(s, room_id, ev.start_ts, ev.end_ts)
                    done += ev.machine_on is not None
                set_setting(s, f"machine_marked:{room_id}", rows[-1].id)
                s.commit()
        return done

    @staticmethod
    def _is_night(st: RoomState, ts: float) -> bool:
        """8 pm to 7 am at home."""
        tz = next((r[1] for r in st.user_rules.values()), "America/Chicago")
        return not 7 <= local_time(ts, tz).hour < 20

    @staticmethod
    def _retire_levels(s, room_id: int, levels: dict, until: float) -> None:
        """Keep the levels that held until now. A tag is always measured against
        the levels of its own time, whatever monitor or volume came later."""
        if not (levels.get("on") and levels.get("off")):
            return
        past = (get_setting(s, f"machine_history:{room_id}") or []) + [{"until": until, **levels}]
        set_setting(s, f"machine_history:{room_id}", sorted(past, key=lambda p: p["until"])[-20:])

    def _notice_new_monitor(self, s, st: RoomState, monitors: list[str]) -> None:
        """A different monitor hears the same room at its own levels."""
        known = get_setting(s, f"room_monitors:{st.room_id}")
        if not monitors or known == monitors:
            return
        set_setting(s, f"room_monitors:{st.room_id}", monitors)
        self._retire_levels(s, st.room_id, st.machine.to_json(), self.clock())
        st.machine.fresh = True
        log.info("Room %s: monitor is now %s; learning its levels", st.room_id, ", ".join(monitors))

    def _save_machine(self, st: RoomState) -> None:
        st.machine.dirty = False
        with session() as s:
            for levels, looks in st.machine.retired:
                self._retire_levels(s, st.room_id, levels, self.clock() - looks * 300)
            st.machine.retired.clear()
            set_setting(s, f"machine:{st.room_id}", st.machine.to_json())
            s.commit()

    def _machine_switched(self, st: RoomState, state: str, end_ts: float) -> None:
        """Use the remembered background at once instead of drifting to it."""
        bg = st.machine.background()
        if bg is None:
            return
        log.info("Room %s: sound machine %s", st.room_id, state)
        if state == "off":
            self._tell_paused(st, end_ts)
        st.fx.baseline.calibrate(np.stack([bg.top]))
        ev = st.event
        if state == "on" and ev is not None and ev.cls not in VOICES and not ev.would_alert \
                and end_ts - ev.start_ts <= 12:
            # The "sound" was the machine starting. It is not one.
            with session() as s:
                row = s.get(Event, ev.id)
                if row is not None:
                    s.delete(row)
                    s.commit()
            st.event, st.active_run = None, 0

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        self.store.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                room_id, samples, end_ts = self._q.get(timeout=0.5)
            except queue.Empty:
                self.housekeeping()
                continue
            try:
                self.process_window(room_id, samples, end_ts)
            except Exception:  # noqa: BLE001
                log.exception("window processing failed for room %s", room_id)
            self.housekeeping()

    def housekeeping(self) -> None:
        now = self.clock()
        if now - self._last_refresh > 5:
            self.refresh()
        if now - self._last_health > HEALTH_CHECK_EVERY_S:
            self._last_health = now
            try:
                self._health_alerts(now)
            except Exception:  # noqa: BLE001
                log.exception("health check failed")
        if now - self._last_prune > 600:
            self._last_prune = now
            self.store.prune(now)
            with session() as s:
                cutoff = int(now - settings.trace_retention_days * 86400)
                s.query(TracePoint).filter(TracePoint.ts < cutoff).delete()
                s.commit()

    def calibrate(self, room_id: int, seconds: float = 20.0) -> None:
        """Learn the sound machine from the next `seconds` of audio."""
        st = self.rooms.get(room_id)
        if st:
            st.calib_frames = []
            st.calibrating_until = self.clock() + seconds

    def set_background(self, room_id: int, pcm: np.ndarray) -> bool:
        """Someone tagged this stretch as the sound machine: make it the room's
        background straight away. Returns False if there was too little audio."""
        st = self.rooms.get(room_id)
        if st is None or pcm.size < settings.sample_rate:      # under a second
            return False
        samples = pcm.astype(np.float32) / 32768.0 if pcm.dtype == np.int16 else pcm
        frames = st.fx.mel.heard_frames_db(samples)
        if frames.shape[0] < 20:                                # mostly dropped audio
            return False
        st.calibrating_until, st.calib_frames = 0.0, []
        st.fx.baseline.calibrate(frames)
        self._save_baseline(st, self.clock())
        st.machine.tagged_on(describe(frames, float(20 * np.log10(np.sqrt(np.mean(samples ** 2)) + 1e-9))))
        self._save_machine(st)
        return True

    def embed(self, waveform: np.ndarray):
        with self._embed_lock:
            return self.embedder.run(waveform)  # type: ignore[union-attr]

    def process_window(self, room_id: int, samples: np.ndarray, end_ts: float) -> None:
        st = self.rooms.get(room_id)
        if st is None:
            return
        hop = settings.hop_seconds

        # A working microphone never produces exact zeros; a run of them is a fault.
        if samples.any():
            st.silent_since = 0.0
        elif not st.silent_since:
            st.silent_since = end_ts - settings.window_seconds

        if st.calibrating_until:
            st.calib_frames.append(st.fx.mel.heard_frames_db(samples))
            if end_ts >= st.calibrating_until and sum(len(f) for f in st.calib_frames) < 20:
                st.calibrating_until = end_ts + 10              # too much dropped audio; keep listening
            elif end_ts >= st.calibrating_until:
                st.fx.baseline.calibrate(np.concatenate(st.calib_frames))
                st.calibrating_until, st.calib_frames = 0.0, []
                self._save_baseline(st, end_ts)

        # An ongoing event must not teach the baseline (unless it turns out to be steady noise).
        # A long sound may be adopted as background only if it does not sound like a
        # voice: a baby can cry for minutes and must never become "the sound machine".
        adoptable = st.event is None or st.event.cls in ADOPTABLE_CLASSES
        f = st.fx.process(samples, frozen=st.event is not None, allow_adopt=adoptable)
        if st.fx.mel.heard_frames_db(samples).shape[0] * 2 >= settings.window_samples // 512:
            state = st.machine.update(f.bands_db, f.dbfs, voice_like=st.event is not None and st.event.cls in VOICES)
            if state is not None:
                self._machine_switched(st, state, end_ts)
                f.novelty = st.fx.novelty_of(f.bands_db)
        active = f.novelty >= st.open_db
        st.novelty = f.novelty
        st.active_run = st.active_run + 1 if active else 0

        probs = None
        if active or st.event is not None:
            with self._embed_lock:
                probs, _ = st.clf.classify(samples)

        if st.event is None and st.active_run >= OPEN_WINDOWS:
            start = end_ts - settings.window_seconds - (OPEN_WINDOWS - 1) * hop
            with session() as s:
                row = Event(room_id=room_id, start_ts=start, end_ts=end_ts, machine_on=st.machine.is_on)
                s.add(row)
                s.commit()
                st.event = OpenEvent(id=row.id, start_ts=start, last_active_ts=end_ts,
                                     probs_sum=np.zeros(len(CLASSES)))

        ev = st.event
        if ev is not None and probs is not None:
            if active:
                ev.last_active_ts = end_ts
                ev.probs_sum += probs
                ev.n += 1
                ev.peak_dbfs = max(ev.peak_dbfs, f.dbfs)
                ev.peak_novelty = max(ev.peak_novelty, f.novelty)
                ev.cls = self._event_summary(ev)[0]
                # Each person has their own sound types, hours and confidence bar.
                for uid, (bar, tz, rules) in st.user_rules.items():
                    on = active_classes(rules, local_time(end_ts, tz))
                    if on and float(sum(probs[CLASSES.index(c)] for c in on)) >= bar:
                        kind = max(on, key=lambda c: probs[CLASSES.index(c)])
                        step = hop / float(rules[kind].get("seconds") or st.min_seconds.get(uid, 10))
                        ev.progress[uid] = ev.progress.get(uid, 0.0) + step
                        st.recent_progress.setdefault(uid, deque()).append((end_ts, step, ev.id))
                self._consider_alerts(st, ev, end_ts)
            if end_ts - ev.last_active_ts >= CLOSE_GAP_S:
                self._close_event(st, ev)

        self._trace(st, end_ts, f.dbfs, f.novelty, probs if active else None)
        if st.event is None and end_ts - st.baseline_saved > 300:
            self._save_baseline(st, end_ts)
            st.machine.settle(night=self._is_night(st, end_ts))
            if st.machine.dirty:
                self._save_machine(st)

    def _save_baseline(self, st: RoomState, ts: float) -> None:
        st.baseline_saved = ts
        if st.fx.baseline.bands_db is None:
            return
        with session() as s:
            room = s.get(Room, st.room_id)
            if room:
                room.baseline = [round(float(x), 2) for x in st.fx.baseline.bands_db]
                room.baseline_at = ts
                s.commit()

    def _trace(self, st: RoomState, end_ts: float, dbfs: float, novelty: float,
               probs: Optional[np.ndarray]) -> None:
        sec = int(end_ts)
        if sec != st.sec and st.sec_rows:
            rows = st.sec_rows
            best = max(rows, key=lambda r: r[1])
            cls = p = None
            if best[2] is not None:
                i = int(np.argmax(best[2]))
                cls, p = CLASSES[i], float(best[2][i])
            with session() as s:
                s.merge(TracePoint(room_id=st.room_id, ts=st.sec,
                                   dbfs=round(float(np.mean([r[0] for r in rows])), 1),
                                   novelty=round(float(best[1]), 1), cls=cls, p=p))
                s.commit()
            st.sec_rows = []
        st.sec = sec
        st.sec_rows.append((dbfs, novelty, probs))

    def _event_summary(self, ev: OpenEvent) -> tuple[str, float, dict]:
        if ev.n == 0:
            return "other", 0.0, {}
        mean = ev.probs_sum / ev.n
        i = int(np.argmax(mean))
        return CLASSES[i], float(mean[i]), {c: round(float(v), 3) for c, v in zip(CLASSES, mean) if v >= 0.01}

    @staticmethod
    def alerts_paused(st: RoomState) -> bool:
        """Only when the machine is known to be off. If Wren cannot tell, it alerts."""
        return st.only_asleep and st.machine.is_on is False

    def _tell_paused(self, st: RoomState, ts: float) -> None:
        """The machine went off in the middle of the night, by itself or by hand:
        say so, because this room has just stopped alerting."""
        if not self.alerts_paused(st) or st.shadow or not self.pusher:
            return
        with session() as s:
            room = s.get(Room, st.room_id)
            for user in s.query(User).all():
                prefs = s.get(UserRoomPrefs, (user.id, st.room_id))
                if (prefs is not None and not prefs.enabled) or 5 <= local_time(ts, user.timezone).hour < 21:
                    continue
                alert = Alert(title=room.name if room else "Wren", room_id=st.room_id, event_id=0,
                              body="The sound machine went off, so alerts are paused for this room.")
                for dev in s.query(PushDevice).filter(PushDevice.user_id == user.id).all():
                    self.pusher.send(dev.platform, dev.token, dev.sandbox, alert)

    def _consider_alerts(self, st: RoomState, ev: OpenEvent, now: float) -> None:
        if self.alerts_paused(st):
            return
        with session() as s:
            users = s.query(User).all()
            for user in users:
                if user.id in ev.muted:
                    continue
                prefs = s.get(UserRoomPrefs, (user.id, st.room_id))
                if prefs is None:
                    prefs = UserRoomPrefs(user_id=user.id, room_id=st.room_id)
                    s.add(prefs)
                    s.flush()
                sens = prefs.sensitivity if prefs.sensitivity is not None else st.sensitivity
                bar = round(alert_probability_threshold(sens), 3)
                # This sound's own progress, plus that of others in the last minute.
                past = st.recent_progress.get(user.id) or deque()
                while past and now - past[0][0] > ADD_UP_S:
                    past.popleft()
                got = ev.progress.get(user.id, 0.0) + sum(a for _, a, eid in past if eid != ev.id)
                d = should_notify(prefs, room_sensitivity=st.sensitivity, shadow_mode=st.shadow,
                                  alert_seconds_at={bar: (got + 1e-6) * prefs.min_duration_s},
                                  now=now, tz=user.timezone,
                                  last_sent=ev.sent.get(user.id))
                if d.reason in ("too_short", "disabled", "already_sent"):
                    continue
                if user.id not in ev.sent and now - st.last_alert.get(user.id, 0.0) < ALERT_GAP_S:
                    ev.would_alert = True        # part of what they were just told about
                    continue
                st.last_alert[user.id] = now
                past.clear()
                # From here the sound itself qualified; anything else is a suppression.
                ev.would_alert = True
                if not d.notify:
                    ev.suppressed = ev.suppressed or d.reason
                    ev.sent[user.id] = now    # do not re-evaluate every half second
                    continue
                ev.sent[user.id] = now
                room = s.get(Room, st.room_id)
                alert = Alert(title=room.name if room else "Wren",
                              body=alert_text(ev.cls, now - ev.start_ts, repeat=user.id in ev.pushed),
                              room_id=st.room_id, event_id=ev.id, tone=prefs.tone,
                              critical=prefs.critical)
                for dev in s.query(PushDevice).filter(PushDevice.user_id == user.id).all():
                    if self.pusher and self.pusher.send(dev.platform, dev.token, dev.sandbox, alert):
                        ev.alerted = True
                        ev.pushed.add(user.id)
            s.commit()

    # ---------- is the room actually being listened to? ----------

    def health(self, room_id: int, now: Optional[float] = None) -> dict:
        """ok | no_monitor | offline | silent, and when the problem started."""
        now = self.clock() if now is None else now
        st = self.rooms.get(room_id)
        if st is None or room_id not in self._node_room.values():
            return {"state": "no_monitor", "since": None}
        last = st.last_audio_ts or self._started
        if now - last > settings.node_offline_seconds:
            return {"state": "offline", "since": last}
        if st.silent_since and now - st.silent_since >= SILENT_AFTER_S:
            return {"state": "silent", "since": st.silent_since}
        return {"state": "ok", "since": None}

    def _health_alerts(self, now: float) -> None:
        """Tell each person when a room has been deaf for longer than they chose.
        Sent in learning mode too: it is about the monitor, not about a sound."""
        from .db import get_setting
        for room_id, st in list(self.rooms.items()):
            h = self.health(room_id, now)
            if h["state"] not in HEALTH_TEXT:
                st.health_sent.clear()
                continue
            with session() as s:
                room = s.get(Room, room_id)
                for user in s.query(User).all():
                    minutes = int(get_setting(s, f"health_minutes:{user.id}", 30) or 0)
                    key = (user.id, h["state"], int(h["since"]))
                    if minutes <= 0 or now - h["since"] < minutes * 60 or key in st.health_sent:
                        continue
                    st.health_sent.add(key)
                    alert = Alert(title=room.name if room else "Wren",
                                  body=HEALTH_TEXT[h["state"]].format(m=minutes),
                                  room_id=room_id, event_id=0)
                    for dev in s.query(PushDevice).filter(PushDevice.user_id == user.id).all():
                        if self.pusher:
                            self.pusher.send(dev.platform, dev.token, dev.sandbox, alert)

    # ---------- live status for the app ----------

    def live_status(self, room_id: int) -> dict:
        """What is happening in a room right now (read by the API thread)."""
        st = self.rooms.get(room_id)
        if st is None:
            return {"novelty": 0.0, "active": None, "machine_on": None}
        ev = st.event
        active = None
        if ev is not None and ev.n > 0:
            active = {"event_id": ev.id, "cls": ev.cls, "start_ts": ev.start_ts,
                      "alerted": ev.alerted, "would_alert": ev.would_alert}
        return {"novelty": round(float(st.novelty), 1), "active": active, "machine_on": st.machine.is_on,
                "alerts_paused": self.alerts_paused(st)}

    def mute_event(self, event_id: int, user_id: int) -> None:
        """Stop repeat alerts to one person for an event still in progress."""
        for st in self.rooms.values():
            if st.event is not None and st.event.id == event_id:
                st.event.muted.add(user_id)

    def _close_event(self, st: RoomState, ev: OpenEvent) -> None:
        st.event, st.active_run = None, 0
        with session() as s:
            row = s.get(Event, ev.id)
            if row is None:
                return
            if ev.last_active_ts - ev.start_ts < MIN_EVENT_S:
                s.delete(row)
            else:
                row.end_ts = ev.last_active_ts
                row.cls, row.confidence, row.probs = self._event_summary(ev)
                row.peak_dbfs, row.peak_novelty = ev.peak_dbfs, ev.peak_novelty
                row.would_alert, row.alerted = ev.would_alert, ev.alerted
                row.suppressed = None if ev.alerted else ev.suppressed
            s.commit()
