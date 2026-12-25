#!/usr/bin/env bash
# Proton VPN egress supervisor.
# openvpn2socks (userspace OpenVPN + gVisor netstack, no TUN needed)
# dials Proton TCP/443 through the local relay (127.0.0.1:18080, which
# holds the runtime proxy credentials) and exposes SOCKS5 on
# 127.0.0.1:18081. All muse2api outbound traffic uses that SOCKS5, so
# the public egress IP is Proton's. Rotates through the imported
# profiles in data/ovpn/ if a server fails.
BASE=/home/hatch/workspace/repos/yusimmuse2api-bot
LOG="$BASE/deploy-local/proton.log"
cd "$BASE" || exit 1
while true; do
  for profile in data/ovpn/*.ovpn; do
    [ -f "$profile" ] || continue
    echo "[run_proton] $(date -Is) connecting via $profile" >> "$LOG"
    deploy-local/bin/openvpn2socks \
      -config "$profile" -port 443 \
      -http-proxy 127.0.0.1:18080 \
      -listen 127.0.0.1:18081 \
      -allow-no-server-identity >> "$LOG" 2>&1
    echo "[run_proton] $(date -Is) exited rc=$? ($profile), next profile in 10s" >> "$LOG"
    sleep 10
  done
  sleep 30
done
