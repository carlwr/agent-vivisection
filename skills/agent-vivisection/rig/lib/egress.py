#!/usr/bin/env python3
"""Egress filter: an HTTP proxy that tunnels HTTPS (CONNECT) to allowed
hosts and ports only, and logs every request as a JSONL record
(egress.jsonl's: TurnDir in session.py).

How the rig runs it: the rig's README. Plain-HTTP requests are
refused whatever the host: the agent CLIs' APIs are HTTPS, and a refusal is
clearer than a half-supported forward.

Usage: egress.py --port N --log FILE [--allow RULE]...
  RULE: as for `rig start --allow-host`
"""
import argparse
import ipaddress
import json
import re
import select
import socket
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

HEAD_MAX = 65536
IDLE = 600  # seconds a tunnel may sit silent
HTTPS = 443  # a rule's port, unless it names one
# a rule: HOST[:PORT] — HOST a name, `.domain`, `*`, an IPv4 address — or
# [IPv6][:PORT]
RULE = re.compile(r"(?:\[([0-9A-Fa-f:.]+)\]|([^\s:/@\[\]]+))(?::(\w+))?")


class Request(NamedTuple):
    """A request line's target; None where unparsable."""

    method: str | None
    host: str | None
    port: int | None


class Rule(NamedTuple):
    """An allowed host — a name, `.domain`, `*`, an IP address — and port."""

    pattern: str  # normal()
    port: int


def normal(host: str) -> str:
    """A host as compared: a name case-insensitive, its root dot optional;
    an IP address in one spelling."""
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return host.lower().rstrip(".")


def rule(text: str) -> Rule:
    """A rule, from `rig start --allow-host`'s syntax; ValueError if none."""
    m = RULE.fullmatch(text)
    try:
        if m is None:
            raise ValueError
        v6, name, port = m.groups()
        host = str(ipaddress.IPv6Address(v6)) if v6 else normal(name)
        number = HTTPS if port is None else port_number(port)
        if number is None or not host or "*" in host and host != "*":
            raise ValueError
    except ValueError:
        raise ValueError(f"not HOST[:PORT], an IPv6 address as [ADDR]: "
                         f"{text}") from None
    return Rule(host, number)


def matches(host: str, pattern: str) -> bool:
    """Whether a rule's pattern admits the host, both normal()."""
    return pattern == "*" or host == pattern or pattern.startswith(".") \
        and (host == pattern[1:] or host.endswith(pattern))


def allowed(host: str, port: int, rules: Iterable[Rule]) -> bool:
    """Whether a rule admits the host and port."""
    host = normal(host)
    return any(r.port == port and matches(host, r.pattern) for r in rules)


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


def addresses(host: str, port: int) -> list[str]:
    """The host's addresses, resolved; none if it has none."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return []
    return [str(info[4][0]) for info in found]


def public(address: str) -> bool:
    """Whether an address is globally reachable — not loopback, private,
    link-local (cloud metadata), shared (CGNAT); an IPv4-mapped one by its
    IPv4 address."""
    ip = ipaddress.ip_address(address.partition("%")[0])  # no zone
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


def destination(req: Request, rules: list[Rule],
                resolve: Callable[[str, int], list[str]] = addresses
                ) -> tuple[str, int] | None:
    """Where to tunnel the request to; None: refused — plain HTTP too, the
    module's docstring says why. A host only `*` admits: its first public
    address, resolved here once — the one dialled, so a second lookup can't
    swap in another."""
    if req.method != "CONNECT" or req.host is None or req.port is None:
        return None
    host, port = req.host, req.port
    if allowed(host, port, (r for r in rules if r.pattern != "*")):
        return host, port
    if not allowed(host, port, (r for r in rules if r.pattern == "*")):
        return None
    return next(((a, port) for a in resolve(host, port) if public(a)), None)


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


def handle(conn: socket.socket, rules: list[Rule],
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
    p.add_argument("--allow", action="append", default=[], type=rule)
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
