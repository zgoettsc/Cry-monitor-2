"""Sign-in. The app signs in with Google; the hub checks that ID token against
Google's public keys (no key file or Firebase service account needed) and then
issues its own long-lived session token."""

from __future__ import annotations

import time
from typing import Callable, Optional

import jwt
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ..config import settings
from ..db import User, get_db

SESSION_DAYS = 180


def verify_google_token(id_token: str) -> dict:
    """Return the Google ID token's claims or raise 401. Replaced in tests."""
    from google.auth.transport import requests as g_requests
    from google.oauth2 import id_token as g_id_token
    audiences = [c.strip() for c in settings.google_client_ids.split(",") if c.strip()]
    try:
        return g_id_token.verify_oauth2_token(id_token, g_requests.Request(), audience=audiences)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(401, f"Google sign-in could not be verified: {e}") from e


verifier: Callable[[str], dict] = verify_google_token


def issue_session(user: User) -> str:
    now = int(time.time())
    return jwt.encode({"sub": str(user.id), "iat": now, "exp": now + SESSION_DAYS * 86400},
                      settings.secret_key(), algorithm="HS256")


def _user_from_token(token: Optional[str], db: Session) -> User:
    if not token:
        raise HTTPException(401, "Not signed in")
    try:
        claims = jwt.decode(token, settings.secret_key(), algorithms=["HS256"])
    except jwt.PyJWTError as e:
        raise HTTPException(401, "Session expired, sign in again") from e
    user = db.get(User, int(claims["sub"]))
    if user is None:
        raise HTTPException(401, "Account no longer exists on this hub")
    return user


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    header = request.headers.get("authorization", "")
    token = header[7:] if header.lower().startswith("bearer ") else request.query_params.get("token")
    return _user_from_token(token, db)


def owner(user: User = Depends(current_user)) -> User:
    if user.role != "owner":
        raise HTTPException(403, "Only the hub owner can do that")
    return user


def is_remote(request: Request) -> bool:
    """True when the request came in through the Cloudflare tunnel."""
    return "cf-connecting-ip" in request.headers
