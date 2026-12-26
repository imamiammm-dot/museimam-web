"""Popup laporan restart: deteksi boot, sapu pekerjaan, notifikasi owner."""
import json
import os

import narration_studio
import storyboard
import webapp


def _setup(tmp_path, monkeypatch, tasks=None):
    monkeypatch.setattr(webapp, "HISTORY_FILE", str(tmp_path / "hist.json"))
    monkeypatch.setattr(webapp, "NOTIFICATIONS_FILE",
                        str(tmp_path / "notif.json"))
    monkeypatch.setattr(webapp, "BOOT_MARKER_FILE",
                        str(tmp_path / "boot.json"))
    monkeypatch.setattr(webapp, "_PROCESS_STARTED_AT", 2000)
    monkeypatch.setattr(webapp, "_task_snapshot", lambda: tasks or {})
    sb_dir = tmp_path / "storyboards"
    monkeypatch.setattr(storyboard, "SB_DIR", str(sb_dir))
    monkeypatch.setattr(storyboard, "SB_ASSETS_DIR", str(sb_dir / "assets"))
    monkeypatch.setattr(storyboard, "SB_MERGED_DIR", str(sb_dir / "merged"))
    nar_dir = tmp_path / "narration"
    monkeypatch.setattr(narration_studio, "NAR_DIR", str(nar_dir))
    monkeypatch.setattr(narration_studio, "NAR_AUDIO_DIR",
                        str(nar_dir / "audio"))
    monkeypatch.setattr(narration_studio, "NAR_ASSETS_DIR",
                        str(nar_dir / "assets"))
    monkeypatch.setattr(narration_studio, "NAR_SEG_DIR",
                        str(nar_dir / "segments"))
    monkeypatch.setattr(narration_studio, "NAR_MERGED_DIR",
                        str(nar_dir / "merged"))
    # Penanda boot lama -> boot baru = VM restart.
    webapp._save_json(webapp.BOOT_MARKER_FILE,
                      {"boot_id": "boot-lama", "started_at": 1000})


def _history_entry(task_id, status="pending", created=1000, **kw):
    base = {"id": "h_" + task_id, "owner": "voucher:aaa", "kind": "video",
            "prompt": "kucing terbang", "task_id": task_id,
            "status": status, "files": [], "urls": [],
            "created_at": created, "completed_at": None}
    base.update(kw)
    return base


