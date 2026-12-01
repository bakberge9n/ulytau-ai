from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from backend.app import db, phone_pairing


def test_one_time_claim_and_scope(app_state):
    first = phone_pairing.issue("operator")
    other = phone_pairing.issue("operator")
    assert first.camera_id != other.camera_id
    assert first.token not in repr(db.query("SELECT * FROM phone_pairings"))

    credential = phone_pairing.claim(first.token)
    assert credential.camera_id == first.camera_id
    assert phone_pairing.claim(first.token) is None
    assert phone_pairing.authorized(first.camera_id, credential.token)
    assert not phone_pairing.authorized(other.camera_id, credential.token)
    assert not phone_pairing.authorized(first.camera_id, first.token)
    assert credential.token not in repr(db.query("SELECT * FROM phone_pairings"))

    assert phone_pairing.revoke(first.camera_id)
    assert not phone_pairing.authorized(first.camera_id, credential.token)
    assert phone_pairing.claim(other.token).camera_id == other.camera_id


def test_expiry_rate_limit_and_unclaimed_revoke(app_state, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(phone_pairing.time, "time", lambda: now)
    invitations = [phone_pairing.issue("operator") for _ in range(phone_pairing.ISSUES_PER_WINDOW)]
    with pytest.raises(phone_pairing.PairingLimit):
        phone_pairing.issue("operator")
    independent = phone_pairing.issue("someone-else")
    assert phone_pairing.revoke(independent.camera_id)
    assert phone_pairing.claim(independent.token) is None
    now += phone_pairing.INVITE_SECONDS
    assert phone_pairing.claim(invitations[0].token) is None
    fresh = phone_pairing.issue("operator")
    assert phone_pairing.claim(fresh.token).camera_id == fresh.camera_id


def test_two_concurrent_claims_have_exactly_one_winner(app_state):
    invitation = phone_pairing.issue("operator")
    barrier = Barrier(2)

    def claim():
        db.conn()
        try:
            barrier.wait(timeout=5)
            return phone_pairing.claim(invitation.token)
        finally:
            db.conn().close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=10) for future in (pool.submit(claim), pool.submit(claim))]
    winner, = [result for result in results if result is not None]
    assert phone_pairing.authorized(invitation.camera_id, winner.token)
