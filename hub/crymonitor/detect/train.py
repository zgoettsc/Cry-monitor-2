"""Train a room's head from human tags.

Each tag is a time span with a class. Its audio was copied to the labeled
store when the tag was made. We cut it into 1 s windows, embed each window,
and fit a softmax regression.

Honest validation: windows from the same night never sit on both sides of the
split (grouped by local date), so the reported accuracy is what a *new* night
should look like.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict
from pathlib import Path
from typing import Optional

import numpy as np
import soundfile as sf
from scipy.optimize import minimize

from ..config import CLASSES, settings
from ..db import Label, ModelVersion, Room, get_setting, now_ts, session
from .classifier import (EARNED_NIGHTS, EARNED_RECALL, EARNED_WINDOWS, GUARDED, Embedder, FallbackMapper, Head,
                         head_path, with_safety_net)

log = logging.getLogger(__name__)
MIN_LABELS = 8
TRAINING_RULES = 6       # raise when training changes enough that every room should be refitted


def fit_softmax(X: np.ndarray, y: np.ndarray, n_classes: int, l2: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
    """Class-balanced multinomial logistic regression (L-BFGS)."""
    n, d = X.shape
    counts = np.bincount(y, minlength=n_classes).astype(float)
    per_class = np.where(counts > 0, n / (np.maximum(counts, 1) * max(1, (counts > 0).sum())), 0.0)
    # Balancing lifts rare classes so they are not ignored, but a class with a
    # handful of examples must not outweigh the rest: cap the lift at 4x the
    # best-represented class.
    present = per_class[counts > 0]
    if present.size:
        per_class = np.minimum(per_class, 4.0 * present.min())
    w = per_class[y]
    Y = np.eye(n_classes)[y]

    def loss(theta: np.ndarray):
        W = theta[: d * n_classes].reshape(d, n_classes)
        b = theta[d * n_classes:]
        z = X @ W + b
        z -= z.max(axis=1, keepdims=True)
        logp = z - np.log(np.exp(z).sum(axis=1, keepdims=True))
        f = -(w[:, None] * Y * logp).sum() / n + 0.5 * l2 * (W ** 2).sum() / n
        g = (w[:, None] * (np.exp(logp) - Y)) / n
        return f, np.concatenate([(X.T @ g + l2 * W / n).ravel(), g.sum(axis=0)])

    res = minimize(loss, np.zeros(d * n_classes + n_classes), jac=True, method="L-BFGS-B",
                   options={"maxiter": 300})
    return res.x[: d * n_classes].reshape(d, n_classes), res.x[d * n_classes:]


GATE_L2 = 100.0      # held back hard: 1024 numbers per second of sound, from about a hundred tags


def fit_gate(X: np.ndarray, yes: np.ndarray, clips: Optional[np.ndarray] = None) -> np.ndarray:
    """Yes/no logistic regression: does this sound need a parent? Both answers
    weigh the same overall, and one long tag does not outvote many short ones."""
    w = np.ones(len(yes))
    if clips is not None:
        _, at, n = np.unique(clips, return_inverse=True, return_counts=True)
        w = 1.0 / np.sqrt(n[at])
    w = w * np.where(yes, len(yes) / (2.0 * yes.sum()), len(yes) / (2.0 * (~yes).sum()))
    t = yes.astype(float)

    def loss(theta: np.ndarray):
        z = X @ theta[:-1] + theta[-1]
        f = (w * (np.logaddexp(0, z) - t * z)).sum() + 0.5 * GATE_L2 * (theta[:-1] ** 2).sum()
        e = w * (1.0 / (1.0 + np.exp(-np.clip(z, -40, 40))) - t)
        return f, np.append(X.T @ e + GATE_L2 * theta[:-1], e.sum())

    return minimize(loss, np.zeros(X.shape[1] + 1), jac=True, method="L-BFGS-B", options={"maxiter": 500}).x


def _fit_head(X: np.ndarray, y: np.ndarray, groups: Optional[np.ndarray] = None,
              clips: Optional[np.ndarray] = None) -> Head:
    mu, sd = X.mean(axis=0), X.std(axis=0) + 1e-6
    W, b = fit_softmax((X - mu) / sd, y, len(CLASSES))
    counts = np.bincount(y, minlength=len(CLASSES))
    nights = np.zeros(len(CLASSES), dtype=int)
    if groups is not None:
        for i in range(len(CLASSES)):
            nights[i] = len(np.unique(groups[y == i]))
    yes = np.isin(y, [CLASSES.index(c) for c in GUARDED])
    gate = fit_gate((X - mu) / sd, yes, clips) if yes.any() and not yes.all() else None
    return Head(W, b, mu, sd, counts=counts, nights=nights, gate=gate)


ALERT_AT = 0.5       # score at which a second counts as "heard as crying, screaming or calling"


def prove(X: np.ndarray, y: np.ndarray, groups: np.ndarray, general: np.ndarray,
          clips: Optional[np.ndarray] = None, mine: Optional[np.ndarray] = None) -> tuple[np.ndarray, dict]:
    """Test the room's model against the general one, each night scored by a
    model that never heard that night. Returns which classes it has earned a say
    over, and how the general model, the room's model and the two together did.

    `mine` marks the examples from this room when others are learned from too:
    a say must be earned on all of them, must not be contradicted by this room's
    own, and the results reported are this room's."""
    mine = np.ones(len(y), dtype=bool) if mine is None else mine
    proven = np.zeros(len(CLASSES), dtype=bool)
    nights = np.unique(groups)
    if len(nights) < 2:
        return proven, {}
    guarded = [CLASSES.index(c) for c in GUARDED]
    room = np.full((len(y), len(CLASSES)), np.nan)
    for night in nights:
        te = groups == night
        if len(np.unique(y[~te])) >= 2:
            room[te] = _fit_head(X[~te], y[~te], clips=None if clips is None else clips[~te]).probs(X[te])
    ok = ~np.isnan(room[:, 0])
    if not ok.any():
        return proven, {}
    heard_room = room[:, guarded].sum(axis=1) >= ALERT_AT
    heard_general = general[:, guarded].sum(axis=1) >= ALERT_AT
    for i in guarded:
        of = ok & (y == i)
        if of.sum() >= EARNED_WINDOWS and len(np.unique(groups[of])) >= EARNED_NIGHTS:
            ours, theirs = float(heard_room[of].mean()), float(heard_general[of].mean())
            here = of & mine
            proven[i] = (ours >= EARNED_RECALL and ours >= theirs - 0.05
                         and (here.sum() < 10 or float(heard_room[here].mean()) >= EARNED_RECALL - 0.1))
    trial = Head(np.zeros((1, len(CLASSES))), np.zeros(len(CLASSES)), np.zeros(1), np.ones(1),
                 counts=np.bincount(y, minlength=len(CLASSES)),
                 nights=[len(np.unique(groups[y == i])) for i in range(len(CLASSES))], proven=proven)
    ok &= mine
    if not ok.any():
        return proven, {}
    both = np.array([with_safety_net(trial, r, g) for r, g in zip(room[ok], general[ok])])
    real = np.isin(y[ok], guarded)

    def score(heard: np.ndarray) -> dict:
        tp, fp, fn = int((real & heard).sum()), int((~real & heard).sum()), int((real & ~heard).sum())
        return {"recall": round(tp / (tp + fn), 3) if tp + fn else None,
                "precision": round(tp / (tp + fp), 3) if tp + fp else None, "false": fp, "missed": fn}
    # Each kind on its own: how much of it was heard as something to alert for.
    heard = np.zeros(len(y), dtype=bool)
    heard[ok] = both[:, guarded].sum(axis=1) >= ALERT_AT
    by_kind = {CLASSES[i]: {"heard": int((heard & ok & (y == i)).sum()), "of": int((ok & (y == i)).sum())}
               for i in guarded if (ok & (y == i)).any()}
    # ...and what else was mistaken for one of them.
    mistaken = {CLASSES[i]: int((heard & (y == i)).sum()) for i in range(len(CLASSES))
                if i not in guarded and (heard & (y == i)).any()}
    return proven, {"by_kind": by_kind, "mistaken": mistaken, "general": score(heard_general[ok]), "room": score(heard_room[ok]),
                    "together": score(both[:, guarded].sum(axis=1) >= ALERT_AT)}


