"""Tes logika auth/billing web pengganti bot Telegram (webapp.py)."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webapp


def test_password_hash_roundtrip():
    salt, digest = webapp.hash_password("rahasia123")
    assert webapp.verify_password("rahasia123", salt, digest)
    assert not webapp.verify_password("salah", salt, digest)


def test_access_state_pending_active_expired_revoked():
    now = time.time()
    assert webapp.access_state({"status": "pending"}, now) == "pending"
    assert webapp.access_state(
        {"status": "active", "approved_until": None}, now) == "active"
    assert webapp.access_state(
        {"status": "active", "approved_until": now + 3600}, now) == "active"
    assert webapp.access_state(
        {"status": "active", "approved_until": now - 1}, now) == "expired"
    assert webapp.access_state({"status": "revoked"}, now) == "revoked"
    assert webapp.access_state(None, now) == "unknown"


def test_session_sign_unsign_and_tamper():
    token = webapp.sign_session(
        {"u": "budi", "admin": False, "exp": int(time.time()) + 600})
    payload = webapp.unsign_session(token)
    assert payload["u"] == "budi" and payload["admin"] is False
    assert webapp.unsign_session(token + "x") is None
    expired = webapp.sign_session(
        {"u": "budi", "admin": False, "exp": int(time.time()) - 1})
    assert webapp.unsign_session(expired) is None


def test_public_user_remaining():
    user = {"status": "active", "approved_until": time.time() + 7200,
            "created_at": 1}
    out = webapp.public_user("budi", user)
    assert out["status"] == "active"
    assert 7000 < out["remaining_seconds"] <= 7200
    assert "hash" not in out and "salt" not in out


def test_rewrite_media_urls():
    assert webapp.rewrite_media_urls(
        "https://musebot1.xzm.web.id/v1/media/abc.mp4") == "/media/abc.mp4"
    assert webapp.rewrite_media_urls({"url": "/v1/media/x.png"}) == {
        "url": "/media/x.png"}


def test_duration_presets():
    assert webapp.DURATION_PRESETS["1_jam"] == 3600
    assert webapp.DURATION_PRESETS["permanen"] is None
