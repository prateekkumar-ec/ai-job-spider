import os
import base64
import ipaddress
import random
import socket
import threading
import select
from urllib.parse import urlparse

PORT = int(os.environ.get("PROXY_PORT", "8080"))
# upstream rotating proxies (user:pass@host:port). Empty -> connect directly (local dev). When
# set (server), every request egresses through a RANDOM one, hiding our server IP.
PROXIES = [p.strip() for p in os.environ.get("PROXIES", "").replace("\n", ",").split(",")
           if p.strip()]
DENY_NAMES = {"localhost", "metadata.google.internal", "metadata"}


def safe_ip(host):
    # SSRF guard: ANY public website is allowed; the only thing blocked is reaching INTERNAL space
    # (loopback / private / link-local / cloud-metadata 169.254.169.254) — nothing that could steal
    # the server's credentials or pivot inward. Resolve the host and return a public IP to connect
    # to (pinning to it defeats DNS-rebinding); return None to block. `ipaddress` knows the ranges.
    host = (host or "").split(":")[0].strip("[]").lower()
    if not host or host in DENY_NAMES:
        return None
    try:
        ips = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except Exception:
        return None
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        return None  # ANY non-public answer blocks the whole host (rebind-safe)
    return sorted(ips, key=lambda x: ipaddress.ip_address(x).version)[0]  # prefer IPv4


def _parse_proxy(p):
    auth, _, hostport = p.rpartition("@")
    host, _, port = hostport.partition(":")
    return host, int(port), (auth or None)


def _auth_header(auth):
    return (b"Proxy-Authorization: Basic " + base64.b64encode(auth.encode()) + b"\r\n") if auth else b""


def _open_tunnel(host, port, ip):
    # CONNECT (https): tunnel through a RANDOM upstream proxy when configured, else connect direct
    # to the PINNED public ip (rebind-safe). Upstream resolves host itself (it can't reach us).
    if not PROXIES:
        return socket.create_connection((ip, port), timeout=30)
    ph, pp, auth = _parse_proxy(random.choice(PROXIES))
    up = socket.create_connection((ph, pp), timeout=30)
    up.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n".encode()
               + _auth_header(auth) + b"\r\n")
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = up.recv(4096)
        if not chunk:
            break
        resp += chunk
    if b" 200" not in resp.split(b"\r\n", 1)[0]:
        up.close()
        raise OSError("upstream proxy CONNECT refused")
    return up


def pipe(a, b):
    try:
        while True:
            r, _, _ = select.select([a, b], [], [], 60)
            if not r:
                break
            for s in r:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        pass


def handle(client):
    try:
        client.settimeout(30)
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096)
            if not chunk:
                client.close()
                return
            head += chunk
        line = head.split(b"\r\n", 1)[0].decode("latin1")
        method, target, _ = line.split(" ", 2)
        if method == "CONNECT":
            host, _, port = target.partition(":")
            ip = safe_ip(host)
            if ip is None:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                client.close()
                return
            up = _open_tunnel(host, int(port or 443), ip)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            pipe(client, up)
            up.close()
        else:
            u = urlparse(target)
            ip = safe_ip(u.hostname)
            if ip is None:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                client.close()
                return
            if PROXIES:  # forward the absolute-form request through a random upstream proxy
                ph, pp, auth = _parse_proxy(random.choice(PROXIES))
                up = socket.create_connection((ph, pp), timeout=30)
                if auth:
                    head = head.replace(b"\r\n", b"\r\n" + _auth_header(auth), 1)
                up.sendall(head)
            else:
                up = socket.create_connection((ip, u.port or 80), timeout=30)  # pinned public ip
                up.sendall(head)
            pipe(client, up)
            up.close()
    except Exception:
        pass
    finally:
        client.close()


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", PORT))
    srv.listen(128)
    while True:
        c, _ = srv.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
