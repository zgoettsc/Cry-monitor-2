"""Hub configuration.

Nothing secret lives in the repo. Every tunable has a default; overrides come
from environment variables (CRYMON_*). Secrets the hub needs (its JWT signing
key, the APNs key the owner uploads from the app) are generated or stored
under DATA_DIR at runtime.
"""

from __future__ import annotations

import secrets
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

VERSION = "2.0.14"

# Sound classes the model predicts. Order is the model's output order.
CLASSES = (
    "cry", "scream", "whimper", "talking", "moan",
    "breathing", "snore", "cough", "background", "other",
    "calling",          # a child calling out for someone; added last so older data keeps its order
)
DEFAULT_ALERT_CLASSES = ("cry", "scream", "calling")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CRYMON_", extra="ignore")

    data_dir: Path = Path("/var/lib/crymonitor")
    api_port: int = 8000
    udp_port: int = 5005
    # Google sign-in client IDs whose tokens this hub accepts (public identifiers,
    # not secrets). Comma-separated; add the Android client ID here later.
    google_client_ids: str = "447931504419-d65nba5aj4lskiim606e2tetftko4fl6.apps.googleusercontent.com"
    ios_bundle_id: str = "com.goettsch.crymonitor"

    sample_rate: int = 16000
    chunk_ms: int = 30              # must match firmware
    window_seconds: float = 1.0
    hop_seconds: float = 0.5

    # Rolling raw audio kept for tagging and review. In practice the card fills
    # first: audio is also dropped, oldest first, once the disk is 80% full.
    audio_retention_hours: int = 24 * 60
    trace_retention_days: int = 30    # per-second trace kept for the graph
    auto_train_new_labels: int = 15   # retrain after this many new labels
    node_offline_seconds: int = 90

    @property
    def db_path(self) -> Path: return self.data_dir / "crymonitor.db"
    @property
    def audio_dir(self) -> Path: return self.data_dir / "audio"
    @property
    def labeled_dir(self) -> Path: return self.data_dir / "labeled"
    @property
    def models_dir(self) -> Path: return self.data_dir / "models"
    @property
    def secrets_dir(self) -> Path: return self.data_dir / "secrets"
    @property
    def firmware_dir(self) -> Path: return self.data_dir / "firmware"
    @property
    def window_samples(self) -> int: return int(self.sample_rate * self.window_seconds)
    @property
    def hop_samples(self) -> int: return int(self.sample_rate * self.hop_seconds)

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.audio_dir, self.labeled_dir, self.models_dir,
                  self.secrets_dir, self.firmware_dir):
            p.mkdir(parents=True, exist_ok=True)
        self.secrets_dir.chmod(0o700)

    def secret_key(self) -> str:
        """JWT signing key, generated on first use and kept only on the hub."""
        self.ensure_dirs()
        f = self.secrets_dir / "jwt.key"
        if not f.exists():
            f.write_text(secrets.token_hex(32))
            f.chmod(0o600)
        return f.read_text().strip()


settings = Settings()
