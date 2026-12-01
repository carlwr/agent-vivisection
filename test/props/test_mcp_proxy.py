"""mcp-proxy: lines passed through both ways and recorded; ending as its
server does."""
import json
import signal
import subprocess
import tempfile
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

import tracelog
from common import HOST_PY, LIB, json_values, paired, script

PROXY = LIB / "mcp-proxy.py"

mcp_parse = script(PROXY).parse  # a line's `msg`, as the proxy records it


# a line: JSON, ASCII-escaped or not — a lone surrogate unescaped, as bytes
# not UTF-8 — or any bytes
lines = st.one_of(
    st.tuples(json_values, st.booleans()).map(
        lambda v: json.dumps(v[0], ensure_ascii=v[1])
        .encode("utf-8", "surrogatepass")),
    st.binary(max_size=40).map(lambda b: b.replace(b"\n", b"")))


@settings(max_examples=60, deadline=None)
@given(st.lists(lines, max_size=6), st.booleans())
def test_mcp_passthrough(sent: list[bytes], last_newline: bool):
    """mcp-proxy, between a client and an echo server: every line through,
    both ways, as sent — blank ones dropped — and each recorded."""
    data = b"\n".join(sent) + (b"\n" if last_newline else b"")
    # lines as the proxy reads them: to \n only
    read = [line + b"\n" for line in data.split(b"\n")]
    read[-1] = read[-1].removesuffix(b"\n")
    kept = [line for line in read if line.strip()]
    with tempfile.TemporaryDirectory() as d:
        trace = Path(d) / "mcp.jsonl"
        p = subprocess.run([*HOST_PY, PROXY, "--name", "echo",
                            "--trace", trace, "--", "cat"],
                           input=data, capture_output=True, timeout=20)
        assert p.returncode == 0, p.stderr
        assert p.stdout == b"".join(kept)
        records = tracelog.messages(trace, strict=True)
    for direction in (tracelog.C2S, tracelog.S2C):
        msgs = [r["msg"] for r in records if r["dir"] == direction]
        assert msgs == paired([mcp_parse(line) for line in kept]), direction


@settings(max_examples=30, deadline=None)
@given(st.integers(0, 3), st.integers(0, 255)
       | st.sampled_from([-signal.SIGTERM, -signal.SIGKILL, -signal.SIGSEGV]))
def test_mcp_server_end(replies: int, status: int):
    """mcp-proxy, its server ending while its client still sends: it ends
    at once, with the server's status — 128+N for signal N — saying
    nothing of its own."""
    end = f"exit {status}" if status >= 0 else f"kill -{-status} $$"
    line = b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n'
    with tempfile.TemporaryDirectory() as d:
        p = subprocess.Popen(
            [*HOST_PY, PROXY, "--name", "s", "--trace", Path(d) / "mcp.jsonl",
             "--", "sh", "-c", f"head -n {replies}; {end}"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
        assert p.stdin and p.stdout and p.stderr  # PIPEs
        try:
            p.stdin.write(line * replies)
            p.stdin.flush()
            rc = p.wait(timeout=20)  # the client's stdin still open
            out, err = p.stdout.read(), p.stderr.read()
        finally:
            p.kill()
            p.stdin.close()
    assert rc == (status if status >= 0 else 128 - status), rc
    assert (out, err) == (line * replies, b""), (out, err)
