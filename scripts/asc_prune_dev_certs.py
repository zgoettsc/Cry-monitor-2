#!/usr/bin/env python3
"""Remove leftover development certificates that earlier CI builds created.

Every TestFlight build signs on a fresh machine, so Xcode asks Apple for a new
development certificate each time. Apple caps how many an account may hold, and
once the cap is reached the next build fails with "Choose a certificate to
revoke". The private key of each of those certificates lived only on a build
machine that no longer exists, so nothing can use them again.

Only certificates that match ALL of these are revoked:
  * type DEVELOPMENT or IOS_DEVELOPMENT (never Distribution),
  * named "Created via API" (never one a person made in Xcode or the portal),
  * created more than MIN_AGE_MINUTES ago (so a build running right now in
    another repository keeps the one it just made).

Reads ASC_KEY_ID, ASC_ISSUER_ID and the key file path in ASC_KEY_PATH.
Prints what it revoked; never prints the key.
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request

import jwt  # PyJWT

API = "https://api.appstoreconnect.apple.com/v1"
MIN_AGE_MINUTES = 20
VALID_FOR = dt.timedelta(days=365)        # development certificates last one year


def token() -> str:
    with open(os.environ["ASC_KEY_PATH"]) as f:
        key = f.read()
    now = int(time.time())
    return jwt.encode({"iss": os.environ["ASC_ISSUER_ID"], "iat": now, "exp": now + 600,
                       "aud": "appstoreconnect-v1"}, key, algorithm="ES256",
                      headers={"kid": os.environ["ASC_KEY_ID"]})


def call(method: str, url: str, tok: str):
    req = urllib.request.Request(url, method=method, headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
        return json.loads(body) if body else None


def main() -> int:
    tok = token()
    url = f"{API}/certificates?limit=200"
    certs = []
    while url:
        page = call("GET", url, tok)
        certs += page.get("data", [])
        url = page.get("links", {}).get("next")
    now = dt.datetime.now(dt.timezone.utc)
    removed = kept = 0
    for c in certs:
        a = c.get("attributes", {})
        kind = a.get("certificateType", "")
        label = f'{a.get("displayName") or ""} {a.get("name") or ""}'
        if kind not in ("DEVELOPMENT", "IOS_DEVELOPMENT") or "Created via API" not in label:
            continue
        try:
            expires = dt.datetime.fromisoformat(a["expirationDate"].replace("Z", "+00:00"))
            age_min = (now - (expires - VALID_FOR)).total_seconds() / 60
        except (KeyError, ValueError):
            age_min = None
        if age_min is not None and age_min < MIN_AGE_MINUTES:
            kept += 1
            continue
        try:
            call("DELETE", f'{API}/certificates/{c["id"]}', tok)
            removed += 1
            print(f'Revoked leftover development certificate {a.get("serialNumber", "?")} ({a.get("name", "")})')
        except urllib.error.HTTPError as e:
            print(f'Could not revoke {a.get("serialNumber", "?")}: HTTP {e.code}')
    print(f"Done: {removed} revoked, {kept} recent one(s) kept, {len(certs)} certificates on the account before.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.HTTPError as e:
        print(f"App Store Connect refused the request: HTTP {e.code}. The key may lack certificate access.")
        sys.exit(1)
