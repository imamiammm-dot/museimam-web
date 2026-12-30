"""Deteksi video slide/diam: klasifikasi gerak + QC file sintetis."""
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from video_qc import classify_motion, motion_qc  # noqa: E402


def test_classify_static_and_slideshow_are_slide():
    assert classify_motion([0.0] * 100)["slide"] is True
    # slideshow: diam lama, sesekali potongan adegan besar
    diffs = [0.01] * 90 + [40.0] * 3 + [0.02] * 7
    assert classify_motion(diffs)["slide"] is True


def test_classify_slow_normal_video_is_not_slide():
    # episode normal paling lambat terukur: median MAD ~0.55
    diffs = [0.3, 0.55, 0.8, 1.4, 0.05, 0.6, 2.0, 0.45] * 15
    out = classify_motion(diffs)
    assert out["slide"] is False, out
    assert classify_motion([])["slide"] is False


def test_classify_slow_slide_is_slide_but_kulkas_ep10_is_not():
    # Dinasti Tang ep4/5: slide bergerak pelan — median 0.401/0.499,
    # low 0.627/0.503, tapi fraksi MAD<1.0 0.931/0.890.
    tang_like = [0.4] * 55 + [0.8] * 35 + [2.0] * 10
    out = classify_motion(tang_like)
    assert out["slide"] is True, out
    assert out["below1_frac"] >= 0.85, out
    # Kulkas Mogok ep10 (sah, paling lambat): median 0.457, low 0.545,
    # tapi fraksi MAD<1.0 hanya 0.681 — tidak boleh tertangkap.
    kulkas10_like = [0.4] * 55 + [0.8] * 13 + [1.2] * 32
    out = classify_motion(kulkas10_like)
    assert out["slide"] is False, out
    assert out["below1_frac"] < 0.85, out


def _ffmpeg(args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args],
                   check=True, capture_output=True, timeout=120)


def test_motion_qc_synthetic_files():
    if not shutil.which("ffmpeg"):
        return
    with tempfile.TemporaryDirectory() as tmp:
        still = os.path.join(tmp, "still.mp4")
        _ffmpeg(["-f", "lavfi", "-i", "color=c=red:s=320x180:r=24:d=4",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", still])
        assert motion_qc(still)["slide"] is True

        moving = os.path.join(tmp, "moving.mp4")
        _ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=4",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", moving])
        out = motion_qc(moving)
        assert out["slide"] is False, out
        assert out["median_mad"] > 0.5, out
