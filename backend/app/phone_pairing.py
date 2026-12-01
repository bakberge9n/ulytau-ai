"""One-time smartphone enrollment and revocable publisher credentials."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import re
from secrets import token_urlsafe
import time

from . import db


INVITE_SECONDS = 300
ISSUE_WINDOW_SECONDS = 60
ISSUES_PER_WINDOW = 6
MAX_ENROLLMENTS = 32
_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")


class PairingLimit(Exception):
    pass


@dataclass(frozen=True)
class Invitation:
    camera_id: str
    token: str
    expires_t: float


@dataclass(frozen=True)
class PhoneCredential:
    camera_id: str
    token: str


def _digest(namespace: str, token: str) -> str:
    return sha256(f"{namespace}:{token}".encode("ascii")).hexdigest()


def issue(actor: str) -> Invitation:
    camera_id = "PHONE-" + token_urlsafe(12)
    token = token_urlsafe(32)
    with db.conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        now = time.time()
        connection.execute("DELETE FROM phone_pairings WHERE expires_t <= ? AND claimed_t IS NULL",
                           (now,))
        recent, = connection.execute(
            "SELECT COUNT(*) FROM phone_pairings WHERE issued_by=? AND created_t > ?",
            (actor, now - ISSUE_WINDOW_SECONDS)).fetchone()
        active, = connection.execute(
            "SELECT COUNT(*) FROM phone_pairings WHERE revoked_t IS NULL").fetchone()
        if recent >= ISSUES_PER_WINDOW or active >= MAX_ENROLLMENTS:
            raise PairingLimit
        expires = now + INVITE_SECONDS
        connection.execute("""
            INSERT INTO phone_pairings(camera_id, issued_by, created_t, expires_t, invite_digest)
            VALUES(?,?,?,?,?)
            """, (camera_id, actor, now, expires, _digest("invite", token)))
    return Invitation(camera_id, token, expires)


def claim(invite: str) -> PhoneCredential | None:
    if not _SECRET.fullmatch(invite):
        return None
    device = token_urlsafe(32)
    with db.conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        now = time.time()
        row = connection.execute("""
            UPDATE phone_pairings SET invite_digest=NULL, claimed_t=?, device_digest=?
            WHERE invite_digest=? AND expires_t>? AND revoked_t IS NULL
            RETURNING camera_id
            """, (now, _digest("device", device), _digest("invite", invite), now)).fetchone()
    return PhoneCredential(row["camera_id"], device) if row else None


def authorized(camera_id: str, device: str) -> bool:
    if not _SECRET.fullmatch(device):
        return False
    return db.conn().execute("""
        SELECT 1 FROM phone_pairings WHERE camera_id=? AND device_digest=? AND revoked_t IS NULL
        """, (camera_id, _digest("device", device))).fetchone() is not None


def paired_camera_ids() -> set[str]:
    return {row["camera_id"] for row in db.query(
        "SELECT camera_id FROM phone_pairings WHERE claimed_t IS NOT NULL AND revoked_t IS NULL")}


def revoke(camera_id: str) -> bool:
    with db.conn() as connection:
        return connection.execute("""
            UPDATE phone_pairings SET invite_digest=NULL, device_digest=NULL, revoked_t=?
            WHERE camera_id=? AND revoked_t IS NULL
            """, (time.time(), camera_id)).rowcount == 1
