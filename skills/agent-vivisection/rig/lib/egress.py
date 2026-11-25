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
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

HEAD_MAX = 65536
IDLE = 600  # seconds a tunnel may sit silent


class Request(NamedTuple):
    """A request line's target; None where unparsable."""

    method: str | None
    host: str | None
    port: int | None


def normal(host: str) -> str:
    """A host name as compared: case-insensitive, its root dot optional."""
    return host.lower().rstrip(".")


def allowed(host: str, rules: Iterable[str]) -> bool:
    """Whether a rule admits the host; rules as `rig start --allow-host`
    takes them."""
    host = normal(host)
    return any(r == "*" or host == r
               or r.startswith(".") and (host == r[1:] or host.endswith(r))
               for r in map(normal, rules))


def port_number(text: str) -> int | None:
    """A TCP port, in ASCII digits; None if not one."""
    if not (text.isascii() and text.isdigit()):
        return None
    port = int(text)
    return port if 0 < port < 1 << 16 else None


def target(line: str) -> Request:
    """A request line's target."""
    parts = line.split()
    if len(parts) != 3:
        return Request(None, None, None)
    method, uri = parts[0], parts[1]
    if method == "CONNECT":
        host, _, port = uri.rpartition(":")
    else:  # absolute-form: http://host[:port]/path
        rest = uri.partition("://")[2] or uri
        hostport = rest.split("/", 1)[0]
        host, sep, port = hostport.rpartition(":")
        if not sep:
            host, port = hostport, "80"
    return Request(method, host.strip("[]") or None, port_number(port))


def destination(req: Request, rules: Iterable[str]) -> tuple[str, int] | None:
    """Where to tunnel the request to; None: refused — plain HTTP too, the
    module's docstring says why."""
    if req.method == "CONNECT" and req.host is not None \
            and req.port is not None and allowed(req.host, rules):
        return req.host, req.port
    return None


def refuse(conn: socket.socket, status: str, why: str) -> None:
    body = f"egress filter: {why}\n".encode()
    conn.sendall(f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\n"
                 f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                 .encode() + body)


def relay(a: socket.socket, b: socket.socket) -> None:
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


def handle(conn: socket.socket, rules: list[str],
           log: Callable[[dict[str, Any]], None]) -> None:
    upstream = None
    try:
        head = b""
        while b"\r\n\r\n" not in head and len(head) < HEAD_MAX:
            chunk = conn.recv(4096)
            if not chunk:
                return
            head += chunk
        req = target(head.split(b"\r\n", 1)[0].decode("latin-1"))
        dest = destination(req, rules)
        log({"t": round(time.time(), 3), **req._asdict(),
             "allowed": dest is not None})
        if req.method != "CONNECT":
            refuse(conn, "403 Forbidden", "only HTTPS (CONNECT) is proxied")
            return
        if dest is None:
            refuse(conn, "403 Forbidden",
                   f"{req.host} is not reachable from this environment")
            return
        try:
            upstream = socket.create_connection(dest, timeout=30)
        except OSError as e:
            refuse(conn, "502 Bad Gateway", f"{req.host}: {e}")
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
    lock = threading.Lock()
    out = open(args.log, "a", buffering=1)

    def log(record: dict[str, Any]) -> None:
        with lock:
            out.write(json.dumps(record) + "\n")

    server = socket.create_server(("0.0.0.0", args.port), backlog=128)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle, args=(conn, args.allow, log),
                         daemon=True).start()


if __name__ == "__main__":
    main()
