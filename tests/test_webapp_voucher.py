"""Tes logika voucher sekali pakai (webapp.py)."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webapp


def test_normalize_and_format_code():
    assert webapp.normalize_code("1234-5678-9012") == "123456789012"
    assert webapp.normalize_code("1234 5678 9012") == "123456789012"
    assert webapp.format_code("123456789012") == "1234-5678-9012"


def test_voucher_state_transitions():
    now = time.time()
    base = {"id": "x", "code": "123456789012", "preset": "1_hari",
            "created_at": now, "redeemed_at": None,
            "expires_at": None, "revoked": False}
    assert webapp.voucher_state(base, now) == "unused"
    active = {**base, "redeemed_at": now, "expires_at": now + 3600}
    assert webapp.voucher_state(active, now) == "active"
    assert webapp.voucher_state(active, now + 7200) == "expired"
    permanent = {**base, "redeemed_at": now, "expires_at": None}
    assert webapp.voucher_state(permanent, now + 10**9) == "active"
    assert webapp.voucher_state({**active, "revoked": True}, now) == "revoked"


def test_public_voucher_remaining():
    now = int(time.time())
    v = {"id": "abc", "code": "123456789012", "preset": "7_hari",
         "note": "tes", "created_at": now, "redeemed_at": now,
         "expires_at": now + 7 * 86400, "revoked": False}
    pv = webapp.public_voucher(v)
    assert pv["code"] == "1234-5678-9012"
    assert pv["status"] == "active"
    assert 7 * 86400 - 60 <= pv["remaining_seconds"] <= 7 * 86400


def test_active_time_accounting_pause():
    now = 1_000_000.0
    v = {"id": "y", "code": "123456789012", "preset": "1_jam",
         "redeemed_at": now, "remaining_seconds": 3600,
         "last_activity_at": None, "session_id": "s1", "revoked": False}
    assert webapp.voucher_state(v, now) == "paused"
    # lanjut dari jeda: tanpa pengurangan
    assert webapp.account_voucher_activity(v, now)
    assert v["remaining_seconds"] == 3600
    # aktivitas 120 dtk kemudian: berkurang 120
    webapp.account_voucher_activity(v, now + 120)
    assert v["remaining_seconds"] == 3480
    # idle 1 jam: hanya 600 dtk yang terpotong, sisanya terjeda
    webapp.account_voucher_activity(v, now + 120 + 3600)
    assert v["remaining_seconds"] == 3480 - 600
    # habis
    v["remaining_seconds"] = 5
    webapp.account_voucher_activity(v, now + 120 + 3600 + 60)
    assert v["remaining_seconds"] == 0
    assert webapp.voucher_state(v, now) == "expired"


def test_migrate_legacy_voucher():
    now = 2_000_000.0
    v = {"id": "z", "code": "123456789012", "preset": "1_hari",
         "redeemed_at": now - 3600, "expires_at": now + 7200,
         "revoked": False}
    assert webapp.migrate_voucher(v, now)
    assert v["remaining_seconds"] == 7200
    assert v["last_activity_at"] is None
    assert webapp.voucher_state(v, now) == "paused"
    unused = {"id": "w", "code": "123456789012", "preset": "7_hari",
              "redeemed_at": None, "expires_at": None, "revoked": False}
    assert webapp.migrate_voucher(unused, now)
    assert unused["remaining_seconds"] == 7 * 86400
