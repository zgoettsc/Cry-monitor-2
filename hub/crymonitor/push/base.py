"""Push notifications, behind one interface so Android (FCM) can be added later."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol

import httpx
import jwt

from ..config import settings

log = logging.getLogger(__name__)


@dataclass
class Alert:
    title: str
    body: str
    room_id: int
    event_id: int
    tone: str = "default"
    critical: bool = False


class PushSender(Protocol):
    def send(self, platform: str, token: str, sandbox: bool, alert: Alert) -> bool: ...


class ApnsSender:
    """Talks straight to Apple. The owner uploads the APNs key from the app once."""

    def __init__(self, secrets_dir: Optional[Path] = None) -> None:
        self._dir = Path(secrets_dir or settings.secrets_dir)
        self._jwt: tuple[float, str] = (0.0, "")
        self._client: Optional[httpx.Client] = None

    @property
    def _cfg_path(self) -> Path:
        return self._dir / "apns.json"

    def configured(self) -> bool:
        return self._cfg_path.exists()

    def configure(self, key_p8: str, key_id: str, team_id: str) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        self._cfg_path.write_text(json.dumps({"key": key_p8, "key_id": key_id, "team_id": team_id}))
        self._cfg_path.chmod(0o600)
        self._jwt = (0.0, "")

    def _token(self) -> str:
        made, tok = self._jwt
        if tok and time.time() - made < 40 * 60:   # Apple allows reuse for up to 1 h
            return tok
        cfg = json.loads(self._cfg_path.read_text())
        tok = jwt.encode({"iss": cfg["team_id"], "iat": int(time.time())}, cfg["key"],
                         algorithm="ES256", headers={"kid": cfg["key_id"]})
        self._jwt = (time.time(), tok)
        return tok

    def payload(self, alert: Alert) -> dict:
        sound: object = "default" if alert.tone == "default" else f"{alert.tone}.wav"
        if alert.critical:
            sound = {"critical": 1, "name": sound, "volume": 1.0}
        return {
            "aps": {
                "alert": {"title": alert.title, "body": alert.body},
                "sound": sound,
                "interruption-level": "critical" if alert.critical else "time-sensitive",
                "thread-id": f"room-{alert.room_id}",
                "category": "WREN_ALERT",   # gives the alert its Listen / Snooze / Not a cry buttons
            },
            "room_id": alert.room_id,
            "event_id": alert.event_id,
        }

    def send(self, platform: str, token: str, sandbox: bool, alert: Alert) -> bool:
        if platform != "ios" or not self.configured():
            return False
        host = "api.sandbox.push.apple.com" if sandbox else "api.push.apple.com"
        try:
            if self._client is None:
                self._client = httpx.Client(http2=True, timeout=10)
            r = self._client.post(
                f"https://{host}/3/device/{token}",
                json=self.payload(alert),
                headers={"authorization": f"bearer {self._token()}",
                         "apns-topic": settings.ios_bundle_id,
                         "apns-push-type": "alert", "apns-priority": "10"},
            )
            if r.status_code != 200:
                log.warning("APNs %s: %s", r.status_code, r.text)
            return r.status_code == 200
        except Exception as e:  # noqa: BLE001 - never let a push failure hurt detection
            log.warning("APNs send failed: %s", e)
            self._client = None
            return False
