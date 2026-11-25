#!/usr/bin/env python3
"""Property tests (Hypothesis): no model, no API. On the host: trace
records' JSONL round trip, mcp-proxy passing lines through both ways and
ending as its server does, credential redaction, the shim's keep limit. In
the rig's base image: the shim — test/shim-props.py. Needs docker, the base
image, and uv: it installs the locked Hypothesis for the image's Python —
from PyPI on a cold cache. About 20 seconds.

Usage: props.py
"""
import importlib.util
import json
import platform
import random
import signal
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

T = Path(__file__).resolve().parent
RIG = T.parent / "skills" / "agent-vivisection" / "rig"
LIB = RIG / "lib"
if sys.version_info < (3, 11):
    sys.exit(f"{Path(__file__).name}: needs Python 3.11+, "
             f"not {sys.version.split()[0]}")
sys.path[:0] = [str(LIB), str(RIG)]  # the modules below
import tracelog
from rig import AUT_LIMITS, BASE, CONTAINER_PREFIX, REDACTED, SHIM, scrub

PY = [sys.executable, "-E", "-s"]  # as the rig runs its lib
PROXY = LIB / "mcp-proxy.py"
fails = []

# any text: lone surrogates too — an MCP message's JSON may escape them
text = st.text(st.characters(exclude_categories=()), max_size=20)
json_values = st.recursive(
    st.none() | st.booleans() | st.integers()
    | st.floats(allow_nan=False) | text,
    lambda kids: st.lists(kids, max_size=4)
    | st.dictionaries(text, kids, max_size=4),
    max_leaves=12)
messages = st.builds(tracelog.Message, ts=st.floats(0, 2e9), server=text,
                     dir=st.sampled_from([tracelog.C2S, tracelog.S2C]),
                     msg=json_values)


def paired(x: Any) -> Any:
    """x, a high surrogate before a low one in a string as the pair they
    spell: JSON reads their escapes back so."""
    if isinstance(x, str):
        return x.encode("utf-16", "surrogatepass").decode("utf-16",
                                                          "surrogatepass")
    if isinstance(x, list):
        return [paired(v) for v in x]
    if isinstance(x, dict):
        return {paired(k): paired(v) for k, v in x.items()}
    return x


@settings(max_examples=300)
@given(st.lists(messages, max_size=4))
def trace_round_trip(records: list[tracelog.Message]):
    """What a trace's writer appends, its reader reads back."""
    with tempfile.TemporaryDirectory() as d:
        trace = Path(d) / "trace.jsonl"
        for r in records:
            tracelog.append(trace, r)
        assert tracelog.messages(trace, strict=True) == paired(records)


