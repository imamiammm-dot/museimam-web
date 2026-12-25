#!/usr/bin/env python3
"""Tiny DNS stub: answers Cloudflare Tunnel edge discovery from known records.
The runtime resolver returns no SRV records, which stops cloudflared.
Other queries get NXDOMAIN-ish empty answers; cloudflared only needs these."""
import socket, struct, threading

EDGE = {
    'region1.v2.argotunnel.com': ['127.0.0.1'],
    'region2.v2.argotunnel.com': ['127.0.0.1'],
}
SRV = [(1,'region1.v2.argotunnel.com'), (2,'region2.v2.argotunnel.com')]

def encode_name(name):
    return b''.join(bytes([len(p)])+p.encode() for p in name.rstrip('.').split('.'))+b'\x00'

def parse(data):
    tid, flags, qd = struct.unpack('>HHH', data[:6])
    pos=12; labels=[]
    while data[pos]!=0:
        ln=data[pos]; labels.append(data[pos+1:pos+1+ln].decode()); pos+=1+ln
    pos+=1
    qtype,qclass=struct.unpack('>HH', data[pos:pos+4]); pos+=4
    return tid, '.'.join(labels).lower(), qtype, data[12:pos]

def handle(data, addr, sock):
    try:
        tid,name,qtype,question=parse(data)
    except Exception:
        return
    answers=[]
    if qtype==33 and name=='_v2-origintunneld._tcp.argotunnel.com':
        for prio,target in SRV:
            rdata=struct.pack('>HHH',prio,1,7844)+encode_name(target)
            answers.append(b'\xc0\x0c'+struct.pack('>HHIH',33,1,300,len(rdata))+rdata)
    elif qtype==1 and name in EDGE:
        for ip in EDGE[name]:
            rdata=socket.inet_aton(ip)
            answers.append(b'\xc0\x0c'+struct.pack('>HHIH',1,1,300,4)+rdata)
    # AAAA / anything else: NOERROR, no answers
    header=struct.pack('>HHHHHH',tid,0x8180,1,len(answers),0,0)
    sock.sendto(header+question+b''.join(answers), addr)

def handle_tcp(conn):
    try:
        while True:
            hdr=conn.recv(2)
            if len(hdr)<2:
                return
            ln=struct.unpack('>H',hdr)[0]
            data=b''
            while len(data)<ln:
                chunk=conn.recv(ln-len(data))
                if not chunk:
                    return
                data+=chunk
            class Fake:
                def sendto(self, payload, addr):
                    conn.sendall(struct.pack('>H',len(payload))+payload)
            handle(data, None, Fake())
    except Exception:
        return
    finally:
        conn.close()

def main():
    # UDP sendto is blocked in this runtime; serve DNS over TCP and
    # resolv.conf uses `options use-vc` to force TCP.
    sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
    sock.bind(('127.0.0.53',53))
    sock.listen(50)
    while True:
        conn,_=sock.accept()
        threading.Thread(target=handle_tcp,args=(conn,),daemon=True).start()

if __name__=='__main__':
    main()
