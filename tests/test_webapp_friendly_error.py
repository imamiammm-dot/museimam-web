"""Pesan error generate ke user harus Bahasa Indonesia; cap attempt video."""
import re

import webapp

CJK = re.compile(r"[\u4e00-\u9fff]")


def test_timeout_mandarin_jadi_indonesia():
    msg = webapp.friendly_error("等待生成超时，未出现新的生成结果")
    assert not CJK.search(msg)
    assert "tidak mengeluarkan hasil tepat waktu" in msg
    assert "10 detik" in msg


def test_error_dikenal_lainnya():
    cases = {
        "没有可用账号，请先在管理页面导入 cookie": "Belum ada akun",
        "账号视频/媒体额度已耗尽: xxx": "Kuota akun",
        "等待空闲账号超时，当前所有账号均处于繁忙中": "antrean penuh",
        "视频服务过载（503）": "sibuk/overload",
        "模型未生成媒体，仅返回文本: 抱歉": "ditolak muse.ai",
        "附加参考素材失败，已停止生成": "Gambar referensi gagal",
        "会话已被 muse.ai 登出": "Sesi akun Muse",
        "账号代理认证失败 (HTTP 407)": "VPN/proxy",
        "任务已取消": "dibatalkan",
        "task 不存在": "tidak ditemukan",
    }
    for raw, expect in cases.items():
        msg = webapp.friendly_error(raw)
        assert expect in msg, (raw, msg)
        assert not CJK.search(msg), (raw, msg)


def test_error_tak_dikenal_jadi_umum():
    msg = webapp.friendly_error("某种完全没见过的内部错误 xyz")
    assert not CJK.search(msg)
    assert "Generate gagal" in msg


def test_pesan_indonesia_tetap():
    assert webapp.friendly_error("Prompt kosong") == "Prompt kosong"
    assert webapp.friendly_error("") == ""


def test_attempt_timeout_cap():
    import app
    # Video attempt pertama dibatasi 600 dari total 1200 agar retry
    # akun lain masih kebagian waktu.
    assert app._attempt_timeout("video", 0, 1200) == 600
    assert app._attempt_timeout("video", 1, 600) == 600
    assert app._attempt_timeout("video", 0, 800) == 800
    assert app._attempt_timeout("image", 0, 1200) == 1200
