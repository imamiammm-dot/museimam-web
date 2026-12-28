"""Unit test inbox Buat Email Baru: validasi domain + normalisasi pesan.

Jalankan: venv/bin/python tests/test_email_inbox.py
Tidak membuat email sungguhan dan tidak mengirim email apa pun.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import HTTPException  # noqa: E402

import webapp  # noqa: E402


def test_validate_ok():
    assert webapp._validate_inbox_address("akunbaru@xzm.web.id") == \
        "akunbaru@xzm.web.id"
    assert webapp._validate_inbox_address("  a.b-c@mail.xzm.web.id ") == \
        "a.b-c@mail.xzm.web.id"
    assert webapp._validate_inbox_address("Nama@XZM.WEB.ID") == \
        "Nama@xzm.web.id"


def test_validate_reject():
    for bad in ["", "bukan-email", "a@gmail.com", "a@xzm.web.id.evil.com",
                "a@evilxzm.web.id", "@xzm.web.id", "a@xzm.web.id@x.com"]:
        try:
            webapp._validate_inbox_address(bad)
        except HTTPException as exc:
            assert exc.status_code == 400, bad
        else:
            raise AssertionError(f"seharusnya ditolak: {bad!r}")


def test_normalize_variants():
    m = webapp._normalize_inbox_message({
        "id": 7, "from": "noreply@muse.ai", "subject": "Kode 123456",
        "body": "Kode kamu 123456", "received_at": "2026-12-28T10:00:00Z"})
    assert m == {"id": "7", "from": "noreply@muse.ai",
                 "subject": "Kode 123456", "body": "Kode kamu 123456",
                 "received_at": "2026-12-28T10:00:00Z"}

    m = webapp._normalize_inbox_message({
        "messageId": "x1", "sender": {"name": "Muse", "address": "a@b.c"},
        "title": "Halo", "html": "<p>Kode: <b>654321</b></p><br>Baris 2",
        "timestamp": 1767000000})
    assert m["id"] == "x1"
    assert m["from"] == "Muse <a@b.c>"
    assert m["subject"] == "Halo"
    assert "654321" in m["body"] and "<" not in m["body"]
    assert m["received_at"] == 1767000000

    m = webapp._normalize_inbox_message({"from_address": "x@y.z",
                                        "text": "isi", "date": "2026-01-01"})
    assert m["from"] == "x@y.z" and m["body"] == "isi"
    assert m["received_at"] == "2026-01-01"

    m = webapp._normalize_inbox_message({"body": "x" * 30000})
    assert len(m["body"]) == 20000


def test_sort_newest_first():
    msgs = [webapp._normalize_inbox_message(x) for x in [
        {"subject": "lama", "received_at": "2026-12-28T09:00:00Z"},
        {"subject": "baru", "receivedAt": "2026-12-28T11:00:00Z"},
        {"subject": "tengah", "timestamp": 1766996400},  # 2026-12-28 10:00 UTC-ish
        {"subject": "tanpa waktu"},
    ]]
    msgs.sort(key=webapp._inbox_sort_key, reverse=True)
    assert msgs[0]["subject"] == "baru"
    assert msgs[-1]["subject"] == "tanpa waktu"


if __name__ == "__main__":
    test_validate_ok()
    test_validate_reject()
    test_normalize_variants()
    test_sort_newest_first()
    print("OK test_email_inbox: 4/4")
