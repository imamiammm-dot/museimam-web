#!/usr/bin/env bash
# Watchdog lokal: cek tiap 30 detik, pulihkan bila ada yang mati.
# Cron recovery (tiap 2 menit) adalah pengaman bila VM diganti dan
# proses ini ikut mati; ensure_up.sh menyalakan watchdog ini lagi.
# Watchdog sengaja hanya cek port, BUKAN egress Proton: cek egress +
# restart supervisor hanya dilakukan ensure_up.sh (cron 2 menit) di
# bawah lock, agar tidak ada restart VPN agresif tiap 30 detik saat
# VPN sedang reconnect (butuh puluhan detik) atau generate berjalan.
# Port 18081 mati total tetap tertangkap watchdog -> ensure_up.
BASE=/home/hatch/workspace/repos/yusimmuse2api-bot/deploy-local
echo $$ > "$BASE/watchdog.pid"
while true; do
  ok=1
  for port in 18610 18611 18080 18081; do
    (exec 3<>/dev/tcp/127.0.0.1/$port) 2>/dev/null || ok=0
  done
  if [ "$ok" = "0" ]; then
    echo "[watchdog] $(date -Is) ada port mati, menjalankan ensure_up" >> "$BASE/watchdog.log"
    bash "$BASE/ensure_up.sh" >> "$BASE/watchdog.log" 2>&1
  fi
  sleep 30
done
