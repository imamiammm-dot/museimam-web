#!/usr/bin/env python3
"""Manajer Storyboard & Serial untuk muse2api + Bot Telegram.

Menyimpan storyboard permanen di data/storyboards/<id>.json,
foto referensi karakter/latar di data/storyboards/assets/,
dan hasil penggabungan video episode di data/storyboards/merged/.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

import logging

import requests

from config import CFG

log = logging.getLogger("storyboard")
import video_merge
import video_qc

SB_DIR = os.path.join(CFG.data_dir, "storyboards")
SB_ASSETS_DIR = os.path.join(SB_DIR, "assets")
SB_MERGED_DIR = os.path.join(SB_DIR, "merged")
_LOCK = threading.RLock()

MAX_REF_VIDEO_BYTES = 35 * 1024 * 1024


def ensure_dirs():
    for d in (SB_DIR, SB_ASSETS_DIR, SB_MERGED_DIR):
        os.makedirs(d, exist_ok=True)


def list_storyboards(owner_id: int | None = None, include_unowned: bool = False) -> list[dict]:
    ensure_dirs()
    out: list[dict] = []
    with _LOCK:
        for fn in os.listdir(SB_DIR):
            if not fn.endswith(".json"):
                continue
            path = os.path.join(SB_DIR, fn)
            try:
                with open(path, encoding="utf-8") as f:
                    obj = json.load(f)
                if owner_id is not None:
                    item_owner = obj.get("owner_id")
                    if item_owner is None:
                        if not include_unowned:
                            continue
                    elif int(item_owner) != int(owner_id):
                        continue
                out.append(obj)
            except Exception:
                continue
    out.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or 0, reverse=True)
    return out


def get_storyboard(sb_id: str) -> dict | None:
    ensure_dirs()
    safe = re.sub(r"[^A-Za-z0-9_-]", "", sb_id or "")
    path = os.path.join(SB_DIR, f"{safe}.json")
    if not os.path.isfile(path):
        return None
    with _LOCK:
        with open(path, encoding="utf-8") as f:
            return json.load(f)


def save_storyboard(sb: dict) -> dict:
    ensure_dirs()
    sb["updated_at"] = int(time.time())
    if not sb.get("created_at"):
        sb["created_at"] = sb["updated_at"]
    path = os.path.join(SB_DIR, f"{sb['id']}.json")
    with _LOCK:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sb, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    return sb


def delete_storyboard(sb_id: str) -> bool:
    ensure_dirs()
    sb = get_storyboard(sb_id)
    if not sb:
        return False
    with _LOCK:
        for rp in sb.get("ref_images") or []:
            if os.path.isfile(rp):
                try:
                    os.remove(rp)
                except OSError:
                    pass
        merged = os.path.join(SB_MERGED_DIR, f"{sb['id']}_full.mp4")
        if os.path.isfile(merged):
            try:
                os.remove(merged)
            except OSError:
                pass
        path = os.path.join(SB_DIR, f"{sb['id']}.json")
        if os.path.isfile(path):
            os.remove(path)
    return True


def add_ref_image(sb_id: str, image_bytes: bytes, ext: str = ".jpg") -> dict | None:
    sb = get_storyboard(sb_id)
    if not sb:
        return None
    ensure_dirs()
    ext = ext if ext.startswith(".") else f".{ext}"
    refs = list(sb.get("ref_images") or [])
    fname = f"{sb_id}_ref_{len(refs) + 1}_{int(time.time())}{ext}"
    fpath = os.path.join(SB_ASSETS_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(image_bytes)
    refs.append(fpath)
    sb["ref_images"] = refs[-5:]
    return save_storyboard(sb)


def clear_ref_images(sb_id: str) -> dict | None:
    sb = get_storyboard(sb_id)
    if not sb:
        return None
    for rp in sb.get("ref_images") or []:
        if os.path.isfile(rp):
            try:
                os.remove(rp)
            except OSError:
                pass
    sb["ref_images"] = []
    return save_storyboard(sb)


def _new_sb_id() -> str:
    return "sb_" + uuid.uuid4().hex[:8]


def create_manual_storyboard(
    title: str,
    episodes_text: str,
    duration: int = 10,
    aspect_ratio: str = "16:9",
    style: str = "",
    characters: str = "",
    transition: str = "new",
    owner_id: int | None = None,
) -> dict:
    """Buat storyboard dari daftar episode tulisan pengguna."""
    raw_lines = [ln.strip() for ln in (episodes_text or "").splitlines() if ln.strip()]
    eps: list[dict] = []
    for ln in raw_lines:
        cleaned = re.sub(r"^(?:ep(?:isode)?\s*\d+\s*[:.\-]|^\d+[.)\-:])\s*", "", ln, flags=re.I).strip()
        if not cleaned:
            continue
        num = len(eps) + 1
        eps.append(
            {
                "num": num,
                "title": f"Episode {num}",
                "prompt": cleaned,
                "summary": cleaned[:160],
                "status": "pending",
                "task_id": "",
                "media_filename": "",
            }
        )
    if not eps:
        raise ValueError("Minimal harus ada 1 episode di dalam storyboard.")
    sb = {
        "id": _new_sb_id(),
        "owner_id": int(owner_id) if owner_id is not None else None,
        "title": (title or "Serial Tanpa Judul").strip()[:80],
        "style": (style or "Sinematik realistis, pencahayaan alami, detail tajam").strip(),
        "characters": (characters or "").strip(),
        "aspect_ratio": aspect_ratio or "16:9",
        "duration": max(4, min(30, int(duration or 10))),
        "transition": transition if transition in ("new", "lastframe", "extend") else "new",
        "ref_images": [],
        "episodes": eps,
    }
    return save_storyboard(sb)


def _extract_json_block(raw: str) -> dict | None:
    text = (raw or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if m:
        text = m.group(1)
    else:
        s = text.find("{")
        e = text.rfind("}")
        if s != -1 and e > s:
            text = text[s : e + 1]
    for candidate in (text, re.sub(r",\s*([}\]])", r"\1", text)):
        try:
            # strict=False: terima newline/tab literal di dalam string,
            # yang sering muncul di balasan AI.
            obj = json.loads(candidate, strict=False)
            return obj if isinstance(obj, dict) else None
        except Exception:
            continue
    return None


def generate_storyboard_via_muse(
    api_base: str,
    headers: dict,
    premise: str,
    num_episodes: int = 4,
    duration: int = 10,
    aspect_ratio: str = "16:9",
    timeout: int = 180,
    owner_id: int | None = None,
    video_style: str = "",
    genre: str = "",
    style_custom: str = "",
) -> dict:
    """Minta Muse AI menyusun storyboard serial terstruktur dalam bahasa Indonesia."""
    num_episodes = max(2, min(12, int(num_episodes or 4)))
    duration = max(4, min(30, int(duration or 10)))

    sys_prompt = (
        "Kamu adalah penulis skenario dan sutradara serial video AI. "
        "Gunakan Bahasa Indonesia sebagai bahasa utama, kecuali jika premis/arahan pengguna ditulis dalam bahasa Inggris atau bahasa lainnya maka ikuti bahasa input pengguna. "
        "Buatlah storyboard serial video yang alurnya runtut, sinematik, dan konsisten karakternya. "
        "Balas HANYA dalam format JSON valid tanpa penjelasan tambahan dengan struktur:\n"
        "{\n"
        '  "title": "Judul Serial Singkat",\n'
        '  "style": "Gaya visual tetap (pencahayaan, kamera, tone warna, gaya animasi/realistis)",\n'
        '  "characters": "Deskripsi fisik & pakaian tokoh utama agar konsisten di semua episode",\n'
        '  "episodes": [\n'
        '    {"num": 1, "title": "Judul Ep 1", "prompt": "Deskripsi adegan visual, aksi, kamera, dan suara/dialog untuk durasi klip", "summary": "Ringkasan 1 kalimat kejadian di Ep 1"}\n'
        "  ]\n"
        "}"
    )
    arahan = []
    if video_style.strip():
        arahan.append(
            f"Gaya/jenis video WAJIB: {video_style.strip()}. Seluruh episode, "
            "prompt visual, pencahayaan, dan gerakan kamera harus konsisten "
            "dengan gaya ini, dan field \"style\" harus menyebutkannya.")
    if "story telling" in video_style.strip().lower():
        arahan.append(
            "Format STORY TELLING NARASI WAJIB: cerita disampaikan suara pencerita "
            "(voiceover narator) yang sama di semua episode, visual hanya mengilustrasikan "
            "isi narasi. Tiap episode WAJIB punya field \"dialog\" berisi teks narasi "
            "pencerita yang diucapkan persis (cukup untuk durasi klip, kira-kira "
            "2-3 kata per detik), dan prompt visualnya menggambarkan adegan ilustrasi "
            "narasi itu TANPA dialog tokoh dan tanpa lip-sync. Episode pertama dibuka "
            "hook yang menarik, episode terakhir ditutup kesimpulan/pesan cerita. "
            "Field \"characters\" juga mendeskripsikan suara narator (mis. suara pria/"
            "wanita dewasa, hangat, jelas) agar konsisten. Jenis visual ilustrasi "
            "mengikuti pilihan pengguna pada gaya video (mis. visual Animasi 3D, "
            "Kartun 2D, Anime, Realistis sinematik) dan WAJIB konsisten di semua "
            "episode; jangan diganti realistis bila pengguna memilih selain itu.")
    if genre.strip():
        arahan.append(f"Genre cerita WAJIB: {genre.strip()}, sesuaikan alur, dialog, dan suasana dengannya.")
    if style_custom.strip():
        arahan.append(f"Arahan gaya tambahan dari pengguna: {style_custom.strip()}")
    arahan_txt = ("\n\nArahan pengguna:\n- " + "\n- ".join(arahan)) if arahan else ""
    user_msg = (
        f"Buatkan storyboard serial video {num_episodes} episode (bahasa utama Indonesia, atau sesuaikan dengan bahasa input jika pengguna menulis dalam bahasa Inggris/lainnya) "
        f"(masing-masing berdurasi {duration} detik, rasio {aspect_ratio}) dari ide berikut:\n\n{premise.strip()}{arahan_txt}"
    )
    r = requests.post(
        f"{api_base.rstrip('/')}/v1/chat/completions",
        headers=headers,
        json={
            "model": "gpt-4o",
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_msg},
            ],
            "stream": False,
        },
        timeout=timeout,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Gagal menyusun storyboard ({r.status_code}): {r.text[:300]}")
    reply = (((r.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
    parsed = _extract_json_block(reply)
    chosen_style = ", ".join(
        s for s in (video_style.strip(), style_custom.strip()) if s)
    if not parsed or not parsed.get("episodes"):
        # Fallback jika model tidak mengembalikan JSON murni
        sb_fb = create_manual_storyboard(
            title=premise.strip()[:50],
            episodes_text=reply,
            duration=duration,
            aspect_ratio=aspect_ratio,
            style=chosen_style,
            owner_id=owner_id,
        )
        sb_fb["video_style"] = video_style.strip()
        sb_fb["genre"] = genre.strip()
        return save_storyboard(sb_fb)

    eps: list[dict] = []
    for idx, item in enumerate(parsed.get("episodes") or [], 1):
        if not isinstance(item, dict):
            continue
        p = str(item.get("prompt") or "").strip()
        if not p:
            continue
        eps.append(
            {
                "num": idx,
                "title": str(item.get("title") or f"Episode {idx}").strip()[:80],
                "prompt": p,
                "summary": str(item.get("summary") or p[:140]).strip(),
                "dialog": str(item.get("dialog") or "").strip(),
                "status": "pending",
                "task_id": "",
                "media_filename": "",
            }
        )
    if not eps:
        raise RuntimeError("Muse AI tidak mengembalikan daftar episode yang valid.")

    sb = {
        "id": _new_sb_id(),
        "owner_id": int(owner_id) if owner_id is not None else None,
        "title": str(parsed.get("title") or premise[:50]).strip()[:80],
        # Gaya pilihan pengguna tidak ditimpa style usulan AI yang bisa
        # bertentangan (mis. tag 3D CGI saat pengguna memilih realistis).
        "style": chosen_style or str(
            parsed.get("style") or "Sinematik, detail tinggi").strip(),
        "video_style": video_style.strip(),
        "genre": genre.strip(),
        "characters": str(parsed.get("characters") or "").strip(),
        "aspect_ratio": aspect_ratio or "16:9",
        "duration": duration,
        "transition": "new",
        "ref_images": [],
        "episodes": eps,
    }
    return save_storyboard(sb)


MAX_TXT_EPISODES = 30
MAX_TXT_ANALYZE_CHARS = 60000


def _chat_reply(api_base: str, headers: dict, sys_prompt: str,
                user_msg: str, timeout: int) -> str:
    r = requests.post(
        f"{api_base.rstrip('/')}/v1/chat/completions",
        headers=headers,
        json={
            "model": "gpt-4o",
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_msg},
            ],
            "stream": False,
        },
        timeout=timeout,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Gagal menganalisa file TXT ({r.status_code}): {r.text[:300]}")
    return (((r.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or ""


def analyze_txt_storyboard(
    api_base: str,
    headers: dict,
    text: str,
    title_hint: str = "",
    duration: int | None = None,
    aspect_ratio: str = "",
    transition: str = "",
    timeout: int = 240,
) -> dict:
    """Analisa isi file TXT storyboard bebas menjadi proyek siap render.

    Durasi, rasio, dan transisi diambil dari isi TXT (AI mengekstraknya);
    argumen duration/aspect_ratio/transition hanya fallback bila TXT
    tidak menyebutkannya. Parsing tahan banting: ekstrak blok JSON,
    retry 1x dengan instruksi perbaikan bila gagal.
    """
    fallback_duration = max(4, min(30, int(duration or 10)))
    source_text = (text or "").strip()
    truncated = len(source_text) > MAX_TXT_ANALYZE_CHARS
    analyze_text = source_text[:MAX_TXT_ANALYZE_CHARS]

    sys_prompt = (
        "Kamu adalah analis naskah, penulis skenario, dan sutradara serial video AI. "
        "Pengguna mengunggah file TXT berisi storyboard/naskah dalam format bebas "
        "(bisa daftar scene, naskah dialog, sinopsis, atau campuran). "
        "Tugasmu: ANALISA isi teks itu lalu SUSUN ULANG menjadi storyboard serial "
        "video yang runtut dan siap dirender per episode. "
        "Pertahankan alur, tokoh, dialog penting, dan gaya yang disebut di teks asli; "
        "jangan mengarang alur baru yang menyimpang. Bila teks sudah membagi scene/episode, "
        "ikuti pembagian itu; bila belum, bagi menjadi episode/scene yang masuk akal. "
        f"Maksimal {MAX_TXT_EPISODES} episode. Durasi tiap episode, rasio video, "
        "dan transisi antar episode IKUTI yang tertulis di teks asli bila ada "
        "(mis. durasi 30 detik, rasio 9:16, transisi frame terakhir/lanjutkan video); "
        "bila teks tidak menyebutkannya, pakai durasi "
        f"{fallback_duration} detik, rasio {aspect_ratio or '16:9'}, transisi adegan baru. "
        "Prompt visual tiap episode harus detail dan siap render: lokasi, aksi, "
        "ekspresi, gerakan kamera, pencahayaan, dan konsistensi penampilan tokoh. "
        "Gunakan Bahasa Indonesia sebagai bahasa utama, kecuali teks asli berbahasa lain. "
        "Balas HANYA JSON valid tanpa penjelasan tambahan dengan struktur:\n"
        "{\n"
        '  "title": "Judul Serial Singkat",\n'
        '  "synopsis": "Sinopsis singkat 1-3 kalimat",\n'
        '  "style": "Gaya visual tetap (pencahayaan, kamera, tone warna, gaya animasi/realistis)",\n'
        '  "characters": "Deskripsi fisik & pakaian tokoh utama agar konsisten di semua episode",\n'
        '  "duration": 10,\n'
        '  "aspect_ratio": "16:9",\n'
        '  "transition": "new",\n'
        '  "episodes": [\n'
        '    {"num": 1, "title": "Judul Ep 1", "prompt": "Deskripsi adegan visual detail siap render", '
        '"dialog": "Dialog/narasi yang diucapkan di episode ini, kosongkan bila tidak ada", '
        '"summary": "Ringkasan 1 kalimat", "duration": 10}\n'
        "  ]\n"
        "}"
    )
    user_msg = (
        "Analisa dan susun storyboard dari file TXT berikut"
        + (f' (judul yang diinginkan pengguna: "{title_hint.strip()}")' if title_hint.strip() else "")
        + ":\n\n--- ISI FILE TXT ---\n" + analyze_text + "\n--- AKHIR FILE TXT ---"
    )
    reply = _chat_reply(api_base, headers, sys_prompt, user_msg, timeout)
    parsed = _extract_json_block(reply)
    if not parsed or not parsed.get("episodes"):
        log.warning("Analisa TXT: balasan AI bukan JSON storyboard: %r", reply[:500])
        # Retry 1x: minta AI memperbaiki balasannya menjadi JSON murni.
        repair_msg = (
            "Balasanmu sebelumnya tidak bisa diparsing sebagai JSON storyboard. "
            "Tulis ulang HANYA sebagai JSON valid persis struktur yang diminta "
            "(title, synopsis, style, characters, episodes berisi num/title/prompt/dialog/summary/duration), "
            "tanpa teks lain di luar JSON. Balasan sebelumnya:\n\n" + reply[:12000]
        )
        reply = _chat_reply(api_base, headers, sys_prompt, repair_msg, timeout)
        parsed = _extract_json_block(reply)
    if not parsed or not parsed.get("episodes"):
        raise RuntimeError(
            "AI tidak berhasil menyusun storyboard dari file TXT itu. "
            "Coba periksa isi file-nya lalu unggah lagi.")

    # Durasi/rasio/transisi dari isi TXT (hasil ekstraksi AI), fallback
    # argumen/default bila tidak disebut atau tidak valid.
    try:
        txt_duration = max(4, min(30, int(parsed.get("duration") or fallback_duration)))
    except (TypeError, ValueError):
        txt_duration = fallback_duration
    txt_ratio = str(parsed.get("aspect_ratio") or "").strip()
    if txt_ratio not in ("16:9", "9:16", "1:1", "3:4", "4:3", "21:9"):
        txt_ratio = aspect_ratio if aspect_ratio in (
            "16:9", "9:16", "1:1", "3:4", "4:3", "21:9") else "16:9"
    txt_transition = str(parsed.get("transition") or "").strip().lower()
    if txt_transition not in ("new", "lastframe", "extend"):
        txt_transition = transition if transition in (
            "new", "lastframe", "extend") else "new"

    eps: list[dict] = []
    for item in parsed.get("episodes") or []:
        if len(eps) >= MAX_TXT_EPISODES:
            break
        if not isinstance(item, dict):
            continue
        p = str(item.get("prompt") or "").strip()
        if not p:
            continue
        try:
            ep_dur = max(4, min(30, int(item.get("duration") or txt_duration)))
        except (TypeError, ValueError):
            ep_dur = txt_duration
        num = len(eps) + 1
        eps.append(
            {
                "num": num,
                "title": str(item.get("title") or f"Episode {num}").strip()[:80],
                "prompt": p,
                "dialog": str(item.get("dialog") or "").strip(),
                "summary": str(item.get("summary") or p[:140]).strip(),
                "dialog": str(item.get("dialog") or "").strip(),
                "duration": ep_dur,
                "status": "pending",
                "task_id": "",
                "media_filename": "",
            }
        )
    if not eps:
        raise RuntimeError(
            "AI tidak menemukan episode yang bisa disusun dari file TXT itu. "
            "Coba periksa isi file-nya lalu unggah lagi.")

    sb = {
        "id": _new_sb_id(),
        "owner_id": None,
        "title": (title_hint.strip() or str(parsed.get("title") or "Storyboard dari TXT")).strip()[:80],
        "synopsis": str(parsed.get("synopsis") or "").strip(),
        "style": str(parsed.get("style") or "Sinematik, detail tinggi").strip(),
        "characters": str(parsed.get("characters") or "").strip(),
        "aspect_ratio": txt_ratio,
        "duration": txt_duration,
        "transition": txt_transition,
        "ref_images": [],
        "episodes": eps,
        "source": "txt",
        "source_text": source_text[:MAX_TXT_ANALYZE_CHARS],
        "source_truncated": truncated,
    }
    return save_storyboard(sb)


def append_episode_via_muse(
    api_base: str,
    headers: dict,
    sb_id: str,
    instruction: str = "",
    timeout: int = 120,
) -> tuple[dict, dict]:
    """Minta Muse AI membuat 1 episode lanjutan berdasarkan storyboard yang sudah ada."""
    sb = get_storyboard(sb_id)
    if not sb:
        raise ValueError("Storyboard tidak ditemukan.")
    eps = list(sb.get("episodes") or [])
    next_num = (max((e.get("num", 0) for e in eps), default=0)) + 1
    history_lines = "\n".join(
        f"- Ep {e['num']} ({e.get('title', '')}): {e.get('summary') or e.get('prompt', '')[:140]}"
        for e in eps[-6:]
    )
    sys_prompt = (
        "Kamu adalah penulis skenario serial video AI. "
        "Buat 1 episode lanjutan yang nyambung dengan cerita sebelumnya. "
        "Balas HANYA JSON valid dengan format:\n"
        '{"title": "Judul Ep Baru", "prompt": "Deskripsi adegan visual, aksi, kamera, dan suara/dialog", "summary": "Ringkasan 1 kalimat"}'
    )
    user_msg = (
        f"Serial: {sb.get('title')}\n"
        f"Gaya: {sb.get('style')}\n"
        f"Karakter: {sb.get('characters')}\n"
        f"Episode sebelumnya:\n{history_lines}\n\n"
        f"Buatlah Episode {next_num} (durasi {sb.get('duration', 10)} detik, rasio {sb.get('aspect_ratio', '16:9')})."
        + (f"\nArahan tambahan pengguna: {instruction.strip()}" if instruction.strip() else "")
    )
    r = requests.post(
        f"{api_base.rstrip('/')}/v1/chat/completions",
        headers=headers,
        json={
            "model": "gpt-4o",
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_msg},
            ],
            "stream": False,
        },
        timeout=timeout,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Gagal membuat episode lanjutan ({r.status_code}): {r.text[:300]}")
    reply = (((r.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
    parsed = _extract_json_block(reply)
    if parsed and parsed.get("prompt"):
        new_ep = {
            "num": next_num,
            "title": str(parsed.get("title") or f"Episode {next_num}").strip()[:80],
            "prompt": str(parsed["prompt"]).strip(),
            "summary": str(parsed.get("summary") or str(parsed["prompt"])[:140]).strip(),
            "status": "pending",
            "task_id": "",
            "media_filename": "",
        }
    else:
        clean = (instruction or reply).strip()
        new_ep = {
            "num": next_num,
            "title": f"Episode {next_num}",
            "prompt": clean,
            "summary": clean[:140],
            "status": "pending",
            "task_id": "",
            "media_filename": "",
        }
    eps.append(new_ep)
    sb["episodes"] = eps
    return save_storyboard(sb), new_ep


def _file_to_data_url(path: str, mime: str) -> str:
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _extract_frame_data_url(video_path: str, at_sec: float = 1.0) -> str | None:
    """Ambil satu frame video sebagai referensi karakter otomatis."""
    if not os.path.isfile(video_path) or not shutil.which("ffmpeg"):
        return None
    tmp_dir = tempfile.mkdtemp(prefix="sb_frame_")
    out_jpg = os.path.join(tmp_dir, "frame.jpg")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", f"{at_sec:.2f}", "-i", video_path,
             "-frames:v", "1", "-q:v", "2", out_jpg],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30, check=False)
        if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 0:
            return _file_to_data_url(out_jpg, "image/jpeg")
    except Exception:
        pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return None


def _extract_last_frame_data_url(video_path: str) -> str | None:
    if not os.path.isfile(video_path) or not shutil.which("ffmpeg"):
        return None
    tmp_dir = tempfile.mkdtemp(prefix="sb_frame_")
    out_jpg = os.path.join(tmp_dir, "last.jpg")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-sseof", "-0.25", "-i", video_path, "-frames:v", "1", "-q:v", "2", out_jpg],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
        if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 0:
            return _file_to_data_url(out_jpg, "image/jpeg")
    except Exception:
        pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return None


def _video_to_ref_data_url(video_path: str) -> str | None:
    if not os.path.isfile(video_path):
        return None
    # Video utuh yang besar (mis. 28 MB) membuat unggahan referensi gagal
    # terkirim; hanya kirim utuh bila kecil, selain itu potong 12 detik
    # terakhir di bawah.
    if os.path.getsize(video_path) <= 8 * 1024 * 1024:
        return _file_to_data_url(video_path, "video/mp4")
    if not shutil.which("ffmpeg"):
        return None
    tmp_dir = tempfile.mkdtemp(prefix="sb_vidref_")
    out_mp4 = os.path.join(tmp_dir, "ref.mp4")
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-sseof", "-12", "-i", video_path,
                "-vf", "scale='min(720,iw)':-2",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
                "-maxrate", "2500k", "-bufsize", "5000k",
                "-c:a", "aac", "-b:a", "64k", out_mp4,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=90,
            check=False,
        )
        if os.path.isfile(out_mp4) and 0 < os.path.getsize(out_mp4) <= MAX_REF_VIDEO_BYTES:
            return _file_to_data_url(out_mp4, "video/mp4")
    except Exception:
        pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return None


def build_episode_payload(sb: dict, ep_num: int, transition_override: str | None = None) -> dict:
    """Bangun payload /v1/videos untuk sebuah episode dari storyboard."""
    episodes = sb.get("episodes") or []
    ep = next((e for e in episodes if e.get("num") == ep_num), None)
    if not ep:
        raise ValueError(f"Episode {ep_num} tidak ditemukan.")

    prev_ep = next((e for e in episodes if e.get("num") == ep_num - 1), None)
    trans = transition_override or sb.get("transition") or "new"

    ctx_parts = [f"Serial: {sb.get('title')} (Episode {ep_num}/{len(episodes)}: {ep.get('title')})"]
    if sb.get("video_style"):
        # Pilihan jenis video pengguna yang berkuasa; field style lama bisa
        # berisi tag bertentangan (mis. [3D CGI...] padahal realistis).
        ctx_parts.append(f"Gaya/jenis video WAJIB: {sb['video_style']}")
    elif sb.get("style"):
        ctx_parts.append(f"Gaya visual tetap: {sb['style']}")
    if sb.get("characters"):
        ctx_parts.append(f"Karakter tetap: {sb['characters']}")
    if sb.get("genre"):
        ctx_parts.append(f"Genre: {sb['genre']}")
    if "story telling" in str(sb.get("video_style") or "").lower():
        ctx_parts.append(
            "Format story telling narasi: suara pencerita (voiceover narator) yang "
            "sama seperti episode sebelumnya mengucapkan teks narasi/dialog episode "
            "ini dengan jelas; visual mengilustrasikan narasi, tokoh tidak berdialog "
            "dan tidak lip-sync")
    # Paket kontinuitas: semua data episode sebelumnya ikut dikirim, jadi
    # akun pengganti pun punya konteks lengkap dan hasil tidak melenceng.
    prev_done = [e for e in episodes
                 if e.get("num", 0) < ep_num and (e.get("summary") or e.get("prompt"))]
    if prev_done:
        ringkasan = " | ".join(
            f"Ep {e['num']} {e.get('title') or ''}: "
            f"{(e.get('summary') or e.get('prompt') or '')[:200]}"
            for e in prev_done[-6:])
        ctx_parts.append(f"Ringkasan episode sebelumnya: {ringkasan}")
    if prev_ep and prev_ep.get("dialog"):
        ctx_parts.append(f"Dialog episode sebelumnya: {str(prev_ep['dialog'])[:300]}")

    ref_imgs: list[str] = []
    for rp in sb.get("ref_images") or []:
        if os.path.isfile(rp):
            ext = os.path.splitext(rp)[1].lower()
            mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
            ref_imgs.append(_file_to_data_url(rp, mime))

    payload: dict = {
        "model": "muse-video-2.0",
        "duration": max(4, min(30, int(ep.get("duration") or sb.get("duration") or 10))),
        "aspect_ratio": sb.get("aspect_ratio") or "16:9",
    }

    prev_file = os.path.join(CFG.media_dir, prev_ep.get("media_filename") or "") if prev_ep and prev_ep.get("media_filename") else ""
    if trans == "extend" and prev_file and os.path.isfile(prev_file):
        v_ref = _video_to_ref_data_url(prev_file)
        if v_ref:
            payload["videos"] = [v_ref]
            payload["video_mode"] = "extend"
            if ref_imgs:
                payload["images"] = ref_imgs[:3]
                ctx_parts.append(f"Pertahankan penampilan tokoh sesuai @Image1 dan lanjutkan mulus dari akhir @Video1. Durasi video BARU ini tepat {payload['duration']} detik penuh, tidak termasuk @Video1, jangan dipersingkat")
            else:
                ctx_parts.append(f"Lanjutkan adegan secara mulus dari detik terakhir @Video1. Durasi video BARU ini tepat {payload['duration']} detik penuh, tidak termasuk @Video1, jangan dipersingkat")
    elif trans == "lastframe" and prev_file and os.path.isfile(prev_file):
        frame_url = _extract_last_frame_data_url(prev_file)
        imgs = ([frame_url] if frame_url else []) + ref_imgs
        if imgs:
            payload["images"] = imgs[:4]
            if ref_imgs:
                ctx_parts.append("Gunakan @Image1 sebagai frame awal dan pertahankan identitas karakter dari gambar referensi")
    else:
        # Referensi karakter otomatis: frame episode pertama yang sudah
        # jadi + frame episode sebelumnya, supaya wajah/pakaian/gaya tetap
        # sama walau akun yang merender berganti.
        auto_refs: list[str] = []
        done_eps = [e for e in episodes
                    if e.get("num", 0) < ep_num and e.get("media_filename")]
        # Episode sebelumnya dulu, baru episode pertama: frame Ep1 tidak
        # lagi selalu jadi @Image1 di semua episode.
        for src_ep, at in ((prev_ep, 1.0),
                           (done_eps[0], 1.0) if done_eps else (None, 0)):
            if not src_ep or not src_ep.get("media_filename"):
                continue
            fpath = os.path.join(CFG.media_dir, src_ep["media_filename"])
            if os.path.isfile(fpath):
                frame = _extract_frame_data_url(fpath, at)
                if frame and frame not in auto_refs:
                    auto_refs.append(frame)
        # Foto karakter manual pengguna paling prioritas.
        imgs = (ref_imgs + auto_refs)[:4]
        if imgs:
            payload["images"] = imgs
            # Scene Baru: referensi hanya identitas tokoh/gaya, bukan
            # frame awal. Tanpa ini app.py memaksa @Image1 jadi frame
            # pertama sehingga semua episode mulai dari gambar yang sama.
            payload["reference_mode"] = "character"
            ctx_parts.append(
                "@Image1 dan gambar referensi lain HANYA referensi identitas "
                "tokoh/gaya dari episode sebelumnya: pertahankan persis wajah, "
                "rambut, pakaian, dan gaya visual tokoh, jangan ganti orang. "
                "JANGAN jadikan gambar referensi sebagai frame awal; ini "
                "scene baru, mulai dari adegan episode ini")

    if sb.get("pinned_account_id"):
        # Kunci 1 akun per storyboard selama akun itu sehat.
        payload["preferred_account_id"] = sb["pinned_account_id"]
    ctx_parts.append(f"Adegan Episode {ep_num}: {ep['prompt']}")
    if str(ep.get("dialog") or "").strip():
        ctx_parts.append(f"Dialog/narasi yang diucapkan: {str(ep['dialog']).strip()}")
    payload["prompt"] = ". ".join(ctx_parts)
    return payload


def _completed_episode_items(sb: dict) -> list[dict]:
    items: list[dict] = []
    for ep in sorted(sb.get("episodes") or [], key=lambda x: x.get("num", 0)):
        fn = ep.get("media_filename") or ""
        p = os.path.join(CFG.media_dir, fn) if fn else ""
        if p and os.path.isfile(p):
            items.append({
                "num": ep.get("num"),
                "label": f"Ep {ep.get('num')} ({str(ep.get('title') or '')[:20]})",
                "path": p,
                "expected_text": f"{ep.get('title') or ''}. {ep.get('prompt') or ''}",
            })
    return items


def audit_storyboard_clips(
    sb_id: str,
    run_speech_audit: bool = False,
    api_base: str = "",
    auth_headers: dict | None = None,
    progress_cb=None,
) -> dict:
    """Audit kualitas teknis (glitch/freeze/black/silence/volume) & opsional dialog episode storyboard."""
    sb = get_storyboard(sb_id)
    if not sb:
        raise ValueError("Storyboard tidak ditemukan.")
    items = _completed_episode_items(sb)
    if not items:
        raise ValueError("Belum ada episode yang selesai dirender untuk diaudit.")
    return video_qc.audit_sequence(
        items,
        run_speech_audit=run_speech_audit,
        api_base=api_base,
        auth_headers=auth_headers,
        progress_cb=progress_cb,
    )


def merge_episodes_ffmpeg(
    sb_id: str,
    transition_style: str | None = None,
    trim_bounds: list[tuple[float, float] | None] | None = None,
    progress_cb=None,
) -> tuple[str, int]:
    """Gabungkan semua episode yang sudah selesai dengan auto-trim, audio mastering & transisi."""
    sb = get_storyboard(sb_id)
    if not sb:
        raise ValueError("Storyboard tidak ditemukan.")

    items = _completed_episode_items(sb)
    files = [it["path"] for it in items]
    if len(files) < 2:
        raise ValueError("Minimal perlu 2 episode yang sudah selesai dirender untuk digabungkan.")

    ensure_dirs()
    out_path = os.path.join(SB_MERGED_DIR, f"{sb_id}_full.mp4")
    style = (transition_style or sb.get("edit_transition") or "crossfade").strip().lower()
    count = video_merge.merge_clips_uniform(
        files,
        out_path,
        aspect_ratio=sb.get("aspect_ratio") or "",
        transition_style=style,
        trim_bounds=trim_bounds,
        master_audio=True,
        normalize_audio=True,
        progress_cb=progress_cb,
    )
    return out_path, count
