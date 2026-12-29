"""Sound classification.

Two layers:
  1. YAMNet (a general audio model) turns one second of sound into a 1024-number
     embedding plus scores over 521 everyday sound categories.
  2. A small per-room "head" trained on the family's own tags maps the embedding
     to our classes. Until a room has a trained head we fall back to grouping
     YAMNet's own categories, so predictions exist from day one.

The head is a plain softmax regression stored as .npz: no TensorFlow needed on
the hub for either inference or training.
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Optional, Protocol

import numpy as np

from ..config import CLASSES, settings

log = logging.getLogger(__name__)

# YAMNet display names -> our classes (used only before a room has a head).
FALLBACK_GROUPS: dict[str, tuple[str, ...]] = {
    "cry": ("Baby cry, infant cry", "Crying, sobbing", "Wail, moan"),
    "scream": ("Screaming",),
    "calling": ("Shout", "Yell", "Children shouting", "Bellow"),
    "whimper": ("Whimper",),
    "talking": ("Speech", "Child speech, kid speaking", "Babbling", "Conversation",
                "Narration, monologue", "Child singing", "Singing", "Laughter",
                "Baby laughter", "Giggle"),
    "moan": ("Groan", "Sigh", "Grunt"),
    "breathing": ("Breathing", "Wheeze", "Gasp", "Pant"),
    "snore": ("Snoring",),
    "cough": ("Cough", "Sneeze", "Throat clearing"),
    # Sound machines play noise, fans, rain, streams and surf.
    "background": ("White noise", "Pink noise", "Static", "Noise", "Silence",
                   "Environmental noise", "Hum", "Mechanical fan", "Air conditioning",
                   "Waterfall", "Stream", "Rain", "Rain on surface", "Raindrop", "Ocean",
                   "Waves, surf", "Wind", "Wind noise (microphone)", "Heart sounds, heartbeat"),
}


class Embedder(Protocol):
    def run(self, waveform: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Return (embedding[1024], scores[521]) for ~1 s of 16 kHz float32 audio."""


