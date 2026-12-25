# Pasang MuseImam Web di Server/Akun Muse Lain

Repo ini adalah versi web (tanpa bot Telegram). Satu pemasangan = satu
server mandiri dengan domain, database voucher, dan pool akun muse.ai
sendiri. Untuk menambah kapasitas, pasang salinan di server lain dengan
subdomain berbeda (mis. museimam2.xzm.web.id), lalu jual voucher per
server. Jangan memakai database voucher yang sama di dua server.

## Langkah ringkas

1. Clone repo private ini (butuh akses GitHub pemilik).
2. Jalankan `./install.sh`, buat `.env` dari `.env.example`:
   - `MUSE2API_KEY` acak baru (jangan pakai kunci server lain)
   - `WEB_REQUIRE_LOGIN=1`
   - `WEB_ADMIN_USERNAME` + hash password admin
     (`WEB_ADMIN_PASSWORD_SALT`/`WEB_ADMIN_PASSWORD_HASH`, PBKDF2)
   - `WEB_ADMIN_CODE_HASH` = sha256 kode admin 12 digit baru
   - `MUSE2API_DEFAULT_PROXY` bila memakai egress VPN/proxy
   - `MUSE2API_CONCURRENCY` sesuaikan RAM/CPU (default 2)
3. Jalankan dua service (contoh unit di `deploy-local/`):
   - `muse2api` : uvicorn app:app 127.0.0.1:18610 (panel admin + /v1)
   - `museimam-web` : uvicorn webapp:app 127.0.0.1:18611 (web voucher)
4. Ekspos via Cloudflare Tunnel hostname baru -> 127.0.0.1:18611
   (dan hostname panel -> 18610 bila perlu). Di runtime Muse,
   `deploy-local/ensure_up.sh` + `watchdog.sh` menangani DNS stub,
   edge forwarder, relay proxy, dan pemulihan otomatis; sesuaikan
   hostname di skrip tersebut.
5. Egress: siapkan profil OpenVPN TCP + kredensial sendiri bila ingin
   IP keluar bukan lokal (`deploy-local/run_proton.sh`).
6. Isi pool akun muse.ai lewat menu Login Akun (OTP) sebagai admin.
7. Verifikasi: halaman masuk kode tampil, voucher tes bisa redeem,
   menu admin tersembunyi untuk voucher, generate + unduh + riwayat jalan.

## Catatan keamanan

- `.env`, `data/web_vouchers.json`, kredensial VPN/tunnel, dan data
  pengguna TIDAK ada di repo; buat baru di tiap server.
- Kode admin dan API key tiap server harus berbeda.
- Panel admin (18610) tidak memakai login secara default
  (`MUSE2API_PANEL_REQUIRE_LOGIN=0`); pertimbangkan mengaktifkannya
  atau membatasi akses hostname panel.
