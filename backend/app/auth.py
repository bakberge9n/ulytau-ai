from __future__ import annotations
import os, hmac, hashlib, base64, json, time

_SECRET = os.environ.get("ULYTAU_SECRET", "change-me-in-production").encode()

USERS = {
    "operator": os.environ.get("ULYTAU_OPERATOR_PW", "ulytau2026"),
    "admin": os.environ.get("ULYTAU_ADMIN_PW", "admin2026"),
    "inspector": os.environ.get("ULYTAU_INSPECTOR_PW", "inspector2026"),
}
ROLES = {"operator": "operator", "admin": "admin", "inspector": "inspector"}

def _sign(payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    sig = hmac.new(_SECRET, body.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{sig}"

def issue_token(username: str) -> str:
    return _sign({"sub": username, "role": ROLES.get(username, "operator"),
                  "exp": int(time.time()) + 8 * 3600})

def verify(username: str, password: str) -> bool:
    expected = USERS.get(username)
    return bool(expected) and hmac.compare_digest(expected.encode("utf-8"), password.encode("utf-8"))

def decode(token: str) -> dict | None:
    try:
        body, sig = token.split(".")
        good = hmac.new(_SECRET, body.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(good, sig):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body).decode())
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None
