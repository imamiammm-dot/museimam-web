#!/usr/bin/env bash
# Recovery check for musebot1.xzm.web.id (admin panel) and
# museimam.xzm.web.id (web pengganti bot Telegram).
# Exit quietly if both public pages already answer 200.
BASE=/home/hatch/workspace/repos/yusimmuse2api-bot/deploy-local
# Satu ensure_up pada satu waktu: cron 2 menit dan watchdog 30 detik
# bisa memanggil bersamaan; yang kedua menunggu, bukan ikut campur
# (terutama saat restart Proton di bawah).
exec 8>"$BASE/ensure_up.lock"
if ! flock -w 60 8; then
  echo "ensure_up lain masih jalan, lewati"
  exit 0
fi
# Segarkan proxy runtime untuk panggilan keluar dari service systemd
# (TempMail, cek IP, Drive). Kredensial berotasi per eksekusi.
if [ -n "${https_proxy:-${HTTPS_PROXY:-}}" ]; then
  ( umask 077; printf '%s' "${https_proxy:-$HTTPS_PROXY}" > "$BASE/.proxy_env" )
fi
REPO=/home/hatch/workspace/repos/yusimmuse2api-bot
# Relay proxy lokal untuk panggilan keluar service (TempMail/IP/OTP/Drive).
# Harus dimulai dari env exec/cron agar kredensial proxy runtime diterima.
if ! (exec 3<>/dev/tcp/127.0.0.1/18080) 2>/dev/null; then
  setsid nohup python3 "$BASE/http_proxy_relay.py" >> "$BASE/http_proxy_relay.log" 2>&1 < /dev/null 8>&- &
fi
# Watchdog lokal 30 detik (cron 2 menit pengaman bila VM diganti).
if [ ! -f "$BASE/watchdog.pid" ] || ! kill -0 "$(cat "$BASE/watchdog.pid" 2>/dev/null)" 2>/dev/null; then
  setsid nohup "$BASE/watchdog.sh" >> "$BASE/watchdog.log" 2>&1 < /dev/null 8>&- &
