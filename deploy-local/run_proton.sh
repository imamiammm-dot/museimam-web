#!/usr/bin/env bash
# Proton VPN egress supervisor (single instance).
# openvpn2socks (userspace OpenVPN + gVisor netstack, no TUN needed)
# dials Proton TCP/443 through the local relay (127.0.0.1:18080, which
# holds the runtime proxy credentials) and exposes SOCKS5 on
# 127.0.0.1:18081. All muse2api outbound traffic uses that SOCKS5, so
# the public egress IP is Proton's. Rotates through the imported
# profiles in data/ovpn/ if a server fails.
#
# Single-instance via flock: a second supervisor exits immediately.
# This prevents two supervisors/openvpn2socks fighting over port
# 18081 after a VM replacement, where a dead VPN session can keep
# holding the port while egress is broken.
BASE=/home/hatch/workspace/repos/yusimmuse2api-bot
DEPLOY="$BASE/deploy-local"
LOG="$DEPLOY/proton.log"
cd "$BASE" || exit 1

exec 9>"$DEPLOY/proton.lock"
if ! flock -n 9; then
  echo "[run_proton] $(date -Is) supervisor lain sudah jalan, keluar" >> "$LOG"
  exit 0
fi
echo $$ > "$DEPLOY/proton.pid"

child=""
cleanup() {
  if [ -n "$child" ] && kill -0 "$child" 2>/dev/null; then
    kill -TERM "$child" 2>/dev/null
    wait "$child" 2>/dev/null
  fi
  rm -f "$DEPLOY/proton.pid" "$DEPLOY/proton_child.pid"
  exit 0
}
trap cleanup TERM INT

while true; do
  for profile in data/ovpn/*.ovpn; do
    [ -f "$profile" ] || continue
    echo "[run_proton] $(date -Is) connecting via $profile" >> "$LOG"
    deploy-local/bin/openvpn2socks \
      -config "$profile" -port 443 \
      -http-proxy 127.0.0.1:18080 \
      -listen 127.0.0.1:18081 \
      -allow-no-server-identity >> "$LOG" 2>&1 &
    child=$!
    echo "$child" > "$DEPLOY/proton_child.pid"
    wait "$child"
    rc=$?
    child=""
    rm -f "$DEPLOY/proton_child.pid"
    echo "[run_proton] $(date -Is) exited rc=$rc ($profile), next profile in 10s" >> "$LOG"
    sleep 10 & wait $!
  done
  sleep 30 & wait $!
done