def grouped_metrics(X: np.ndarray, y: np.ndarray, groups: np.ndarray, alert_idx: list[int],
                    clips: Optional[np.ndarray] = None, mine: Optional[np.ndarray] = None) -> dict:
    """Leave-one-night-out validation, summarized for the alert decision."""
    nights = np.unique(groups)
    if len(nights) < 2:
        return {"nights": int(len(nights)), "note": "need tags from at least 2 nights to validate"}
    pred = np.full(len(y), -1)
    for night in nights:
        te = groups == night
        if len(np.unique(y[~te])) < 2:
            continue
        pred[te] = _fit_head(X[~te], y[~te], clips=None if clips is None else clips[~te]).probs(X[te]).argmax(axis=1)
    ok = pred >= 0
    if mine is not None:
        ok &= mine
        nights = np.unique(groups[mine])
    if not ok.any():
        return {"nights": int(len(nights)), "note": "not enough variety to validate"}
    yt, yp = np.isin(y[ok], alert_idx), np.isin(pred[ok], alert_idx)
    tp, fp, fn = int((yt & yp).sum()), int((~yt & yp).sum()), int((yt & ~yp).sum())
    return {
        "nights": int(len(nights)),
        "windows": int(ok.sum()),
        "accuracy": float((pred[ok] == y[ok]).mean()),
        "alert_recall": tp / (tp + fn) if tp + fn else None,       # real cries caught
        "alert_precision": tp / (tp + fp) if tp + fp else None,    # alerts that were real
        "false_alert_windows": fp,
        "missed_alert_windows": fn,
    }


