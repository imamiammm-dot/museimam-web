"""Hapus semua akun: endpoint delete-all dengan store dummy (bukan pool asli)."""
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app as app_mod  # noqa: E402
from store import Store  # noqa: E402


def _acc(aid):
    return {"id": aid, "label": aid, "cookies": {"hatch_sess": "x"},
            "enabled": True, "ok": True, "created_at": int(time.time())}


def test_delete_all_removes_every_account():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = types.SimpleNamespace(
            accounts_file=os.path.join(tmp, "accounts.json"),
            tasks_file=os.path.join(tmp, "tasks.json"),
        )
        dummy = Store(cfg)
        dummy.accounts = [_acc("a1"), _acc("a2"), _acc("a3")]
        real = app_mod.store
        app_mod.store = dummy
        try:
            result = app_mod.delete_all_accounts(request=None, _=None)
        finally:
            app_mod.store = real
        assert result["total"] == 3, result
        assert result["deleted_count"] == 3, result
        assert result["failed_count"] == 0, result
        assert sorted(result["deleted"]) == ["a1", "a2", "a3"], result
        assert dummy.accounts == [], dummy.accounts


def test_delete_all_empty_pool():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = types.SimpleNamespace(
            accounts_file=os.path.join(tmp, "accounts.json"),
            tasks_file=os.path.join(tmp, "tasks.json"),
        )
        dummy = Store(cfg)
        dummy.accounts = []
        real = app_mod.store
        app_mod.store = dummy
        try:
            result = app_mod.delete_all_accounts(request=None, _=None)
        finally:
            app_mod.store = real
        assert result == {"deleted_count": 0, "deleted": [],
                          "failed_count": 0, "failed": [], "total": 0}, result
