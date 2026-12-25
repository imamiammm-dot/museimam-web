#!/bin/bash
# Runs INSIDE a pasta user+net namespace (started by run_proton.sh).
# OpenVPN gets a real tun device here (we have NET_ADMIN in this userns),
# connects to Proton TCP/443 through the host relay proxy (gateway maps
# to host loopback), then a small HTTP proxy on :18081 serves the host
# with Proton egress.
set -u
cd "$(dirname "$0")/.."
LOG=deploy-local/proton.log
PROFILE="${PROTON_PROFILE:-us-ca-407.protonvpn.tcp.ovpn}"

GW=$(ip route show default | awk '{print $3; exit}')
echo "[proton-ns] gateway=$GW profile=$PROFILE" >> "$LOG"

# runtime config: single remote on 443 + http-proxy via host relay
REMOTE_IP=$(awk '/^remote /{print $2; exit}' "data/ovpn/$PROFILE")
grep -v '^remote ' "data/ovpn/$PROFILE" > deploy-local/proton-runtime.ovpn
printf 'remote %s 443\nhttp-proxy %s 18080\n' "$REMOTE_IP" "$GW" >> deploy-local/proton-runtime.ovpn
chmod 600 deploy-local/proton-runtime.ovpn

while true; do
  echo "[proton-ns] starting openvpn $(date -Is)" >> "$LOG"
  /usr/sbin/openvpn --config deploy-local/proton-runtime.ovpn \
    --dev tun0 --connect-timeout 30 --verb 3 \
    --ping 10 --ping-restart 60 >> "$LOG" 2>&1 &
  OVPN_PID=$!
  # wait for tun + default route via tun
  for i in $(seq 1 60); do
    if ip addr show tun0 >/dev/null 2>&1 && grep -q 'Initialization Sequence Completed' "$LOG"; then
      break
    fi
    kill -0 "$OVPN_PID" 2>/dev/null || break
    sleep 1
  done
  if ip addr show tun0 >/dev/null 2>&1; then
    echo "[proton-ns] tun0 up: $(ip -br addr show tun0)" >> "$LOG"
    python3 deploy-local/proton_proxy.py >> deploy-local/proton_proxy.log 2>&1 &
    PROXY_PID=$!
    wait "$OVPN_PID"
    echo "[proton-ns] openvpn exited rc=$?, restarting in 10s" >> "$LOG"
    kill "$PROXY_PID" 2>/dev/null
  else
    echo "[proton-ns] openvpn failed to bring tun0 up, retry in 15s" >> "$LOG"
    kill "$OVPN_PID" 2>/dev/null
    sleep 15
  fi
  sleep 5
done