class YamnetEmbedder:
    def __init__(self, models_dir: Optional[Path] = None) -> None:
        md = Path(models_dir or settings.models_dir)
        try:
            from ai_edge_litert.interpreter import Interpreter  # type: ignore
        except ImportError:
            from tflite_runtime.interpreter import Interpreter  # type: ignore
        self._interp = Interpreter(model_path=str(md / "yamnet.tflite"))
        self._in = self._interp.get_input_details()[0]["index"]
        outs = self._interp.get_output_details()
        self._emb = next(o["index"] for o in outs if o["shape"][-1] == 1024)
        self._scores = next(o["index"] for o in outs if o["shape"][-1] == 521)
        self._size = -1
        self.class_names = load_class_names(md / "yamnet_class_map.csv")

    def run(self, waveform: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        waveform = waveform.astype(np.float32)
        if waveform.size != self._size:
            self._interp.resize_tensor_input(self._in, [waveform.size])
            self._interp.allocate_tensors()
            self._size = waveform.size
        self._interp.set_tensor(self._in, waveform)
        self._interp.invoke()
        emb = self._interp.get_tensor(self._emb)
        scores = self._interp.get_tensor(self._scores)
        return emb.mean(axis=0).copy(), scores.mean(axis=0).copy()


def load_class_names(path: Path) -> list[str]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [row["display_name"] for row in csv.DictReader(f)]


class FallbackMapper:
    """Group YAMNet's 521 scores into our classes.

    Each class takes the strongest score among its YAMNet categories; "other"
    takes the strongest score among everything we did not group. Normalizing
    those gives a rough probability that is good enough until a room has its
    own trained head.
    """

    def __init__(self, class_names: list[str]) -> None:
        idx = {n: i for i, n in enumerate(class_names)}
        self._groups = [
            [idx[n] for n in FALLBACK_GROUPS.get(c, ()) if n in idx] for c in CLASSES
        ]
        grouped = {i for g in self._groups for i in g}
        self._rest = [i for i in range(len(class_names)) if i not in grouped]

    def probs(self, scores: np.ndarray) -> np.ndarray:
        out = np.array([scores[g].max() if g else 0.0 for g in self._groups], dtype=np.float64)
        rest = float(scores[self._rest].max()) if self._rest else 0.0
        out[CLASSES.index("other")] = max(0.02, rest)
        return out / out.sum()


# Sounds a parent must never miss. For these the general model always counts:
# a room's own model may lower their score only once it has shown, on nights it
# was not trained on, that it catches them at least as well as the general model.
# (Having enough examples is not proof: a model with plenty still caught only a
# quarter of the crying on a new night.)
GUARDED = ("cry", "scream", "calling")
EARNED_WINDOWS = 30
EARNED_NIGHTS = 2
EARNED_RECALL = 0.8


class Head:
    """Softmax regression over standardized embeddings."""

    def __init__(self, W: np.ndarray, b: np.ndarray, mu: np.ndarray, sd: np.ndarray,
                 classes: tuple[str, ...] = CLASSES, counts: Optional[np.ndarray] = None,
                 nights: Optional[np.ndarray] = None, proven: Optional[np.ndarray] = None,
                 gate: Optional[np.ndarray] = None) -> None:
        self.W, self.b, self.mu, self.sd, self.classes = W, b, mu, sd, tuple(classes)
        n = len(self.classes)
        # Training windows and distinct nights behind each class.
        self.counts = np.zeros(n, dtype=int) if counts is None else np.asarray(counts, dtype=int)
        self.nights = np.zeros(n, dtype=int) if nights is None else np.asarray(nights, dtype=int)
        # Passed the unseen-nights test (see train.prove). Models saved before
        # that test existed have not, so they lose any say they had.
        self.proven = np.zeros(n, dtype=bool) if proven is None else np.asarray(proven, dtype=bool)
        # "Does this need a parent?" asked on its own: weights, then the offset.
        self.gate = None if gate is None or not np.size(gate) else np.asarray(gate, dtype=np.float64)

    def probs(self, emb: np.ndarray) -> np.ndarray:
        x = (emb - self.mu) / self.sd
        z = x @ self.W + self.b
        z = z - z.max(axis=-1, keepdims=True)
        e = np.exp(z)
        p = e / e.sum(axis=-1, keepdims=True)
        if self.gate is None:
            return p
        # The yes/no question decides how much goes to the sounds that alert;
        # the kinds only decide how that is shared out.
        yes = 1.0 / (1.0 + np.exp(-np.clip(x @ self.gate[:-1] + self.gate[-1], -40, 40)))
        g = np.array([c in GUARDED for c in self.classes])
        p = p + 1e-9
        p[..., g] *= (yes / p[..., g].sum(axis=-1))[..., None]
        p[..., ~g] *= ((1.0 - yes) / p[..., ~g].sum(axis=-1))[..., None]
        return p

    def earned(self, cls: str) -> bool:
        i = self.classes.index(cls)
        return bool(self.proven[i] and self.counts[i] >= EARNED_WINDOWS and self.nights[i] >= EARNED_NIGHTS)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        np.savez(path, W=self.W, b=self.b, mu=self.mu, sd=self.sd, classes=np.array(self.classes),
                 counts=self.counts, nights=self.nights, proven=self.proven,
                 gate=np.zeros(0) if self.gate is None else self.gate)

    @classmethod
    def load(cls, path: Path) -> "Head":
        d = np.load(path, allow_pickle=False)
        return cls(d["W"], d["b"], d["mu"], d["sd"], tuple(str(c) for c in d["classes"]),
                   d["counts"] if "counts" in d else None, d["nights"] if "nights" in d else None,
                   d["proven"] if "proven" in d else None, d["gate"] if "gate" in d else None)


def with_safety_net(head: Head, head_p: np.ndarray, general_p: np.ndarray) -> np.ndarray:
    """Combine the room's model with the general one.

    For cry, scream and calling out the result is never below the general model's score
    until the room's model has earned the right to lower it; after that the
    general score still carries 30% of the weight when it is the higher one. Every other class comes
    from the room's model, scaled into what is left.
    """
    out = np.array(head_p, dtype=np.float64)
    guarded = [CLASSES.index(c) for c in GUARDED]
    for c, i in zip(GUARDED, guarded):
        if head.earned(c):
            # It may talk the general model down, but a general model that heard
            # nothing must not talk it down: in real bedrooms, over a sound
            # machine, the general one missed over 90% of the crying.
            out[i] = max(head_p[i], 0.7 * head_p[i] + 0.3 * general_p[i])
        else:
            out[i] = max(head_p[i], general_p[i])
    g = float(out[guarded].sum())
    if g > 1.0:
        out[guarded] /= g
        g = 1.0
    rest = [i for i in range(len(CLASSES)) if i not in guarded]
    src = head_p[rest] if float(np.sum(head_p[rest])) > 1e-9 else general_p[rest]
    total = float(np.sum(src))
    out[rest] = (src / total) * (1.0 - g) if total > 1e-9 else (1.0 - g) / len(rest)
    return out


def head_path(room_id: int, version: int) -> Path:
    return settings.models_dir / f"room{room_id}_v{version}.npz"


class RoomClassifier:
    """Embedder + (trained head | fallback) for one room."""

    def __init__(self, room_id: int, embedder: Optional[Embedder], class_names: list[str]) -> None:
        self.room_id, self.embedder = room_id, embedder
        self._fallback = FallbackMapper(class_names)
        self.head: Optional[Head] = None
        self.version = 0

    def load_version(self, version: int) -> None:
        if version == self.version:
            return
        p = head_path(self.room_id, version)
        if version > 0 and p.exists():
            self.head, self.version = Head.load(p), version
            log.info("room %s: loaded head v%d", self.room_id, version)
        else:
            self.head, self.version = None, 0

    def classify(self, waveform: np.ndarray) -> tuple[np.ndarray, Optional[np.ndarray]]:
        """Return (probs over CLASSES, embedding or None)."""
        if self.embedder is None:
            p = np.zeros(len(CLASSES))
            p[CLASSES.index("other")] = 1.0
            return p, None
        emb, scores = self.embedder.run(waveform)
        general = self._fallback.probs(scores)
        # A model trained before a sound type was added cannot be lined up with
        # today's types; fall back to the general model until the room retrains.
        if self.head is not None and self.head.classes == CLASSES:
            return with_safety_net(self.head, self.head.probs(emb), general), emb
        return general, emb
