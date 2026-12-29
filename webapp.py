#!/usr/bin/env python3
"""Halaman web pengganti bot Telegram muse2api.

Antarmuka user (chat, buat gambar/video, email, status, billing) yang
sebelumnya hanya ada di telegram_bot.py, kini sebagai web app terpisah.
Server ini memanggil muse2api lokal (127.0.0.1:18610) dari sisi server
dengan API key dari .env; key tidak pernah dikirim ke browser.

Auth menggantikan billing per ID Telegram: user daftar username+password,
status awal "pending", admin (WEB_ADMIN_USERNAME + password yang hash-nya
disimpan di WEB_ADMIN_PASSWORD_SALT/WEB_ADMIN_PASSWORD_HASH pada .env,
bukan API key) menyetujui dengan preset durasi. User pending/kedaluwarsa
tidak bisa memakai fitur generasi.

Jalankan: venv/bin/python -m uvicorn webapp:app --host 127.0.0.1 --port 18611
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import pathlib
import re
import secrets
import threading
import time

import requests
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               StreamingResponse)
from pydantic import BaseModel

from config import CFG

log = logging.getLogger("museimam-web")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
USERS_FILE = os.path.join(DATA_DIR, "web_users.json")
CHATS_FILE = os.path.join(DATA_DIR, "web_chats.json")
VOUCHERS_FILE = os.path.join(DATA_DIR, "web_vouchers.json")
HISTORY_FILE = os.path.join(DATA_DIR, "web_history.json")
USAGE_FILE = os.path.join(DATA_DIR, "web_usage.json")
NOTIFICATIONS_FILE = os.path.join(DATA_DIR, "web_notifications.json")
BOOT_MARKER_FILE = os.path.join(DATA_DIR, "web_boot_marker.json")
CHAT_FILES_DIR = os.path.join(DATA_DIR, "chat_files")
CHAT_FILES_INDEX = os.path.join(CHAT_FILES_DIR, "index.json")
MAX_CHAT_FILE_BYTES = 1024 * 1024
SECRET_FILE = os.path.join(DATA_DIR, ".webapp_secret")
API_BASE = os.environ.get("MUSE2API_LOCAL_URL", f"http://127.0.0.1:{CFG.port}").rstrip("/")
SESSION_COOKIE = "museimam_session"
SESSION_TTL = 7 * 24 * 3600
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_REFERENCE_FILES = 5  # gambar referensi per generate (engine sanggup 10)
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
DURATION_PRESETS = {
    "1_jam": 3600,
    "1_hari": 24 * 3600,
    "7_hari": 7 * 24 * 3600,
    "30_hari": 30 * 24 * 3600,
    "permanen": None,
}
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.\-]{3,32}$")
WEB_REQUIRE_LOGIN = os.environ.get("WEB_REQUIRE_LOGIN", "1") == "1"
WEB_ADMIN_USERNAME = os.environ.get("WEB_ADMIN_USERNAME", "imam").strip().lower()
WEB_ADMIN_PASSWORD_SALT = os.environ.get("WEB_ADMIN_PASSWORD_SALT", "")
WEB_ADMIN_PASSWORD_HASH = os.environ.get("WEB_ADMIN_PASSWORD_HASH", "")
WEB_ADMIN_CODE_HASH = os.environ.get("WEB_ADMIN_CODE_HASH", "").strip().lower()

# Kalau model whisper sudah ada di cache lokal, jangan cek jaringan lagi
# (egress service bisa terhalang; transkrip tetap jalan offline).
_hf_cache = os.path.join(os.path.expanduser("~"), ".cache", "huggingface", "hub")
if os.path.isdir(_hf_cache) and any(
        "faster-whisper" in n for n in os.listdir(_hf_cache)):
    os.environ.setdefault("HF_HUB_OFFLINE", "1")

app = FastAPI(title="museimam web", version="1.0.0")
_LOCK = threading.RLock()


# --------------------------------------------------------------------------
# Penyimpanan user & chat (JSON sederhana, tulis atomik)
# --------------------------------------------------------------------------
def _load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_users() -> dict:
    data = _load_json(USERS_FILE, {})
    return data if isinstance(data, dict) else {}


def save_users(users: dict) -> None:
    _save_json(USERS_FILE, users)


# --------------------------------------------------------------------------
# Voucher kode akses — model "waktu aktif"
# Durasi hanya berkurang selama user aktif. Logout = jeda penuh.
# Tidak ada aktivitas >10 menit = terjeda (pengurangan per gap maks 600 dtk).
# Kode boleh dipakai masuk berulang selama sisa >0, satu sesi aktif saja.
# --------------------------------------------------------------------------
VOUCHER_IDLE_PAUSE_SECONDS = 600


def load_vouchers() -> list:
    data = _load_json(VOUCHERS_FILE, [])
    return data if isinstance(data, list) else []


def save_vouchers(vouchers: list) -> None:
    _save_json(VOUCHERS_FILE, vouchers)  # chmod 600 via _save_json


def normalize_code(code: str) -> str:
    return re.sub(r"\D", "", code or "")


def format_code(digits: str) -> str:
    return "-".join(digits[i:i + 4] for i in range(0, len(digits), 4))


def migrate_voucher(v: dict, now: float | None = None) -> bool:
    """Voucher format lama (expires_at) -> waktu aktif. True bila berubah."""
    if "remaining_seconds" in v and "last_activity_at" in v:
        return False
    now = now or time.time()
    if "remaining_seconds" not in v:
        if not v.get("redeemed_at"):
            v["remaining_seconds"] = DURATION_PRESETS.get(v.get("preset"), 24 * 3600)
        elif v.get("expires_at") is None:
            v["remaining_seconds"] = None  # permanen
        else:
            v["remaining_seconds"] = max(0, int(float(v["expires_at"]) - now))
    v.setdefault("last_activity_at", None)  # terjeda sampai dipakai lagi
    v.setdefault("session_id", None)
    return True


def load_vouchers_migrated(now: float | None = None) -> list:
    """Panggil di dalam _LOCK. Migrasi + simpan bila ada yang berubah."""
    vouchers = load_vouchers()
    if any(migrate_voucher(v, now) for v in vouchers):
        save_vouchers(vouchers)
    return vouchers


def _voucher_remaining(v: dict, now: float) -> float | None:
    if "remaining_seconds" in v:
        return v["remaining_seconds"]
    if not v.get("redeemed_at"):
        return DURATION_PRESETS.get(v.get("preset"), 24 * 3600)
    exp = v.get("expires_at")
    return None if exp is None else max(0, float(exp) - now)


def voucher_state(v: dict, now: float | None = None) -> str:
    """unused | active | paused | expired | revoked"""
    if v.get("revoked"):
        return "revoked"
    if not v.get("redeemed_at"):
        return "unused"
    now = now or time.time()
    remaining = _voucher_remaining(v, now)
    if remaining is not None and remaining <= 0:
        return "expired"
    if "remaining_seconds" in v and v.get("last_activity_at") is None:
        return "paused"
    return "active"


def account_voucher_activity(v: dict, now: float | None = None) -> bool:
    """Akuntansi waktu aktif. True bila data berubah.

    - last_activity_at null (baru masuk / lanjut dari jeda): mulai hitung, tanpa pengurangan.
    - gap <=600 dtk: remaining -= gap.
    - gap >600 dtk: remaining -= 600 saja, sisanya terjeda (tidak aktif).
    """
    now = now or time.time()
    last = v.get("last_activity_at")
    if last is None:
        v["last_activity_at"] = now
        return True
    gap = max(0.0, now - float(last))
    if gap < 1:
        return False
    if v.get("remaining_seconds") is not None:
        v["remaining_seconds"] = max(
            0, v["remaining_seconds"] - min(gap, VOUCHER_IDLE_PAUSE_SECONDS))
    v["last_activity_at"] = now
    return True


def public_voucher(v: dict) -> dict:
    now = time.time()
    state = voucher_state(v, now)
    remaining = _voucher_remaining(v, now)
    return {
        "id": v.get("id"),
        "code": format_code(normalize_code(v.get("code", ""))),
        "preset": v.get("preset"),
        "note": v.get("note", ""),
        "status": state,
        "paused": state == "paused",
        "created_at": v.get("created_at"),
        "redeemed_at": v.get("redeemed_at"),
        "expires_at": v.get("expires_at"),
        "permanent": remaining is None,
        "remaining_seconds": None if remaining is None else int(remaining),
        "last_activity_at": v.get("last_activity_at"),
    }


def find_voucher(vouchers: list, voucher_id: str) -> dict | None:
    return next((v for v in vouchers if v.get("id") == voucher_id), None)


def touch_voucher_session(sess: dict) -> tuple[dict | None, str]:
    """Validasi sesi voucher + akuntansi aktivitas. Return (public, state).

    state: active | paused | expired | revoked | unused | unknown | session_replaced
    """
    now = time.time()
    with _LOCK:
        vouchers = load_vouchers_migrated(now)
        v = find_voucher(vouchers, sess.get("voucher", ""))
        if not v:
            return None, "unknown"
        if v.get("session_id") and sess.get("vsid") != v["session_id"]:
            return public_voucher(v), "session_replaced"
        state = voucher_state(v, now)
        if state in ("active", "paused"):
            if account_voucher_activity(v, now):
                save_vouchers(vouchers)
            state = voucher_state(v, now)
        return public_voucher(v), state


# --------------------------------------------------------------------------
# Billing pemakaian: laporan pemakaian per voucher/pemilik
# Event dicatat saat request diterima / job dimulai. Pencatatan tidak
# boleh menggagalkan fitur utama (semua dibungkus try/except).
# --------------------------------------------------------------------------
USAGE_KINDS = ("chat", "image", "video", "storyboard_render",
               "narration_render", "storyboard_ai")


def load_usage() -> list:
    data = _load_json(USAGE_FILE, [])
    return data if isinstance(data, list) else []


def save_usage(events: list) -> None:
    _save_json(USAGE_FILE, events)  # chmod 600 via _save_json


def record_usage(owner, kind: str, label: str = "", key: str | None = None,
                 ts: float | None = None, source: str = "live") -> bool:
    """Catat satu event pemakaian. Idempotent bila key diberikan."""
    try:
        if not owner or kind not in USAGE_KINDS:
            return False
        with _LOCK:
            events = load_usage()
            if key and any(e.get("key") == key for e in events):
                return False
            events.append({
                "id": secrets.token_hex(8),
                "key": key,
                "owner": str(owner),
                "kind": kind,
                "label": str(label or "")[:120],
                "ts": int(ts or time.time()),
                "source": source,
            })
            save_usage(events)
        return True
    except Exception:
        log.exception("gagal mencatat pemakaian")
        return False


def _usage_backfill_events() -> list:
    """Event lama dari Riwayat Hasil + proyek storyboard/narasi selesai."""
    out = []
    for h in _load_json(HISTORY_FILE, []) or []:
        if not isinstance(h, dict) or h.get("kind") not in ("image", "video"):
            continue
        out.append({
            "owner": h.get("owner") or WEB_ADMIN_USERNAME,
            "kind": h["kind"],
            "label": str(h.get("prompt") or "")[:80],
            "key": f"hist:{h.get('task_id') or h.get('id')}",
            "ts": h.get("created_at") or h.get("completed_at"),
        })
    try:
        import storyboard as _sb
        for sb in _sb.list_storyboards():
            owner = sb.get("owner") or WEB_ADMIN_USERNAME
            for ep in sb.get("episodes") or []:
                if ep.get("status") != "done":
                    continue
                out.append({
                    "owner": owner, "kind": "storyboard_render",
                    "label": f"{sb.get('title') or ''} Ep {ep.get('num')}",
                    "key": f"sb:{sb.get('id')}:{ep.get('num')}:"
                           f"{ep.get('task_id') or ep.get('media_filename') or ''}",
                    "ts": sb.get("updated_at") or sb.get("created_at"),
                })
    except Exception:
        log.exception("backfill storyboard gagal")
    try:
        import narration_studio as _nar
        for proj in _nar.list_projects():
            owner = proj.get("owner") or WEB_ADMIN_USERNAME
            for seg in proj.get("segments") or []:
                if seg.get("status") != "done":
                    continue
                out.append({
                    "owner": owner, "kind": "narration_render",
                    "label": f"{proj.get('title') or ''} Segmen {seg.get('num')}",
                    "key": f"nar:{proj.get('id')}:{seg.get('num')}:"
                           f"{seg.get('task_id') or seg.get('raw_filename') or ''}",
                    "ts": proj.get("updated_at") or proj.get("created_at"),
                })
    except Exception:
        log.exception("backfill narasi gagal")
    return out


def ensure_usage_backfill() -> int:
    """Masukkan event lama yang belum tercatat. Return jumlah baru."""
    try:
        with _LOCK:
            events = load_usage()
            known = {e.get("key") for e in events if e.get("key")}
            added = 0
            for ev in _usage_backfill_events():
                if ev["key"] in known:
                    continue
                known.add(ev["key"])
                events.append({
                    "id": secrets.token_hex(8), "key": ev["key"],
                    "owner": str(ev["owner"]), "kind": ev["kind"],
                    "label": str(ev.get("label") or "")[:120],
                    "ts": int(ev.get("ts") or time.time()),
                    "source": "backfill",
                })
                added += 1
            if added:
                save_usage(events)
            return added
    except Exception:
        log.exception("backfill pemakaian gagal")
        return 0


def usage_summary(owner: str | None = None) -> dict:
    """Ringkasan jumlah per jenis; owner=None berarti semua pemilik."""
    ensure_usage_backfill()
    counts = {k: 0 for k in USAGE_KINDS}
    last = None
    for e in load_usage():
        if owner is not None and e.get("owner") != owner:
            continue
        if e.get("kind") in counts:
            counts[e["kind"]] += 1
        ts = e.get("ts") or 0
        if last is None or ts > last:
            last = ts
    counts["render"] = counts["storyboard_render"] + counts["narration_render"]
    counts["total"] = sum(counts[k] for k in USAGE_KINDS)
    counts["last_used_at"] = last
    return counts


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt), 200_000)
    return salt, digest.hex()


def verify_password(password: str, salt: str, expected: str) -> bool:
    _, digest = hash_password(password, salt)
    return hmac.compare_digest(digest, expected)


def access_state(user: dict | None, now: float | None = None) -> str:
    """pending | active | expired | revoked | unknown"""
    if not user:
        return "unknown"
    status = user.get("status", "pending")
    if status != "active":
        return status if status in ("pending", "revoked") else "pending"
    until = user.get("approved_until")
    if until is None:
        return "active"  # permanen
    return "active" if float(until) > (now or time.time()) else "expired"


def public_user(username: str, user: dict) -> dict:
    state = access_state(user)
    until = user.get("approved_until")
    remaining = None
    if state == "active" and until is not None:
        remaining = max(0, int(float(until) - time.time()))
    return {
        "username": username,
        "status": state,
        "created_at": user.get("created_at"),
        "approved_until": until,
        "permanent": state == "active" and until is None,
        "remaining_seconds": remaining,
    }


# --------------------------------------------------------------------------
# Sesi (cookie bertanda tangan HMAC)
# --------------------------------------------------------------------------
def _session_secret() -> bytes:
    env = os.environ.get("WEBAPP_SECRET", "").strip()
    if env:
        return env.encode()
    try:
        with open(SECRET_FILE, encoding="utf-8") as f:
            value = f.read().strip()
        if value:
            return value.encode()
    except OSError:
        pass
    value = secrets.token_urlsafe(48)
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(SECRET_FILE, "w", encoding="utf-8") as f:
        f.write(value)
    os.chmod(SECRET_FILE, 0o600)
    return value.encode()


def sign_session(payload: dict) -> str:
    body = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    sig = hmac.new(_session_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def unsign_session(token: str) -> dict | None:
    try:
        body, sig = token.rsplit(".", 1)
        expected = hmac.new(
            _session_secret(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if float(payload.get("exp", 0)) < time.time():
            return None
        return payload
    except Exception:
        return None


def current_session(request: Request) -> dict | None:
    if not WEB_REQUIRE_LOGIN:
        # Login dimatikan atas permintaan pemilik: semua pengunjung
        # langsung masuk sebagai admin.
        return {"u": WEB_ADMIN_USERNAME, "admin": True}
    token = request.cookies.get(SESSION_COOKIE, "")
    return unsign_session(token) if token else None


def require_login(request: Request) -> dict:
    sess = current_session(request)
    if not sess:
        raise HTTPException(401, "Silakan login dulu")
    return sess


def require_approved(request: Request) -> dict:
    sess = require_login(request)
    if sess.get("admin"):
        return sess
    if sess.get("voucher"):
        _pv, state = touch_voucher_session(sess)
        if state not in ("active", "paused"):
            messages = {
                "expired": "Sisa waktu aktif voucher kamu sudah habis, hubungi admin untuk kode baru",
                "revoked": "Voucher kamu telah dicabut admin",
                "session_replaced": "Kode ini sedang dipakai di sesi lain. Masuk lagi dengan kodemu untuk melanjutkan di sini.",
            }
            raise HTTPException(403, messages.get(state, "Voucher tidak aktif"))
        return sess
    with _LOCK:
        user = load_users().get(sess.get("u", ""))
    state = access_state(user)
    if state != "active":
        messages = {
            "pending": "Akun kamu masih menunggu persetujuan admin",
            "expired": "Masa akses kamu sudah habis, hubungi admin untuk perpanjangan",
            "revoked": "Akses kamu telah dicabut admin",
        }
        raise HTTPException(403, messages.get(state, "Akun tidak aktif"))
    return sess


def require_admin(request: Request) -> dict:
    sess = require_login(request)
    if not sess.get("admin"):
        raise HTTPException(403, "Khusus admin")
    return sess


# --------------------------------------------------------------------------
# Rate limit sederhana untuk login/register
# --------------------------------------------------------------------------
_ATTEMPTS: dict[str, list[float]] = {}


def rate_limit(key: str, limit: int = 10, window: int = 600) -> None:
    now = time.time()
    with _LOCK:
        hits = [t for t in _ATTEMPTS.get(key, []) if now - t < window]
        if len(hits) >= limit:
            raise HTTPException(429, "Terlalu banyak percobaan, coba lagi nanti")
        hits.append(now)
        _ATTEMPTS[key] = hits


def _client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "unknown")


# --------------------------------------------------------------------------
# Panggilan ke muse2api lokal (server-side, API key tidak ke browser)
# --------------------------------------------------------------------------
def api_headers() -> dict:
    return {"Authorization": f"Bearer {CFG.api_key}"}


def api_call(method: str, path: str, timeout: int = 60, **kwargs):
    try:
        kwargs.setdefault("proxies", {"http": None, "https": None})
        resp = requests.request(
            method, API_BASE + path, headers=api_headers(), timeout=timeout, **kwargs)
    except requests.RequestException as exc:
        raise HTTPException(502, f"Server muse2api tidak terjangkau: {exc}") from exc
    try:
        data = resp.json()
    except ValueError:
        data = {"detail": resp.text[:500]}
    if resp.status_code >= 400:
        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("detail") or data.get("error") or "")
            if isinstance(data.get("error"), dict):
                detail = str(data["error"].get("message") or detail)
        raise HTTPException(resp.status_code if resp.status_code < 500 else 502,
                            friendly_error(detail) or f"muse2api error {resp.status_code}")
    return data


# Pesan error dari engine/muse2api banyak yang berbahasa Mandarin/Inggris
# teknis. Semua yang sampai ke user diterjemahkan di sini; detail asli
# hanya dicatat di log server.
_FRIENDLY_RULES = (
    (("服务重启中断", "server restart", "restart di tengah proses",
      "terputus karena restart"),
     "Gagal karena server restart di tengah proses. "
     "Silakan coba/render ulang."),
    (("没有可用账号", "没有可用的生成账号", "no available account", "no account",
      "请先在管理页面导入", "belum ada akun", "请检查账号池"),
     "Belum ada akun Muse yang terhubung di server. "
     "Admin perlu menambahkan akun dulu lewat panel admin."),
    (("国家或地区", "地区暂不支持", "不支持视频生成", "region", "country"),
     "Wilayah akun yang dipakai sedang tidak mendukung generate ini. "
     "Coba lagi, sistem akan memakai akun lain; bila tetap gagal, "
     "hubungi admin."),
    (("媒体服务暂时不可用", "视频服务过载", "服务暂时不可用", "服务过载",
      "overloaded", "service busy", "503"),
     "Layanan generate muse.ai sedang sibuk/overload. "
     "Tunggu beberapa menit lalu coba lagi."),
    (("额度", "quota", "rate limit", "冷却", "cooldown"),
     "Kuota akun Muse di server sedang habis atau dalam masa cooldown. "
     "Tunggu beberapa saat lalu coba lagi; bila sering terjadi, "
     "admin perlu menambah akun."),
    (("等待空闲账号", "所有账号均处于繁忙", "排队时限", "queue is full",
      "antrean penuh"),
     "Semua akun sedang dipakai pengguna lain, antrean penuh. "
     "Tunggu beberapa menit lalu coba lagi."),
    (("等待生成超时", "生成时限已到", "任务准备超时", "生成准备超时",
      "页面加载超时", "网关连接超时", "云端 vm 连接超时", "等待助手",
      "timed out", "timeout"),
     "muse.ai tidak mengeluarkan hasil tepat waktu. Coba lagi; "
     "untuk video, turunkan durasi (mis. 10 detik) dan sederhanakan "
     "prompt agar lebih cepat selesai."),
    (("模型未生成媒体", "违反了使用政策", "content policy", "refusal",
      "refused", "ditolak"),
     "Permintaan ditolak muse.ai, kemungkinan isi prompt/referensi "
     "dianggap melanggar kebijakan. Ubah prompt atau gambar "
     "referensinya lalu coba lagi."),
    (("参考素材", "参考图", "上传控件", "reference image", "reference media"),
     "Gambar referensi gagal diunggah/dibaca. Coba gambar lain yang "
     "lebih kecil (JPG/PNG, maks 10 MB per gambar)."),
    (("提示词没有发出去", "提示词发送未确认", "找不到聊天输入框"),
     "Prompt gagal terkirim ke muse.ai. Coba lagi sebentar lagi."),
    (("未能取回", "已生成但未能", "提取成品", "下载成品", "只返回了本次上传"),
     "Hasil sebenarnya sempat dibuat tapi gagal diambil dari muse.ai. "
     "Coba generate lagi."),
    (("登出", "会话认证失败", "重新登录", "重新导入 cookie", "one-tap",
      "unauthorized", "401"),
     "Sesi akun Muse di server bermasalah/kedaluwarsa. "
     "Admin perlu login ulang akunnya; coba lagi nanti."),
    (("代理", "proxy", "407"),
     "Koneksi keluar server (VPN/proxy) sedang bermasalah. "
     "Tunggu beberapa menit lalu coba lagi; bila berlanjut hubungi admin."),
    (("chromium", "浏览器未连接", "独立浏览器会话", "独立账号会话"),
     "Browser di server sedang bermasalah. Coba lagi sebentar lagi; "
     "bila berlanjut hubungi admin."),
    (("任务已取消", "已取消", "cancelled", "canceled", "dihentikan"),
     "Proses dibatalkan."),
    (("task 不存在", "任务不存在", "文件不存在", "not found"),
     "Tugas/file tidak ditemukan, mungkin sudah kedaluwarsa. "
     "Silakan buat ulang."),
    (("必须是数组", "文件类型不受支持", "不是有效素材", "超过", "最多"),
     "Gambar referensi tidak valid atau melebihi batas. Periksa "
     "jumlah (maks 5), format, dan ukuran gambar lalu coba lagi."),
)

_ID_MARKERS = ("tidak", "gagal", "sudah", "belum", "silakan", "coba",
               "maksimal", "maks", "harus", "kosong", "dihentikan",
               "terlalu", "hanya", "perlu", "admin", "kode", "voucher",
               "gambar", "video", "berhasil", "sedang", "tunggu")


def friendly_error(detail: str) -> str:
    text = (detail or "").strip()
    if not text:
        return ""
    low = text.lower()
    for keys, message in _FRIENDLY_RULES:
        if any(k in low for k in keys):
            if text != message:
                log.warning("error generate (asli): %s", text[:500])
            return message
    # Sudah Bahasa Indonesia yang wajar -> tampilkan apa adanya.
    if not re.search(r"[\u4e00-\u9fff]", text) and \
            any(k in low for k in _ID_MARKERS):
        return text
    log.warning("error generate tak dikenal (asli): %s", text[:500])
    return ("Generate gagal karena gangguan di sisi muse.ai/server. "
            "Coba lagi sebentar lagi; bila berulang, hubungi admin.")


def ensure_account_available() -> None:
    status = api_call("GET", "/admin/status", timeout=15)
    total = (status.get("stats") or {}).get("total", 0)
    if not total:
        raise HTTPException(
            503,
            "Belum ada akun Muse yang terhubung di server, jadi fitur ini "
            "belum bisa jalan. Admin perlu menambahkan akun dulu lewat panel admin "
            "(musebot1.xzm.web.id).")


def rewrite_media_urls(obj):
    """Ubah URL media muse2api menjadi path /media/... di origin web ini."""
    if isinstance(obj, dict):
        return {k: rewrite_media_urls(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [rewrite_media_urls(v) for v in obj]
    if isinstance(obj, str) and "/v1/media/" in obj:
        name = obj.rsplit("/v1/media/", 1)[1].split("?", 1)[0]
        return f"/media/{name}"
    return obj


async def read_reference_image(upload: UploadFile | None) -> str | None:
    if upload is None or not upload.filename:
        return None
    ctype = (upload.content_type or "").split(";")[0].strip().lower()
    if ctype not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(400, "File referensi harus gambar JPG/PNG/WebP/GIF")
    content = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, "Gambar referensi maksimal 10 MB per gambar")
    if not content:
        return None
    return f"data:{ctype};base64,{base64.b64encode(content).decode()}"


async def read_reference_images(
        uploads: list[UploadFile] | None,
        legacy: UploadFile | None = None) -> list[str]:
    """Baca beberapa gambar referensi (field `images`, field lama `image`
    tetap diterima). Urutan dipertahankan sesuai urutan unggah."""
    files = [u for u in (uploads or []) if u is not None and u.filename]
    if legacy is not None and legacy.filename:
        files.append(legacy)
    if len(files) > MAX_REFERENCE_FILES:
        raise HTTPException(
            400, f"Gambar referensi maksimal {MAX_REFERENCE_FILES} gambar "
                 f"(kamu memilih {len(files)})")
    refs = []
    for upload in files:
        ref = await read_reference_image(upload)
        if ref:
            refs.append(ref)
    return refs


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
class AuthRequest(BaseModel):
    username: str
    password: str


def _set_session_cookie(resp: JSONResponse, request: Request,
                        username: str, admin: bool,
                        extra: dict | None = None,
                        ttl: int = SESSION_TTL) -> None:
    payload = {"u": username, "admin": admin,
               "exp": int(time.time()) + ttl}
    if extra:
        payload.update(extra)
    token = sign_session(payload)
    secure = request.headers.get("x-forwarded-proto", "").lower() == "https" \
        or request.url.scheme == "https"
    resp.set_cookie(SESSION_COOKIE, token, max_age=ttl, httponly=True,
                    samesite="lax", secure=secure, path="/")


@app.post("/api/register")
def register(req: AuthRequest, request: Request):
    rate_limit(f"register:{_client_ip(request)}")
    username = req.username.strip().lower()
    if not USERNAME_RE.match(username) or username in ("admin", WEB_ADMIN_USERNAME):
        raise HTTPException(400, "Username 3-32 karakter: huruf, angka, _ . -")
    if len(req.password) < 6:
        raise HTTPException(400, "Password minimal 6 karakter")
    with _LOCK:
        users = load_users()
        if username in users:
            raise HTTPException(409, "Username sudah dipakai")
        salt, digest = hash_password(req.password)
        users[username] = {
            "salt": salt, "hash": digest, "status": "pending",
            "approved_until": None, "created_at": int(time.time()),
        }
        save_users(users)
    return {"ok": True, "status": "pending",
            "message": "Pendaftaran diterima. Akun menunggu persetujuan admin."}


@app.post("/api/login")
def login(req: AuthRequest, request: Request):
    username = req.username.strip().lower()
    rate_limit(f"login:{_client_ip(request)}:{username}")
    if username == WEB_ADMIN_USERNAME:
        if not WEB_ADMIN_PASSWORD_HASH or not verify_password(
                req.password.strip(), WEB_ADMIN_PASSWORD_SALT, WEB_ADMIN_PASSWORD_HASH):
            raise HTTPException(401, "Username atau password salah")
        resp = JSONResponse({"ok": True, "username": WEB_ADMIN_USERNAME,
                             "admin": True, "status": "active",
                             "permanent": True})
        _set_session_cookie(resp, request, WEB_ADMIN_USERNAME, True)
        return resp
    with _LOCK:
        user = load_users().get(username)
    if not user or not verify_password(req.password, user.get("salt", ""),
                                       user.get("hash", "")):
        raise HTTPException(401, "Username atau password salah")
    resp = JSONResponse({"ok": True, "admin": False,
                         **public_user(username, user)})
    _set_session_cookie(resp, request, username, False)
    return resp


@app.post("/api/logout")
def logout(request: Request):
    sess = current_session(request)
    if sess and sess.get("voucher"):
        # Keluar = durasi terjeda penuh sejak sekarang.
        now = time.time()
        with _LOCK:
            vouchers = load_vouchers_migrated(now)
            v = find_voucher(vouchers, sess["voucher"])
            if v and (not v.get("session_id") or sess.get("vsid") == v["session_id"]):
                account_voucher_activity(v, now)
                v["last_activity_at"] = None
                v["session_id"] = None
                save_vouchers(vouchers)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.get("/api/me")
def me(request: Request):
    sess = current_session(request)
    if not sess:
        return {"logged_in": False}
    if sess.get("admin"):
        return {"logged_in": True, "username": sess.get("u", WEB_ADMIN_USERNAME),
                "admin": True, "status": "active", "permanent": True,
                "remaining_seconds": None}
    if sess.get("voucher"):
        pv, state = touch_voucher_session(sess)
        if not pv or state == "session_replaced":
            return {"logged_in": False}
        return {"logged_in": True, "admin": False, "username": "Voucher",
                "voucher": pv["id"], "status": state, "paused": pv["paused"],
                "permanent": pv["permanent"],
                "remaining_seconds": pv["remaining_seconds"],
                "expires_at": pv["expires_at"], "preset": pv["preset"]}
    with _LOCK:
        user = load_users().get(sess.get("u", ""))
    if not user:
        return {"logged_in": False}
    return {"logged_in": True, "admin": False,
            **public_user(sess["u"], user)}


@app.get("/api/billing")
def billing(sess: dict = Depends(require_login)):
    if sess.get("admin"):
        return {"username": sess.get("u", WEB_ADMIN_USERNAME),
                "status": "active", "permanent": True,
                "remaining_seconds": None,
                "usage": usage_summary(sess.get("u", WEB_ADMIN_USERNAME))}
    if sess.get("voucher"):
        pv, state = touch_voucher_session(sess)
        if not pv:
            raise HTTPException(404, "Voucher tidak ditemukan")
        if state == "session_replaced":
            raise HTTPException(403, "Kode ini sedang dipakai di sesi lain. Masuk lagi dengan kodemu untuk melanjutkan di sini.")
        return {"username": "Voucher", "voucher": pv["id"],
                "status": state, "paused": pv["paused"],
                "permanent": pv["permanent"],
                "remaining_seconds": pv["remaining_seconds"],
                "expires_at": pv["expires_at"], "preset": pv["preset"],
                "redeemed_at": pv["redeemed_at"],
                "usage": usage_summary(sess.get("u"))}
    with _LOCK:
        user = load_users().get(sess.get("u", ""))
    if not user:
        raise HTTPException(404, "User tidak ditemukan")
    out = public_user(sess["u"], user)
    out["usage"] = usage_summary(sess.get("u"))
    return out



# --------------------------------------------------------------------------
# Voucher: redeem kode akses
# --------------------------------------------------------------------------
class VoucherRedeemIn(BaseModel):
    code: str


@app.post("/api/voucher/redeem")
def voucher_redeem(req: VoucherRedeemIn, request: Request):
    rate_limit(f"voucher:{_client_ip(request)}", limit=20, window=600)
    digits = normalize_code(req.code)
    if len(digits) != 12:
        raise HTTPException(400, "Kode harus 12 digit angka, contoh 1234-5678-9012")
    # Kode admin: hanya hash-nya yang disimpan di .env.
    if WEB_ADMIN_CODE_HASH and hmac.compare_digest(
            hashlib.sha256(digits.encode()).hexdigest(), WEB_ADMIN_CODE_HASH):
        resp = JSONResponse({"ok": True, "admin": True, "username": WEB_ADMIN_USERNAME,
                             "status": "active", "permanent": True})
        _set_session_cookie(resp, request, WEB_ADMIN_USERNAME, True,
                            ttl=30 * 24 * 3600)
        return resp
    now = int(time.time())
    with _LOCK:
        vouchers = load_vouchers_migrated(now)
        v = next((x for x in vouchers
                  if normalize_code(x.get("code", "")) == digits), None)
        if not v:
            raise HTTPException(404, "Kode tidak ditemukan. Periksa lagi angka yang kamu masukkan.")
        state = voucher_state(v, now)
        if state == "revoked":
            raise HTTPException(403, "Kode ini sudah dicabut admin dan tidak bisa dipakai.")
        if state == "expired":
            raise HTTPException(403, "Sisa waktu aktif kode ini sudah habis. Minta kode baru ke admin.")
        # Pertama kali: aktifkan. Berikutnya: masuk lagi melanjutkan sisa
        # waktu aktif (terjeda selama keluar/tidak aktif). Sesi lama
        # diinvalidasi lewat session_id baru (satu sesi aktif).
        if state == "unused":
            v["redeemed_at"] = now
            v["remaining_seconds"] = DURATION_PRESETS.get(
                v.get("preset"), 24 * 3600)
        elif v.get("last_activity_at") is not None:
            account_voucher_activity(v, now)
            if voucher_state(v, now) == "expired":
                v["last_activity_at"] = None
                save_vouchers(vouchers)
                raise HTTPException(403, "Sisa waktu aktif kode ini sudah habis. Minta kode baru ke admin.")
        vsid = secrets.token_hex(16)
        v["session_id"] = vsid
        v["last_activity_at"] = now
        save_vouchers(vouchers)
        pv = public_voucher(v)
    resp = JSONResponse({"ok": True, "admin": False, "username": "Voucher",
                         "voucher": pv["id"], "status": "active",
                         "paused": False,
                         "permanent": pv["permanent"],
                         "remaining_seconds": pv["remaining_seconds"],
                         "expires_at": pv["expires_at"]})
    _set_session_cookie(resp, request, f"voucher:{pv['id']}", False,
                        extra={"voucher": pv["id"], "vsid": vsid},
                        ttl=30 * 24 * 3600)
    return resp


# --------------------------------------------------------------------------
# Admin: Voucher
# --------------------------------------------------------------------------
@app.get("/api/admin/vouchers")
def admin_vouchers(_: dict = Depends(require_admin)):
    with _LOCK:
        vouchers = load_vouchers_migrated()
    items = [public_voucher(v) for v in vouchers]
    items.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
    return {"vouchers": items}


@app.get("/api/admin/usage")
def admin_usage(_: dict = Depends(require_admin)):
    """Laporan pemakaian per voucher + total keseluruhan (admin saja)."""
    ensure_usage_backfill()
    events = load_usage()
    by_owner: dict[str, list] = {}
    for e in events:
        by_owner.setdefault(str(e.get("owner") or ""), []).append(e)

    def summarize(owner: str) -> dict:
        counts = {k: 0 for k in USAGE_KINDS}
        last = None
        for e in by_owner.get(owner, []):
            if e.get("kind") in counts:
                counts[e["kind"]] += 1
            ts = e.get("ts") or 0
            if last is None or ts > last:
                last = ts
        counts["render"] = (counts["storyboard_render"]
                            + counts["narration_render"])
        counts["total"] = sum(counts[k] for k in USAGE_KINDS)
        counts["last_used_at"] = last
        return counts

    with _LOCK:
        vouchers = load_vouchers_migrated()
    rows = []
    seen_owners = set()
    for v in vouchers:
        pv = public_voucher(v)
        owner = f"voucher:{pv['id']}"
        seen_owners.add(owner)
        rows.append({**pv, "owner": owner, "usage": summarize(owner)})
    # Pemilik non-voucher yang punya pemakaian (admin/user lama)
    others = [{"owner": o, "usage": summarize(o)}
              for o in sorted(by_owner) if o not in seen_owners]
    rows.sort(key=lambda r: (r["usage"]["last_used_at"] or 0,
                             r.get("created_at") or 0), reverse=True)
    return {"vouchers": rows, "others": others,
            "totals": summarize_all(events)}


def summarize_all(events: list) -> dict:
    counts = {k: 0 for k in USAGE_KINDS}
    last = None
    for e in events:
        if e.get("kind") in counts:
            counts[e["kind"]] += 1
        ts = e.get("ts") or 0
        if last is None or ts > last:
            last = ts
    counts["render"] = counts["storyboard_render"] + counts["narration_render"]
    counts["total"] = sum(counts[k] for k in USAGE_KINDS)
    counts["last_used_at"] = last
    return counts


class VoucherCreateIn(BaseModel):
    preset: str
    count: int = 1
    note: str = ""


@app.post("/api/admin/vouchers")
def admin_vouchers_create(req: VoucherCreateIn,
                          _: dict = Depends(require_admin)):
    if req.preset not in DURATION_PRESETS:
        raise HTTPException(400, "Preset durasi tidak dikenal")
    if not 1 <= req.count <= 50:
        raise HTTPException(400, "Jumlah voucher harus 1-50")
    now = int(time.time())
    created = []
    with _LOCK:
        vouchers = load_vouchers_migrated(now)
        existing = {normalize_code(v.get("code", "")) for v in vouchers}
        for _i in range(req.count):
            while True:
                digits = "".join(secrets.choice("0123456789") for _ in range(12))
                if digits not in existing:
                    break
            existing.add(digits)
            v = {"id": secrets.token_hex(6), "code": digits,
                 "preset": req.preset, "note": (req.note or "").strip()[:120],
                 "created_at": now, "redeemed_at": None,
                 "expires_at": None, "revoked": False,
                 "remaining_seconds": DURATION_PRESETS.get(req.preset),
                 "last_activity_at": None, "session_id": None}
            vouchers.append(v)
            created.append(public_voucher(v))
        save_vouchers(vouchers)
    return {"vouchers": created}


@app.post("/api/admin/vouchers/{voucher_id}/revoke")
def admin_voucher_revoke(voucher_id: str, _: dict = Depends(require_admin)):
    with _LOCK:
        vouchers = load_vouchers_migrated()
        v = find_voucher(vouchers, voucher_id)
        if not v:
            raise HTTPException(404, "Voucher tidak ditemukan")
        v["revoked"] = True
        save_vouchers(vouchers)
        return public_voucher(v)


# --------------------------------------------------------------------------
# Admin: Billing & Akses
# --------------------------------------------------------------------------
@app.get("/api/admin/users")
def admin_users(_: dict = Depends(require_admin)):
    with _LOCK:
        users = load_users()
    return {"users": [public_user(name, users[name]) for name in sorted(users)]}


class ApproveRequest(BaseModel):
    preset: str


@app.post("/api/admin/users/{username}/approve")
def admin_approve(username: str, req: ApproveRequest,
                  _: dict = Depends(require_admin)):
    if req.preset not in DURATION_PRESETS:
        raise HTTPException(400, "Preset durasi tidak dikenal")
    seconds = DURATION_PRESETS[req.preset]
    with _LOCK:
        users = load_users()
        user = users.get(username)
        if not user:
            raise HTTPException(404, "User tidak ditemukan")
        base = time.time()
        if access_state(user) == "active" and user.get("approved_until"):
            base = max(base, float(user["approved_until"]))
        user["status"] = "active"
        user["approved_until"] = None if seconds is None else int(base + seconds)
        save_users(users)
        return public_user(username, user)


@app.post("/api/admin/users/{username}/revoke")
def admin_revoke(username: str, _: dict = Depends(require_admin)):
    with _LOCK:
        users = load_users()
        user = users.get(username)
        if not user:
            raise HTTPException(404, "User tidak ditemukan")
        user["status"] = "revoked"
        save_users(users)
        return public_user(username, user)


# --------------------------------------------------------------------------
# Chat AI
# --------------------------------------------------------------------------
class ChatIn(BaseModel):
    message: str


CHAT_SYSTEM_PROMPT = (
    "Kamu adalah asisten AI di web MuseImam. Jawab dalam bahasa yang sama "
    "dengan pengguna. PENTING soal file: bila pengguna meminta file "
    "(mis. format txt, dokumen, unduh/download, lampiran), tulis SELURUH "
    "isi file dalam SATU blok kode ```txt ... ```, dan teks di luar blok "
    "singkat saja. JANGAN pernah mengaku file sudah terlampir, sudah "
    "dibuat sebagai lampiran, atau menyuruh pengguna mengunduh lampiran — "
    "sistem yang akan mengubah blok kode itu menjadi file unduhan "
    "sungguhan. Bila pengguna tidak meminta file, jawab normal tanpa "
    "blok kode txt."
)

_CHAT_FILE_REQUEST_RE = re.compile(
    r"(format\s*\.?txt|file\s*\.?txt|\.txt\b|buatkan\s+(?:file|dokumen)|"
    r"buat\s+(?:file|dokumen)|dalam\s+bentuk\s+file|jadi(?:kan)?\s+file|"
    r"\w*unduh\w*|\bdownload\w*|\blampiran\w*|\battachment\b|"
    r"\battach\b|kirim(?:kan)?\s+(?:file|filenya)|mana\s+file)",
    re.IGNORECASE)
_CHAT_CODE_BLOCK_RE = re.compile(
    r"```([A-Za-z0-9_-]*)[ \t]*\n(.*?)```", re.DOTALL)
_CHAT_FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _chat_wants_file(message: str) -> bool:
    return bool(_CHAT_FILE_REQUEST_RE.search(message or ""))


def _extract_chat_file_content(reply: str) -> str | None:
    """Isi blok kode txt/teks terbesar; None bila tidak ada blok cocok."""
    blocks = [(lang.lower(), body) for lang, body
              in _CHAT_CODE_BLOCK_RE.findall(reply or "")
              if lang.lower() in ("", "txt", "text", "plain", "plaintext")]
    if not blocks:
        return None
    # Utamakan blok berlabel txt, lalu yang terbesar.
    blocks.sort(key=lambda b: (b[0] in ("txt", "text", "plain",
                                        "plaintext"), len(b[1])),
                reverse=True)
    content = blocks[0][1].strip("\n")
    return content if content.strip() else None


def _chat_file_name(message: str, content: str) -> str:
    m = re.search(r"([A-Za-z0-9][A-Za-z0-9._-]{0,60})\.txt\b",
                  message or "", re.IGNORECASE)
    if m:
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", m.group(1)).strip(".-_")
        if name:
            return name[:64] + ".txt"
    hay = ((message or "") + " " + (content or "")[:200]).lower()
    for keyword, name in (("storyboard", "storyboard.txt"),
                          ("caption", "caption.txt"),
                          ("naskah", "naskah.txt"),
                          ("skrip", "skrip.txt"),
                          ("script", "script.txt")):
        if keyword in hay:
            return name
    return "hasil-chat.txt"


def _save_chat_file(owner: str, name: str, content: str) -> dict:
    raw = (content or "").encode("utf-8", "ignore")[:MAX_CHAT_FILE_BYTES]
    text = raw.decode("utf-8", "ignore")
    if not text.endswith("\n"):
        text += "\n"
    file_id = secrets.token_hex(16)
    with _LOCK:
        os.makedirs(CHAT_FILES_DIR, exist_ok=True)
        path = os.path.join(CHAT_FILES_DIR, file_id + ".txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(path, 0o600)
        index = _load_json(CHAT_FILES_INDEX, {})
        if not isinstance(index, dict):
            index = {}
        index[file_id] = {"owner": owner, "name": name,
                          "created": int(time.time())}
        _save_json(CHAT_FILES_INDEX, index)
    return {"name": name, "url": f"/api/chat/file/{file_id}"}


def _get_chat_file(file_id: str, sess: dict):
    """(path, name) bila file ada dan milik sess (atau admin); else None."""
    if not _CHAT_FILE_ID_RE.match(file_id or ""):
        return None
    with _LOCK:
        index = _load_json(CHAT_FILES_INDEX, {})
    meta = index.get(file_id) if isinstance(index, dict) else None
    if not isinstance(meta, dict):
        return None
    if not sess.get("admin") and meta.get("owner") != sess.get("u"):
        return None
    path = os.path.join(CHAT_FILES_DIR, file_id + ".txt")
    if not os.path.isfile(path):
        return None
    name = re.sub(r"[^A-Za-z0-9._-]+", "-",
                  str(meta.get("name") or "hasil-chat.txt")).strip(".-_")
    return path, (name or "hasil-chat") + ("" if name.endswith(".txt")
                                           else ".txt")


def _load_chats() -> dict:
    data = _load_json(CHATS_FILE, {})
    return data if isinstance(data, dict) else {}


@app.get("/api/chat/history")
def chat_history(sess: dict = Depends(require_approved)):
    with _LOCK:
        history = _load_chats().get(sess["u"], [])
    return {"messages": history}


@app.post("/api/chat/reset")
def chat_reset(sess: dict = Depends(require_approved)):
    with _LOCK:
        chats = _load_chats()
        chats.pop(sess["u"], None)
        _save_json(CHATS_FILE, chats)
    return {"ok": True}


@app.post("/api/chat")
def chat(req: ChatIn, sess: dict = Depends(require_approved)):
    message = req.message.strip()
    if not message:
        raise HTTPException(400, "Pesan kosong")
    if len(message) > 8000:
        raise HTTPException(400, "Pesan terlalu panjang (maks 8000 karakter)")
    ensure_account_available()
    record_usage(sess.get("u"), "chat", message[:80])
    with _LOCK:
        history = _load_chats().get(sess["u"], [])[-20:]
    messages = [{"role": "system", "content": CHAT_SYSTEM_PROMPT}]
    messages += [{"role": m["role"], "content": m["content"]}
                 for m in history]
    messages.append({"role": "user", "content": message})
    data = api_call("POST", "/v1/chat/completions", timeout=320,
                    json={"model": "muse-spark", "messages": messages})
    reply = ""
    try:
        reply = data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        reply = str(data.get("output_text") or "")
    if not reply:
        raise HTTPException(502, "AI tidak memberikan jawaban, coba lagi")
    # File sungguhan: user minta file, atau balasan memuat blok ```txt.
    attachment = None
    block = _extract_chat_file_content(reply)
    if _chat_wants_file(message) or block is not None:
        content = block if block is not None else reply
        try:
            attachment = _save_chat_file(
                sess["u"], _chat_file_name(message, content), content)
        except OSError:
            log.exception("gagal menyimpan file chat")
            attachment = None
    assistant_msg = {"role": "assistant", "content": reply}
    if attachment:
        assistant_msg["attachment"] = attachment
    with _LOCK:
        chats = _load_chats()
        hist = chats.get(sess["u"], [])
        hist += [{"role": "user", "content": message}, assistant_msg]
        chats[sess["u"]] = hist[-50:]
        _save_json(CHATS_FILE, chats)
    result = {"reply": reply}
    if attachment:
        result["attachment"] = attachment
    return result


@app.get("/api/chat/file/{file_id}")
def chat_file_download(file_id: str,
                       sess: dict = Depends(require_approved)):
    found = _get_chat_file(file_id, sess)
    if not found:
        raise HTTPException(404, "File tidak ditemukan")
    path, name = found
    return FileResponse(
        path, media_type="text/plain; charset=utf-8", filename=name,
        headers={"Content-Disposition": f'attachment; filename="{name}"'})



# --------------------------------------------------------------------------
# Riwayat hasil Buat Gambar / Video (tidak hilang saat refresh)
# Dicatat sejak tugas dibuat (status pending + prompt + owner), lalu
# diperbarui saat status diketahui selesai. GET /api/history juga
# menyegarkan tugas pending ke muse2api, jadi refresh/logout di tengah
# proses tidak menghilangkan hasil.
# --------------------------------------------------------------------------
def load_history() -> list:
    data = _load_json(HISTORY_FILE, [])
    return data if isinstance(data, list) else []


def save_history(items: list) -> None:
    _save_json(HISTORY_FILE, items)  # chmod 600 via _save_json


def _media_name_from_url(url: str) -> str:
    name = str(url or "").rsplit("/", 1)[-1].split("?", 1)[0]
    return name if name and ".." not in name else ""


def history_record_start(owner: str, kind: str, prompt: str, task_id) -> None:
    if not task_id:
        return
    with _LOCK:
        items = load_history()
        if any(i.get("task_id") == str(task_id) for i in items):
            return
        items.append({
            "id": secrets.token_hex(8), "owner": owner, "kind": kind,
            "prompt": (prompt or "").strip()[:500],
            "task_id": str(task_id), "status": "pending",
            "files": [], "urls": [], "created_at": int(time.time()),
            "completed_at": None,
        })
        save_history(items)


def history_update(owner: str, kind: str, task_id, status, urls) -> None:
    """Idempotent per task_id; poll berulang tidak menggandakan catatan."""
    if not task_id:
        return
    urls = [u for u in (urls or []) if u]
    with _LOCK:
        items = load_history()
        entry = next((i for i in items if i.get("task_id") == str(task_id)), None)
        if entry is None:
            if status != "completed" or not urls:
                return
            entry = {"id": secrets.token_hex(8), "owner": owner, "kind": kind,
                     "prompt": "", "task_id": str(task_id), "status": "pending",
                     "files": [], "urls": [], "created_at": int(time.time()),
                     "completed_at": None}
            items.append(entry)
        if entry.get("owner") not in (None, owner):
            return  # tugas milik orang lain, jangan sentuh
        changed = False
        if status and entry.get("status") != status:
            entry["status"] = status
            changed = True
        if urls and entry.get("urls") != urls:
            entry["urls"] = urls
            entry["files"] = [n for n in (_media_name_from_url(u) for u in urls) if n]
            changed = True
        if status == "completed" and not entry.get("completed_at"):
            entry["completed_at"] = int(time.time())
            changed = True
        if changed:
            save_history(items)


def _history_task_owner(task_id) -> str | None:
    with _LOCK:
        entry = next((i for i in load_history()
                      if i.get("task_id") == str(task_id)), None)
    return entry.get("owner") if entry else None


def _check_task_access(sess: dict, task_id) -> None:
    owner = _history_task_owner(task_id)
    if owner and not sess.get("admin") and owner != sess.get("u"):
        raise HTTPException(404, "Tugas tidak ditemukan")


def _refresh_pending_history(sess: dict) -> None:
    """Segarkan status tugas pending milik peminta (admin: semua)."""
    with _LOCK:
        pending = [dict(i) for i in load_history()
                   if i.get("status") not in ("completed", "failed", "cancelled", "error")
                   and (sess.get("admin") or i.get("owner") == sess.get("u"))][-20:]
    for entry in pending:
        kind, task_id = entry.get("kind"), entry.get("task_id")
        try:
            if kind == "image":
                data = api_call("GET", f"/v1/images/tasks/{task_id}", timeout=15)
                urls = [rewrite_media_urls(it["url"]) for it in data.get("data") or []
                        if isinstance(it, dict) and it.get("url")]
                if not urls and isinstance(data.get("result"), dict) and data["result"].get("url"):
                    urls = [rewrite_media_urls(data["result"]["url"])]
            else:
                data = api_call("GET", f"/v1/videos/{task_id}", timeout=15)
                url = data.get("url") or (data.get("video") or {}).get("url")
                urls = [rewrite_media_urls(url)] if url else []
        except Exception:
            continue
        history_update(entry.get("owner"), kind, task_id, data.get("status"), urls)


def _public_history(entry: dict, sess: dict) -> dict:
    out = {k: entry.get(k) for k in
           ("id", "kind", "prompt", "task_id", "status", "files", "urls",
            "created_at", "completed_at", "error")}
    if sess.get("admin"):
        out["owner"] = entry.get("owner")
    return out


@app.get("/api/history")
def result_history(sess: dict = Depends(require_approved)):
    _refresh_pending_history(sess)
    with _LOCK:
        items = [i for i in load_history()
                 if sess.get("admin") or i.get("owner") == sess.get("u")]
    items.sort(key=lambda i: i.get("created_at") or 0, reverse=True)
    return {"items": [_public_history(i, sess) for i in items[:100]]}


@app.delete("/api/history/{history_id}")
def delete_history(history_id: str, sess: dict = Depends(require_approved)):
    with _LOCK:
        items = load_history()
        entry = next((i for i in items if i.get("id") == history_id), None)
        if not entry or not _owns(sess, entry):
            raise HTTPException(404, "Riwayat tidak ditemukan")
        items = [i for i in items if i.get("id") != history_id]
        save_history(items)
        # Hapus file media bila tidak dipakai catatan/proyek lain.
        still_used = {f for i in items for f in i.get("files") or []}
        try:
            import storyboard as _sb_mod
            for _sb in _sb_mod.list_storyboards():
                still_used.update(e.get("media_filename")
                                  for e in _sb.get("episodes") or [])
                still_used.add(f"serial_{_sb['id']}.mp4")
        except Exception:
            pass
        for name in entry.get("files") or []:
            if name and name not in still_used and "/" not in name and ".." not in name:
                try:
                    os.remove(os.path.join(CFG.media_dir, name))
                except OSError:
                    pass
    return {"ok": True}


# --------------------------------------------------------------------------
# Laporan popup bila generate/render terputus karena VM/server restart
# --------------------------------------------------------------------------
# Penanda boot disimpan persisten. Saat webapp start:
# - boot_id berubah  -> VM restart: semua pekerjaan yang masih
#   pending/processing/rendering dari boot sebelumnya pasti terputus.
# - boot_id sama tapi proses webapp baru -> job background render
#   storyboard/narasi tetap mati bersama proses lama, jadi episode/
#   segmen "rendering" dikembalikan pending; riwayat generate hanya
#   ditandai gagal bila task muse2api memang gagal karena restart
#   (task bisa saja masih jalan di proses muse2api yang tidak restart).
# Pekerjaan yang sebenarnya sudah selesai (file hasil ada / task
# completed) tidak ditandai gagal. Setiap pekerjaan terputus membuat
# notifikasi belum-dibaca untuk pemiliknya; UI menampilkannya sebagai
# popup "Server sempat restart" sekali sampai ditutup user.
RESTART_ERROR_MSG = ("Gagal karena server restart di tengah proses. "
                     "Silakan coba/render ulang.")
_PROCESS_STARTED_AT = int(time.time())


def _current_boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def load_notifications() -> list:
    data = _load_json(NOTIFICATIONS_FILE, [])
    return data if isinstance(data, list) else []


def save_notifications(items: list) -> None:
    _save_json(NOTIFICATIONS_FILE, items)  # chmod 600 via _save_json


def add_notification(owner: str, kind: str, title: str, message: str,
                     ref: str = "", action: dict | None = None) -> bool:
    """Tambah notifikasi belum-dibaca; dedupe per owner+kind+ref."""
    owner = owner or WEB_ADMIN_USERNAME
    with _LOCK:
        items = load_notifications()
        if ref and any(i.get("owner") == owner and i.get("kind") == kind
                       and i.get("ref") == ref and not i.get("read_at")
                       for i in items):
            return False
        items.append({
            "id": secrets.token_hex(8), "owner": owner, "kind": kind,
            "title": (title or "")[:200], "message": (message or "")[:500],
            "ref": ref, "action": action or {},
            "created_at": int(time.time()), "read_at": None,
        })
        # Jaga ukuran file: simpan maks 300 notifikasi terakhir.
        save_notifications(items[-300:])
    return True


class NotificationReadIn(BaseModel):
    ids: list[str] = []


@app.get("/api/notifications")
def notifications_list(sess: dict = Depends(require_approved)):
    """Notifikasi belum dibaca milik sesi ini saja (admin: miliknya)."""
    with _LOCK:
        mine = [i for i in load_notifications()
                if i.get("owner") == sess.get("u") and not i.get("read_at")]
    mine.sort(key=lambda i: i.get("created_at") or 0)
    return {"notifications": mine, "unread": len(mine)}


@app.post("/api/notifications/read")
def notifications_read(req: NotificationReadIn,
                       sess: dict = Depends(require_approved)):
    """Tandai dibaca: ids tertentu, atau semua milik sesi bila kosong."""
    wanted = set(req.ids or [])
    marked = 0
    with _LOCK:
        items = load_notifications()
        for i in items:
            if (i.get("owner") == sess.get("u") and not i.get("read_at")
                    and (not wanted or i.get("id") in wanted)):
                i["read_at"] = int(time.time())
                marked += 1
        if marked:
            save_notifications(items)
    return {"ok": True, "marked": marked}


def _task_snapshot() -> dict:
    """Baca data/tasks.json muse2api (read-only) untuk cek status task."""
    data = _load_json(CFG.tasks_file, {})
    if isinstance(data, dict):
        tasks = data.get("tasks", data)
        if isinstance(tasks, dict):
            return tasks
        if isinstance(tasks, list):
            return {str(t.get("id")): t for t in tasks if isinstance(t, dict)}
    if isinstance(data, list):
        return {str(t.get("id")): t for t in data if isinstance(t, dict)}
    return {}


def _task_result_url(task: dict) -> str:
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    url = (task.get("url") or result.get("url")
           or (result.get("video") or {}).get("url") or "")
    if not url:
        for item in result.get("data") or task.get("data") or []:
            if isinstance(item, dict) and item.get("url"):
                url = item["url"]
                break
    return rewrite_media_urls(url) if url else ""


def _media_file_exists(name: str) -> bool:
    name = os.path.basename(str(name or ""))
    return bool(name) and os.path.isfile(os.path.join(CFG.media_dir, name))


def _sweep_history_after_restart(vm_restart: bool, tasks: dict) -> int:
    """Tandai riwayat pending/processing yang terputus restart."""
    marked = 0
    with _LOCK:
        items = load_history()
        changed = False
        for entry in items:
            if entry.get("status") in ("completed", "failed",
                                       "cancelled", "error"):
                continue
            if (entry.get("created_at") or 0) >= _PROCESS_STARTED_AT:
                continue  # pekerjaan boot/proses saat ini, jangan ganggu
            task = tasks.get(str(entry.get("task_id"))) or {}
            tstatus = str(task.get("status") or "")
            url = _task_result_url(task) if task else ""
            if tstatus in ("completed", "succeeded") and url:
                entry["status"] = "completed"
                entry["urls"] = [url]
                entry["files"] = [n for n in [_media_name_from_url(url)] if n]
                entry["completed_at"] = entry.get("completed_at") or int(time.time())
                changed = True
                continue
            if any(_media_file_exists(f) for f in entry.get("files") or []):
                continue  # file hasil ada, jangan tandai gagal
            terror = str(task.get("error") or "")
            restart_failed = (tstatus in ("failed", "error") and (
                "重启" in terror or "restart" in terror.lower()))
            if not vm_restart and not restart_failed:
                continue  # mungkin masih jalan di muse2api; polling lanjut
            entry["status"] = "failed"
            entry["error"] = RESTART_ERROR_MSG
            entry["completed_at"] = int(time.time())
            changed = True
            marked += 1
            kind = entry.get("kind") or "video"
            label = "Video" if kind == "video" else "Gambar"
            prompt = (entry.get("prompt") or "").strip()
            add_notification(
                entry.get("owner"), f"restart_{kind}",
                f"{label} gagal karena server restart",
                (f"“{prompt[:120]}” " if prompt else "")
                + "terputus di tengah proses karena server restart. "
                  "Silakan buat ulang.",
                ref=f"history:{entry.get('task_id')}",
                action={"page": "history", "label": "Lihat Riwayat Hasil"})
        if changed:
            save_history(items)
    return marked


def _sweep_storyboards_after_restart(tasks: dict) -> int:
    """Episode rendering -> pending (siap render ulang) + notifikasi."""
    import storyboard
    marked = 0
    for sb in storyboard.list_storyboards():
        changed = False
        for ep in sb.get("episodes") or []:
            if ep.get("status") != "rendering":
                continue
            task = tasks.get(str(ep.get("task_id"))) or {}
            fn = ep.get("media_filename") or _media_name_from_url(
                _task_result_url(task)) if task else ep.get("media_filename")
            if fn and _media_file_exists(fn):
                ep["status"] = "done"
                ep["media_filename"] = fn
                changed = True
                continue
            ep["status"] = "pending"
            ep["last_error"] = RESTART_ERROR_MSG
            changed = True
            marked += 1
            add_notification(
                sb.get("owner"), "restart_storyboard",
                "Render storyboard terputus karena server restart",
                f"“{sb.get('title') or 'Storyboard'}” episode "
                f"{ep.get('num')} ({ep.get('title') or ''}) terputus di "
                "tengah render karena server restart. Episode sudah "
                "dikembalikan ke antrean, silakan render ulang.",
                ref=f"storyboard:{sb.get('id')}:{ep.get('num')}",
                action={"page": "video_storyboard",
                        "project_id": sb.get("id"),
                        "label": "Render Ulang di Buat Video"})
        if changed:
            storyboard.save_storyboard(sb)
    return marked


def _sweep_narrations_after_restart(tasks: dict) -> int:
    """Segmen narasi rendering -> pending + notifikasi."""
    import narration_studio
    marked = 0
    for proj in narration_studio.list_projects():
        changed = False
        for seg in proj.get("segments") or []:
            if seg.get("status") != "rendering":
                continue
            mixed = seg.get("mixed_video") or ""
            if mixed and os.path.isfile(mixed):
                seg["status"] = "done"
                changed = True
                continue
            seg["status"] = "pending"
            seg["last_error"] = RESTART_ERROR_MSG
            changed = True
            marked += 1
            add_notification(
                proj.get("owner"), "restart_narration",
                "Render narasi terputus karena server restart",
                f"“{proj.get('title') or 'Studio Narasi'}” segmen "
                f"{seg.get('num')} terputus di tengah render karena "
                "server restart. Segmen sudah dikembalikan ke antrean, "
                "silakan render ulang.",
                ref=f"narration:{proj.get('id')}:{seg.get('num')}",
                action={"page": "narration",
                        "project_id": proj.get("id"),
                        "label": "Render Ulang di Studio Narasi"})
        if changed:
            narration_studio.save_project(proj)
    return marked


def run_restart_sweep(boot_id: str | None = None) -> dict:
    """Deteksi restart dari penanda boot lalu sapu pekerjaan terputus.

    Idempotent: notifikasi dedupe per pekerjaan, status yang sudah
    final tidak disentuh, jadi aman dipanggil ulang.
    """
    boot_id = _current_boot_id() if boot_id is None else boot_id
    marker = _load_json(BOOT_MARKER_FILE, {})
    prev_boot = marker.get("boot_id") if isinstance(marker, dict) else None
    vm_restart = bool(prev_boot and boot_id and prev_boot != boot_id)
    tasks = _task_snapshot()
    result = {
        "vm_restart": vm_restart,
        "history_failed": _sweep_history_after_restart(vm_restart, tasks),
        "storyboard_episodes": _sweep_storyboards_after_restart(tasks),
        "narration_segments": _sweep_narrations_after_restart(tasks),
    }
    _save_json(BOOT_MARKER_FILE, {
        "boot_id": boot_id, "pid": os.getpid(),
        "started_at": _PROCESS_STARTED_AT,
    })
    if any(result[k] for k in ("history_failed", "storyboard_episodes",
                               "narration_segments")):
        log.warning("sapu restart: %s", result)
    return result


@app.on_event("startup")
def _restart_sweep_on_startup():
    if os.environ.get("MUSEIMAM_DISABLE_RESTART_SWEEP") == "1":
        return

    def work():
        # Beri muse2api kesempatan start & menandai task-nya dulu,
        # supaya status completed/failed-restart terbaca akurat.
        for delay in (2, 5, 10):
            try:
                run_restart_sweep()
                return
            except Exception:  # noqa: BLE001
                log.exception("sapu restart gagal, coba lagi")
                time.sleep(delay)

    threading.Thread(target=work, daemon=True,
                     name="restart-sweep").start()


# --------------------------------------------------------------------------
# Buat Gambar / Video
# --------------------------------------------------------------------------
@app.post("/api/image")
async def create_image(prompt: str = Form(...),
                       aspect_ratio: str = Form(""),
                       images: list[UploadFile] = File(default=[]),
                       image: UploadFile | None = File(None),
                       sess: dict = Depends(require_approved)):
    if not prompt.strip():
        raise HTTPException(400, "Prompt kosong")
    ensure_account_available()
    refs = await read_reference_images(images, image)
    payload = {"prompt": prompt.strip(), "model": "muse-image"}
    if aspect_ratio:
        payload["aspect_ratio"] = aspect_ratio
    if refs:
        payload["images"] = refs
    data = api_call("POST", "/v1/images/tasks", timeout=60, json=payload)
    record_usage(sess.get("u"), "image", prompt[:80],
                 key=f"hist:{data.get('task_id') or data.get('id')}")
    history_record_start(sess["u"], "image", prompt,
                         data.get("task_id") or data.get("id"))
    return {"task_id": data.get("task_id") or data.get("id"),
            "status": data.get("status", "queued")}


@app.get("/api/image/{task_id}")
def image_status(task_id: str, sess: dict = Depends(require_approved)):
    _check_task_access(sess, task_id)
    data = api_call("GET", f"/v1/images/tasks/{task_id}", timeout=30)
    out = {"task_id": task_id, "status": data.get("status"),
           "progress": data.get("progress"),
           "error": friendly_error(str(data.get("error") or "")) or None}
    urls = []
    for item in data.get("data") or []:
        if isinstance(item, dict) and item.get("url"):
            urls.append(rewrite_media_urls(item["url"]))
    if not urls and isinstance(data.get("result"), dict):
        url = data["result"].get("url")
        if url:
            urls.append(rewrite_media_urls(url))
    out["urls"] = urls
    history_update(sess["u"], "image", task_id, data.get("status"), urls)
    return out


@app.post("/api/video")
async def create_video(prompt: str = Form(...),
                       duration: int = Form(10),
                       aspect_ratio: str = Form("9:16"),
                       images: list[UploadFile] = File(default=[]),
                       image: UploadFile | None = File(None),
                       sess: dict = Depends(require_approved)):
    if not prompt.strip():
        raise HTTPException(400, "Prompt kosong")
    duration = max(4, min(30, int(duration)))
    ensure_account_available()
    refs = await read_reference_images(images, image)
    payload = {"prompt": prompt.strip(), "model": "muse-video",
               "duration": duration, "aspect_ratio": aspect_ratio or "9:16"}
    if refs:
        payload["images"] = refs
    data = api_call("POST", "/v1/videos", timeout=60, json=payload)
    record_usage(sess.get("u"), "video", prompt[:80],
                 key=f"hist:{data.get('task_id') or data.get('id')}")
    history_record_start(sess["u"], "video", prompt,
                         data.get("task_id") or data.get("id"))
    return {"task_id": data.get("task_id") or data.get("id"),
            "status": data.get("status", "queued")}


@app.get("/api/video/{task_id}")
def video_status(task_id: str, sess: dict = Depends(require_approved)):
    _check_task_access(sess, task_id)
    data = api_call("GET", f"/v1/videos/{task_id}", timeout=30)
    url = data.get("url") or (data.get("video") or {}).get("url")
    out_url = rewrite_media_urls(url) if url else None
    history_update(sess["u"], "video", task_id, data.get("status"),
                   [out_url] if out_url else [])
    return {"task_id": task_id, "status": data.get("status"),
            "progress": data.get("progress"),
            "error": friendly_error(str(data.get("error") or "")) or None,
            "url": out_url}


@app.post("/api/task/{task_id}/cancel")
def cancel_task(task_id: str, sess: dict = Depends(require_approved)):
    # Stop Proses: endpoint cancel generik di muse2api
    try:
        api_call("POST", f"/admin/tasks/{task_id}/cancel", timeout=30)
    except HTTPException:
        api_call("POST", f"/v1/videos/{task_id}/cancel", timeout=30)
    return {"ok": True, "status": "cancelled"}



# --- Thumbnail/poster video -------------------------------------------------
THUMB_DIR = os.path.join(DATA_DIR, "thumbnails")
_THUMB_LOCK = threading.Lock()
_VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".m4v"}


def _check_media_access(sess: dict, name: str) -> None:
    """Cek kepemilikan file media (dipakai /media dan /thumb)."""
    if sess.get("admin"):
        return
    with _LOCK:
        for _h in load_history():
            if name in (_h.get("files") or []) and not _owns(sess, _h):
                raise HTTPException(404, "Media tidak ditemukan")
    import storyboard as _sb_mod
    for _sb in _sb_mod.list_storyboards():
        _files = [e.get("media_filename") for e in _sb.get("episodes") or []]
        _files.append(f"serial_{_sb['id']}.mp4")
        if name in _files and not _owns(sess, _sb):
            raise HTTPException(404, "Media tidak ditemukan")


def _make_thumbnail(src_path: str) -> str | None:
    """Buat poster JPG dari frame ~detik ke-1 (fallback frame awal).

    Hasil di-cache di data/thumbnails/ berdasarkan path+mtime+ukuran
    sumber, jadi tidak dibuat ulang tiap request. Gagal -> None,
    pemanggil menampilkan poster kosong, generate/riwayat tidak ikut gagal.
    """
    import subprocess
    try:
        st = os.stat(src_path)
    except OSError:
        return None
    key = hashlib.sha256(
        f"{os.path.abspath(src_path)}|{st.st_mtime_ns}|{st.st_size}"
        .encode()).hexdigest()[:32]
    out = os.path.join(THUMB_DIR, f"{key}.jpg")
    if os.path.isfile(out) and os.path.getsize(out) > 0:
        return out
    with _THUMB_LOCK:
        if os.path.isfile(out) and os.path.getsize(out) > 0:
            return out
        os.makedirs(THUMB_DIR, exist_ok=True)
        tmp = out + f".tmp{os.getpid()}.jpg"
        for seek in ("1", "0"):
            try:
                r = subprocess.run(
                    ["ffmpeg", "-nostdin", "-v", "error", "-ss", seek,
                     "-i", src_path, "-frames:v", "1",
                     "-vf", "scale='min(480,iw)':-2", "-q:v", "4",
                     "-y", tmp],
                    capture_output=True, timeout=60)
            except Exception as exc:  # ffmpeg hilang/timeout: poster kosong
                log.warning("thumbnail gagal untuk %s: %s", src_path, exc)
                return None
            if r.returncode == 0 and os.path.isfile(tmp) \
                    and os.path.getsize(tmp) > 0:
                os.replace(tmp, out)
                return out
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None


def _thumb_response(src_path: str):
    thumb = _make_thumbnail(src_path)
    if not thumb:
        raise HTTPException(404, "Thumbnail tidak tersedia")
    return FileResponse(
        thumb, media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"})


@app.get("/thumb/{name}")
def media_thumb(name: str, sess: dict = Depends(require_approved)):
    """Poster untuk video di /media/{name}; cek owner sama seperti /media."""
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Nama file tidak valid")
    if os.path.splitext(name)[1].lower() not in _VIDEO_EXTS:
        raise HTTPException(404, "Thumbnail tidak tersedia")
    _check_media_access(sess, name)
    local_path = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(local_path):
        raise HTTPException(404, "Media tidak ditemukan")
    return _thumb_response(local_path)


@app.get("/media/{name}")
def media_proxy(name: str, request: Request,
                sess: dict = Depends(require_approved)):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Nama file tidak valid")
    _check_media_access(sess, name)
    # File lokal disajikan langsung: FileResponse mendukung HTTP Range
    # (206) + Content-Length, wajib agar Safari iOS mau memutar video.
    import mimetypes
    local_path = os.path.join(CFG.media_dir, name)
    if os.path.isfile(local_path):
        media_type = (mimetypes.guess_type(name)[0]
                      or "application/octet-stream")
        return FileResponse(
            local_path, media_type=media_type,
            headers={"Content-Disposition": f'inline; filename="{name}"',
                     "Cache-Control": "private, max-age=3600"})
    # Fallback proxy: teruskan Range agar Safari tetap bisa seek/preview.
    headers = api_headers()
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]
    try:
        upstream = requests.get(f"{API_BASE}/v1/media/{name}",
                                headers=headers, stream=True, timeout=60,
                                proxies={"http": None, "https": None})
    except requests.RequestException as exc:
        raise HTTPException(502, f"Media tidak terjangkau: {exc}") from exc
    if upstream.status_code not in (200, 206):
        raise HTTPException(upstream.status_code, "Media tidak ditemukan")
    resp_headers = {"Content-Disposition": f'inline; filename="{name}"',
                    "Cache-Control": "private, max-age=3600",
                    "Accept-Ranges": upstream.headers.get(
                        "accept-ranges", "bytes")}
    for _h in ("content-range", "content-length"):
        if upstream.headers.get(_h):
            resp_headers[_h.title()] = upstream.headers[_h]
    return StreamingResponse(
        upstream.iter_content(chunk_size=65536),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type",
                                        "application/octet-stream"),
        headers=resp_headers)


# --------------------------------------------------------------------------
# Status, akun, IP, email baru
# --------------------------------------------------------------------------
_SAFE_ACCOUNT_KEYS = ("id", "label", "enabled", "healthy", "status", "cookie_count",
                      "essential_ok", "video_24h_count", "expires_at")


@app.get("/api/status")
def server_status(sess: dict = Depends(require_admin)):
    data = api_call("GET", "/admin/status", timeout=20)
    accounts = []
    for acc in data.get("accounts") or []:
        if isinstance(acc, dict):
            accounts.append({k: acc.get(k) for k in _SAFE_ACCOUNT_KEYS
                             if k in acc})
    return {
        "stats": data.get("stats") or {},
        "accounts": accounts,
        "media_count": data.get("media_count"),
        "browser_running": data.get("browser_running"),
        "queue": data.get("generation_queue") or {},
    }


@app.get("/api/admin/accounts/region-blocked")
def admin_region_blocked(_: dict = Depends(require_admin)):
    """Daftar saran hapus: akun kena blokir/batasan region."""
    return api_call("GET", "/admin/accounts/region-blocked", timeout=20)


@app.post("/api/admin/accounts/region-blocked/delete-all")
def admin_delete_all_region_blocked(_: dict = Depends(require_admin)):
    """Hapus semua akun di daftar saran hapus (blokir region) sekaligus."""
    return api_call("POST", "/admin/accounts/region-blocked/delete-all",
                    timeout=60)


@app.post("/api/admin/accounts/delete-all")
def admin_delete_all_accounts(_: dict = Depends(require_admin)):
    """Hapus SEMUA akun di pool sekaligus (destruktif; konfirmasi di UI)."""
    return api_call("POST", "/admin/accounts/delete-all", timeout=120)


@app.post("/api/admin/accounts/{account_id}/ignore-region-blocked")
def admin_ignore_region_blocked(account_id: str,
                                _: dict = Depends(require_admin)):
    return api_call("POST",
                    f"/admin/accounts/{account_id}/clear-region-blocked",
                    timeout=20)


@app.delete("/api/admin/accounts/{account_id}")
def admin_delete_account(account_id: str, _: dict = Depends(require_admin)):
    return api_call("DELETE", f"/admin/accounts/{account_id}", timeout=20)


def external_proxies() -> dict:
    """Proxy runtime untuk panggilan keluar (service systemd tidak mewarisi
    env proxy dari tool; ensure_up.sh menyegarkan file ini tiap 10 menit)."""
    # File .proxy_env disegarkan recovery cron; kredensial runtime berotasi,
    # jadi file selalu didahulukan daripada env proses yang bisa basi.
    # Relay lokal (deploy-local/http_proxy_relay.py) memegang kredensial
    # proxy runtime; service systemd memakai relay tanpa auth.
    import socket as _socket
    # Proton VPN egress didahulukan: SOCKS5 lokal dari openvpn2socks.
    try:
        with _socket.create_connection(("127.0.0.1", 18081), timeout=1):
            return {"http": "socks5h://127.0.0.1:18081",
                    "https": "socks5h://127.0.0.1:18081"}
    except OSError:
        pass
    try:
        with _socket.create_connection(("127.0.0.1", 18080), timeout=1):
            return {"http": "http://127.0.0.1:18080",
                    "https": "http://127.0.0.1:18080"}
    except OSError:
        pass
    try:
        raw = pathlib.Path(
            BASE_DIR, "deploy-local", ".proxy_env").read_text().strip()
    except OSError:
        raw = ""
    if not raw:
        raw = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
    return {"http": raw, "https": raw} if raw else {}


@app.get("/api/ip")
def server_ip(sess: dict = Depends(require_approved)):
    info = _fetch_ip_info()
    if info.get("ip"):
        return info
    return {"ip": None, "location": "", "isp": "",
            "message": "IP server tidak bisa dicek saat ini (jaringan keluar "
                       "server terhalang). Di VPS biasa fitur ini langsung jalan."}


@app.post("/api/email/new")
def new_email(local_part: str = Form(""),
              sess: dict = Depends(require_admin)):
    local = re.sub(r"[^A-Za-z0-9._-]", "", (local_part or "").strip())[:40]
    try:
        from auto_login import TempMailClient
        client = TempMailClient()
        client.session.proxies.update(external_proxies())
        result = client.create_inbox(local_part=local)
    except Exception as exc:  # noqa: BLE001 - tampilkan sebagai error ramah
        raise HTTPException(
            502, "Gagal membuat email baru di mail.xzm.web.id "
                 f"(jaringan keluar server mungkin terhalang): {exc}") from exc
    address = ""
    if isinstance(result, dict):
        address = str(result.get("address") or result.get("email") or "")
        if not address and result.get("localPart") and result.get("domain"):
            address = f"{result['localPart']}@{result['domain']}"
    if not address:
        raise HTTPException(502, "Layanan email tidak mengembalikan alamat")
    return {"address": address}


_INBOX_ADDRESS_RE = re.compile(
    r"^[A-Za-z0-9._%+\-]{1,64}@([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)$")


def _validate_inbox_address(address: str) -> str:
    """Validasi alamat inbox: format email + domain xzm.web.id saja.

    Agar endpoint ini tidak jadi proxy inbox sembarang, domain di luar
    xzm.web.id (dan subdomainnya) ditolak.
    """
    addr = (address or "").strip()
    m = _INBOX_ADDRESS_RE.match(addr)
    if not m:
        raise HTTPException(400, "Alamat email tidak valid. "
                                 "Contoh: nama@xzm.web.id")
    domain = m.group(1).lower()
    if domain != "xzm.web.id" and not domain.endswith(".xzm.web.id"):
        raise HTTPException(400, "Inbox hanya bisa dicek untuk alamat "
                                 "@xzm.web.id.")
    local = addr.rsplit("@", 1)[0]
    return f"{local}@{domain}"


def _strip_html_tags(text: str) -> str:
    import html as _html
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|tr|li|h[1-6])>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = _html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _normalize_inbox_message(raw) -> dict:
    """Normalisasi satu pesan mail.xzm.web.id ke bentuk tetap untuk UI."""
    if not isinstance(raw, dict):
        raw = {"body": str(raw)}
    sender = (raw.get("from") or raw.get("sender")
              or raw.get("from_address") or raw.get("fromAddress") or "")
    if isinstance(sender, dict):
        name = str(sender.get("name") or "").strip()
        addr = str(sender.get("address") or sender.get("email") or "").strip()
        sender = f"{name} <{addr}>" if name and addr else (addr or name)
    body = (raw.get("body") or raw.get("text") or raw.get("plain")
            or raw.get("textBody") or raw.get("text_body") or "")
    if not body:
        html_body = raw.get("html") or raw.get("htmlBody") or raw.get("html_body") or ""
        body = _strip_html_tags(str(html_body)) if html_body else ""
    elif re.search(r"<[a-zA-Z][^>]*>", str(body)):
        body = _strip_html_tags(str(body))
    received = (raw.get("received_at") or raw.get("receivedAt")
                or raw.get("date") or raw.get("timestamp")
                or raw.get("created_at") or raw.get("createdAt") or "")
    return {
        "id": str(raw.get("id") or raw.get("message_id")
                  or raw.get("messageId") or ""),
        "from": str(sender),
        "subject": str(raw.get("subject") or raw.get("title") or ""),
        "body": str(body)[:20000],
        "received_at": received,
    }


def _inbox_sort_key(msg: dict) -> float:
    """Kunci urut terbaru-dulu dari received_at (epoch atau ISO)."""
    val = msg.get("received_at")
    if isinstance(val, (int, float)):
        return float(val) / 1000.0 if val > 1e12 else float(val)
    text = str(val or "").strip()
    if not text:
        return 0.0
    try:
        return float(text) / 1000.0 if float(text) > 1e12 else float(text)
    except ValueError:
        pass
    try:
        from datetime import datetime
        return datetime.fromisoformat(
            text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


@app.get("/api/email/inbox")
def email_inbox(address: str = "",
                sess: dict = Depends(require_admin)):
    addr = _validate_inbox_address(address)
    try:
        from auto_login import TempMailClient
        client = TempMailClient()
        client.session.proxies.update(external_proxies())
        raw_messages = client.get_messages(addr)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - tampilkan sebagai error ramah
        raise HTTPException(
            502, "Gagal mengambil inbox dari mail.xzm.web.id "
                 f"(jaringan keluar server mungkin terhalang): {exc}") from exc
    messages = [_normalize_inbox_message(m) for m in (raw_messages or [])]
    messages.sort(key=_inbox_sort_key, reverse=True)
    return {"address": addr, "messages": messages[:100]}


# --------------------------------------------------------------------------
# Fitur porting bot Telegram: OTP, Storyboard, Narasi, VPN, Proxy, Drive
# --------------------------------------------------------------------------
import shutil as _shutil
import subprocess as _subprocess
import uuid as _uuid

from fastapi.responses import FileResponse

PROXIES_FILE = os.path.join(DATA_DIR, "web_proxies.json")
GDRIVE_FILE = os.path.join(DATA_DIR, "web_gdrive.json")
MAX_AUDIO_BYTES = 100 * 1024 * 1024
ALLOWED_AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".oga", ".wav", ".flac", ".aac", ".opus", ".webm", ".mp4"}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


# --- Job background generik (polling + cancel) ---------------------------
_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()


def _public_job(job: dict) -> dict:
    return {k: job.get(k) for k in
            ("id", "kind", "title", "status", "message", "progress",
             "result", "error", "created_at", "updated_at", "context")}


def _job_update(job: dict, message: str | None = None,
                progress: int | None = None) -> None:
    if message:
        job["message"] = str(message)[:500]
    if progress is not None:
        job["progress"] = max(0, min(100, int(progress)))
    job["updated_at"] = int(time.time())


def start_job(kind: str, title: str, fn, owner: str | None = None,
              context: dict | None = None) -> dict:
    job = {
        "id": "job_" + _uuid.uuid4().hex[:12],
        "kind": kind, "title": title, "status": "running",
        "message": "Memulai…", "progress": 2, "result": None, "error": None,
        "created_at": int(time.time()), "updated_at": int(time.time()),
        "cancel_event": threading.Event(), "owner": owner,
        "context": dict(context or {}),
    }
    with _JOBS_LOCK:
        # Jaga memori: buang job lama yang sudah selesai
        done = [j for j in _JOBS.values() if j["status"] != "running"]
        for old in sorted(done, key=lambda j: j["created_at"])[:-30]:
            _JOBS.pop(old["id"], None)
        _JOBS[job["id"]] = job

    def runner():
        try:
            result = fn(job)
            if job["cancel_event"].is_set():
                job["status"] = "cancelled"
                job["message"] = "Proses dihentikan."
            else:
                job["status"] = "completed"
                job["progress"] = 100
                job["result"] = result
                if isinstance(result, dict):
                    for _key in ("storyboard", "project"):
                        _proj = result.get(_key)
                        if isinstance(_proj, dict) and _proj.get("id"):
                            job["context"]["project_id"] = _proj["id"]
                            job["context"]["project_title"] = _proj.get("title")
                if not job.get("message") or job["message"] == "Memulai…":
                    job["message"] = "Selesai."
        except _JobCancelled:
            job["status"] = "cancelled"
            job["message"] = "Proses dihentikan."
        except HTTPException as exc:
            job["status"] = "failed"
            job["error"] = friendly_error(str(exc.detail)) or str(exc.detail)
            job["message"] = job["error"]
        except Exception as exc:  # noqa: BLE001
            job["status"] = "failed"
            job["error"] = friendly_error(str(exc)) or str(exc)[:500]
            job["message"] = job["error"]
        job["updated_at"] = int(time.time())

    threading.Thread(target=runner, daemon=True, name=job["id"]).start()
    return _public_job(job)


class _JobCancelled(Exception):
    pass


def _check_cancel(job: dict) -> None:
    if job["cancel_event"].is_set():
        raise _JobCancelled()



@app.get("/api/jobs/active")
def jobs_active(sess: dict = Depends(require_approved)):
    """Pekerjaan milik sesi ini yang sedang berjalan / baru selesai.

    Dipakai UI setelah refresh halaman untuk memulihkan tampilan proses
    (generate gambar/video, render storyboard/narasi, analisa TXT, OTP,
    dsb.) tanpa menampilkan pekerjaan milik pengguna lain. Admin pun
    hanya melihat pekerjaannya sendiri di sini.
    """
    me = sess.get("u")
    now = int(time.time())
    recent = now - 600  # baru selesai <=10 menit ikut dilaporkan
    _refresh_pending_history(sess)
    with _JOBS_LOCK:
        jobs = [_public_job(j) for j in _JOBS.values()
                if j.get("owner") == me and (
                    j.get("status") == "running"
                    or (j.get("updated_at") or 0) >= recent)]
    jobs.sort(key=lambda j: j.get("created_at") or 0, reverse=True)
    with _LOCK:
        history = [dict(i) for i in load_history() if i.get("owner") == me]
    tasks = []
    for i in history:
        status = i.get("status")
        active = status not in ("completed", "failed", "cancelled", "error")
        finished_at = i.get("completed_at") or i.get("created_at") or 0
        if active or finished_at >= recent:
            tasks.append({
                "id": i.get("id"), "task_id": i.get("task_id"),
                "kind": i.get("kind"), "title": (i.get("prompt") or "")[:120],
                "status": status, "urls": i.get("urls") or [],
                "error": i.get("error"), "created_at": i.get("created_at"),
                "completed_at": i.get("completed_at"),
                "context": {"page": "video" if i.get("kind") == "video"
                            else "image"},
            })
    tasks.sort(key=lambda t: t.get("created_at") or 0, reverse=True)
    projects = []
    try:
        import storyboard as _sb
        for sb in _sb.list_storyboards():
            eps = sb.get("episodes") or []
            if sb.get("owner") == me and any(
                    e.get("status") == "rendering" for e in eps):
                projects.append({
                    "kind": "storyboard", "id": sb.get("id"),
                    "title": sb.get("title"), "status": "rendering",
                    "done": sum(1 for e in eps if e.get("status") == "done"),
                    "total": len(eps),
                    "context": {"page": "storyboard",
                                "project_id": sb.get("id")}})
    except Exception:
        pass
    try:
        import narration_studio as _nar
        for proj in _nar.list_projects():
            segs = proj.get("segments") or []
            if proj.get("owner") == me and any(
                    x.get("status") == "rendering" for x in segs):
                projects.append({
                    "kind": "narration", "id": proj.get("id"),
                    "title": proj.get("title"), "status": "rendering",
                    "done": sum(1 for x in segs if x.get("status") == "done"),
                    "total": len(segs),
                    "context": {"page": "narration",
                                "project_id": proj.get("id")}})
    except Exception:
        pass
    return {"jobs": jobs, "tasks": tasks[:20], "projects": projects,
            "server_time": now}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str, sess: dict = Depends(require_approved)):
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if not job or not _owns(sess, job):
        raise HTTPException(404, "Job tidak ditemukan (mungkin server baru restart)")
    return _public_job(job)


@app.post("/api/jobs/{job_id}/cancel")
def job_cancel(job_id: str, sess: dict = Depends(require_approved)):
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if not job or not _owns(sess, job):
        raise HTTPException(404, "Job tidak ditemukan")
    job["cancel_event"].set()
    task_id = job.get("task_id")
    if task_id:
        try:
            api_call("POST", f"/admin/tasks/{task_id}/cancel", timeout=15)
        except HTTPException:
            pass
    return {"ok": True, "status": "cancelling"}


def _run_video_payload(payload: dict, job: dict, label: str,
                       on_task_id=None) -> dict:
    """POST /v1/videos lalu polling sampai selesai (sama seperti bot)."""
    _check_cancel(job)
    data = api_call("POST", "/v1/videos", timeout=60, json=payload)
    task_id = data.get("task_id") or data.get("id")
    if not task_id:
        raise RuntimeError(f"Task ID tidak ditemukan dari server: {str(data)[:200]}")
    job["task_id"] = task_id
    if on_task_id:
        on_task_id(task_id)
    _job_update(job, f"{label} sedang diproses di muse.ai…", 10)
    deadline = time.time() + max(1800, CFG.video_timeout * 2)
    while time.time() < deadline:
        if job["cancel_event"].wait(5):
            try:
                api_call("POST", f"/admin/tasks/{task_id}/cancel", timeout=15)
            except HTTPException:
                pass
            raise _JobCancelled()
        st = api_call("GET", f"/v1/videos/{task_id}", timeout=30)
        status = st.get("status")
        prog = st.get("progress")
        if isinstance(prog, (int, float)):
            _job_update(job, f"{label}: {status} ({int(prog)}%)",
                        10 + int(prog) * 85 // 100)
        if status in ("completed", "succeeded"):
            return st
        if status == "cancelled":
            raise _JobCancelled()
        if status in ("failed", "error"):
            raise RuntimeError(friendly_error(str(st.get("error") or status))
                               or str(st.get("error") or status))
    raise RuntimeError(f"Timeout menunggu render {label}.")


def _media_filename_from_task(st: dict) -> str:
    url = st.get("url") or (st.get("video") or {}).get("url") or ""
    return os.path.basename(str(url).split("?")[0]) if url else ""


def _safe_id(value: str, what: str = "ID") -> str:
    if not SAFE_ID_RE.match(value or ""):
        raise HTTPException(400, f"{what} tidak valid")
    return value


async def _read_upload(upload: UploadFile, max_bytes: int,
                       what: str) -> bytes:
    content = await upload.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(400, f"{what} maksimal {max_bytes // (1024 * 1024)} MB")
    if not content:
        raise HTTPException(400, f"{what} kosong")
    return content


def _apply_external_proxy_env() -> None:
    """Di runtime ini egress systemd terintersep; pakai proxy runtime yang
    disegarkan ensure_up.sh supaya TempMail/IP/Drive bisa keluar. Di VPS
    biasa file itu tidak ada dan ini no-op."""
    proxies = external_proxies()
    raw = proxies.get("https") if proxies else ""
    if raw:
        os.environ["https_proxy"] = raw
        os.environ["http_proxy"] = raw
        os.environ["NO_PROXY"] = "127.0.0.1,localhost"
        # Proxy runtime mem-MITM TLS dengan CA khusus; requests (certifi)
        # perlu diarahkan ke bundle CA sistem runtime bila ada.
        for _ca in ("/run/hatch/egress-tls/ca-bundle.pem",):
            if os.path.isfile(_ca):
                os.environ.setdefault("REQUESTS_CA_BUNDLE", _ca)
                os.environ.setdefault("SSL_CERT_FILE", _ca)
        os.environ["no_proxy"] = "127.0.0.1,localhost"


# --- Login Akun (OTP) ------------------------------------------------------
class OtpLoginIn(BaseModel):
    emails: str
    label: str = ""


@app.post("/api/otp/login")
def otp_login(req: OtpLoginIn, sess: dict = Depends(require_admin)):
    emails: list[str] = []
    for m in EMAIL_RE.findall(req.emails or ""):
        if m.lower() not in [e.lower() for e in emails]:
            emails.append(m)
    if not emails:
        raise HTTPException(400, "Masukkan minimal 1 alamat email yang valid")
    if len(emails) > 20:
        raise HTTPException(400, "Maksimal 20 email sekali jalan")

    def work(job):
        from auto_login import auto_login_muse
        _apply_external_proxy_env()
        results = []
        for idx, email in enumerate(emails, 1):
            _check_cancel(job)
            _job_update(job, f"Login {email} ({idx}/{len(emails)})…",
                        int((idx - 1) * 100 / len(emails)) + 2)
            try:
                res = auto_login_muse(
                    email=email,
                    label=(req.label.strip() or None) if len(emails) == 1 else None,
                    progress_cb=lambda m, e=email, i=idx: _job_update(
                        job, f"{e}: {m}",
                        int((i - 1) * 100 / len(emails)) + 5),
                )
                acc = res.get("account") or {}
                results.append({
                    "email": email, "ok": True,
                    "label": res.get("label"),
                    "cookie_count": res.get("cookie_count"),
                    "account_id": acc.get("id"),
                })
            except Exception as exc:  # noqa: BLE001
                if job["cancel_event"].is_set():
                    raise _JobCancelled() from exc
                results.append({"email": email, "ok": False,
                                "error": friendly_error(str(exc)) or str(exc)[:400]})
        ok = sum(1 for r in results if r["ok"])
        _job_update(job, f"Selesai: {ok}/{len(emails)} akun berhasil login.", 100)
        return {"results": results, "ok_count": ok, "total": len(emails)}

    return start_job("otp_login", f"Login OTP {len(emails)} email", work,
                     owner=sess.get("u"), context={"page": "otp"})


# --- Storyboard / Serial ---------------------------------------------------
# --- Kepemilikan proyek (storyboard & narasi) -------------------------------
# Setiap proyek web punya field "owner" = sess["u"] pembuatnya
# ("voucher:<id>" / username admin / username user lama). Proyek lama
# tanpa owner dianggap milik admin. Admin boleh mengakses semua proyek
# (pengawasan); pemakai lain hanya miliknya, proyek orang lain = 404.
def _owns(sess: dict, obj: dict | None) -> bool:
    if not obj:
        return False
    if sess.get("admin"):
        return True
    return bool(obj.get("owner")) and obj.get("owner") == sess.get("u")


def _get_sb_or_404(sess: dict, sb_id: str) -> dict:
    import storyboard
    sb = storyboard.get_storyboard(_safe_id(sb_id, "ID storyboard"))
    if not _owns(sess, sb):
        raise HTTPException(404, "Storyboard tidak ditemukan")
    return sb


def _get_proj_or_404(sess: dict, proj_id: str) -> dict:
    import narration_studio
    proj = narration_studio.get_project(_safe_id(proj_id, "ID proyek"))
    if not _owns(sess, proj):
        raise HTTPException(404, "Proyek narasi tidak ditemukan")
    return proj


def _public_storyboard(sb: dict) -> dict:
    eps = []
    for e in sb.get("episodes") or []:
        fn = e.get("media_filename") or ""
        eps.append({
            "num": e.get("num"), "title": e.get("title"),
            "prompt": e.get("prompt"), "summary": e.get("summary"),
            "dialog": e.get("dialog") or "",
            "duration": e.get("duration"),
            "status": e.get("status") or "pending",
            "last_error": e.get("last_error") or "",
            "url": f"/media/{fn}" if fn else None,
        })
    merged = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "data", "storyboards", "merged", f"{sb['id']}_full.mp4")
    return {
        "id": sb["id"], "title": sb.get("title"), "style": sb.get("style"),
        "synopsis": sb.get("synopsis") or "",
        "source": sb.get("source") or "",
        "characters": sb.get("characters"),
        "aspect_ratio": sb.get("aspect_ratio"), "duration": sb.get("duration"),
        "transition": sb.get("transition") or "new",
        "edit_transition": sb.get("edit_transition") or "crossfade",
        "speech_qc": bool(sb.get("speech_qc")),
        "ref_count": len(sb.get("ref_images") or []),
        "episodes": eps,
        "done_count": sum(1 for e in eps if e["status"] == "done"),
        "merged_url": (f"/api/storyboard/{sb['id']}/download"
                       if os.path.isfile(merged) else None),
        "created_at": sb.get("created_at"), "updated_at": sb.get("updated_at"),
        "owner": sb.get("owner") or "admin (lama)",
    }


@app.get("/api/storyboard")
def storyboard_list(sess: dict = Depends(require_approved)):
    import storyboard
    return {"storyboards": [_public_storyboard(sb)
                             for sb in storyboard.list_storyboards()
                             if _owns(sess, sb)]}


class StoryboardCreateIn(BaseModel):
    mode: str = "manual"          # manual | ai
    title: str = ""
    episodes_text: str = ""
    premise: str = ""
    num_episodes: int = 4
    duration: int = 10
    aspect_ratio: str = "16:9"
    style: str = ""
    characters: str = ""
    transition: str = "new"
    video_style: str = ""
    genre: str = ""
    style_custom: str = ""


@app.post("/api/storyboard")
def storyboard_create(req: StoryboardCreateIn,
                      sess: dict = Depends(require_approved)):
    import storyboard
    if req.mode == "ai":
        if not req.premise.strip():
            raise HTTPException(400, "Premis/ide cerita kosong")
        ensure_account_available()

        def work(job):
            _job_update(job, "Muse AI sedang menyusun storyboard…", 20)
            sb = storyboard.generate_storyboard_via_muse(
                API_BASE, api_headers(), req.premise.strip(),
                num_episodes=max(2, min(12, req.num_episodes)),
                duration=max(4, min(30, req.duration)),
                aspect_ratio=req.aspect_ratio or "16:9",
                video_style=req.video_style.strip()[:120],
                genre=req.genre.strip()[:80],
                style_custom=req.style_custom.strip()[:300],
                timeout=CFG.chat_timeout + 60)
            if req.transition in ("new", "lastframe", "extend"):
                sb["transition"] = req.transition
            sb["owner"] = sess.get("u")
            storyboard.save_storyboard(sb)
            _job_update(job, f"Storyboard “{sb.get('title')}” siap.", 100)
            return {"storyboard": _public_storyboard(sb)}

        record_usage(sess.get("u"), "storyboard_ai",
                     ("AI: " + req.premise.strip())[:80])
        return start_job("storyboard_ai", "Buat Storyboard dengan AI", work,
                         owner=sess.get("u"),
                         context={"page": "storyboard"})
    try:
        sb = storyboard.create_manual_storyboard(
            title=req.title, episodes_text=req.episodes_text,
            duration=req.duration, aspect_ratio=req.aspect_ratio,
            style=req.style, characters=req.characters,
            transition=req.transition)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    sb["owner"] = sess.get("u")
    storyboard.save_storyboard(sb)
    return {"storyboard": _public_storyboard(sb)}


MAX_TXT_UPLOAD_BYTES = 1 * 1024 * 1024


@app.post("/api/storyboard/upload-txt")
async def storyboard_upload_txt(
        file: UploadFile = File(...),
        title: str = Form(""),
        duration: int = Form(0),
        aspect_ratio: str = Form(""),
        transition: str = Form(""),
        sess: dict = Depends(require_approved)):
    """Unggah file .txt storyboard bebas; AI menganalisa & menyusunnya
    menjadi proyek storyboard siap render milik pengunggah."""
    import storyboard
    filename = (file.filename or "").strip()
    if not filename.lower().endswith(".txt"):
        raise HTTPException(400, "File harus berformat .txt")
    content = await _read_upload(file, MAX_TXT_UPLOAD_BYTES, "File TXT")
    if b"\x00" in content:
        raise HTTPException(400, "File itu bukan teks biasa (terdeteksi biner). "
                                 "Unggah file .txt berisi storyboard.")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1")
    text = text.strip()
    if len(text) < 20:
        raise HTTPException(400, "Isi file TXT terlalu pendek/kosong. "
                                 "Tulis storyboard, naskah, atau daftar scene dulu.")
    ensure_account_available()
    # Judul kosong: AI yang menentukan judul dari isi teks.
    title_hint = title.strip()
    truncated_note = (" Teks sangat panjang, yang dianalisa 60.000 karakter pertama."
                      if len(text) > storyboard.MAX_TXT_ANALYZE_CHARS else "")

    def work(job):
        _job_update(job, "AI sedang menganalisa file TXT dan menyusun storyboard…", 20)
        sb = storyboard.analyze_txt_storyboard(
            API_BASE, api_headers(), text,
            title_hint=title_hint,
            duration=duration or None,
            aspect_ratio=aspect_ratio,
            transition=transition,
            timeout=CFG.chat_timeout + 120)
        sb["owner"] = sess.get("u")
        storyboard.save_storyboard(sb)
        _job_update(
            job,
            f"Storyboard “{sb.get('title')}” siap: {len(sb.get('episodes') or [])} "
            f"episode tersusun dan siap dirender.{truncated_note}", 100)
        return {"storyboard": _public_storyboard(sb)}

    record_usage(sess.get("u"), "storyboard_ai",
                 ("TXT: " + (title_hint or filename))[:80])
    return start_job("storyboard_txt", "Analisa Storyboard dari File TXT", work,
                     owner=sess.get("u"), context={"page": "storyboard"})


@app.get("/api/storyboard/{sb_id}")
def storyboard_get(sb_id: str, sess: dict = Depends(require_approved)):
    import storyboard
    sb = _get_sb_or_404(sess, sb_id)
    return {"storyboard": _public_storyboard(sb)}


@app.delete("/api/storyboard/{sb_id}")
def storyboard_delete(sb_id: str, sess: dict = Depends(require_approved)):
    import storyboard
    sb = _get_sb_or_404(sess, sb_id)
    if not storyboard.delete_storyboard(sb["id"]):
        raise HTTPException(404, "Storyboard tidak ditemukan")
    return {"ok": True}


class StoryboardMetaIn(BaseModel):
    title: str | None = None
    style: str | None = None
    characters: str | None = None
    transition: str | None = None
    edit_transition: str | None = None
    speech_qc: bool | None = None
    duration: int | None = None
    aspect_ratio: str | None = None


@app.patch("/api/storyboard/{sb_id}")
def storyboard_patch(sb_id: str, req: StoryboardMetaIn,
                     sess: dict = Depends(require_approved)):
    import storyboard
    sb = _get_sb_or_404(sess, sb_id)
    data = req.model_dump(exclude_none=True)
    if data.get("transition") not in (None, "new", "lastframe", "extend"):
        raise HTTPException(400, "Transisi AI tidak dikenal")
    if data.get("edit_transition") not in (None, "crossfade", "fadeblack", "cut"):
        raise HTTPException(400, "Transisi edit tidak dikenal")
    if "duration" in data:
        data["duration"] = max(4, min(30, int(data["duration"])))
    sb.update(data)
    storyboard.save_storyboard(sb)
    return {"storyboard": _public_storyboard(sb)}


class EpisodeEditIn(BaseModel):
    title: str | None = None
    prompt: str | None = None


@app.patch("/api/storyboard/{sb_id}/episodes/{ep_num}")
def storyboard_episode_patch(sb_id: str, ep_num: int, req: EpisodeEditIn,
                             sess: dict = Depends(require_approved)):
    import storyboard
    sb = _get_sb_or_404(sess, sb_id)
    ep = next((e for e in sb.get("episodes") or [] if e.get("num") == ep_num), None)
    if not ep:
        raise HTTPException(404, f"Episode {ep_num} tidak ditemukan")
    if req.title is not None:
        ep["title"] = req.title.strip()[:80] or ep.get("title")
    if req.prompt is not None:
        if not req.prompt.strip():
            raise HTTPException(400, "Prompt episode kosong")
        ep["prompt"] = req.prompt.strip()
        ep["summary"] = req.prompt.strip()[:160]
    storyboard.save_storyboard(sb)
    return {"storyboard": _public_storyboard(sb)}


class EpisodeAddIn(BaseModel):
    mode: str = "ai"              # ai | manual
    title: str = ""
    prompt: str = ""
    instruction: str = ""


@app.post("/api/storyboard/{sb_id}/episodes")
def storyboard_episode_add(sb_id: str, req: EpisodeAddIn,
                           sess: dict = Depends(require_approved)):
    import storyboard
    sb = _get_sb_or_404(sess, sb_id)
    sb_id = sb["id"]
    if req.mode == "manual":
        if not req.prompt.strip():
            raise HTTPException(400, "Prompt episode kosong")
        eps = list(sb.get("episodes") or [])
        num = (max((e.get("num", 0) for e in eps), default=0)) + 1
        eps.append({"num": num, "title": req.title.strip()[:80] or f"Episode {num}",
                    "prompt": req.prompt.strip(),
                    "summary": req.prompt.strip()[:160], "status": "pending",
                    "task_id": "", "media_filename": ""})
        sb["episodes"] = eps
        storyboard.save_storyboard(sb)
        return {"storyboard": _public_storyboard(sb)}
    ensure_account_available()

    def work(job):
        _job_update(job, "Muse AI menyusun episode lanjutan…", 30)
        sb2, ep = storyboard.append_episode_via_muse(
            API_BASE, api_headers(), sb_id, instruction=req.instruction,
            timeout=CFG.chat_timeout + 60)
        _job_update(job, f"Episode {ep['num']} ditambahkan.", 100)
        return {"storyboard": _public_storyboard(sb2)}

    return start_job("storyboard_add_ep", "Tambah Episode (AI)", work,
                         owner=sess.get("u"),
                         context={"page": "storyboard", "project_id": sb_id})


@app.post("/api/storyboard/{sb_id}/ref")
async def storyboard_ref_upload(sb_id: str,
                                image: UploadFile = File(...),
                                sess: dict = Depends(require_approved)):
    import storyboard
    sb_id = _get_sb_or_404(sess, sb_id)["id"]
    ctype = (image.content_type or "").split(";")[0].strip().lower()
    ext = {"image/jpeg": ".jpg", "image/png": ".png",
           "image/webp": ".webp"}.get(ctype)
    if not ext:
        raise HTTPException(400, "Foto referensi harus JPG/PNG/WebP")
    content = await _read_upload(image, MAX_UPLOAD_BYTES, "Foto referensi")
    sb = storyboard.add_ref_image(sb_id, content, ext)
    return {"storyboard": _public_storyboard(sb)}


@app.delete("/api/storyboard/{sb_id}/ref")
def storyboard_ref_clear(sb_id: str, sess: dict = Depends(require_approved)):
    import storyboard
    sb = storyboard.clear_ref_images(_get_sb_or_404(sess, sb_id)["id"])
    if not sb:
        raise HTTPException(404, "Storyboard tidak ditemukan")
    return {"storyboard": _public_storyboard(sb)}


def _render_sb_episode(sb_id: str, ep_num: int, job: dict) -> bool:
    import storyboard
    sb = storyboard.get_storyboard(sb_id)
    if not sb:
        raise RuntimeError("Storyboard tidak ditemukan")
    ep = next((e for e in sb.get("episodes") or [] if e.get("num") == ep_num), None)
    if not ep:
        raise RuntimeError(f"Episode {ep_num} tidak ditemukan")
    ep["status"] = "rendering"
    ep["last_error"] = ""
    storyboard.save_storyboard(sb)
    try:
        payload = storyboard.build_episode_payload(sb, ep_num)

        def _save_tid(tid):
            ep["task_id"] = tid
            storyboard.save_storyboard(sb)
            record_usage(sb.get("owner") or WEB_ADMIN_USERNAME,
                         "storyboard_render",
                         f"{sb.get('title') or ''} Ep {ep_num}",
                         key=f"sb:{sb_id}:{ep_num}:{tid}")

        st = _run_video_payload(payload, job, f"Episode {ep_num}", _save_tid)
        # Kunci akun yang berhasil merender sebagai akun storyboard ini,
        # supaya episode berikutnya diusahakan akun yang sama.
        acc_id = st.get("account") or ""
        if acc_id:
            ep["account_id"] = acc_id
            sb["pinned_account_id"] = acc_id
        ep["status"] = "done"
        ep["task_id"] = st.get("id") or ep.get("task_id") or ""
        ep["media_filename"] = _media_filename_from_task(st)
        storyboard.save_storyboard(sb)
        return True
    except _JobCancelled:
        ep["status"] = "pending"
        storyboard.save_storyboard(sb)
        raise
    except Exception:
        ep["status"] = "failed"
        storyboard.save_storyboard(sb)
        raise


@app.post("/api/storyboard/{sb_id}/render")
def storyboard_render(sb_id: str, ep_num: int = 0,
                      sess: dict = Depends(require_approved)):
    """ep_num=0 berarti render semua episode yang belum selesai."""
    import storyboard
    sb = _get_sb_or_404(sess, sb_id)
    sb_id = sb["id"]
    ensure_account_available()
    if ep_num:
        nums = [ep_num]
    else:
        nums = [e["num"] for e in sb.get("episodes") or []
                if e.get("status") != "done"]
    if not nums:
        raise HTTPException(400, "Semua episode sudah selesai dirender")

    def work(job):
        done = 0
        for i, num in enumerate(nums, 1):
            _check_cancel(job)
            _job_update(job, f"Merender Episode {num} ({i}/{len(nums)})…",
                        int((i - 1) * 100 / len(nums)) + 2)
            _render_sb_episode(sb_id, num, job)
            done += 1
        sb2 = storyboard.get_storyboard(sb_id)
        _job_update(job, f"Selesai merender {done} episode.", 100)
        return {"storyboard": _public_storyboard(sb2)}

    return start_job("storyboard_render",
                     f"Render Storyboard {sb.get('title') or sb_id}", work,
                     owner=sess.get("u"),
                     context={"page": "storyboard", "project_id": sb_id,
                              "project_title": sb.get("title")})


@app.post("/api/storyboard/{sb_id}/merge")
def storyboard_merge(sb_id: str, force: bool = False,
                     sess: dict = Depends(require_approved)):
    import storyboard
    sb = _get_sb_or_404(sess, sb_id)
    sb_id = sb["id"]
    done = sum(1 for e in sb.get("episodes") or [] if e.get("status") == "done")
    if done < 2:
        raise HTTPException(400, "Minimal 2 episode selesai untuk digabungkan")

    def work(job):
        _job_update(job, "Audit QC klip episode…", 10)
        audit = storyboard.audit_storyboard_clips(
            sb_id, run_speech_audit=bool(sb.get("speech_qc")) and not force,
            api_base=API_BASE, auth_headers=api_headers(),
            progress_cb=lambda m: _job_update(job, str(m)[:300], 25))
        if not force and audit.get("fail_count", 0) > 0:
            _job_update(job, "Audit menemukan klip bermasalah; "
                             "penggabungan ditunda. Render ulang atau gabung paksa.", 100)
            return {"audit": _public_audit(audit), "merged": False}
        _check_cancel(job)
        _job_update(job, "Menggabungkan episode (ffmpeg)…", 55)
        out_path, count = storyboard.merge_episodes_ffmpeg(
            sb_id, transition_style=sb.get("edit_transition") or "crossfade",
            trim_bounds=audit.get("trim_bounds"),
            progress_cb=lambda m: _job_update(job, str(m)[:300], 75))
        media_name = f"serial_{sb_id}.mp4"
        os.makedirs(CFG.media_dir, exist_ok=True)
        _shutil.copy2(out_path, os.path.join(CFG.media_dir, media_name))
        _job_update(job, f"{count} episode berhasil digabungkan.", 100)
        return {"merged": True, "count": count,
                "url": f"/api/storyboard/{sb_id}/download",
                "audit": _public_audit(audit)}

    return start_job("storyboard_merge", f"Gabung Storyboard {sb.get('title')}",
                     work, owner=sess.get("u"),
                     context={"page": "storyboard", "project_id": sb_id,
                              "project_title": sb.get("title")})


@app.post("/api/storyboard/{sb_id}/audit")
def storyboard_audit(sb_id: str, sess: dict = Depends(require_approved)):
    import storyboard
    sb = _get_sb_or_404(sess, sb_id)
    sb_id = sb["id"]
    if not any(e.get("status") == "done" for e in sb.get("episodes") or []):
        raise HTTPException(400, "Belum ada episode selesai untuk diaudit")

    def work(job):
        audit = storyboard.audit_storyboard_clips(
            sb_id, run_speech_audit=bool(sb.get("speech_qc")),
            api_base=API_BASE, auth_headers=api_headers(),
            progress_cb=lambda m: _job_update(job, str(m)[:300], 50))
        _job_update(job, "Audit QC selesai.", 100)
        return {"audit": _public_audit(audit)}

    return start_job("storyboard_audit", "Audit QC Storyboard", work,
                     owner=sess.get("u"),
                     context={"page": "storyboard", "project_id": sb_id})


def _public_audit(audit: dict) -> dict:
    results = []
    for r in audit.get("results") or []:
        results.append({k: r.get(k) for k in
                        ("num", "label", "severity", "issues", "warnings",
                         "duration", "score") if k in r})
    return {"fail_count": audit.get("fail_count", 0),
            "warn_count": audit.get("warn_count", 0),
            "ok_count": audit.get("ok_count", 0),
            "results": results}


@app.get("/api/storyboard/{sb_id}/thumb")
def storyboard_thumb(sb_id: str, sess: dict = Depends(require_approved)):
    sb_id = _get_sb_or_404(sess, sb_id)["id"]
    path = os.path.join(BASE_DIR, "data", "storyboards", "merged",
                        f"{sb_id}_full.mp4")
    if not os.path.isfile(path):
        raise HTTPException(404, "Video gabungan belum ada")
    return _thumb_response(path)


@app.get("/api/storyboard/{sb_id}/download")
def storyboard_download(sb_id: str, sess: dict = Depends(require_approved)):
    sb_id = _get_sb_or_404(sess, sb_id)["id"]
    path = os.path.join(BASE_DIR, "data", "storyboards", "merged",
                        f"{sb_id}_full.mp4")
    if not os.path.isfile(path):
        raise HTTPException(404, "Video gabungan belum ada; gabungkan dulu episodenya")
    return FileResponse(path, media_type="video/mp4",
                        filename=f"serial_{sb_id}.mp4")


# --- Studio Narasi ---------------------------------------------------------
def _public_narration(proj: dict) -> dict:
    segs = []
    for s in proj.get("segments") or []:
        mixed = s.get("mixed_video") or ""
        segs.append({
            "num": s.get("num"), "kind": s.get("kind"),
            "title": s.get("title"), "duration": s.get("duration"),
            "start": s.get("start"), "end": s.get("end"),
            "transcript": s.get("transcript"), "prompt": s.get("prompt"),
            "status": s.get("status") or "pending",
            "last_error": s.get("last_error") or "",
            "url": (f"/api/narration/{proj['id']}/segments/{s.get('num')}/download"
                    if mixed and os.path.isfile(mixed) else None),
        })
    merged = os.path.join(BASE_DIR, "data", "narration", "merged",
                          f"{proj['id']}_full.mp4")
    return {
        "id": proj["id"], "title": proj.get("title"),
        "style": proj.get("style"), "characters": proj.get("characters"),
        "aspect_ratio": proj.get("aspect_ratio"),
        "ai_bg_volume": proj.get("ai_bg_volume"),
        "audio_duration": proj.get("audio_duration"),
        "edit_transition": proj.get("edit_transition") or "cut",
        "speech_qc": bool(proj.get("speech_qc")),
        "ref_count": len(proj.get("ref_images") or []),
        "segments": segs,
        "done_count": sum(1 for s in segs if s["status"] == "done"),
        "merged_url": (f"/api/narration/{proj['id']}/download"
                       if os.path.isfile(merged) else None),
        "created_at": proj.get("created_at"),
        "updated_at": proj.get("updated_at"),
        "owner": proj.get("owner") or "admin (lama)",
    }


@app.get("/api/narration")
def narration_list(sess: dict = Depends(require_approved)):
    import narration_studio
    return {"projects": [_public_narration(p)
                          for p in narration_studio.list_projects()
                          if _owns(sess, p)]}


@app.post("/api/narration")
async def narration_create(theme: str = Form(""),
                           aspect_ratio: str = Form("9:16"),
                           ai_bg_volume: float = Form(0.10),
                           audio: UploadFile = File(...),
                           sess: dict = Depends(require_approved)):
    import narration_studio
    ext = os.path.splitext(audio.filename or "")[1].lower()
    if ext not in ALLOWED_AUDIO_EXTS:
        raise HTTPException(
            400, "File audio harus MP3/M4A/OGG/WAV/FLAC/AAC/OPUS/WebM/MP4")
    content = await _read_upload(audio, MAX_AUDIO_BYTES, "File audio")
    narration_studio.ensure_dirs()
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_",
                       os.path.basename(audio.filename or "narasi"))[:60]
    audio_path = os.path.join(
        narration_studio.NAR_AUDIO_DIR,
        f"web_{int(time.time())}_{_uuid.uuid4().hex[:6]}_{safe_name}")
    with open(audio_path, "wb") as f:
        f.write(content)
    os.chmod(audio_path, 0o600)
    bg = max(0.0, min(1.0, float(ai_bg_volume)))

    def work(job):
        proj = narration_studio.create_project_from_audio(
            API_BASE, api_headers(), audio_path=audio_path, theme=theme,
            aspect_ratio=aspect_ratio or "9:16", ai_bg_volume=bg,
            timeout=CFG.chat_timeout + 60,
            progress_cb=lambda m: _job_update(job, str(m)[:400], 40))
        proj["owner"] = sess.get("u")
        narration_studio.save_project(proj)
        _job_update(job, f"Proyek “{proj.get('title')}” siap "
                         f"({len(proj.get('segments') or [])} segmen).", 100)
        return {"project": _public_narration(proj)}

    return start_job("narration_create", "Proyek Studio Narasi Baru", work,
                     owner=sess.get("u"), context={"page": "narration"})


@app.get("/api/narration/{proj_id}")
def narration_get(proj_id: str, sess: dict = Depends(require_approved)):
    import narration_studio
    proj = _get_proj_or_404(sess, proj_id)
    return {"project": _public_narration(proj)}


@app.delete("/api/narration/{proj_id}")
def narration_delete(proj_id: str, sess: dict = Depends(require_approved)):
    import narration_studio
    proj = _get_proj_or_404(sess, proj_id)
    if not narration_studio.delete_project(proj["id"]):
        raise HTTPException(404, "Proyek narasi tidak ditemukan")
    return {"ok": True}


class NarrationMetaIn(BaseModel):
    title: str | None = None
    style: str | None = None
    characters: str | None = None
    edit_transition: str | None = None
    speech_qc: bool | None = None
    ai_bg_volume: float | None = None


@app.patch("/api/narration/{proj_id}")
def narration_patch(proj_id: str, req: NarrationMetaIn,
                    sess: dict = Depends(require_approved)):
    import narration_studio
    proj = _get_proj_or_404(sess, proj_id)
    data = req.model_dump(exclude_none=True)
    if data.get("edit_transition") not in (None, "crossfade", "fadeblack", "cut"):
        raise HTTPException(400, "Transisi edit tidak dikenal")
    if "ai_bg_volume" in data:
        data["ai_bg_volume"] = max(0.0, min(1.0, float(data["ai_bg_volume"])))
    proj.update(data)
    narration_studio.save_project(proj)
    return {"project": _public_narration(proj)}


class SegmentEditIn(BaseModel):
    title: str | None = None
    prompt: str | None = None


@app.patch("/api/narration/{proj_id}/segments/{seg_num}")
def narration_segment_patch(proj_id: str, seg_num: int, req: SegmentEditIn,
                            sess: dict = Depends(require_approved)):
    import narration_studio
    proj = _get_proj_or_404(sess, proj_id)
    proj_id = proj["id"]
    seg = next((s for s in proj.get("segments") or []
                if s.get("num") == seg_num), None)
    if not seg:
        raise HTTPException(404, f"Segmen {seg_num} tidak ditemukan")
    if req.title is not None:
        seg["title"] = req.title.strip()[:80] or seg.get("title")
    if req.prompt is not None:
        if not req.prompt.strip():
            raise HTTPException(400, "Prompt segmen kosong")
        seg["prompt"] = req.prompt.strip()
    narration_studio.save_project(proj)
    return {"project": _public_narration(proj)}


class InsertIn(BaseModel):
    after_num: int
    title: str = ""
    prompt: str
    duration: int = 15


@app.post("/api/narration/{proj_id}/insert")
def narration_insert(proj_id: str, req: InsertIn,
                     sess: dict = Depends(require_approved)):
    import narration_studio
    if not req.prompt.strip():
        raise HTTPException(400, "Prompt sisipan kisah kosong")
    proj = narration_studio.insert_story_after(
        _get_proj_or_404(sess, proj_id)["id"], req.after_num, req.title,
        req.prompt, duration=req.duration)
    if not proj:
        raise HTTPException(404, "Proyek narasi tidak ditemukan")
    return {"project": _public_narration(proj)}


@app.delete("/api/narration/{proj_id}/segments/{seg_num}")
def narration_segment_delete(proj_id: str, seg_num: int,
                             sess: dict = Depends(require_approved)):
    import narration_studio
    proj_id = _get_proj_or_404(sess, proj_id)["id"]
    ok, msg = narration_studio.delete_insert_segment(proj_id, seg_num)
    if not ok:
        raise HTTPException(400, msg or "Segmen tidak bisa dihapus")
    proj = narration_studio.get_project(proj_id)
    return {"project": _public_narration(proj)}


@app.post("/api/narration/{proj_id}/ref")
async def narration_ref_upload(proj_id: str, image: UploadFile = File(...),
                               sess: dict = Depends(require_approved)):
    import narration_studio
    proj_id = _get_proj_or_404(sess, proj_id)["id"]
    ctype = (image.content_type or "").split(";")[0].strip().lower()
    ext = {"image/jpeg": ".jpg", "image/png": ".png",
           "image/webp": ".webp"}.get(ctype)
    if not ext:
        raise HTTPException(400, "Foto referensi harus JPG/PNG/WebP")
    content = await _read_upload(image, MAX_UPLOAD_BYTES, "Foto referensi")
    proj = narration_studio.add_ref_image(proj_id, content, ext)
    return {"project": _public_narration(proj)}


@app.delete("/api/narration/{proj_id}/ref")
def narration_ref_clear(proj_id: str, sess: dict = Depends(require_approved)):
    import narration_studio
    proj = narration_studio.clear_ref_images(_get_proj_or_404(sess, proj_id)["id"])
    if not proj:
        raise HTTPException(404, "Proyek narasi tidak ditemukan")
    return {"project": _public_narration(proj)}


def _render_nar_segment(proj_id: str, seg_num: int, job: dict) -> bool:
    import narration_studio
    proj = narration_studio.get_project(proj_id)
    if not proj:
        raise RuntimeError("Proyek narasi tidak ditemukan")
    seg = next((s for s in proj.get("segments") or []
                if s.get("num") == seg_num), None)
    if not seg:
        raise RuntimeError(f"Segmen {seg_num} tidak ditemukan")
    seg["status"] = "rendering"
    seg["last_error"] = ""
    narration_studio.save_project(proj)
    try:
        payload = narration_studio.build_segment_payload(proj, seg_num)

        def _save_tid(tid):
            seg["task_id"] = tid
            narration_studio.save_project(proj)
            record_usage(proj.get("owner") or WEB_ADMIN_USERNAME,
                         "narration_render",
                         f"{proj.get('title') or ''} Segmen {seg_num}",
                         key=f"nar:{proj_id}:{seg_num}:{tid}")

        st = _run_video_payload(payload, job, f"Segmen {seg_num}", _save_tid)
        raw_fn = _media_filename_from_task(st)
        raw_path = os.path.join(CFG.media_dir, raw_fn) if raw_fn else ""
        if not raw_path or not os.path.isfile(raw_path):
            url = st.get("url") or (st.get("video") or {}).get("url") or ""
            if not url:
                raise RuntimeError("Hasil render tidak berisi file video")
            if url.startswith("/"):
                url = API_BASE + url
            resp = requests.get(url, headers=api_headers(), timeout=180,
                                proxies={"http": None, "https": None}
                                if url.startswith(API_BASE) else None)
            resp.raise_for_status()
            narration_studio.ensure_dirs()
            raw_path = os.path.join(narration_studio.NAR_SEG_DIR,
                                    f"{proj_id}_raw_{seg_num}.mp4")
            with open(raw_path, "wb") as f:
                f.write(resp.content)
        _job_update(job, f"Menyelaraskan audio narasi segmen {seg_num}…", 92)
        mixed_path = narration_studio.mix_segment_audio(proj, seg, raw_path)
        seg["status"] = "done"
        seg["task_id"] = st.get("id") or seg.get("task_id") or ""
        seg["raw_filename"] = raw_fn
        seg["mixed_video"] = mixed_path
        narration_studio.save_project(proj)
        return True
    except _JobCancelled:
        seg["status"] = "pending"
        narration_studio.save_project(proj)
        raise
    except Exception:
        seg["status"] = "failed"
        narration_studio.save_project(proj)
        raise


@app.post("/api/narration/{proj_id}/render")
def narration_render(proj_id: str, seg_num: int = 0,
                     sess: dict = Depends(require_approved)):
    import narration_studio
    proj = _get_proj_or_404(sess, proj_id)
    proj_id = proj["id"]
    ensure_account_available()
    if seg_num:
        nums = [seg_num]
    else:
        nums = [s["num"] for s in proj.get("segments") or []
                if s.get("status") != "done"]
    if not nums:
        raise HTTPException(400, "Semua segmen sudah selesai dirender")

    def work(job):
        done = 0
        for i, num in enumerate(nums, 1):
            _check_cancel(job)
            _job_update(job, f"Merender segmen {num} ({i}/{len(nums)})…",
                        int((i - 1) * 100 / len(nums)) + 2)
            _render_nar_segment(proj_id, num, job)
            done += 1
        proj2 = narration_studio.get_project(proj_id)
        _job_update(job, f"Selesai merender {done} segmen.", 100)
        return {"project": _public_narration(proj2)}

    return start_job("narration_render",
                     f"Render Narasi {proj.get('title') or proj_id}", work,
                     owner=sess.get("u"),
                     context={"page": "narration", "project_id": proj_id,
                              "project_title": proj.get("title")})


@app.post("/api/narration/{proj_id}/merge")
def narration_merge(proj_id: str, force: bool = False,
                    sess: dict = Depends(require_approved)):
    import narration_studio
    proj = _get_proj_or_404(sess, proj_id)
    proj_id = proj["id"]
    done = sum(1 for s in proj.get("segments") or [] if s.get("status") == "done")
    if done < 2:
        raise HTTPException(400, "Minimal 2 segmen selesai untuk digabungkan")

    def work(job):
        _job_update(job, "Audit QC klip segmen…", 10)
        audit = narration_studio.audit_project_clips(
            proj_id, run_speech_audit=bool(proj.get("speech_qc")) and not force,
            api_base=API_BASE, auth_headers=api_headers(),
            progress_cb=lambda m: _job_update(job, str(m)[:300], 25))
        if not force and audit.get("fail_count", 0) > 0:
            _job_update(job, "Audit menemukan klip bermasalah; "
                             "penggabungan ditunda. Render ulang atau gabung paksa.", 100)
            return {"audit": _public_audit(audit), "merged": False}
        _check_cancel(job)
        _job_update(job, "Menggabungkan segmen (ffmpeg)…", 55)
        out_path, media_name, count = narration_studio.merge_project_ffmpeg(
            proj_id, transition_style=proj.get("edit_transition") or "cut",
            trim_bounds=audit.get("trim_bounds"),
            progress_cb=lambda m: _job_update(job, str(m)[:300], 75))
        _job_update(job, f"{count} segmen berhasil digabungkan.", 100)
        return {"merged": True, "count": count,
                "url": f"/api/narration/{proj_id}/download",
                "audit": _public_audit(audit)}

    return start_job("narration_merge", f"Gabung Narasi {proj.get('title')}",
                     work, owner=sess.get("u"),
                     context={"page": "narration", "project_id": proj_id,
                              "project_title": proj.get("title")})


@app.post("/api/narration/{proj_id}/audit")
def narration_audit(proj_id: str, sess: dict = Depends(require_approved)):
    import narration_studio
    proj = _get_proj_or_404(sess, proj_id)
    proj_id = proj["id"]
    if not any(s.get("status") == "done" for s in proj.get("segments") or []):
        raise HTTPException(400, "Belum ada segmen selesai untuk diaudit")

    def work(job):
        audit = narration_studio.audit_project_clips(
            proj_id, run_speech_audit=bool(proj.get("speech_qc")),
            api_base=API_BASE, auth_headers=api_headers(),
            progress_cb=lambda m: _job_update(job, str(m)[:300], 50))
        _job_update(job, "Audit QC selesai.", 100)
        return {"audit": _public_audit(audit)}

    return start_job("narration_audit", "Audit QC Narasi", work,
                     owner=sess.get("u"),
                     context={"page": "narration", "project_id": proj_id})


@app.get("/api/narration/{proj_id}/thumb")
def narration_thumb(proj_id: str, sess: dict = Depends(require_approved)):
    proj_id = _get_proj_or_404(sess, proj_id)["id"]
    path = os.path.join(BASE_DIR, "data", "narration", "merged",
                        f"{proj_id}_full.mp4")
    if not os.path.isfile(path):
        raise HTTPException(404, "Video gabungan belum ada")
    return _thumb_response(path)


@app.get("/api/narration/{proj_id}/segments/{seg_num}/thumb")
def narration_segment_thumb(proj_id: str, seg_num: int,
                            sess: dict = Depends(require_approved)):
    import narration_studio
    proj = _get_proj_or_404(sess, proj_id)
    seg = next((s for s in proj.get("segments") or []
                if s.get("num") == seg_num), None)
    mixed = (seg or {}).get("mixed_video") or ""
    seg_dir = os.path.abspath(narration_studio.NAR_SEG_DIR)
    if (not mixed or not os.path.isfile(mixed)
            or not os.path.abspath(mixed).startswith(seg_dir)):
        raise HTTPException(404, "Segmen belum selesai dirender")
    return _thumb_response(mixed)


@app.get("/api/narration/{proj_id}/download")
def narration_download(proj_id: str, sess: dict = Depends(require_approved)):
    proj_id = _get_proj_or_404(sess, proj_id)["id"]
    path = os.path.join(BASE_DIR, "data", "narration", "merged",
                        f"{proj_id}_full.mp4")
    if not os.path.isfile(path):
        raise HTTPException(404, "Video gabungan belum ada; gabungkan dulu segmennya")
    return FileResponse(path, media_type="video/mp4",
                        filename=f"narasi_{proj_id}.mp4")


@app.get("/api/narration/{proj_id}/segments/{seg_num}/download")
def narration_segment_download(proj_id: str, seg_num: int,
                               sess: dict = Depends(require_approved)):
    import narration_studio
    proj = _get_proj_or_404(sess, proj_id)
    seg = next((s for s in proj.get("segments") or []
                if s.get("num") == seg_num), None)
    mixed = (seg or {}).get("mixed_video") or ""
    seg_dir = os.path.abspath(narration_studio.NAR_SEG_DIR)
    if (not mixed or not os.path.isfile(mixed)
            or not os.path.abspath(mixed).startswith(seg_dir)):
        raise HTTPException(404, "Segmen belum selesai dirender")
    return FileResponse(mixed, media_type="video/mp4",
                        filename=f"{proj_id}_seg_{seg_num:03d}.mp4")


# --- VPN (OpenVPN) ---------------------------------------------------------
def _fetch_ip_info() -> dict:
    _apply_external_proxy_env()
    proxies = external_proxies()
    info = {"ip": None, "location": "", "isp": ""}
    try:
        resp = requests.get("https://ipwho.is/", timeout=8, proxies=proxies)
        if resp.ok:
            d = resp.json()
            if d.get("success", True) and d.get("ip"):
                info["ip"] = d["ip"]
                info["location"] = ", ".join(
                    x for x in (d.get("city"), d.get("country")) if x)
                info["isp"] = (d.get("connection") or {}).get("isp") or ""
                return info
    except requests.RequestException:
        pass
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            resp = requests.get(url, timeout=8, proxies=proxies)
            if resp.ok and resp.text.strip():
                info["ip"] = resp.text.strip()[:64]
                return info
        except requests.RequestException:
            continue
    return info


@app.get("/api/vpn/status")
def vpn_status(sess: dict = Depends(require_admin)):
    import vpn_ovpn
    up, iface = vpn_ovpn.is_connected()
    profiles = []
    for name in vpn_ovpn.list_profiles():
        path = os.path.join(vpn_ovpn.OVPN_DIR, name)
        profiles.append({
            "name": name,
            "size": os.path.getsize(path) if os.path.isfile(path) else 0,
            "has_auth": os.path.isfile(path + ".auth"),
        })
    return {
        "connected": up, "interface": iface,
        "openvpn_installed": os.path.isfile(vpn_ovpn.OVPN_BIN)
        or bool(_shutil.which("openvpn")),
        "profiles": profiles,
        "ip": _fetch_ip_info(),
        "warning": ("Menghubungkan VPN mengubah rute jaringan server dan bisa "
                    "memutus akses web/tunnel bila profilnya salah. "
                    "Pastikan profil benar sebelum menghubungkan."),
    }


@app.post("/api/vpn/profiles")
async def vpn_profile_upload(file: UploadFile = File(...),
                             username: str = Form(""),
                             password: str = Form(""),
                             sess: dict = Depends(require_admin)):
    import vpn_ovpn
    name = os.path.basename(file.filename or "")
    if not name.lower().endswith(".ovpn"):
        raise HTTPException(400, "File harus berformat .ovpn")
    content = await _read_upload(file, 1024 * 1024, "File .ovpn")
    text = content.decode("utf-8", errors="replace")
    if "remote" not in text.lower():
        raise HTTPException(400, "Isi file .ovpn tidak valid (tidak ada baris remote)")
    # Cegah directive berbahaya yang menjalankan perintah lokal
    for bad in ("script-security", "up ", "down ", "plugin", "management"):
        for line in text.splitlines():
            if line.strip().lower().startswith(bad):
                raise HTTPException(
                    400, f"Profil .ovpn berisi directive berisiko ({bad.strip()}), ditolak")
    saved = vpn_ovpn.save_profile(name, content, username=username.strip(),
                                  password=password)
    return {"ok": True, "profile": saved}


@app.delete("/api/vpn/profiles/{name}")
def vpn_profile_delete(name: str, sess: dict = Depends(require_admin)):
    import vpn_ovpn
    if not vpn_ovpn.delete_profile(os.path.basename(name)):
        raise HTTPException(404, "Profil VPN tidak ditemukan")
    return {"ok": True}


class VpnAuthIn(BaseModel):
    username: str
    password: str


@app.post("/api/vpn/auth")
def vpn_set_auth(req: VpnAuthIn, sess: dict = Depends(require_admin)):
    import vpn_ovpn
    if not req.username.strip() or not req.password:
        raise HTTPException(400, "Username dan password VPN wajib diisi")
    updated = vpn_ovpn.set_global_auth(req.username.strip(), req.password)
    return {"ok": True, "updated_profiles": updated}


class VpnConnectIn(BaseModel):
    profile: str


@app.post("/api/vpn/connect")
def vpn_connect(req: VpnConnectIn, sess: dict = Depends(require_admin)):
    import vpn_ovpn
    name = os.path.basename(req.profile)
    if name not in vpn_ovpn.list_profiles():
        raise HTTPException(404, "Profil VPN tidak ditemukan")
    if not (os.path.isfile(vpn_ovpn.OVPN_BIN) or _shutil.which("openvpn")):
        raise HTTPException(
            503, "OpenVPN belum terpasang di server ini, jadi VPN belum bisa "
                 "dihubungkan. Di VPS biasa pasang paket openvpn dulu.")
    ok, detail = vpn_ovpn.connect(name)
    if not ok:
        raise HTTPException(502, detail)
    return {"ok": True, "message": detail, "ip": _fetch_ip_info()}


@app.post("/api/vpn/disconnect")
def vpn_disconnect(sess: dict = Depends(require_admin)):
    import vpn_ovpn
    ok, detail = vpn_ovpn.disconnect()
    if not ok:
        raise HTTPException(502, detail)
    return {"ok": True, "message": detail, "ip": _fetch_ip_info()}


# --- Proxy HTTP/SOCKS5 -----------------------------------------------------
def _load_proxy_store() -> dict:
    data = _load_json(PROXIES_FILE, {"proxies": [], "selected_id": None})
    if not isinstance(data, dict):
        data = {"proxies": [], "selected_id": None}
    data.setdefault("proxies", [])
    data.setdefault("selected_id", None)
    return data


def _save_proxy_store(data: dict) -> None:
    _save_json(PROXIES_FILE, data)


def mask_proxy_cfg(proxy: dict | None) -> dict | None:
    """Proxy untuk frontend: password tidak pernah dikirim balik."""
    if not proxy or not proxy.get("server"):
        return None
    return {"server": proxy["server"],
            "username": proxy.get("username", ""),
            "has_password": bool(proxy.get("password"))}


def _public_saved_proxy(item: dict, selected_id) -> dict:
    return {"id": item["id"], "label": item.get("label") or item["id"],
            "proxy": mask_proxy_cfg(item.get("proxy")),
            "selected": item["id"] == selected_id,
            "created_at": item.get("created_at")}


def _save_env_var(key: str, value: str) -> None:
    env_path = os.path.join(BASE_DIR, ".env")
    lines = []
    if os.path.isfile(env_path):
        with open(env_path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    out, found = [], False
    for line in lines:
        if line.startswith(key + "="):
            if value:
                out.append(f"{key}={value}")
            found = True
        else:
            out.append(line)
    if not found and value:
        out.append(f"{key}={value}")
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(env_path, 0o600)
    if value:
        os.environ[key] = value
    else:
        os.environ.pop(key, None)


def _proxy_env_value(proxy: dict) -> str:
    srv = proxy["server"]
    if proxy.get("username"):
        from urllib.parse import quote as _q
        scheme, _, rest = srv.partition("://")
        return (f"{scheme}://{_q(proxy['username'], safe='')}:"
                f"{_q(proxy.get('password', ''), safe='')}@{rest}")
    return srv


def _accounts_with_proxy() -> list[dict]:
    data = api_call("GET", "/admin/accounts", timeout=15)
    out = []
    for acc in data.get("accounts") or []:
        out.append({
            "id": acc.get("id"), "label": acc.get("label"),
            "enabled": acc.get("enabled"),
            "proxy": mask_proxy_cfg(acc.get("proxy")),
        })
    return out


@app.get("/api/proxy")
def proxy_status(sess: dict = Depends(require_admin)):
    from auto_login import parse_proxy_string
    store_data = _load_proxy_store()
    default_raw = os.environ.get("MUSE2API_DEFAULT_PROXY", "").strip()
    default_proxy = None
    if default_raw:
        try:
            default_proxy = mask_proxy_cfg(parse_proxy_string(default_raw))
        except Exception:
            default_proxy = {"server": "(format tidak valid)",
                             "username": "", "has_password": False}
    try:
        accounts = _accounts_with_proxy()
    except HTTPException:
        accounts = []
    return {
        "default_proxy": default_proxy,
        "saved": [_public_saved_proxy(p, store_data.get("selected_id"))
                  for p in store_data["proxies"]],
        "accounts": accounts,
        "accounts_with_proxy": sum(1 for a in accounts if a["proxy"]),
    }


class ProxyAddIn(BaseModel):
    label: str = ""
    proxy: str


@app.post("/api/proxy")
def proxy_add(req: ProxyAddIn, sess: dict = Depends(require_admin)):
    from auto_login import parse_proxy_string
    try:
        cfg = parse_proxy_string(req.proxy)
    except Exception as exc:
        raise HTTPException(400, f"Format proxy tidak valid: {exc}") from exc
    if not cfg or not cfg.get("server"):
        raise HTTPException(
            400, "Format proxy tidak valid. Contoh: socks5://user:pass@ip:port, "
                 "http://ip:port, atau ip:port:user:pass")
    with _LOCK:
        data = _load_proxy_store()
        item = {"id": "px_" + _uuid.uuid4().hex[:8],
                "label": req.label.strip()[:60] or cfg["server"],
                "proxy": cfg, "created_at": int(time.time())}
        data["proxies"].append(item)
        _save_proxy_store(data)
    return {"proxy": _public_saved_proxy(item, data.get("selected_id"))}


@app.delete("/api/proxy/{proxy_id}")
def proxy_delete(proxy_id: str, sess: dict = Depends(require_admin)):
    with _LOCK:
        data = _load_proxy_store()
        before = len(data["proxies"])
        data["proxies"] = [p for p in data["proxies"] if p["id"] != proxy_id]
        if len(data["proxies"]) == before:
            raise HTTPException(404, "Proxy tersimpan tidak ditemukan")
        if data.get("selected_id") == proxy_id:
            data["selected_id"] = None
        _save_proxy_store(data)
    return {"ok": True}


def _get_saved_proxy(proxy_id: str) -> dict:
    data = _load_proxy_store()
    item = next((p for p in data["proxies"] if p["id"] == proxy_id), None)
    if not item:
        raise HTTPException(404, "Proxy tersimpan tidak ditemukan")
    return item


@app.post("/api/proxy/{proxy_id}/test")
def proxy_test(proxy_id: str, sess: dict = Depends(require_admin)):
    from proxy import request_proxy_context
    item = _get_saved_proxy(proxy_id)
    cfg = item.get("proxy") or {}
    try:
        with request_proxy_context(cfg) as opts:
            session = requests.Session()
            session.trust_env = False
            resp = session.get("https://api.ipify.org?format=json",
                               timeout=(6, 12), **opts)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        exit_ip = str(resp.json().get("ip") or "")
        if not exit_ip:
            raise RuntimeError("IP keluar kosong")
        return {"ok": True, "exit_ip": exit_ip,
                "proxy": mask_proxy_cfg(cfg)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "proxy": mask_proxy_cfg(cfg),
                "message": f"Proxy tidak terjangkau: {str(exc)[:300]}"}


class ProxyApplyIn(BaseModel):
    scope: str = "global"         # global | account
    account_id: str = ""


@app.post("/api/proxy/{proxy_id}/apply")
def proxy_apply(proxy_id: str, req: ProxyApplyIn,
                sess: dict = Depends(require_admin)):
    item = _get_saved_proxy(proxy_id)
    cfg = item.get("proxy") or {}
    if req.scope == "account":
        if not req.account_id:
            raise HTTPException(400, "Pilih akun dulu")
        api_call("PATCH", f"/admin/accounts/{req.account_id}", timeout=20,
                 json={"proxy": cfg})
        return {"ok": True, "applied_to": 1,
                "message": "Proxy dipasang ke akun terpilih."}
    # Global: simpan default untuk login baru + terapkan ke semua akun
    _save_env_var("MUSE2API_DEFAULT_PROXY", _proxy_env_value(cfg))
    accounts = _accounts_with_proxy()
    updated, errors = 0, []
    for acc in accounts:
        try:
            api_call("PATCH", f"/admin/accounts/{acc['id']}", timeout=20,
                     json={"proxy": cfg})
            updated += 1
        except HTTPException as exc:
            errors.append(f"{acc.get('label') or acc['id']}: {exc.detail}")
    with _LOCK:
        data = _load_proxy_store()
        data["selected_id"] = proxy_id
        _save_proxy_store(data)
    return {"ok": True, "applied_to": updated, "errors": errors[:3],
            "message": f"Proxy global disimpan dan diterapkan ke {updated} akun "
                       "(otomatis juga untuk login OTP baru)."}


@app.post("/api/proxy/clear")
def proxy_clear(sess: dict = Depends(require_admin)):
    _save_env_var("MUSE2API_DEFAULT_PROXY", "")
    accounts = _accounts_with_proxy()
    updated = 0
    for acc in accounts:
        if acc["proxy"]:
            try:
                api_call("PATCH", f"/admin/accounts/{acc['id']}", timeout=20,
                         json={"proxy": None})
                updated += 1
            except HTTPException:
                pass
    with _LOCK:
        data = _load_proxy_store()
        data["selected_id"] = None
        _save_proxy_store(data)
    return {"ok": True, "cleared": updated,
            "message": f"Proxy dihapus dari {updated} akun dan default global."}


@app.post("/api/proxy/accounts/{account_id}/test")
def proxy_account_test(account_id: str, sess: dict = Depends(require_admin)):
    data = api_call("POST", f"/admin/accounts/{account_id}/proxy/test",
                    timeout=40, json={})
    return {"ok": bool(data.get("proxy_reachable")),
            "exit_ip": data.get("exit_ip"),
            "session_ok": data.get("session_ok"),
            "message": data.get("message") or ""}


# --- Google Drive ----------------------------------------------------------
def _load_gdrive_settings() -> dict:
    data = _load_json(GDRIVE_FILE, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("folder", "")
    data.setdefault("auto_upload", True)
    data.setdefault("uploads", [])
    return data


def _save_gdrive_settings(data: dict) -> None:
    _save_json(GDRIVE_FILE, data)


def _gdrive_folder(settings: dict) -> str:
    return (settings.get("folder") or "").strip().strip("/") or "Muse2API"


def _local_mp4s() -> list[dict]:
    dirs = [("media", CFG.media_dir),
            ("storyboard", os.path.join(BASE_DIR, "data", "storyboards", "merged")),
            ("narasi", os.path.join(BASE_DIR, "data", "narration", "merged"))]
    out = []
    for source, d in dirs:
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if not fn.lower().endswith(".mp4"):
                continue
            path = os.path.join(d, fn)
            if os.path.isfile(path):
                out.append({
                    "name": fn, "source": source,
                    "size_mb": round(os.path.getsize(path) / (1024 * 1024), 2),
                    "mtime": int(os.path.getmtime(path)),
                })
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out[:50]


def _resolve_local_mp4(name: str, source: str) -> str:
    base = {"media": CFG.media_dir,
            "storyboard": os.path.join(BASE_DIR, "data", "storyboards", "merged"),
            "narasi": os.path.join(BASE_DIR, "data", "narration", "merged")}.get(source)
    if not base:
        raise HTTPException(400, "Sumber file tidak dikenal")
    safe = os.path.basename(name or "")
    path = os.path.join(base, safe)
    if not safe.lower().endswith(".mp4") or not os.path.isfile(path):
        raise HTTPException(404, "File video tidak ditemukan di server")
    return path


@app.get("/api/gdrive/status")
def gdrive_status(sess: dict = Depends(require_admin)):
    import gdrive_sync
    settings = _load_gdrive_settings()
    try:
        st = gdrive_sync.get_status(None, True)
    except Exception as exc:  # noqa: BLE001
        st = {"installed": bool(gdrive_sync.find_rclone()),
              "connected": False, "quota": "", "error": str(exc)[:200]}
    return {
        "installed": bool(st.get("installed")),
        "connected": bool(st.get("connected")),
        "quota": st.get("quota") or "",
        "folder": _gdrive_folder(settings),
        "auto_upload": bool(settings.get("auto_upload", True)),
        "has_custom_client": bool(settings.get("client_id")),
        "local_files": _local_mp4s(),
        "uploads": (settings.get("uploads") or [])[-10:][::-1],
        "setup_hint": (
            "Belum terhubung. Di komputer yang punya browser jalankan: "
            "rclone authorize \"drive\" lalu tempel JSON token hasilnya di form "
            "Hubungkan di bawah."),
    }


class GdriveTokenIn(BaseModel):
    token: str
    client_id: str = ""
    client_secret: str = ""


@app.post("/api/gdrive/connect")
def gdrive_connect(req: GdriveTokenIn, sess: dict = Depends(require_admin)):
    import gdrive_sync
    if not req.token.strip():
        raise HTTPException(400, "Tempel JSON token dari rclone authorize dulu")
    settings = _load_gdrive_settings()
    if req.client_id.strip():
        settings["client_id"] = req.client_id.strip()
        settings["client_secret"] = req.client_secret.strip()
        _save_gdrive_settings(settings)
    if settings.get("client_id"):
        os.environ["MUSE2API_GDRIVE_CLIENT_ID"] = settings["client_id"]
        os.environ["MUSE2API_GDRIVE_CLIENT_SECRET"] = settings.get("client_secret", "")
    _apply_external_proxy_env()
    ok, detail = gdrive_sync.configure_from_token(req.token, None, True)
    if not ok:
        raise HTTPException(502, detail)
    return {"ok": True, "message": detail}


@app.post("/api/gdrive/disconnect")
def gdrive_disconnect(sess: dict = Depends(require_admin)):
    import gdrive_sync
    if not gdrive_sync.disconnect(None, True):
        raise HTTPException(502, "Gagal memutuskan Google Drive (rclone tidak ada?)")
    return {"ok": True, "message": "Google Drive diputuskan."}


class GdriveSettingsIn(BaseModel):
    folder: str | None = None
    auto_upload: bool | None = None


@app.patch("/api/gdrive/settings")
def gdrive_settings(req: GdriveSettingsIn, sess: dict = Depends(require_admin)):
    settings = _load_gdrive_settings()
    if req.folder is not None:
        settings["folder"] = req.folder.strip().strip("/")[:120]
    if req.auto_upload is not None:
        settings["auto_upload"] = bool(req.auto_upload)
    _save_gdrive_settings(settings)
    return {"ok": True, "folder": _gdrive_folder(settings),
            "auto_upload": bool(settings.get("auto_upload", True))}


class GdriveUploadIn(BaseModel):
    name: str
    source: str = "media"


def _gdrive_upload_job(local_path: str, display_name: str):
    def work(job):
        import gdrive_sync
        settings = _load_gdrive_settings()
        if not gdrive_sync.is_connected(None, True):
            raise RuntimeError(
                "Google Drive belum terhubung. Hubungkan dulu lewat form token "
                "di menu Google Drive.")
        _apply_external_proxy_env()
        _job_update(job, f"Mengunggah {display_name} ke Google Drive…", 20)
        res = gdrive_sync.upload_file(
            local_path, folder=_gdrive_folder(settings),
            owner_id=None, is_admin=True)
        with _LOCK:
            settings = _load_gdrive_settings()
            uploads = list(settings.get("uploads") or [])
            uploads.append({"name": display_name, "url": res.get("url") or "",
                            "remote_path": res.get("remote_path"),
                            "size_mb": res.get("size_mb"),
                            "at": int(time.time())})
            settings["uploads"] = uploads[-30:]
            _save_gdrive_settings(settings)
        _job_update(job, f"{display_name} terunggah ke Google Drive.", 100)
        return {"upload": res}
    return work


@app.post("/api/gdrive/upload")
def gdrive_upload(req: GdriveUploadIn, sess: dict = Depends(require_admin)):
    path = _resolve_local_mp4(req.name, req.source)
    return start_job("gdrive_upload", f"Upload Drive {os.path.basename(path)}",
                     _gdrive_upload_job(path, os.path.basename(path)),
                     owner=sess.get("u"), context={"page": "gdrive"})


@app.post("/api/gdrive/upload-file")
async def gdrive_upload_file(file: UploadFile = File(...),
                             sess: dict = Depends(require_admin)):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_",
                  os.path.basename(file.filename or "upload.bin"))[:80]
    tmp_dir = os.path.join(DATA_DIR, "downloads")
    os.makedirs(tmp_dir, exist_ok=True)
    tmp_path = os.path.join(tmp_dir, f"gdrive_{int(time.time())}_{safe}")
    size = 0
    with open(tmp_path, "wb") as out:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > 500 * 1024 * 1024:
                out.close()
                os.remove(tmp_path)
                raise HTTPException(400, "File maksimal 500 MB")
            out.write(chunk)
    if size == 0:
        os.remove(tmp_path)
        raise HTTPException(400, "File kosong")
    os.chmod(tmp_path, 0o600)
    return start_job("gdrive_upload", f"Upload Drive {safe}",
                     _gdrive_upload_job(tmp_path, safe),
                     owner=sess.get("u"), context={"page": "gdrive"})


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(BASE_DIR, "web_ui.html"), encoding="utf-8") as f:
        return HTMLResponse(f.read())
