"""Tes billing pemakaian per voucher (webapp.py)."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webapp
from fastapi import HTTPException


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "USAGE_FILE", str(tmp_path / "usage.json"))
    monkeypatch.setattr(webapp, "HISTORY_FILE", str(tmp_path / "history.json"))
    monkeypatch.setattr(webapp, "VOUCHERS_FILE", str(tmp_path / "vouchers.json"))


def test_record_and_summary(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    assert webapp.record_usage("voucher:aaa", "chat", "halo")
    assert webapp.record_usage("voucher:aaa", "video", "kucing",
                               key="hist:t1")
    # kunci sama = idempotent, tidak dobel
    assert not webapp.record_usage("voucher:aaa", "video", "kucing",
                                   key="hist:t1")
    assert webapp.record_usage("voucher:bbb", "image", "gunung")
    assert not webapp.record_usage("voucher:aaa", "tidak-ada", "x")
    s = webapp.usage_summary("voucher:aaa")
    assert s["chat"] == 1 and s["video"] == 1 and s["total"] == 2
    assert s["last_used_at"]
    assert webapp.usage_summary("voucher:bbb")["image"] == 1
    # file tersimpan chmod 600
    assert oct(os.stat(webapp.USAGE_FILE).st_mode)[-3:] == "600"


def test_backfill_idempotent(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    hist = [{"owner": "voucher:aaa", "kind": "image", "prompt": "a",
             "task_id": "t1", "status": "completed", "created_at": 1000},
            {"owner": "imam", "kind": "video", "prompt": "b",
             "task_id": "t2", "status": "completed", "created_at": 2000}]
    with open(webapp.HISTORY_FILE, "w") as f:
        json.dump(hist, f)
    # proyek storyboard/narasi asli jangan ikut: kosongkan lewat monkeypatch
    import storyboard
    import narration_studio
    monkeypatch.setattr(storyboard, "list_storyboards", lambda *a, **k: [
        {"id": "sb1", "owner": "voucher:aaa", "title": "Cerita",
         "created_at": 3000, "updated_at": 3000,
         "episodes": [{"num": 1, "status": "done", "task_id": "rt1"},
                      {"num": 2, "status": "pending", "task_id": ""}]}])
    monkeypatch.setattr(narration_studio, "list_projects", lambda *a, **k: [
        {"id": "nar1", "owner": "voucher:bbb", "title": "Narasi",
         "created_at": 4000, "updated_at": 4000,
         "segments": [{"num": 1, "status": "done", "task_id": "nt1"}]}])
    added = webapp.ensure_usage_backfill()
    assert added == 4
    assert webapp.ensure_usage_backfill() == 0  # restart tidak dobel
    s = webapp.usage_summary("voucher:aaa")
    assert s["image"] == 1 and s["storyboard_render"] == 1
    assert webapp.usage_summary("voucher:bbb")["narration_render"] == 1
    events = webapp.load_usage()
    assert all(e["source"] == "backfill" for e in events)


def test_admin_usage_access(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    import storyboard
    import narration_studio
    monkeypatch.setattr(storyboard, "list_storyboards", lambda *a, **k: [])
    monkeypatch.setattr(narration_studio, "list_projects", lambda *a, **k: [])
    vouchers = [{"id": "aaa", "code": "123456789012", "preset": "1_hari",
                 "note": "pembeli", "created_at": 1000, "redeemed_at": 1000,
                 "expires_at": None, "revoked": False,
                 "remaining_seconds": 3600, "last_activity_at": None,
                 "session_id": None}]
    with open(webapp.VOUCHERS_FILE, "w") as f:
        json.dump(vouchers, f)
    webapp.record_usage("voucher:aaa", "chat", "halo")
    out = webapp.admin_usage({"u": "imam", "admin": True})
    assert out["totals"]["total"] == 1
    row = out["vouchers"][0]
    assert row["note"] == "pembeli" and row["usage"]["chat"] == 1
    # require_admin menolak sesi voucher
    class Req:
        cookies = {}
        headers = {}
    monkeypatch.setattr(webapp, "current_session",
                        lambda req: {"u": "voucher:aaa", "voucher": "aaa"})
    try:
        webapp.require_admin(Req())
        raise AssertionError("voucher tidak boleh lolos require_admin")
    except HTTPException as exc:
        assert exc.status_code == 403
