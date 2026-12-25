"""Tes logika fitur porting bot Telegram di webapp.py.

Menjalankan manual: venv/bin/python -m pytest tests/test_webapp_features.py
atau tanpa pytest: venv/bin/python tests/test_webapp_features.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webapp


def test_mask_proxy_hides_password():
    masked = webapp.mask_proxy_cfg(
        {"server": "socks5://127.0.0.1:1080", "username": "u",
         "password": "rahasia"})
    assert masked == {"server": "socks5://127.0.0.1:1080",
                      "username": "u", "has_password": True}
    assert "rahasia" not in str(masked)
    assert webapp.mask_proxy_cfg(None) is None
    assert webapp.mask_proxy_cfg({}) is None


def test_proxy_env_value_quotes_credentials():
    value = webapp._proxy_env_value(
        {"server": "http://127.0.0.1:8080", "username": "u@x",
         "password": "p:ss"})
    assert value == "http://u%40x:p%3Ass@127.0.0.1:8080"
    assert webapp._proxy_env_value(
        {"server": "socks5://127.0.0.1:1080"}) == "socks5://127.0.0.1:1080"


def test_public_storyboard_strips_paths():
    sb = {
        "id": "sb_test123", "title": "Serial", "style": "s",
        "characters": "c", "aspect_ratio": "9:16", "duration": 10,
        "transition": "new", "ref_images": ["/rahasia/ref.jpg"],
        "episodes": [
            {"num": 1, "title": "Ep 1", "prompt": "p", "summary": "s",
             "status": "done", "media_filename": "ep1.mp4",
             "task_id": "t1"},
            {"num": 2, "title": "Ep 2", "prompt": "p2", "summary": "s2",
             "status": "pending", "media_filename": ""},
        ],
    }
    out = webapp._public_storyboard(sb)
    assert out["ref_count"] == 1
    assert "/rahasia" not in str(out)
    assert out["episodes"][0]["url"] == "/media/ep1.mp4"
    assert out["episodes"][1]["url"] is None
    assert out["done_count"] == 1
    assert "task_id" not in str(out)


def test_public_narration_strips_paths():
    proj = {
        "id": "nar_test123", "title": "Narasi", "aspect_ratio": "9:16",
        "audio_path": "/rahasia/audio.mp3", "audio_duration": 60,
        "ref_images": [],
        "segments": [
            {"num": 1, "kind": "narration", "title": "Narasi",
             "duration": 20, "transcript": "halo", "prompt": "visual",
             "status": "pending", "mixed_video": "/rahasia/seg.mp4"},
        ],
    }
    out = webapp._public_narration(proj)
    assert "/rahasia" not in str(out)
    assert out["segments"][0]["url"] is None  # file tidak ada -> bukan URL
    assert out["done_count"] == 0


def test_safe_id_rejects_traversal():
    assert webapp._safe_id("sb_abc-123") == "sb_abc-123"
    for bad in ("../etc/passwd", "a/b", "a\\b", "", "a b"):
        try:
            webapp._safe_id(bad)
        except Exception as exc:
            assert getattr(exc, "status_code", None) == 400
        else:
            raise AssertionError(f"id berbahaya lolos: {bad!r}")


def test_job_lifecycle_and_cancel():
    done = webapp.start_job("uji", "Uji selesai",
                            lambda job: {"nilai": 42})
    for _ in range(50):
        job = webapp._JOBS[done["id"]]
        if job["status"] != "running":
            break
        time.sleep(0.05)
    assert job["status"] == "completed"
    assert job["result"] == {"nilai": 42}
    assert "cancel_event" not in webapp._public_job(job)

    def tunggu(job):
        for _ in range(200):
            webapp._check_cancel(job)
            time.sleep(0.02)
        return {}

    slow = webapp.start_job("uji", "Uji batal", tunggu)
    webapp._JOBS[slow["id"]]["cancel_event"].set()
    for _ in range(50):
        job = webapp._JOBS[slow["id"]]
        if job["status"] != "running":
            break
        time.sleep(0.05)
    assert job["status"] == "cancelled"

    def gagal(job):
        raise RuntimeError("sesuatu rusak")

    bad = webapp.start_job("uji", "Uji gagal", gagal)
    for _ in range(50):
        job = webapp._JOBS[bad["id"]]
        if job["status"] != "running":
            break
        time.sleep(0.05)
    assert job["status"] == "failed"
    assert "sesuatu rusak" in job["error"]


def test_email_regex_extracts_multiple():
    found = webapp.EMAIL_RE.findall(
        "akun1@xzm.web.id, akun2@xzm.web.id\nbukan email")
    assert found == ["akun1@xzm.web.id", "akun2@xzm.web.id"]


def test_public_audit_shape():
    out = webapp._public_audit({
        "fail_count": 1, "warn_count": 0, "ok_count": 2,
        "trim_bounds": [(0, 1)],
        "results": [{"num": 1, "label": "Ep 1", "severity": "fail",
                     "issues": ["freeze"], "path": "/rahasia/x.mp4"}],
    })
    assert out["fail_count"] == 1
    assert "/rahasia" not in str(out)
    assert "trim_bounds" not in out


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"OK {name}")
    print("semua tes fitur web lulus")
