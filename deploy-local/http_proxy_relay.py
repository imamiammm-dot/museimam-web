#!/usr/bin/env python3
"""Local HTTP proxy relay (127.0.0.1:18080) for systemd services.

This runtime only accepts its egress proxy credentials from processes it
spawned (exec/cron identity); systemd services using the same credentials
get 407. This relay is started from an exec/cron environment (like
edge_forwarder.py), holds the runtime proxy credentials in its own env,
and lets local services use it as a plain no-auth HTTP proxy. TLS stays
end-to-end through CONNECT.
"""
import base64
import os
import socket
import threading
import urllib.parse

LISTEN = ("127.0.0.1", 18080)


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
            try:
                s.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass


def read_headers(sock):
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 65536:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return head.decode("iso-8859-1", "replace"), rest


def upstream_connect(target):
    raw = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
    u = urllib.parse.urlparse(raw)
    if not u.hostname:
        raise ConnectionError("runtime proxy env missing")
    upstream = socket.create_connection((u.hostname, u.port), timeout=20)
    auth = base64.b64encode(
        f"{urllib.parse.unquote(u.username or '')}:"
        f"{urllib.parse.unquote(u.password or '')}".encode()).decode()
    req = (f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
           f"Proxy-Authorization: Basic {auth}\r\n"
           f"Proxy-Connection: Keep-Alive\r\n\r\n")
    upstream.sendall(req.encode())
    head, rest = read_headers(upstream)
    if " 200 " not in head.split("\r\n")[0]:
        upstream.close()
        raise ConnectionError(f"proxy CONNECT failed: {head.splitlines()[0]!r}")
    return upstream, rest


def handle(client):
    try:
        head, rest = read_headers(client)
        if not head:
            client.close()
            return
        lines = head.split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        if method.upper() == "CONNECT":
            upstream, urest = upstream_connect(target)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if urest:
                client.sendall(urest)
            if rest:
                upstream.sendall(rest)
        else:
            # Plain HTTP proxy request: absolute URI in request line.
            u = urllib.parse.urlparse(target)
            host = u.hostname or ""
            port = u.port or 80
            upstream, urest = upstream_connect(f"{host}:{port}")
            path = u.path or "/"
            if u.query:
                path += "?" + u.query
            headers = [ln for ln in lines[1:]
                       if not ln.lower().startswith(("proxy-", "host:"))]
            req = "\r\n".join(
                [f"{method} {path} HTTP/1.1", f"Host: {u.netloc}"] + headers)
            upstream.sendall(req.encode("iso-8859-1") + b"\r\n\r\n" + rest)
            if urest:
                client.sendall(urest)
        threading.Thread(target=pipe, args=(client, upstream),
                         daemon=True).start()
        pipe(upstream, client)
    except Exception as e:
        print("relay error:", e, flush=True)
        try:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            client.close()
        except Exception:
            pass


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(LISTEN)
    srv.listen(100)
    print("http proxy relay listening on 127.0.0.1:18080", flush=True)
    while True:
        client, _ = srv.accept()
        threading.Thread(target=handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
