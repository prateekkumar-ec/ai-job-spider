import os
import base64
import random
import socket
import threading
import select
from urllib.parse import urlparse

ALLOW = [h.strip().lower() for h in os.environ.get("ALLOW", "").split(",") if h.strip()]
PORT = int(os.environ.get("PROXY_PORT", "8080"))
# upstream rotating proxies (user:pass@host:port). Empty -> connect directly (local dev). When
# set (server), every allowed request egresses through a RANDOM one, hiding our server IP. The
# allowlist is always enforced BEFORE we tunnel, so fail-closed safety is preserved.
PROXIES = [p.strip() for p in os.environ.get("OK_PROXIES", "").replace("\n", ",").split(",")
           if p.strip()]


def allowed(host):
    host = (host or "").lower().split(":")[0]
    return any(host == a or host.endswith("." + a) for a in ALLOW)


def _parse_proxy(p):
    auth, _, hostport = p.rpartition("@")
    host, _, port = hostport.partition(":")
    return host, int(port), (auth or None)


def _auth_header(auth):
    return (b"Proxy-Authorization: Basic " + base64.b64encode(auth.encode()) + b"\r\n") if auth else b""


def _open_tunnel(host, port):
    # CONNECT (https): tunnel host:port through a RANDOM upstream proxy when configured, else direct.
    if not PROXIES:
        return socket.create_connection((host, port), timeout=30)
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
            if not allowed(host):
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                client.close()
                return
            up = _open_tunnel(host, int(port or 443))
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            pipe(client, up)
            up.close()
        else:
            u = urlparse(target)
            if not allowed(u.hostname):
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
                up = socket.create_connection((u.hostname, u.port or 80), timeout=30)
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
