#!/usr/bin/env bash
set -e
BASE=/home/hatch/workspace/repos/yusimmuse2api-bot/deploy-local
if ! (exec 3<>/dev/tcp/127.0.0.53/53) 2>/dev/null; then
  nohup python3 "$BASE/dns_stub.py" >> "$BASE/dns_stub.log" 2>&1 &
  sleep 1
fi
# Direct egress TLS is intercepted in this runtime; cloudflared must reach
# the Cloudflare edge through the runtime HTTP proxy (CONNECT works there).
python3 - <<'PY'
import os, urllib.parse, pathlib
raw=os.environ.get('https_proxy') or os.environ.get('HTTPS_PROXY') or ''
if raw:
    u=urllib.parse.urlparse(raw)
    cfg=("strict_chain\nproxy_dns\ntcp_read_time_out 30000\ntcp_connect_time_out 10000\n"
         "[ProxyList]\n"
         f"http {u.hostname} {u.port} {urllib.parse.unquote(u.username or '')} {urllib.parse.unquote(u.password or '')}\n")
    p=pathlib.Path('/home/hatch/workspace/repos/yusimmuse2api-bot/deploy-local/proxychains.conf')
    p.write_text(cfg); p.chmod(0o600)
PY
exec unshare --mount bash -c '
  mount --bind /home/hatch/workspace/repos/yusimmuse2api-bot/deploy-local/resolv.conf /etc/resolv.conf
  export HOME=/home/hatch/workspace/repos/yusimmuse2api-bot/deploy-local/cloudflared
  exec
    /home/hatch/workspace/repos/yusimmuse2api-bot/deploy-local/bin/cloudflared tunnel \
    --config /home/hatch/workspace/repos/yusimmuse2api-bot/deploy-local/cloudflared/config.yml \
    --protocol http2 --edge-ip-version 4 --no-autoupdate run musebot1
'
