#!/usr/bin/env python3
"""Local DNS forwarder: 360 DoH primary, plain DNS fallback.

systemd-resolved points at 127.0.0.1:5353. This process answers wire-format
DNS queries by POSTing them to 360 DoH, and falls back to ordinary DNS when
DoH is unreachable (network switch, outage, or bootstrap failure).

The DoH hostname is resolved against plain DNS servers directly, never
through the system resolver, so it cannot loop back into this process.
"""
import http.client
import os
import socket
import ssl
import struct
import sys
import threading
import time

DOH_SNI = "doh.360.cn"
DOH_PATH = "/dns-query"
# Seed addresses for doh.360.cn, used only if bootstrap DNS is unreachable.
DOH_SEED_IPS = ["101.91.111.153", "36.99.170.86", "106.63.24.74"]
BOOTSTRAP_DNS = ["223.5.5.5", "119.29.29.29", "114.114.114.114"]
FALLBACK_DNS = ["223.5.5.5", "119.29.29.29", "114.114.114.114",
                "202.103.24.68", "202.103.44.150"]
LISTEN = "127.0.0.1"
PORT = int(os.environ.get("DOH360_PORT", "5353"))
DOH_TIMEOUT = float(os.environ.get("DOH360_DOH_TIMEOUT", "2.5"))
DNS_TIMEOUT = float(os.environ.get("DOH360_DNS_TIMEOUT", "2.0"))
FORCE_FALLBACK = os.environ.get("DOH360_FORCE_FALLBACK") == "1"
FORCE_DOH_FAIL = os.environ.get("DOH360_FORCE_DOH_FAIL") == "1"
BOOTSTRAP_TTL = 600.0
COOLDOWN = 60.0

CTX = ssl.create_default_context()

_doh_ips = list(DOH_SEED_IPS)
_bootstrap_at = 0.0
_doh_down_until = 0.0
_lock = threading.Lock()


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def encode_name(name):
    out = bytearray()
    for label in name.rstrip(".").split("."):
        out.append(len(label))
        out += label.encode("ascii")
    out.append(0)
    return bytes(out)


def skip_name(wire, pos):
    while pos < len(wire):
        n = wire[pos]
        if n & 0xC0 == 0xC0:
            return pos + 2
        if n == 0:
            return pos + 1
        pos += 1 + n
    return pos


def question_end(wire):
    if len(wire) < 12:
        return 12
    qd = struct.unpack("!H", wire[4:6])[0]
    pos = 12
    for _ in range(qd):
        pos = skip_name(wire, pos) + 4
    return pos


def parse_a(wire):
    if len(wire) < 12:
        return []
    qd, an = struct.unpack("!HH", wire[4:8])
    pos = 12
    for _ in range(qd):
        pos = skip_name(wire, pos) + 4
    ips = []
    for _ in range(an):
        pos = skip_name(wire, pos)
        if pos + 10 > len(wire):
            break
        typ, cls, _ttl, rdlen = struct.unpack("!HHIH", wire[pos:pos + 10])
        pos += 10
        rdata = wire[pos:pos + rdlen]
        pos += rdlen
        if typ == 1 and cls == 1 and rdlen == 4:
            ips.append(socket.inet_ntoa(rdata))
    return ips


def refresh_doh_ips(force=False):
    """Resolve the DoH hostname via plain DNS, independent of this resolver."""
    global _doh_ips, _bootstrap_at
    now = time.monotonic()
    with _lock:
        if not force and _doh_ips and now - _bootstrap_at < BOOTSTRAP_TTL:
            return list(_doh_ips)
    msg = (struct.pack("!HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
           + encode_name(DOH_SNI) + struct.pack("!HH", 1, 1))
    found = []
    for server in BOOTSTRAP_DNS:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(1.5)
        try:
            s.sendto(msg, (server, 53))
            data, _ = s.recvfrom(4096)
            found = parse_a(data)
        except Exception:
            pass
        finally:
            s.close()
        if found:
            break
    with _lock:
        if found:
            _doh_ips = found
        _bootstrap_at = now
        return list(_doh_ips)


class SNIConnection(http.client.HTTPSConnection):
    """HTTPSConnection to an IP address with SNI set to a hostname."""

    def __init__(self, host, sni, timeout):
        super().__init__(host, 443, timeout=timeout, context=CTX)
        self.sni = sni

    def connect(self):
        sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.sni)


