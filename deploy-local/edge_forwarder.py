#!/usr/bin/env python3
"""Forward cloudflared edge TCP (127.0.0.1:7844) via the runtime HTTP proxy
to a real Cloudflare edge IP:7844. Direct egress TLS is intercepted here,
but proxy CONNECT to the edge works. DNS stub points region*.v2.argotunnel.com
at 127.0.0.1 so cloudflared dials this forwarder; TLS stays end-to-end."""
import base64, os, socket, threading, urllib.parse, itertools

EDGE_IPS = ['region1.v2.argotunnel.com','region2.v2.argotunnel.com']
_counter = itertools.count()

def pipe(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except Exception:
        pass
    finally:
        for s in (a, b):
            try: s.shutdown(socket.SHUT_RDWR)
            except Exception: pass

def handle(client):
    raw = os.environ.get('https_proxy') or os.environ.get('HTTPS_PROXY') or ''
    u = urllib.parse.urlparse(raw)
    edge = EDGE_IPS[next(_counter) % len(EDGE_IPS)]
    try:
        upstream = socket.create_connection((u.hostname, u.port), timeout=15)
        auth = base64.b64encode(f"{urllib.parse.unquote(u.username or '')}:{urllib.parse.unquote(u.password or '')}".encode()).decode()
        req = (f"CONNECT {edge}:7844 HTTP/1.1\r\nHost: {edge}:7844\r\n"
               f"Proxy-Authorization: Basic {auth}\r\nProxy-Connection: Keep-Alive\r\n\r\n")
        upstream.sendall(req.encode())
        resp = b''
        while b'\r\n\r\n' not in resp:
            chunk = upstream.recv(4096)
            if not chunk:
                raise ConnectionError('proxy closed during CONNECT')
            resp += chunk
        if b' 200 ' not in resp.split(b'\r\n')[0]:
            raise ConnectionError(f"proxy CONNECT failed: {resp.splitlines()[0]!r}")
        rest = resp.split(b'\r\n\r\n', 1)[1]
        if rest:
            client.sendall(rest)
        threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
        pipe(upstream, client)
    except Exception as e:
        print('forwarder error:', e, flush=True)
        try: client.close()
        except Exception: pass

def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(('127.0.0.1', 7844)); srv.listen(50)
    print('edge forwarder listening on 127.0.0.1:7844', flush=True)
    while True:
        client, _ = srv.accept()
        threading.Thread(target=handle, args=(client,), daemon=True).start()

if __name__ == '__main__':
    main()
