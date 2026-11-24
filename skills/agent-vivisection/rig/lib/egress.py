#!/usr/bin/env python3
"""Egress filter: an HTTP proxy that tunnels HTTPS (CONNECT) to allowed
hosts only, and logs every request as a JSONL record (egress.jsonl's:
TurnDir in session.py).

How the rig runs it: the rig's README. Plain-HTTP requests are
refused whatever the host: the agent CLIs' APIs are HTTPS, and a refusal is
clearer than a half-supported forward.

Usage: egress.py --port N --log FILE [--allow HOST]...
  HOST: as for `rig start --allow-host`
"""
import argparse
import json
import select
import socket
import threading
import time

HEAD_MAX = 65536
IDLE = 600  # seconds a tunnel may sit silent


def allowed(host, rules):
    host = host.lower().rstrip(".")
    return any(r == "*" or host == r or (r.startswith(".") and
                             (host == r[1:] or host.endswith(r)))
               for r in rules)


def target(line):
    """(method, host, port) of a request line; host None if unparsable."""
    parts = line.split()
    if len(parts) != 3:
        return None, None, None
    method, uri = parts[0], parts[1]
    if method == "CONNECT":
        host, _, port = uri.rpartition(":")
    else:  # absolute-form: http://host[:port]/path
        rest = uri.partition("://")[2] or uri
        hostport = rest.split("/", 1)[0]
        host, sep, port = hostport.rpartition(":")
        if not sep:
            host, port = hostport, "80"
    host = host.strip("[]")
    return method, host or None, int(port) if port.isdigit() else None


def refuse(conn, status, why):
    body = f"egress filter: {why}\n".encode()
    conn.sendall(f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\n"
                 f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                 .encode() + body)


def relay(a, b):
    socks = [a, b]
    while True:
        ready, _, _ = select.select(socks, [], [], IDLE)
        if not ready:
            return
        for s in ready:
            data = s.recv(65536)
            if not data:
                return
            (b if s is a else a).sendall(data)


def handle(conn, rules, log):
    upstream = None
    try:
        head = b""
        while b"\r\n\r\n" not in head and len(head) < HEAD_MAX:
            chunk = conn.recv(4096)
            if not chunk:
                return
            head += chunk
        line = head.split(b"\r\n", 1)[0].decode("latin-1")
        method, host, port = target(line)
        ok = method == "CONNECT" and host is not None and port is not None \
            and allowed(host, rules)
        log({"t": round(time.time(), 3), "method": method, "host": host,
             "port": port, "allowed": ok})
        if method != "CONNECT":
            refuse(conn, "403 Forbidden", "only HTTPS (CONNECT) is proxied")
            return
        if not ok:
            refuse(conn, "403 Forbidden",
                   f"{host} is not reachable from this environment")
            return
        assert host is not None and port is not None  # ok: both parsed
        try:
            upstream = socket.create_connection((host, port), timeout=30)
        except OSError as e:
            refuse(conn, "502 Bad Gateway", f"{host}: {e}")
            return
        upstream.settimeout(None)
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        rest = head.split(b"\r\n\r\n", 1)[1]
        if rest:
            upstream.sendall(rest)
        relay(conn, upstream)
    except OSError:
        pass
    finally:
        for s in (conn, upstream):
            if s:
                s.close()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--allow", action="append", default=[])
    args = p.parse_args()
    rules = [r.lower() for r in args.allow]
    lock = threading.Lock()
    out = open(args.log, "a", buffering=1)

    def log(record):
        with lock:
            out.write(json.dumps(record) + "\n")

    server = socket.create_server(("0.0.0.0", args.port), backlog=128)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle, args=(conn, rules, log),
                         daemon=True).start()


if __name__ == "__main__":
    main()
