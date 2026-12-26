"""GET /api/jobs/active: proses aktif milik sesi untuk pemulihan refresh."""
import time

import narration_studio
import storyboard
import webapp


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "HISTORY_FILE", str(tmp_path / "hist.json"))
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
    # Task pending dianggap masih processing oleh muse2api.
    monkeypatch.setattr(webapp, "api_call",
                        lambda *a, **k: {"status": "processing"})
    monkeypatch.setattr(webapp, "_JOBS", {})


def _job(jid, owner, status="running", updated=None, kind="storyboard_render"):
    now = int(time.time())
    return {"id": jid, "kind": kind, "title": "Render " + jid,
            "status": status, "message": "Merender…", "progress": 40,
            "result": None, "error": None, "created_at": now - 60,
            "updated_at": updated if updated is not None else now,
            "owner": owner,
            "context": {"page": "storyboard", "project_id": "sb_tes"}}


def test_active_only_own_running_and_recent(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    now = int(time.time())
    webapp._JOBS.update({
        "job_mine": _job("job_mine", "voucher:aaa"),
        "job_other": _job("job_other", "voucher:bbb"),
        "job_recent": _job("job_recent", "voucher:aaa",
                           status="completed", updated=now - 60),
        "job_old": _job("job_old", "voucher:aaa",
                        status="completed", updated=now - 3600),
    })
    webapp.save_history([
        {"id": "h1", "owner": "voucher:aaa", "kind": "video",
         "prompt": "kereta lewat", "task_id": "task_mine",
         "status": "pending", "files": [], "urls": [],
         "created_at": now - 30, "completed_at": None},
        {"id": "h2", "owner": "voucher:bbb", "kind": "video",
         "prompt": "punya orang", "task_id": "task_other",
         "status": "pending", "files": [], "urls": [],
         "created_at": now - 30, "completed_at": None},
        {"id": "h3", "owner": "voucher:aaa", "kind": "image",
         "prompt": "sudah lama selesai", "task_id": "task_old",
         "status": "completed", "files": [], "urls": ["/media/x.jpg"],
         "created_at": now - 7200, "completed_at": now - 7000},
    ])
    storyboard.save_storyboard({
        "id": "sb_tes", "title": "Kulkas Mogok", "owner": "voucher:aaa",
        "episodes": [{"num": 1, "status": "rendering"},
                     {"num": 2, "status": "done"}]})
    storyboard.save_storyboard({
        "id": "sb_orang", "title": "Punya Orang", "owner": "voucher:bbb",
        "episodes": [{"num": 1, "status": "rendering"}]})

    out = webapp.jobs_active(sess={"u": "voucher:aaa", "admin": False})
    assert [j["id"] for j in out["jobs"]] == ["job_recent", "job_mine"] or \
        {j["id"] for j in out["jobs"]} == {"job_mine", "job_recent"}
    assert [t["task_id"] for t in out["tasks"]] == ["task_mine"]
    assert out["tasks"][0]["context"]["page"] == "video"
    assert [p["id"] for p in out["projects"]] == ["sb_tes"]
    assert out["projects"][0]["done"] == 1
    assert out["projects"][0]["total"] == 2

    # Admin pun hanya melihat pekerjaannya sendiri di daftar ini.
    out_admin = webapp.jobs_active(sess={"u": "imam", "admin": True})
    assert out_admin["jobs"] == []
    assert out_admin["tasks"] == []
    assert out_admin["projects"] == []


def test_start_job_context_and_result_project(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    done = webapp.start_job(
        "storyboard_txt", "Analisa TXT",
        lambda job: {"storyboard": {"id": "sb_baru", "title": "Baru"}},
        owner="voucher:aaa", context={"page": "video"})
    for _ in range(50):
        job = webapp._JOBS[done["id"]]
        if job["status"] != "running":
            break
        time.sleep(0.05)
    assert job["status"] == "completed"
    assert job["context"]["page"] == "video"
    assert job["context"]["project_id"] == "sb_baru"
    out = webapp.jobs_active(sess={"u": "voucher:aaa", "admin": False})
    assert out["jobs"][0]["context"]["project_id"] == "sb_baru"
