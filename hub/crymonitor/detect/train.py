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
from ..db import Label, ModelVersion, Room, now_ts, session
from .classifier import Embedder, Head, head_path

log = logging.getLogger(__name__)
MIN_LABELS = 8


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


def _fit_head(X: np.ndarray, y: np.ndarray, groups: Optional[np.ndarray] = None) -> Head:
    mu, sd = X.mean(axis=0), X.std(axis=0) + 1e-6
    W, b = fit_softmax((X - mu) / sd, y, len(CLASSES))
    counts = np.bincount(y, minlength=len(CLASSES))
    nights = np.zeros(len(CLASSES), dtype=int)
    if groups is not None:
        for i in range(len(CLASSES)):
            nights[i] = len(np.unique(groups[y == i]))
    return Head(W, b, mu, sd, counts=counts, nights=nights)


def grouped_metrics(X: np.ndarray, y: np.ndarray, groups: np.ndarray, alert_idx: list[int]) -> dict:
    """Leave-one-night-out validation, summarized for the alert decision."""
    nights = np.unique(groups)
    if len(nights) < 2:
        return {"nights": int(len(nights)), "note": "need tags from at least 2 nights to validate"}
    pred = np.full(len(y), -1)
    for night in nights:
        te = groups == night
        if len(np.unique(y[~te])) < 2:
            continue
        pred[te] = _fit_head(X[~te], y[~te]).probs(X[te]).argmax(axis=1)
    ok = pred >= 0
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


def build_dataset(labels: list[Label], embedder: Embedder, tz: str = "America/Chicago",
                  baseline: Optional[np.ndarray] = None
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
    if baseline is not None and len(baseline):
        fx = FeatureExtractor(settings.sample_rate, Baseline(bands_db=np.asarray(baseline, dtype=np.float64)))
        if len(fx.mel.frames_db(np.zeros(settings.window_samples, dtype=np.float32))[0]) != len(baseline):
            fx = None
    bg = CLASSES.index("background")
    xs, ys, gs = [], [], []
    win = settings.window_samples
    for lab in labels:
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
            rise = [fx.novelty_of(fx.mel.frames_db(w).mean(axis=0)) for w in windows]
            if max(rise) >= PRESENT_DB:
                kinds = [cls if r >= PRESENT_DB else bg if r < GAP_DB else None for r in rise]
        for w, kind in zip(windows, kinds):
            if kind is None:
                continue
            emb, _ = embedder.run(w)
            xs.append(emb); ys.append(kind); gs.append(night)
    if not xs:
        return np.zeros((0, 1024)), np.zeros(0, dtype=int), np.zeros(0, dtype=int)
    return np.stack(xs).astype(np.float64), np.array(ys), np.array(gs)


def train_room(room_id: int, embedder: Embedder) -> Optional[dict]:
    """Fit and activate a new head. Returns the metrics, or None if not enough tags."""
    with session() as s:
        room = s.get(Room, room_id)
        if room is None:
            return None
        labels = s.query(Label).filter(Label.room_id == room_id).all()
        if len(labels) < MIN_LABELS:
            return None
        X, y, groups = build_dataset(labels, embedder, baseline=room.baseline)
        if len(np.unique(y)) < 2:
            return None
        alert_idx = [CLASSES.index(c) for c in room.alert_classes if c in CLASSES]
        metrics = grouped_metrics(X, y, groups, alert_idx)
        metrics["per_class"] = {CLASSES[i]: int(n) for i, n in enumerate(np.bincount(y, minlength=len(CLASSES))) if n}
        version = room.model_version + 1
        path = head_path(room_id, version)
        _fit_head(X, y, groups).save(path)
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