# A tagged sound usually contains pauses: the breath between two cries, the
# gap between coughs. Those seconds are only the sound machine. Taught as
# "cry" they push the model toward false alarms, so each second of a tag is
# sorted by how far it rises above the room's sound-machine profile:
PRESENT_DB = 4.0     # at or above: the tagged sound is there (same bar that opens a sound)
GAP_DB = 1.5         # below: nothing but the sound machine, kept as a "sound machine" example
# In between is ambiguous and is left out.
UNSORTED = ("background", "other")   # tags that describe the background itself are used whole
MIN_BACKGROUND = 30  # sound-machine examples always allowed, however few other tags there are


def pick_profile(frames: np.ndarray, profiles: list[np.ndarray]) -> np.ndarray:
    """The background a tag was recorded over, out of the room's known ones
    (sound machine on, sound machine off). A running machine never lets the
    room fall below its own level, so it is the loudest profile that the tag's
    quiet moments still reach."""
    floor = np.percentile(frames, 20, axis=0)
    fits = [p for p in profiles if float(np.median(floor - p)) > -6.0]
    return max(fits, key=lambda p: float(np.mean(p))) if fits else min(profiles, key=lambda p: float(np.mean(p)))


def thin(keep: list[int], limit: int) -> list[int]:
    """At most `limit` of `keep`, spread evenly over it."""
    if len(keep) <= limit:
        return keep
    return [keep[i] for i in np.linspace(0, len(keep) - 1, limit).round().astype(int)]


