#!/usr/bin/env python3
"""MCP trace proxy: between an MCP client and a stdio MCP server, forwards
newline-delimited JSON-RPC both ways and appends every message to a JSONL
trace. Past the budget, a `tools/call` is answered with a tool error instead.

Usage: mcp-proxy.py --name NAME --trace FILE [--cap N] -- SERVER [ARGS...]

Record: mcp-trace.schema.json, beside this file. Server stderr:
FILE.NAME.stderr.
"""
import argparse
import json
import subprocess
import sys
import threading
import time

import tracelog
from tracelog import C2S, S2C


def parse(line):
    """A message as JSON, else as text."""
    try:
        return json.loads(line)
    except ValueError:
        return line.decode("utf-8", "replace").rstrip("\n")


def refusal(request, cap):
    note = tracelog.exhausted(cap)
    return {"jsonrpc": "2.0", "id": request.get("id"),
            "result": {"content": [{"type": "text", "text": note}],
                       "isError": True}}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--name", required=True)
    p.add_argument("--trace", required=True)
    p.add_argument("--cap", type=int, default=0,
                   help="tool-call budget; 0: none")
    p.add_argument("server", nargs="+")
    args = p.parse_args()
    lock = threading.Lock()

    def log(direction, msg, refused=False):
        record = {"ts": time.time(), "server": args.name, "dir": direction,
                  "msg": msg}
        if refused:
            record["refused"] = True
        tracelog.append(args.trace, record)

    def to_client(line):
        with lock:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()

    with open(f"{args.trace}.{args.name}.stderr", "ab") as err:
        server = subprocess.Popen(args.server, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=err)
    to_server, from_server = server.stdin, server.stdout
    assert to_server and from_server  # PIPEs

    def pump():
        for line in from_server:
            log(S2C, parse(line))
            to_client(line)

    replies = threading.Thread(target=pump, daemon=True)
    replies.start()
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        msg = parse(line)
        if isinstance(msg, dict) and msg.get("method") == "tools/call" \
                and not tracelog.reserve(args.trace, args.name, args.cap):
            reply = refusal(msg, args.cap)
            log(C2S, msg, refused=True)
            log(S2C, reply, refused=True)
            to_client((json.dumps(reply) + "\n").encode())
            continue
        log(C2S, msg)
        to_server.write(line)
        to_server.flush()
    to_server.close()
    replies.join(timeout=5)
    return server.wait()


if __name__ == "__main__":
    sys.exit(main())
