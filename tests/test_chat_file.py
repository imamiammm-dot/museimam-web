"""Unit test file unduhan Chat AI: deteksi permintaan, ekstraksi blok
kode txt, simpan file + owner-check, dan endpoint chat (mock AI).

Jalankan: venv/bin/python tests/test_chat_file.py
Tidak memanggil AI sungguhan.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webapp  # noqa: E402


def test_wants_file():
    for msg in ["buatkan dalam format txt", "mana filenya",
                "tolong buatkan file-nya", "bisa diunduh tidak?",
                "download dong", "kirim lampirannya",
                "simpan sebagai storyboard.txt", "make it a .txt file"]:
        assert webapp._chat_wants_file(msg), msg
    for msg in ["halo, apa kabar?", "buatkan caption produk",
                "jelaskan fotosintesis"]:
        assert not webapp._chat_wants_file(msg), msg


def test_extract_block():
    reply = "Ini filenya:\n\n```txt\nBaris satu\nBaris dua\n```\nSelesai."
    assert webapp._extract_chat_file_content(reply) == \
        "Baris satu\nBaris dua"
    # Blok txt diutamakan walau blok lain lebih besar.
    reply2 = "```python\n" + "x" * 500 + "\n```\n```txt\nisi\n```"
    assert webapp._extract_chat_file_content(reply2) == "isi"
    # Tanpa bahasa boleh; bahasa lain tidak.
    assert webapp._extract_chat_file_content("```\nhalo\n```") == "halo"
    assert webapp._extract_chat_file_content(
        "```python\nprint(1)\n```") is None
    assert webapp._extract_chat_file_content("tidak ada blok") is None


def test_file_name():
    assert webapp._chat_file_name("simpan jadi promo-akhir.txt ya", "") == \
        "promo-akhir.txt"
    assert webapp._chat_file_name("buatkan storyboard format txt", "") == \
        "storyboard.txt"
    assert webapp._chat_file_name("buatkan format txt", "isi biasa") == \
        "hasil-chat.txt"


def _with_temp_dirs(fn):
    tmp = tempfile.mkdtemp()
    old = (webapp.CHAT_FILES_DIR, webapp.CHAT_FILES_INDEX,
           webapp.CHATS_FILE, webapp.api_call,
           webapp.ensure_account_available)
    webapp.CHAT_FILES_DIR = os.path.join(tmp, "chat_files")
    webapp.CHAT_FILES_INDEX = os.path.join(tmp, "chat_files", "index.json")
    webapp.CHATS_FILE = os.path.join(tmp, "web_chats.json")
    webapp.ensure_account_available = lambda: None
    try:
        fn()
    finally:
        (webapp.CHAT_FILES_DIR, webapp.CHAT_FILES_INDEX,
         webapp.CHATS_FILE, webapp.api_call,
         webapp.ensure_account_available) = old


def test_save_and_owner_check():
    def run():
        att = webapp._save_chat_file("voucher:1", "storyboard.txt",
                                     "isi storyboard")
        assert att["name"] == "storyboard.txt"
        file_id = att["url"].rsplit("/", 1)[-1]
        found = webapp._get_chat_file(file_id, {"u": "voucher:1"})
        assert found and found[1] == "storyboard.txt"
        assert open(found[0], encoding="utf-8").read() == \
            "isi storyboard\n"
        assert oct(os.stat(found[0]).st_mode)[-3:] == "600"
        # Bukan owner -> None; admin boleh; id ngawur -> None.
        assert webapp._get_chat_file(file_id, {"u": "voucher:2"}) is None
        assert webapp._get_chat_file(
            file_id, {"u": "imam", "admin": True}) is not None
        assert webapp._get_chat_file("../etc/passwd",
                                     {"u": "voucher:1"}) is None
        assert webapp._get_chat_file("0" * 32, {"u": "voucher:1"}) is None
    _with_temp_dirs(run)


def test_chat_endpoint_creates_attachment():
    def run():
        seen = {}

        def fake_api(method, path, timeout=None, json=None):
            seen["messages"] = json["messages"]
            return {"choices": [{"message": {"content":
                    "Siap, ini isinya:\n\n```txt\nSTORYBOARD\nScene 1\n```"
                    }}]}

        webapp.api_call = fake_api
        result = webapp.chat(webapp.ChatIn(
            message="buatkan dalam format txt"), {"u": "voucher:9"})
        # System prompt terkirim tapi tidak masuk history.
        assert seen["messages"][0]["role"] == "system"
        assert "JANGAN" in seen["messages"][0]["content"]
        att = result["attachment"]
        assert att["name"] == "storyboard.txt"  # dari isi blok
        file_id = att["url"].rsplit("/", 1)[-1]
        path, _ = webapp._get_chat_file(file_id, {"u": "voucher:9"})
        assert open(path, encoding="utf-8").read() == \
            "STORYBOARD\nScene 1\n"
        history = webapp._load_chats()["voucher:9"]
        assert [m["role"] for m in history] == ["user", "assistant"]
        assert history[1]["attachment"] == att

        # Chat biasa tanpa minta file & tanpa blok txt: tanpa attachment.
        webapp.api_call = lambda *a, **k: {"choices": [{"message":
                                           {"content": "Halo juga!"}}]}
        result2 = webapp.chat(webapp.ChatIn(message="halo"),
                              {"u": "voucher:9"})
        assert "attachment" not in result2
    _with_temp_dirs(run)


if __name__ == "__main__":
    test_wants_file()
    test_extract_block()
    test_file_name()
    test_save_and_owner_check()
    test_chat_endpoint_creates_attachment()
    print("5/5 lolos")
