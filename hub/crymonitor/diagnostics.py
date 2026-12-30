"""A plain-text health and detection report the owner can copy out of the app.

No audio and no account details: versions, the Pi's health, monitors, per-room
detection numbers, and the hub's recent log lines."""

from __future__ import annotations

import shutil
import socket
import statistics
import re
import subprocess
import time
from pathlib import Path

from sqlalchemy.orm import Session

from .config import VERSION, settings
from .db import Event, Label, Node, Room, TracePoint, get_setting

STARTED = time.time()


# Sign-in tokens and keys (they begin "eyJ" or "sk-") must never leave the hub in a
# report that gets copied and pasted.
_SECRET = re.compile(r"(eyJ|sk-)[A-Za-z0-9_\-+/=.]{16,}")


def scrub(text: str) -> str:
    return _SECRET.sub("[hidden]", text)


def _run(cmd: list[str], limit: int = 6000) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        text = scrub((out.stdout or out.stderr).strip())
        return text[-limit:] if text else "(nothing)"
    except Exception as e:  # noqa: BLE001
        return f"(unavailable: {type(e).__name__})"


def _read(path: str) -> str:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def _ago(ts: float, now: float) -> str:
    if not ts:
        return "never"
    s = int(now - ts)
    if s < 120:
        return f"{s}s ago"
    if s < 7200:
        return f"{s // 60}m ago"
    return f"{s // 3600}h ago"


def _clock(ts: float) -> str:
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ts))


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    return v[min(len(v) - 1, int(q * len(v)))]


VOICE_KINDS = ("cry", "scream", "calling")


def asleep(evs: list, labels: list, elsewhere: list, most: int = 25) -> list[str]:
    """What happened while the sound machine ran, which is when the child was in
    bed: every alert there was or would have been, and the likeliest cries and
    calls that stayed quiet. `elsewhere` is (room name, event) for other rooms,
    to show when a sound was heard in two rooms at once."""
    night = [e for e in evs if e.machine_on]
    loud = [e for e in night if e.alerted or e.would_alert]
    awake = sum(1 for e in evs if e.machine_on is False and (e.alerted or e.would_alert))
    out = [f"  with the sound machine on (24 h): {len(night)} sounds, {len(loud)} alerts or would-be alerts;"
           f" {awake} more with it off"]

    def sure(e) -> float:
        return sum(float((e.probs or {}).get(k, 0.0)) for k in VOICE_KINDS)

    def line(e) -> str:
        tags = sorted({l.cls for l in labels if l.start_ts < e.end_ts and l.end_ts > e.start_ts})
        also = [f"{name} +{o.peak_novelty:.0f} dB" for name, o in elsewhere
                if o.start_ts < e.end_ts and o.end_ts > e.start_ts]
        return (f"    {_clock(e.start_ts)}  {e.cls} {e.confidence:.2f}  +{e.peak_novelty:.0f} dB  "
                f"{e.end_ts - e.start_ts:.0f}s  cry/scream/call {sure(e):.2f}"
                + (f"  you said: {', '.join(tags)}" if tags else "")
                + (f"  also in {', '.join(sorted(set(also))[:3])}" if also else ""))
    for e in sorted(loud, key=lambda e: e.start_ts)[-most:]:
        out.append(line(e))
    quiet = sorted((e for e in night if not (e.alerted or e.would_alert) and sure(e) >= 0.3), key=sure)[-10:]
    if quiet:
        out.append("  likeliest cries and calls that did not alert:")
        out += [line(e) for e in sorted(quiet, key=lambda e: e.start_ts)]
    return out


