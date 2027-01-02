#!/usr/bin/env python3
"""Inside the agy verdict container (--network=none): 127.0.0.1:443 -> a unix socket.

The container has no network. /etc/hosts (podman --add-host) points the one
model host name at 127.0.0.1; this forwarder passes the bytes, still TLS, to
the socket of the host-side proxy (scripts/beside_proxy.py), which holds the
real login. The forwarder has no token and no certificate key.
"""
import os
import socket
import sys
import threading

SOCKET = os.environ.get("CFGMS_VERDICT_PROXY_SOCKET", "/proxy/p.sock")
PORT = int(os.environ.get("CFGMS_VERDICT_FORWARD_PORT", "443"))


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


def handle(c):
    u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        u.connect(SOCKET)
    except OSError:
        c.close()
        return
    threading.Thread(target=pipe, args=(c, u), daemon=True).start()
    pipe(u, c)
    c.close()
    u.close()


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", PORT))
    srv.listen(64)
    while True:
        c, _ = srv.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    sys.exit(main())
