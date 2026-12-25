"""Kepemilikan storyboard/narasi per pemilik web (voucher/admin)."""
import webapp


def test_owns_voucher_only_own():
    a = {"u": "voucher:aaa", "admin": False}
    b = {"u": "voucher:bbb", "admin": False}
    proj = {"id": "x", "owner": "voucher:aaa"}
    assert webapp._owns(a, proj)
    assert not webapp._owns(b, proj)


def test_owns_unowned_is_admin_only():
    voucher = {"u": "voucher:aaa", "admin": False}
    admin = {"u": "imam", "admin": True}
    legacy = {"id": "x"}  # proyek lama tanpa owner
    assert not webapp._owns(voucher, legacy)
    assert webapp._owns(admin, legacy)
    assert webapp._owns(admin, {"id": "y", "owner": "voucher:aaa"})
    assert not webapp._owns(voucher, None)


def test_job_owner_isolation():
    job = {"owner": "voucher:aaa"}
    assert webapp._owns({"u": "voucher:aaa"}, job)
    assert not webapp._owns({"u": "voucher:bbb"}, job)
    assert webapp._owns({"u": "imam", "admin": True}, job)
