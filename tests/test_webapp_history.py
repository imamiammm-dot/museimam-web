"""Riwayat hasil Buat Gambar/Video: pencatatan idempotent per task."""
import webapp


def _use_tmp_history(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "HISTORY_FILE", str(tmp_path / "web_history.json"))


def test_history_record_and_complete_idempotent(tmp_path, monkeypatch):
    _use_tmp_history(tmp_path, monkeypatch)
    webapp.history_record_start("voucher:aaa", "video", "kucing terbang", "task1")
    webapp.history_record_start("voucher:aaa", "video", "kucing terbang", "task1")
    webapp.history_update("voucher:aaa", "video", "task1", "completed",
                          ["/media/vid1.mp4"])
    webapp.history_update("voucher:aaa", "video", "task1", "completed",
                          ["/media/vid1.mp4"])
    items = webapp.load_history()
    assert len(items) == 1
    assert items[0]["status"] == "completed"
    assert items[0]["files"] == ["vid1.mp4"]
    assert items[0]["prompt"] == "kucing terbang"
    assert items[0]["completed_at"]


def test_history_update_other_owner_ignored(tmp_path, monkeypatch):
    _use_tmp_history(tmp_path, monkeypatch)
    webapp.history_record_start("voucher:aaa", "image", "gunung", "task2")
    webapp.history_update("voucher:bbb", "image", "task2", "completed",
                          ["/media/img2.png"])
    items = webapp.load_history()
    assert items[0]["status"] == "pending"
    assert items[0]["urls"] == []
    assert webapp._history_task_owner("task2") == "voucher:aaa"


def test_history_completed_without_start_recorded(tmp_path, monkeypatch):
    _use_tmp_history(tmp_path, monkeypatch)
    webapp.history_update("voucher:aaa", "image", "task3", "completed",
                          ["/media/img3.png"])
    items = webapp.load_history()
    assert len(items) == 1
    assert items[0]["files"] == ["img3.png"]
