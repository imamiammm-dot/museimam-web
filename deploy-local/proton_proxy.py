#!/usr/bin/env python3
"""Tiny HTTP proxy running inside the Proton VPN network namespace.
All outbound connections go through the OpenVPN tun device, so the
egress IP is Proton's. DNS is resolved via Proton's resolver (10.2.0.1)
through the tunnel."""
import socket, struct, threading, sys, random

LISTEN = ("0.0.0.0", 18081)
DNS_SERVER = "10.2.0.1"

def dns_resolve(host):
    if all(c.isdigit() or c == "." for c in host):
        return host
    tid = random.randint(0, 65535)
    qname = b"".join(bytes([len(p)]) + p.encode() for p in host.split(".")) + b"\x00"
    query = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0) + qname + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    try:
        s.sendto(query, (DNS_SERVER, 53))
        data, _ = s.recvfrom(2048)
    finally:
        s.close()
    ancount = struct.unpack(">H", data[6:8])[0]
    off = 12 + len(qname) + 4
    for _ in range(ancount):
        while data[off] != 0:
            if data[off] & 0xC0 == 0xC0:
                off += 1
                break
            off += data[off] + 1
        off += 1
        rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[off:off+10])
        off += 10
        if rtype == 1 and rdlen == 4:
            return socket.inet_ntoa(data[off:off+4])
        off += rdlen
    raise OSError(f"DNS no A record for {host}")

def pipe(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

def handle(client):
    try:
        client.settimeout(30)
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 65536:
            chunk = client.recv(4096)
            if not chunk:
                return
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        method, target = lines[0].split(" ")[:2]
        if method.upper() == "CONNECT":
            host, _, port = target.rpartition(":")
            upstream = socket.create_connection((dns_resolve(host), int(port or 443)), timeout=20)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                upstream.sendall(rest)
        else:
            # plain HTTP absolute-form
            from urllib.parse import urlparse
            u = urlparse(target)
            host, port = u.hostname, u.port or 80
            upstream = socket.create_connection((dns_resolve(host), port), timeout=20)
            path = u.path or "/"
            if u.query:
                path += "?" + u.query
            lines[0] = f"{method} {path} HTTP/1.1"
            lines = [l for l in lines if not l.lower().startswith("proxy-")]
            upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1") + rest)
        client.settimeout(None)
        upstream.settimeout(None)
        t = threading.Thread(target=pipe, args=(client, upstream), daemon=True)
        t.start()
        pipe(upstream, client)
    except Exception as e:
        try:
            client.sendall(f"HTTP/1.1 502 Bad Gateway\r\n\r\n{e}".encode())
        except OSError:
            pass
    finally:
        try:
            client.close()
        except OSError:
            pass

def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(LISTEN)
    srv.listen(128)
    print(f"proton proxy listening on {LISTEN}", flush=True)
    while True:
        c, _ = srv.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()

if __name__ == "__main__":
    main()