def test_vm_restart_sweeps_history_storyboard_narration(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    webapp.save_history([
        _history_entry("task_putus"),
        _history_entry("task_selesai", status="completed"),
        _history_entry("task_boot_ini", created=3000),
    ])
    storyboard.save_storyboard({
        "id": "sb_tes", "title": "Kulkas Mogok", "owner": "voucher:aaa",
        "episodes": [
            {"num": 1, "title": "Kulkas Mati", "status": "rendering",
             "task_id": "task_ep1", "media_filename": ""},
            {"num": 2, "title": "Antre", "status": "pending"},
            {"num": 3, "title": "Beres", "status": "done"},
        ]})
    narration_studio.save_project({
        "id": "nar_tes", "title": "Dongeng", "owner": "voucher:bbb",
        "segments": [{"num": 1, "status": "rendering", "mixed_video": ""},
                     {"num": 2, "status": "done"}]})

    result = webapp.run_restart_sweep(boot_id="boot-baru")
    assert result == {"vm_restart": True, "history_failed": 1,
                      "storyboard_episodes": 1, "narration_segments": 1}

    hist = {i["task_id"]: i for i in webapp.load_history()}
    assert hist["task_putus"]["status"] == "failed"
    assert "server restart" in hist["task_putus"]["error"]
    assert hist["task_selesai"]["status"] == "completed"
    assert hist["task_boot_ini"]["status"] == "pending"  # boot ini aman

    sb = storyboard.get_storyboard("sb_tes")
    eps = {e["num"]: e for e in sb["episodes"]}
    assert eps[1]["status"] == "pending"  # bisa render ulang
    assert "server restart" in eps[1]["last_error"]
    assert eps[2]["status"] == "pending" and not eps[2].get("last_error")
    assert eps[3]["status"] == "done"

    proj = narration_studio.get_project("nar_tes")
    assert proj["segments"][0]["status"] == "pending"
    assert "server restart" in proj["segments"][0]["last_error"]

    # Notifikasi hanya untuk pemilik masing-masing.
    mine = webapp.notifications_list({"u": "voucher:aaa"})
    assert mine["unread"] == 2
    assert {n["kind"] for n in mine["notifications"]} == {
        "restart_video", "restart_storyboard"}
    other = webapp.notifications_list({"u": "voucher:bbb"})
    assert other["unread"] == 1
    assert other["notifications"][0]["kind"] == "restart_narration"
    assert webapp.notifications_list({"u": "voucher:ccc"})["unread"] == 0
    # Admin hanya melihat notifikasinya sendiri.
    assert webapp.notifications_list(
        {"u": "imam", "admin": True})["unread"] == 0

    # Sapu ulang idempotent: tidak ada notifikasi/status baru.
    again = webapp.run_restart_sweep(boot_id="boot-baru")
    assert again["history_failed"] == 0
    assert webapp.notifications_list({"u": "voucher:aaa"})["unread"] == 2

    # Tandai dibaca -> popup tidak muncul lagi.
    ids = [n["id"] for n in mine["notifications"]]
    out = webapp.notifications_read(
        webapp.NotificationReadIn(ids=ids), {"u": "voucher:aaa"})
    assert out["marked"] == 2
    assert webapp.notifications_list({"u": "voucher:aaa"})["unread"] == 0
    # User lain tidak bisa menandai notifikasi orang lain.
    bbb_id = other["notifications"][0]["id"]
    out = webapp.notifications_read(
        webapp.NotificationReadIn(ids=[bbb_id]), {"u": "voucher:aaa"})
    assert out["marked"] == 0
    assert webapp.notifications_list({"u": "voucher:bbb"})["unread"] == 1


def test_completed_task_not_marked_failed(tmp_path, monkeypatch):
    tasks = {"task_beres": {"id": "task_beres", "status": "completed",
                            "result": {"url": "/media/vid_beres.mp4"}}}
    _setup(tmp_path, monkeypatch, tasks=tasks)
    webapp.save_history([_history_entry("task_beres")])
    result = webapp.run_restart_sweep(boot_id="boot-baru")
    assert result["history_failed"] == 0
    entry = webapp.load_history()[0]
    assert entry["status"] == "completed"
    assert entry["files"] == ["vid_beres.mp4"]
    assert webapp.load_notifications() == []


def test_service_restart_only_fails_restart_error_tasks(tmp_path, monkeypatch):
    tasks = {
        "task_restart": {"id": "task_restart", "status": "failed",
                         "error": "Gagal karena server restart di tengah "
                                  "proses. Silakan coba/render ulang."},
        "task_jalan": {"id": "task_jalan", "status": "processing"},
    }
    _setup(tmp_path, monkeypatch, tasks=tasks)
    # Boot sama dengan penanda = restart service saja, bukan VM.
    webapp.save_history([_history_entry("task_restart"),
                         _history_entry("task_jalan")])
    result = webapp.run_restart_sweep(boot_id="boot-lama")
    assert result["vm_restart"] is False
    assert result["history_failed"] == 1
    hist = {i["task_id"]: i for i in webapp.load_history()}
    assert hist["task_restart"]["status"] == "failed"
    assert hist["task_jalan"]["status"] == "pending"  # masih jalan
    assert webapp.notifications_list({"u": "voucher:aaa"})["unread"] == 1


def test_friendly_error_restart_message():
    msg = webapp.friendly_error("服务重启中断了任务，请重新提交")
    assert "server restart" in msg
    assert "render ulang" in msg
    # File notifikasi/penanda boot tidak boleh ikut git.
    root = os.path.join(os.path.dirname(__file__), "..")
    ignore = open(os.path.join(root, ".gitignore")).read()
    assert "data/web_notifications.json" in ignore
    assert "data/web_boot_marker.json" in ignore
    assert json.dumps({"ok": True})