def build_dataset(labels: list[Label], embedder: Embedder, tz: str = "America/Chicago",
                  baseline: Optional[np.ndarray] = None,
                  profiles: Optional[list[np.ndarray]] = None,
                  scores_out: Optional[list] = None,
                  clips_out: Optional[list] = None,
                  history: Optional[list[dict]] = None
                  ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Embeddings, classes and nights for training.

    With the room's sound-machine profile (`baseline`), only the seconds where
    the tagged sound is present count as that sound, and clear gaps become
    sound-machine examples. Without a profile, or when no second of a tag
    rises above it (a faint sound, or a profile that has changed since), the
    whole tag is used as the person tagged it.
    """
    from zoneinfo import ZoneInfo

    from ..audio.features import Baseline, FeatureExtractor
    zone = ZoneInfo(tz)
    fx = None
    known = [np.asarray(p, dtype=np.float64) for p in (profiles or ([baseline] if baseline is not None else []))]
    if known and len(known[0]):
        fx = FeatureExtractor(settings.sample_rate, Baseline(bands_db=known[0]))
        if len(fx.mel.frames_db(np.zeros(settings.window_samples, dtype=np.float32))[0]) != len(known[0]):
            fx = None
    bg = CLASSES.index("background")
    picked: list[tuple[np.ndarray, int, int, int]] = []       # (window, class, night, which tag)
    win = settings.window_samples
    for tag, lab in enumerate(labels):
        if lab.cls not in CLASSES or not lab.audio_path or not Path(lab.audio_path).exists():
            continue
        data, _ = sf.read(lab.audio_path, dtype="float32")
        if data.size < win:
            data = np.pad(data, (0, win - data.size))
        # Night = local date after shifting back 12 h, so 7pm-7am is one group.
        night = (dt.datetime.fromtimestamp(lab.start_ts, zone) - dt.timedelta(hours=12)).date().toordinal()
        hop = win // 2 if data.size < 6 * win else win
        cls = CLASSES.index(lab.cls)
        windows = [data[start:start + win] for start in range(0, data.size - win + 1, hop)]
        kinds = [cls] * len(windows)
        if fx is not None and lab.cls not in UNSORTED:
            bands = [fx.mel.frames_db(w).mean(axis=0) for w in windows]
            then = next((p for p in history or [] if lab.start_ts < p["until"]), None)
            levels = known if then is None else [np.asarray(then[k]["top"], dtype=np.float64) for k in ("on", "off")]
            fx.baseline.bands_db = pick_profile(np.concatenate([fx.mel.frames_db(w) for w in windows]), levels)
            rise = [fx.novelty_of(b) for b in bands]
            if max(rise) >= PRESENT_DB:
                kinds = [cls if r >= PRESENT_DB else bg if r < GAP_DB else None for r in rise]
        for w, kind in zip(windows, kinds):
            if kind is not None:
                picked.append((w, kind, night, tag))
    if not picked:
        return np.zeros((0, 1024)), np.zeros(0, dtype=int), np.zeros(0, dtype=int)
    # Every tag brings pauses with it, so sound-machine examples pile up far
    # faster than anything else and the model starts calling real sounds "sound
    # machine". Keep no more of them than of the best-represented real sound.
    counts = np.bincount([row[1] for row in picked], minlength=len(CLASSES))
    most = int(np.delete(counts, bg).max()) if len(counts) > 1 else 0
    bg_at = [i for i, row in enumerate(picked) if row[1] == bg]
    keep = set(thin(bg_at, max(MIN_BACKGROUND, most)))
    picked = [row for i, row in enumerate(picked) if row[1] != bg or i in keep]
    ran = [embedder.run(row[0]) for row in picked]
    if scores_out is not None:
        scores_out.extend(scores for _, scores in ran)
    if clips_out is not None:
        clips_out.extend(row[3] for row in picked)
    X = np.stack([emb for emb, _ in ran]).astype(np.float64)
    return X, np.array([row[1] for row in picked]), np.array([row[2] for row in picked])


def gather(s, embedder: Embedder) -> Optional[dict]:
    """Examples from every room's tags. Each tag is measured against the
    sound-machine profile of the room it came from."""
    parts = []
    for room in s.query(Room).all():
        labels = s.query(Label).filter(Label.room_id == room.id).all()
        if not labels:
            continue
        stored = get_setting(s, f"machine:{room.id}") or {}
        profiles = [np.array(stored[k]["top"]) for k in ("on", "off") if stored.get(k)]
        scores: list = []
        clips: list = []
        X, y, nights = build_dataset(labels, embedder, baseline=room.baseline, scores_out=scores, clips_out=clips,
                                     profiles=profiles if len(profiles) == 2 else None,
                                     history=get_setting(s, f"machine_history:{room.id}"))
        if len(y):
            parts.append((X, y, nights, np.array(scores), np.array(clips) + 1_000_000 * room.id,
                          np.full(len(y), room.id)))
    if not parts:
        return None
    names = ("X", "y", "nights", "scores", "clips", "rooms")
    return {n: np.concatenate([p[i] for p in parts]) for i, n in enumerate(names)}


def train_room(room_id: int, embedder: Embedder, class_names: Optional[list[str]] = None,
               data: Optional[dict] = None) -> Optional[dict]:
    """Fit and activate a new head. Returns the metrics, or None if not enough tags.

    It learns from every room's tags. A cry in one room teaches what a cry is in
    the other: tested on real tags, a model that had only heard one boy picked
    out the other's cries and calls nearly perfectly, and learning from both
    made fewer mistakes than learning from either alone."""
    with session() as s:
        room = s.get(Room, room_id)
        if room is None:
            return None
        labels = s.query(Label).filter(Label.room_id == room_id).all()
        if len(labels) < MIN_LABELS:
            return None
        data = data or gather(s, embedder)
        if data is None:
            return None
        X, y, groups, scores, clips = (data[k] for k in ("X", "y", "nights", "scores", "clips"))
        mine = data["rooms"] == room_id
        if not mine.any() or len(np.unique(y)) < 2:
            return None
        alert_idx = [CLASSES.index(c) for c in room.alert_classes if c in CLASSES]
        metrics = grouped_metrics(X, y, groups, alert_idx, clips, mine)
        metrics["per_class"] = {CLASSES[i]: int(n)
                                for i, n in enumerate(np.bincount(y[mine], minlength=len(CLASSES))) if n}
        metrics["learned_from_rooms"] = int(len(np.unique(data["rooms"])))
        head = _fit_head(X, y, groups, clips)
        names = class_names or getattr(embedder, "class_names", None)
        if names:
            mapper = FallbackMapper(names)
            general = np.array([mapper.probs(s_) for s_ in scores])
            head.proven, tested = prove(X, y, groups, general, clips, mine)
            if tested:
                # Report what the room really runs: both models together.
                together = tested["together"]
                metrics["alert_recall"], metrics["alert_precision"] = together["recall"], together["precision"]
                metrics["false_alert_windows"], metrics["missed_alert_windows"] = together["false"], together["missed"]
                metrics["tested"] = tested
            metrics["proven"] = [CLASSES[i] for i in np.flatnonzero(head.proven)]
        version = room.model_version + 1
        path = head_path(room_id, version)
        head.save(path)
        s.add(ModelVersion(room_id=room_id, version=version, path=str(path),
                           n_labels=len(labels), metrics=metrics))
        for lab in labels:
            lab.trained_version = version
        room.model_version = version
        s.commit()
        log.info("room %s trained v%d on %d tags: %s", room_id, version, len(labels), metrics)
        return {"version": version, **metrics}


def untrained_label_count(room_id: int) -> int:
    with session() as s:
        return s.query(Label).filter(Label.room_id == room_id, Label.trained_version == 0).count()
