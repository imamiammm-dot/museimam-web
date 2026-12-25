#!/usr/bin/env bash
# Recovery check for musebot1.xzm.web.id (admin panel) and
# museimam.xzm.web.id (web pengganti bot Telegram).
# Exit quietly if both public pages already answer 200.
BASE=/home/hatch/workspace/repos/yusimmuse2api-bot/deploy-local
# Segarkan proxy runtime untuk panggilan keluar dari service systemd
# (TempMail, cek IP, Drive). Kredensial berotasi per eksekusi.
if [ -n "${https_proxy:-${HTTPS_PROXY:-}}" ]; then
  ( umask 077; printf '%s' "${https_proxy:-$HTTPS_PROXY}" > "$BASE/.proxy_env" )
fi
REPO=/home/hatch/workspace/repos/yusimmuse2api-bot
# Relay proxy lokal untuk panggilan keluar service (TempMail/IP/OTP/Drive).
# Harus dimulai dari env exec/cron agar kredensial proxy runtime diterima.
if ! (exec 3<>/dev/tcp/127.0.0.1/18080) 2>/dev/null; then
  setsid nohup python3 "$BASE/http_proxy_relay.py" >> "$BASE/http_proxy_relay.log" 2>&1 < /dev/null &
fi
# Watchdog lokal 30 detik (cron 2 menit pengaman bila VM diganti).
if [ ! -f "$BASE/watchdog.pid" ] || ! kill -0 "$(cat "$BASE/watchdog.pid" 2>/dev/null)" 2>/dev/null; then
  setsid nohup "$BASE/watchdog.sh" >> "$BASE/watchdog.log" 2>&1 < /dev/null &
fi
# Proton VPN egress (SOCKS5 127.0.0.1:18081 via openvpn2socks).
if ! (exec 3<>/dev/tcp/127.0.0.1/18081) 2>/dev/null; then
  setsid nohup "$BASE/run_proton.sh" >> "$BASE/proton_supervisor.log" 2>&1 < /dev/null &
fi
code1=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 https://musebot1.xzm.web.id/ || echo 000)
code2=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 https://museimam.xzm.web.id/ || echo 000)
if [ "$code1" = "200" ] && [ "$code2" = "200" ]; then
  echo "OK musebot1 + museimam HTTP 200"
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
  nohup python3 "$BASE/dns_stub.py" >> "$BASE/dns_stub.log" 2>&1 &
  nohup python3 "$BASE/edge_forwarder.py" >> "$BASE/edge_forwarder.log" 2>&1 &
  sleep 1
  nohup "$BASE/run_tunnel.sh" >> "$BASE/cloudflared.log" 2>&1 &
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