def script(path: Path) -> Any:
    """A script, imported — its name may not be a module's."""
    spec = importlib.util.spec_from_file_location(
        path.stem.replace("-", "_"), path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mcp_parse = script(PROXY).parse  # a line's `msg`, as the proxy records it


# a line: JSON, ASCII-escaped or not — or any bytes
lines = st.one_of(
    st.tuples(json_values, st.booleans()).map(
        lambda v: json.dumps(v[0], ensure_ascii=v[1]).encode()),
    st.binary(max_size=40).map(lambda b: b.replace(b"\n", b"")))


@settings(max_examples=60, deadline=None)
@given(st.lists(lines, max_size=6), st.booleans())
def mcp_passthrough(sent: list[bytes], last_newline: bool):
    """mcp-proxy, between a client and an echo server: every line through,
    both ways, as sent — blank ones dropped — and each recorded."""
    data = b"\n".join(sent) + (b"\n" if last_newline else b"")
    # lines as the proxy reads them: to \n only
    read = [line + b"\n" for line in data.split(b"\n")]
    read[-1] = read[-1].removesuffix(b"\n")
    kept = [line for line in read if line.strip()]
    with tempfile.TemporaryDirectory() as d:
        trace = Path(d) / "mcp.jsonl"
        p = subprocess.run([*PY, PROXY, "--name", "echo",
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
def mcp_server_end(replies: int, status: int):
    """mcp-proxy, its server ending while its client still sends: it ends
    at once, with the server's status — 128+N for signal N — saying
    nothing of its own."""
    end = f"exit {status}" if status >= 0 else f"kill -{-status} $$"
    line = b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n'
    with tempfile.TemporaryDirectory() as d:
        p = subprocess.Popen(
            [*PY, PROXY, "--name", "s", "--trace", Path(d) / "mcp.jsonl",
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


# few distinct bytes: secrets overlap, nest and repeat
small = st.lists(st.sampled_from(b"ab\0"), max_size=24).map(bytes)


@settings(max_examples=500)
@given(small, st.lists(small.filter(bool).map(lambda b: b[:5]), max_size=4))
def redaction(data: bytes, secrets: list[bytes]):
    """Each byte within any occurrence of a secret is redacted, and only
    those: each run of them, one REDACTED."""
    hit = [any(data[j:j + len(s)] == s for s in secrets
               for j in range(max(i - len(s) + 1, 0), i + 1))
           for i in range(len(data))]
    want, i = bytearray(), 0
    while i < len(data):
        if hit[i]:
            want += REDACTED
            while i < len(data) and hit[i]:
                i += 1
        else:
            want.append(data[i])
            i += 1
    assert scrub(data, secrets) == want


def shim_props() -> bool:
    """test/shim-props.py, run in the base image, Hypothesis copied in."""
    probe = "import sys; print(*sys.version_info[:2], sep='.')"
    version = subprocess.run(["docker", "run", "--rm", BASE, "python3", "-c",
                              probe], capture_output=True, text=True,
                             check=True).stdout.strip()
    machine = subprocess.run(["docker", "info", "--format",
                              "{{.Architecture}}"], capture_output=True,
                             text=True, check=True).stdout.strip()
    with tempfile.TemporaryDirectory() as d:
        stage = Path(d)
        stage.chmod(0o755)  # copied in as is: the image's user reads it
        reqs = stage / "requirements.txt"
        reqs.write_text(subprocess.run(
            ["uv", "export", "--frozen", "--only-group", "dev",
             "--no-header", "--no-emit-project"], cwd=T.parent,
            capture_output=True, text=True, check=True).stdout)
        subprocess.run(["uv", "pip", "install", "--quiet", "--target",
                        stage / "site", "--python-platform",
                        f"{machine}-unknown-linux-gnu", "--python-version",
                        version, "-r", reqs], check=True)
        (stage / "shim-props.py").write_bytes(
            (T / "shim-props.py").read_bytes())
        container = f"{CONTAINER_PREFIX}props-{random.randrange(1 << 15)}"
        subprocess.run(
            ["docker", "create", "--init", *AUT_LIMITS, "--network", "none",
             "-e", f"SHIM={json.dumps(SHIM)}", "--name", container, BASE,
             "/opt/rig/bin/python3", "-E", "-s", "/opt/props/shim-props.py"],
            capture_output=True, check=True)
        try:
            for src, dst in ((stage, "/opt/props"), (LIB, "/opt/rig/lib")):
                subprocess.run(["docker", "cp", "-q", f"{src}/.",
                                f"{container}:{dst}"], check=True)
            return subprocess.run(["docker", "start", "-a",
                                   container]).returncode == 0
        finally:
            subprocess.run(["docker", "rm", "-f", container],
                           capture_output=True)


def check(test):
    name = test.__name__.replace("_", " ")
    try:
        ok = test() is not False
    except Exception:
        traceback.print_exc()
        ok = False
    print(("ok   " if ok else "FAIL ") + name, flush=True)
    if not ok:
        fails.append(name)


if __name__ == "__main__":
    print(f"host: Python {platform.python_version()}", flush=True)
    for test in (trace_round_trip, mcp_passthrough, mcp_server_end,
                 redaction, shim_props):
        check(test)
    print(f"{len(fails)} failed" if fails else "all passed")
    sys.exit(1 if fails else 0)