def doh(query):
    if FORCE_DOH_FAIL:
        raise RuntimeError("forced DoH failure (test)")
    ips = refresh_doh_ips()
    last = "no DoH IP"
    for ip in ips:
        conn = None
        try:
            conn = SNIConnection(ip, DOH_SNI, DOH_TIMEOUT)
            conn.request("POST", DOH_PATH, body=query, headers={
                "Content-Type": "application/dns-message",
                "Accept": "application/dns-message",
                "Host": DOH_SNI,
            })
            resp = conn.getresponse()
            data = resp.read()
            if resp.status != 200 or len(data) < 12 or not (data[2] & 0x80):
                raise RuntimeError(f"HTTP {resp.status} / malformed DNS reply")
            return query[:2] + data[2:]
        except Exception as e:
            last = f"{ip}: {e}"
        finally:
            if conn is not None:
                conn.close()
    raise RuntimeError(last)


def plain_udp(query, server):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(DNS_TIMEOUT)
    try:
        s.sendto(query, (server, 53))
        data, _ = s.recvfrom(65535)
    finally:
        s.close()
    if len(data) < 12 or not (data[2] & 0x80):
        raise RuntimeError("malformed DNS response")
    if data[2] & 0x02:  # TC bit: retry over TCP
        return plain_tcp(query, server)
    return query[:2] + data[2:]


def plain_tcp(query, server):
    with socket.create_connection((server, 53), DNS_TIMEOUT) as s:
        s.sendall(struct.pack("!H", len(query)) + query)
        hdr = s.recv(2)
        if len(hdr) < 2:
            raise RuntimeError("short TCP response")
        length = struct.unpack("!H", hdr)[0]
        data = b""
        while len(data) < length:
            chunk = s.recv(length - len(data))
            if not chunk:
                raise RuntimeError("short TCP response")
            data += chunk
    if len(data) < 12 or not (data[2] & 0x80):
        raise RuntimeError("malformed DNS response")
    return query[:2] + data[2:]


def plain(query):
    last = "no fallback server"
    for server in FALLBACK_DNS:
        try:
            return plain_udp(query, server)
        except Exception as e:
            last = f"{server}: {e}"
    raise RuntimeError(last)


def servfail(query):
    if len(query) < 12:
        return None
    out = bytearray(query[:question_end(query)])
    out[0:2] = query[0:2]
    out[2] = (query[2] & 0x01) | 0x80  # QR flag, keep RD
    out[3] = (query[3] & 0xF0) | 0x02  # keep opcode, RCODE=SERVFAIL
    return bytes(out)


def resolve(query):
    global _doh_down_until
    now = time.monotonic()
    if not FORCE_FALLBACK and now >= _doh_down_until:
        try:
            answer = doh(query)
            _doh_down_until = 0.0
            return answer
        except Exception as e:
            log(f"DoH unavailable ({e}); using plain DNS for {int(COOLDOWN)}s")
            _doh_down_until = now + COOLDOWN
            try:
                refresh_doh_ips(force=True)
            except Exception:
                pass
    elif not FORCE_FALLBACK:
        log("DoH cooling down; using plain DNS")
    try:
        return plain(query)
    except Exception as e:
        log(f"Plain DNS unavailable ({e}); answering SERVFAIL")
        return servfail(query)


def handle_udp(sock, data, addr):
    answer = resolve(data)
    if answer is None:
        return
    try:
        sock.sendto(answer, addr)
    except Exception as e:
        log(f"UDP send error: {e}")


def recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def handle_tcp(conn):
    with conn:
        conn.settimeout(max(DOH_TIMEOUT, DNS_TIMEOUT) + 2)
        while True:
            try:
                hdr = recv_exact(conn, 2)
                if hdr is None:
                    return
                length = struct.unpack("!H", hdr)[0]
                query = recv_exact(conn, length)
                if query is None:
                    return
                answer = resolve(query)
                if answer is None:
                    return
                conn.sendall(struct.pack("!H", len(answer)) + answer)
            except Exception as e:
                log(f"TCP error: {e}")
                return


def udp_loop():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((LISTEN, PORT))
    log(f"UDP listening on {LISTEN}:{PORT}")
    while True:
        data, addr = s.recvfrom(65535)
        threading.Thread(target=handle_udp, args=(s, data, addr), daemon=True).start()


def tcp_loop():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((LISTEN, PORT))
    s.listen(64)
    log(f"TCP listening on {LISTEN}:{PORT}")
    while True:
        conn, _ = s.accept()
        threading.Thread(target=handle_tcp, args=(conn,), daemon=True).start()


def main():
    refresh_doh_ips()
    if FORCE_FALLBACK:
        mode = "forced plain DNS (test)"
    elif FORCE_DOH_FAIL:
        mode = "forced DoH failure (test)"
    else:
        mode = "360 DoH + plain DNS fallback"
    log(f"mode={mode} DoH IPs={','.join(_doh_ips)} fallback={','.join(FALLBACK_DNS)}")
    threading.Thread(target=udp_loop, daemon=True).start()
    tcp_loop()


if __name__ == "__main__":
    main()