fi
# Proton VPN egress (SOCKS5 127.0.0.1:18081 via openvpn2socks).
# Port terbuka TIDAK cukup: sesi VPN bisa mati sementara openvpn2socks
# tetap memegang port, dan generate gagal proxy timeout. Jadi cek
# egress beneran lewat SOCKS5. Restart hanya bila egress terkonfirmasi
# mati berkali-kali selama ~45 detik, agar generate yang sedang jalan
# tidak diganggu. openvpn2socks punya reconnect internal yang pulih
# dalam hitungan detik (terlihat di proton.log 2026-12-27 dini hari:
# reconnect sukses, lalu supervisor tetap direstart karena cek egress
# keburu gagal dua kali dalam 5 detik). Dua endpoint cek IP dipakai
# agar satu endpoint yang lambat/mati tidak memicu restart palsu.
proton_recovered=0
egress_ok() {
  curl -s --max-time 8 -x socks5h://127.0.0.1:18081 https://api.ipify.org 2>/dev/null | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' && return 0
  curl -s --max-time 8 -x socks5h://127.0.0.1:18081 https://icanhazip.com 2>/dev/null | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'
}
port_open() { (exec 3<>/dev/tcp/127.0.0.1/"$1") 2>/dev/null; }
start_proton() {
  setsid nohup "$BASE/run_proton.sh" >> "$BASE/proton_supervisor.log" 2>&1 < /dev/null 8>&- &
}
wait_egress() { # $1 = detik maksimum
  local deadline=$(( $(date +%s) + $1 ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    egress_ok && return 0
    sleep 5
  done
  egress_ok
}
stop_proton() {
  # Bunuh lewat pidfile; fallback pgrep pola persis. Supervisor baru
  # punya trap yang ikut membunuh openvpn2socks anaknya.
  local pid
  if [ -f "$BASE/proton.pid" ]; then
    pid=$(cat "$BASE/proton.pid" 2>/dev/null)
    if [ -n "$pid" ] && grep -qa 'run_proton' "/proc/$pid/cmdline" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null || true
    fi
  fi
  for pid in $(pgrep -f 'deploy-local/run_proton\.sh' 2>/dev/null); do
    [ "$pid" != "$$" ] && kill -TERM "$pid" 2>/dev/null || true
  done
  for i in $(seq 1 10); do port_open 18081 || break; sleep 1; done
  # Sisa openvpn2socks yatim yang masih memegang port.
  for pid in $(pgrep -x openvpn2socks 2>/dev/null); do
    kill -TERM "$pid" 2>/dev/null || true
  done
  for i in $(seq 1 5); do port_open 18081 || break; sleep 1; done
  for pid in $(pgrep -x openvpn2socks 2>/dev/null); do
    kill -KILL "$pid" 2>/dev/null || true
  done
}
if ! port_open 18081; then
  echo "proton port 18081 mati, menyalakan supervisor"
  start_proton
  if wait_egress 90; then proton_recovered=1; else echo "proton egress belum pulih setelah start"; fi
elif ! egress_ok; then
  # Beri reconnect internal openvpn2socks kesempatan pulih dulu:
  # cek ulang tiap 10 detik sampai ~45 detik sebelum restart paksa.
  egress_dead=1
  for i in 1 2 3 4; do
    sleep 10
    if egress_ok; then egress_dead=0; break; fi
  done
  if [ "$egress_dead" = "1" ]; then
    echo "proton port terbuka tapi egress mati >45 detik, restart supervisor"
    stop_proton
    start_proton
    if wait_egress 90; then
      proton_recovered=1
      echo "proton egress pulih"
    else
      echo "proton egress belum pulih setelah restart"
    fi
  fi
fi
code1=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 https://musebot1.xzm.web.id/ || echo 000)
code2=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 https://museimam.xzm.web.id/ || echo 000)
if [ "$code1" = "200" ] && [ "$code2" = "200" ]; then
  if [ "$proton_recovered" = "1" ]; then
    echo "RECOVERED proton egress, musebot1 + museimam HTTP 200"
  else
    echo "OK musebot1 + museimam HTTP 200"
  fi
  exit 0
fi
echo "musebot1 HTTP $code1, museimam HTTP $code2 - recovering"
# Services (units live in /etc, may vanish on VM replacement)
for unit in muse2api museimam-web; do
  if ! systemctl cat "$unit.service" >/dev/null 2>&1; then
    cp "$BASE/$unit.service" "/etc/systemd/system/$unit.service"
    systemctl daemon-reload
    systemctl enable "$unit.service" >/dev/null 2>&1 || true
  fi
  systemctl start "$unit.service" || true
done
# Chrome for generation (apt install does not survive VM replacement)
if ! command -v google-chrome >/dev/null 2>&1; then
  echo "google-chrome missing, reinstalling"
  curl -fsSL -o /tmp/google-chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb \
    && apt-get install -y /tmp/google-chrome.deb >/dev/null 2>&1 || echo "chrome reinstall failed"
fi
# DNS stub + edge forwarder + tunnel, fresh proxy credentials from this env.
# Only restart the tunnel stack if a public hostname is actually down;
# if only the webapp was down, starting its service above is enough.
if [ "$code1" != "200" ] || [ "$code2" != "200" ]; then
  # give a just-started webapp a chance before tearing down the tunnel
  sleep 3
  code2=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 https://museimam.xzm.web.id/ || echo 000)
  code1=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 https://musebot1.xzm.web.id/ || echo 000)
  if [ "$code1" = "200" ] && [ "$code2" = "200" ]; then
    echo "RECOVERED (service restart only)"
    exit 0
  fi
  pkill -f '[c]loudflared tunnel' || true
  pkill -f '[e]dge_forwarder.py' || true
  pkill -f '[d]ns_stub.py' || true
  sleep 1
  nohup python3 "$BASE/dns_stub.py" >> "$BASE/dns_stub.log" 2>&1 8>&- &
  nohup python3 "$BASE/edge_forwarder.py" >> "$BASE/edge_forwarder.log" 2>&1 8>&- &
  sleep 1
  nohup "$BASE/run_tunnel.sh" >> "$BASE/cloudflared.log" 2>&1 8>&- &
fi
for i in $(seq 1 15); do
  sleep 4
  code1=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 https://musebot1.xzm.web.id/ || echo 000)
  code2=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 https://museimam.xzm.web.id/ || echo 000)
  echo "recovery try $i musebot1 HTTP $code1 museimam HTTP $code2"
  if [ "$code1" = "200" ] && [ "$code2" = "200" ]; then echo "RECOVERED"; exit 0; fi
done
echo "FAILED to recover, musebot1 HTTP $code1 museimam HTTP $code2"
exit 1
