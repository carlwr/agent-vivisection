#!/usr/bin/env python3
"""MCP trace proxy: between an MCP client and a stdio MCP server, forwards
newline-delimited JSON-RPC both ways and appends every message to a JSONL
trace. Past the budget, a `tools/call` is answered with a tool error instead.
Exits with the server — its status; killed by signal N: 128+N — so its
client sees the server's exit, a crash too; the server dies with it, killed
outright too.

Usage: mcp-proxy.py --name NAME --trace FILE [--cap N] [--unset NAME]...
                    -- SERVER [ARGS...]

Record: mcp-trace.schema.json, beside this file. Server stderr:
FILE.NAME.stderr.
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time
from typing import Any, NoReturn

import proc
import rawtrace
import tracelog
from tracelog import C2S, S2C, Direction


def parse(line: bytes) -> Any:
    """A message as JSON, else as text; bytes not UTF-8 replaced."""
    text = line.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except ValueError:
        return text.rstrip("\n")


def refusal(request: dict[str, Any], cap: int) -> dict[str, Any]:
    """A tool error answering `request`, past the budget."""
    note = rawtrace.exhausted(cap)
    return {"jsonrpc": "2.0", "id": request.get("id"),
            "result": {"content": [{"type": "text", "text": note}],
                       "isError": True}}


def end_as(status: int) -> NoReturn:
    """Exit with the server's status, at once: the requests thread may hold
    stdin's lock, which interpreter shutdown would trip over."""
    os._exit(tracelog.shell_status(status))


def main() -> NoReturn:
    p = argparse.ArgumentParser()
    p.add_argument("--name", required=True)
    p.add_argument("--trace", required=True)
    p.add_argument("--cap", type=int, default=0,
                   help="tool-call budget; 0: none")
    p.add_argument("--unset", action="append", default=[], metavar="NAME",
                   help="kept out of the server's env")
    p.add_argument("server", nargs="+")
    args = p.parse_args()
    lock = threading.Lock()
    count = f"{args.trace}.{args.name}.count"  # the budget's

    def log(direction: Direction, msg: Any, refused: bool = False) -> None:
        record: tracelog.Message = {"ts": time.time(), "server": args.name,
                                    "dir": direction, "msg": msg}
        if refused:
            record["refused"] = True
        tracelog.append(args.trace, record)

    def to_client(line: bytes) -> None:
        with lock:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()

    # Popen first, on the main thread: PDEATHSIG watches the thread that
    # forks, and preexec_fn is unsafe once threads run
    with open(f"{args.trace}.{args.name}.stderr", "ab") as err:
        unset = set(map(os.fsencode, args.unset))
        env = {k: v for k, v in os.environb.items() if k not in unset}
        server = subprocess.Popen(args.server, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=err, env=env,
                                  preexec_fn=proc.dies_with_parent())
    to_server, from_server = server.stdin, server.stdout
    assert to_server and from_server  # PIPEs

    def requests():
        """Client to server, until the client's EOF — then the server's —
        or the server is gone."""
        try:
            for line in sys.stdin.buffer:
                if not line.strip():
                    continue
                msg = parse(line)
                if tracelog.is_tool_call(msg) \
                        and not rawtrace.reserve(count, args.cap):
                    reply = refusal(msg, args.cap)
                    log(C2S, msg, refused=True)
                    log(S2C, reply, refused=True)
                    to_client((json.dumps(reply) + "\n").encode())
                    continue
                log(C2S, msg)
                to_server.write(line)
                to_server.flush()
            to_server.close()
        except (BrokenPipeError, ValueError):  # the server's stdin closed
            pass

    threading.Thread(target=requests, daemon=True).start()
    # Server to client, until the server's EOF: the proxy ends with it, so
    # the client sees the server's exit, a crash included.
    try:
        for line in from_server:
            log(S2C, parse(line))
            to_client(line)
    except BrokenPipeError:  # the client is gone
        server.terminate()
    end_as(server.wait())


if __name__ == "__main__":
    main()
