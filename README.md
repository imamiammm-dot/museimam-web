# MUSE2API + Bot Telegram (Bahasa Indonesia & Multibahasa)

Platform otomasi & API yang membungkus **[muse.ai](https://muse.ai/)** menjadi layanan **RESTful API kompatibel OpenAI**, dilengkapi **Panel Admin Web**, **Bot Telegram interaktif**, **Auto-Login OTP TempMail**, **Storyboard Serial**, **Studio Narasi**, **Google Drive Auto-Upload**, **VPN OpenVPN**, dan **Sistem Billing & Isolasi Sesi per User ID**.

> **Bahasa Utama: Bahasa Indonesia**, sekaligus tetap mendukung deteksi otomatis & antarmuka **English**, **中文 (Mandarin)**, dan bahasa lainnya (baik pada Panel Admin, Ekstensi Browser, transkrip audio Whisper, penyusunan Storyboard/Narasi, maupun deteksi pesan error Muse AI).

---

## Fitur Utama

### 1. API Kompatibel OpenAI + Panel Web Admin
- **Chat & Kode (`/v1/chat/completions`, `/v1/responses`, `/v1/messages`)**: mendukung teks, gambar (multimodal), dan output streaming SSE.
- **Buat & Edit Gambar (`/v1/images/generations`, `/v1/images/edits`, `/v1/images/tasks`)**.
- **Buat Video (`/v1/videos`, `/v1/videos/{task_id}/cancel`)**: mendukung text-to-video, image-to-video, kontrol durasi/rasio, rotasi multi-akun otomatis, cooldown 24 jam, dan pembatalan tugas live.
- **Panel Admin Web (`/admin`)**: berbahasa utama **Bahasa Indonesia** dengan opsi ganti bahasa ke **English** dan **中文** di pojok kanan atas.

### 2. Bot Telegram Interaktif (`telegram_bot.py`)
- **Auto-Login OTP Otomatis (`auto_login.py`)**: mendukung login 1 akun maupun banyak akun berurutan (*multi-login 1 per 1*) dengan pencarian OTP otomatis dari `mail.xzm.web.id` (TempMail).
- **Sistem Billing & Isolasi Sesi per User ID (`bot_access.py`)**:
  - `TELEGRAM_ADMIN_ID` memiliki akses Admin Permanen penuh.
  - ID Telegram lain otomatis menunggu persetujuan Admin melalui notifikasi interaktif (preset durasi **1 Jam – 30 Hari, Permanen**, atau **Durasi Custom** sesuai keinginan Admin).
  - Setiap User ID memiliki **sesi, riwayat chat, daftar akun `muse.ai`, koneksi Google Drive, storyboard, proyek narasi, dan file media yang terpisah**.
- **Storyboard & Serial Video (`storyboard.py`)**: menyusun naskah multi-episode otomatis dengan AI atau manual, menjaga konsistensi gaya & foto karakter, serta menggabungkan episode menjadi 1 video via FFmpeg.
- **Studio Narasi (`narration_studio.py`)**: kirim audio narasi panjang (mis. 7+ menit) → transkrip otomatis lokal pakai `faster-whisper` (deteksi otomatis Bahasa Indonesia, Inggris, dan bahasa lainnya) → AI merancang visual & titik jeda **Sisipan Kisah** → penggabungan video menjaga suara asli narator.
- **Google Drive Auto-Upload (`gdrive_sync.py`)**: video >47 MB / 300+ MB otomatis diunggah ke Google Drive memakai `rclone` (mendukung OAuth pribadi per user).
- **VPN OpenVPN & Proxy (`vpn_ovpn.py`, `proxy.py`)**: unggah/hubungkan profil `.ovpn` atau pasang proxy HTTP/SOCKS5 langsung dari bot.
- **Tombol Stop Proses (`/stop` / `🛑 Stop Proses`)**: hentikan proses render video, serial, narasi, atau antrean login kapan saja langsung dari Telegram.

---

## Instalasi Cepat di PC Linux

Lihat panduan lengkap di **[INSTALL_ID.md](INSTALL_ID.md)**:

```bash
git clone <URL_REPO_GITHUB_ANDA> muse2api
cd muse2api
chmod +x install.sh start.sh launcher.sh
./install.sh
```

Lalu edit `.env` (dari `.env.example`), isi `TELEGRAM_BOT_TOKEN` & `TELEGRAM_ADMIN_ID`, dan jalankan:

```bash
systemctl --user start muse2api.service muse2api-bot.service
```

---

## Dokumentasi Tambahan
- [INSTALL_ID.md](INSTALL_ID.md) — Panduan instalasi lengkap & konfigurasi `.env` / `systemd`
- [GENERATION_QUEUE.md](GENERATION_QUEUE.md) — Cara kerja antrean & batas waktu generasi
- [VERSION_REPORTING.md](VERSION_REPORTING.md) — Pelaporan versi & pembaruan
- [extension/README.md](extension/README.md) — Pemasangan ekstensi Chrome impor cookie

---

## Halaman Web Pengganti Bot Telegram (`webapp.py`)

Selain bot Telegram, fitur user kini tersedia sebagai halaman web
(`webapp.py` + `web_ui.html`, Bahasa Indonesia, ramah HP):

- **Jalankan**: `venv/bin/python -m uvicorn webapp:app --host 127.0.0.1 --port 18611`
  (di server ini sebagai service `museimam-web.service`, publik di
  https://museimam.xzm.web.id lewat Cloudflare Tunnel yang sama dengan panel admin).
- **Gerbang kode akses (voucher)**: `WEB_REQUIRE_LOGIN=1` di `.env` membuat
  pengunjung museimam harus memasukkan kode 12 digit. Admin masuk dengan
  kode admin (hanya hash sha256-nya di `WEB_ADMIN_CODE_HASH`), lalu dari menu
  **Billing & Akses** bisa generate voucher (preset 1 jam / 1 hari /
  7 hari / 30 hari / permanen, maks 50 sekali generate) untuk diberikan ke
  orang lain. Durasi adalah *waktu aktif*: hanya berkurang selama pemakai
  aktif, terjeda penuh saat logout, dan terjeda setelah 10 menit tanpa
  aktivitas (pengurangan per jeda idle maks 10 menit). Kode yang sama bisa
  dipakai masuk lagi selama sisa waktu masih ada, dengan satu sesi aktif
  (login baru menginvalidasi sesi lama). Voucher bisa dicabut kapan saja. Data voucher di
  `data/web_vouchers.json` (chmod 600, tidak masuk git). Panel musebot1
  memakai flag terpisah `MUSE2API_PANEL_REQUIRE_LOGIN` (default 0 = terbuka).
  API `/v1` tetap memakai API key.
- **Login panel admin** (`admin.html`): username `WEB_ADMIN_USERNAME` + sandi admin web yang sama (hash di `.env`), bukan API key. API key tetap untuk klien API `/v1`.
- **Auth/Billing**: user daftar username+password, status awal *pending*.
  Admin login dengan `WEB_ADMIN_USERNAME` dan password admin web
  (hash-nya di `WEB_ADMIN_PASSWORD_SALT`/`WEB_ADMIN_PASSWORD_HASH` pada `.env`,
  bukan API key), lalu
  menyetujui user dari menu **Billing & Akses** dengan preset 1 jam / 1 hari /
  7 hari / 30 hari / permanen, atau mencabut akses. Data user di
  `data/web_users.json` (hash pbkdf2, tidak masuk git).
- **Semua fitur bot sudah diporting ke web**: Chat AI (riwayat per user +
  Reset Chat), Buat Gambar dan Buat Video (prompt, rasio/durasi, gambar
  referensi, polling, Stop Proses, unduh hasil; hasil tersimpan per pemilik
  di menu **Riwayat Hasil** — `data/web_history.json` chmod 600 — tidak
  hilang saat refresh/logout, bisa diunduh ulang atau dihapus), **Login Akun (OTP)**
  (satu/banyak email, job background + progres + stop), **Storyboard/Serial**
  (buat manual/AI, edit & tambah episode, foto referensi, render per
  episode/semua, audit QC, gabung ffmpeg + unduh), **Studio Narasi**
  (upload audio, transkrip faster-whisper, segmen + Sisipan Kisah, render,
  audit QC, gabung + unduh), Buat Email Baru, Daftar Akun, Status Server,
  **VPN OpenVPN** (upload/hapus profil .ovpn, auth global/per profil,
  hubungkan/putuskan + status IP; butuh paket `openvpn` di server),
  **Proxy HTTP/SOCKS5** (simpan/tes/pasang global/per akun/hapus, password
  tidak pernah dikirim ke browser), **Google Drive** (status rclone, hubungkan
  via token `rclone authorize "drive"`, folder/auto-upload, upload video
  server/file + riwayat), Cek IP Server, Panduan, Billing & Akses.
  Proyek storyboard/narasi memakai penyimpanan `data/` yang sama dengan bot,
  jadi proyek dari bot tampil juga di web dan sebaliknya. Di web, proyek
  terpisah per pemilik (field `owner` = sesi pembuat, mis. `voucher:<id>`):
  pemakai voucher hanya melihat/mengakses proyeknya sendiri (proyek orang
  lain = 404, termasuk download/render/job terkait), admin melihat semua
  dengan label pemilik, dan proyek lama tanpa owner dianggap milik admin.
- Web app memanggil muse2api lokal dari sisi server; API key tidak pernah
  dikirim ke browser. Kalau belum ada akun Muse terhubung, fitur generasi
  menampilkan pesan jelas dan admin perlu menambahkan akun di panel admin.