def build(db: Session, pipeline) -> str:
    now = time.time()
    out: list[str] = []
    add = out.append

    add(f"WREN DIAGNOSTICS  {_clock(now)}")
    add(f"hub v{VERSION}  host {socket.gethostname()}  hub program up {_ago(STARTED, now)}")
    up = _read("/proc/uptime").split()
    if up:
        add(f"pi up {int(float(up[0])) // 60} min  load {_read('/proc/loadavg')}")
    mem = {l.split(':')[0]: l.split()[1] for l in _read("/proc/meminfo").splitlines() if ":" in l}
    if mem:
        add(f"memory free {int(mem.get('MemAvailable', 0)) // 1024} of {int(mem.get('MemTotal', 0)) // 1024} MB")
    temp = _read("/sys/class/thermal/thermal_zone0/temp")
    if temp.isdigit():
        add(f"cpu temp {int(temp) / 1000:.0f} C")
    add(f"power flags {_run(['vcgencmd', 'get_throttled'])}  (0x0 is good)")
    usage = shutil.disk_usage(settings.data_dir)
    add(f"storage free {usage.free / 1e9:.1f} of {usage.total / 1e9:.1f} GB")
    add("addresses " + _run(["ip", "-4", "-o", "addr", "show", "scope", "global"]).replace("\n", " | "))
    add(f"sound model {'ready' if pipeline is not None and pipeline.embedder is not None else 'NOT loaded'}")

    add("")
    add("MONITORS")
    rooms = {r.id: r for r in db.query(Room).all()}
    for n in db.query(Node).all():
        room = rooms.get(n.room_id).name if n.room_id in rooms else "unassigned"
        up = getattr(pipeline, "_node_uptime", {}).get(n.id)
        running = f"  running {up // 3600}h{up % 3600 // 60:02d}m" if up is not None else ""
        add(f"  {n.id}  room {room}  fw {n.fw_version or '?'}  wifi {n.rssi} dBm  seen {_ago(n.last_seen, now)}"
            f"  at {n.ip or '?'}{running}")

    for r in rooms.values():
        add("")
        add(f"ROOM {r.name}  learning {'on' if r.shadow_mode else 'off'}"
            f"{'  alerts only with the machine on' if get_setting(db, f'only_asleep:{r.id}', False) else ''}  model v{r.model_version}"
            f"  sound-machine profile set {_ago(r.baseline_at or 0, now)}")
        if r.baseline:
            b = r.baseline
            add(f"  profile bands min {min(b):.0f} max {max(b):.0f} mean {sum(b) / len(b):.0f} dB")
        st = pipeline.rooms.get(r.id) if pipeline is not None else None
        if st is not None:
            got, lost = st.ring.got_chunks, st.ring.lost_chunks
            share = 100.0 * lost / max(1, got + lost)
            add(f"  audio since hub start: {got} packets received, {lost} lost ({share:.1f}%)")
            live = st.fx.baseline.bands_db
            if live is not None:
                add(f"  profile in use now: mean {float(live.mean()):.0f} dB")
        pts = db.query(TracePoint).filter(TracePoint.room_id == r.id, TracePoint.ts >= now - 600).all()
        if pts:
            fresh = [p for p in pts if p.ts >= now - 30]
            if fresh:
                add(f"  right now (30 s): level {_pct([p.dbfs for p in fresh], .5):.0f} dBFS, "
                    f"above profile {_pct([p.novelty for p in fresh], .5):.1f} dB"
                    + ("  << MICROPHONE SILENT: check its wiring" if max(p.dbfs for p in fresh) <= -110 else ""))
            else:
                add("  right now (30 s): no audio arriving")
            nov = [p.novelty for p in pts]
            lvl = [p.dbfs for p in pts]
            add(f"  last 10 min: {len(pts)} points, above profile median {_pct(nov, .5):.1f} "
                f"p90 {_pct(nov, .9):.1f} max {max(nov):.1f} dB; level median {_pct(lvl, .5):.0f} dBFS")
        else:
            add("  last 10 min: no audio received")
        evs = db.query(Event).filter(Event.room_id == r.id, Event.start_ts >= now - 86400).all()
        by: dict[str, list[Event]] = {}
        for e in evs:
            by.setdefault(e.cls, []).append(e)
        add(f"  sounds in 24 h: {len(evs)}")
        for cls, items in sorted(by.items(), key=lambda kv: -len(kv[1])):
            add(f"    {cls}: {len(items)}, median {statistics.median(e.peak_novelty for e in items):.1f} dB above profile,"
                f" median length {statistics.median(e.end_ts - e.start_ts for e in items):.0f}s")
        labs = db.query(Label).filter(Label.room_id == r.id).all()
        counts: dict[str, int] = {}
        for lab in labs:
            counts[lab.cls] = counts.get(lab.cls, 0) + 1
        add("  your tags: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none"))
        others = [(rooms[e.room_id].name, e) for e in db.query(Event).filter(
            Event.room_id != r.id, Event.start_ts >= now - 86400).all() if e.room_id in rooms]
        out += asleep(evs, labs, others)
        recent = sorted(evs, key=lambda e: e.start_ts)[-15:]
        if recent:
            add("  latest sounds (time, guess, confidence, dB above profile, length, alert):")
        for e in recent:
            add(f"    {_clock(e.start_ts)}  {e.cls} {e.confidence:.2f}  +{e.peak_novelty:.0f} dB  "
                f"{e.end_ts - e.start_ts:.0f}s  {'alerted' if e.alerted else 'would' if e.would_alert else '-'}"
                f"{'  hidden:' + e.suppressed if e.suppressed else ''}")

    try:
        from .detect.second_ear import SecondEar
        r = SecondEar().status()
        if r["result"]:
            add("")
            add(f"SECOND OPINION ({r['model']}, asked without seeing the tags)")
            for rid, m in r["rooms"].items():
                got = m["alert_caught"] + m["alert_missed"]
                add(f"  room {rid}: same kind {m['same']} of {m['clips']}; cry/scream/calling caught "
                    f"{m['alert_caught']} of {got}, false {m['alert_false']}")
                for kind, k in m["kinds"].items():
                    add(f"    tagged {kind}: {k['same']} of {k['clips']} the same; it said {k['said']}")
        if r["message"]:
            add(f"  second opinion stopped: {r['message']}")
    except Exception as e:  # noqa: BLE001
        add(f"  second opinion: {type(e).__name__}")

    add("")
    add("HUB LOG (latest)")
    add(_run(["journalctl", "-u", "wren-hub", "-n", "120", "--no-pager", "-o", "short"]))
    add("")
    add("HUB LOG (end of the run before the last restart)")
    add(_run(["journalctl", "-u", "wren-hub", "-b", "-1", "-n", "40", "--no-pager", "-o", "short"], 3500))
    return scrub("\n".join(out))
