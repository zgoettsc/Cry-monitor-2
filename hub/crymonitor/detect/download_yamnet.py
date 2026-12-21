"""Fetch the YAMNet sound model (once, at install time) into the hub's models folder.

The model comes from Kaggle Models (google/yamnet); the class list from GitHub.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

from ..config import settings

YAMNET_CLASSMAP_URL = (
    "https://raw.githubusercontent.com/tensorflow/models/master/research/"
    "audioset/yamnet/yamnet_class_map.csv"
)


def _ensure_kagglehub():
    """Import kagglehub, pip-installing into the active venv if missing."""
    try:
        import kagglehub  # noqa: F401
    except ImportError:
        print("Installing kagglehub...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "kagglehub"])
    import kagglehub  # noqa: F401
    return kagglehub


def _download_tflite(dest: Path) -> None:
    """Fetch the YAMNet TFLite binary via kagglehub and copy it to `dest`."""
    kagglehub = _ensure_kagglehub()
    print("Fetching google/yamnet (TFLite variant) from Kaggle Models...")
    cached_dir = kagglehub.model_download("google/yamnet/tfLite/tflite")
    tflite_src = next(Path(cached_dir).rglob("*.tflite"), None)
    if tflite_src is None:
        print("ERROR: no .tflite in the downloaded model. Directory contents:")
        for p in Path(cached_dir).rglob("*"):
            print(" ", p)
        raise SystemExit(1)
    shutil.copy(tflite_src, dest)
    print(f"  -> {dest}  ({dest.stat().st_size} bytes)")


def _download_classmap(dest: Path) -> None:
    """Pull the AudioSet class map CSV from tensorflow/models (still on GitHub)."""
    print(f"Downloading {YAMNET_CLASSMAP_URL}")
    with urllib.request.urlopen(YAMNET_CLASSMAP_URL) as r, open(dest, "wb") as f:
        f.write(r.read())
    print(f"  -> {dest}  ({dest.stat().st_size} bytes)")


def main() -> int:
    models_dir = Path(settings.models_dir)
    models_dir.mkdir(parents=True, exist_ok=True)
    tflite_path = models_dir / "yamnet.tflite"
    classmap_path = models_dir / "yamnet_class_map.csv"

    if tflite_path.exists() and classmap_path.exists():
        print("YAMNet already present. Delete the files in", models_dir, "to refresh.")
        return 0

    if not tflite_path.exists():
        _download_tflite(tflite_path)
    if not classmap_path.exists():
        _download_classmap(classmap_path)

    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
