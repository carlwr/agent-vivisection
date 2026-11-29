#!/usr/bin/env python3
"""Property tests (Hypothesis): no model, no API. On the host: trace
records' JSONL round trip, mcp-proxy passing lines through both ways and
ending as its server does, credential redaction, session.json's round trip,
transcripts read leniently, traces the AUT wrote to, archives it shaped
for the copy-out, the egress filter's
request lines and host rules; the base image's runner layers; the scripts'
merge over turns, intervals, sign
test and tables; the shim's build cache, and its host build (skipped
without cc). In the rig's base image: the shim — test/shim-props.py. Needs
docker, the base and builder images, and uv: it installs the locked
Hypothesis for the image's Python — from PyPI on a cold cache. About 90
seconds.

Usage: props.py
"""
import contextlib
import importlib.util
import io
import json
import os
import platform
import random
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import traceback
from fractions import Fraction
from math import comb, isclose
from pathlib import Path, PurePosixPath
from typing import Any, get_args

from hypothesis import given, settings
from hypothesis import strategies as st

T = Path(__file__).resolve().parent
RIG = T.parent / "skills" / "agent-vivisection" / "rig"
LIB = RIG / "lib"
SCRIPTS = RIG.parent / "scripts"
sys.path[:0] = [str(LIB), str(RIG)]  # the modules below
import floor  # noqa: F401
import rawtrace
import rig
import tracelog
from rig import (
    BASE,
    CONFINED,
    CONTAINER_PREFIX,
    PY,
    REDACTED,
    SHIM_SOURCE,
    TURN,
    host_shim,
    scrub,
    shim_binary,
    write_trace,
)
from runner import Install
from session import Egress, Session, SessionDir, Tool, TurnDir, jsonl

HOST_PY = [sys.executable, *PY[1:]]  # as the rig runs its lib
PROXY = LIB / "mcp-proxy.py"
fails = []


def script(path: Path) -> Any:
    """A script, imported — its name may not be a module's."""
    spec = importlib.util.spec_from_file_location(
        path.stem.replace("-", "_"), path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


egress = script(LIB / "egress.py")
summarize = script(SCRIPTS / "summarize.py")
tabulate = script(SCRIPTS / "tabulate.py")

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
def mcp_server_end(replies: int, status: int):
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


# JSON values as session.json and transcripts hold them: no lone surrogates
plain = st.text(max_size=8)
plain_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False)
    | plain,
    lambda kids: st.lists(kids, max_size=3)
    | st.dictionaries(plain, kids, max_size=3),
    max_leaves=8)
sessions = st.builds(
    Session, variant=st.none() | st.dictionaries(plain, plain_json),
    tools=st.dictionaries(plain, st.builds(Tool, sha256=..., active=...),
                          max_size=3),
    egress=st.none() | st.builds(Egress, allow=..., seen=...),
    files=..., env=..., env_secrets=..., labels=..., turns=...,
    runner_version=..., rig_revision=..., shim_sha256=..., runner_env=...,
    credentials=..., stopped=...)


@settings(max_examples=200)
@given(sessions)
def session_round_trip(session: Session):
    """What session.json saves, it loads back."""
    with tempfile.TemporaryDirectory() as d:
        sdir = SessionDir(Path(d))
        session.save(sdir)
        assert Session.load(sdir) == session


finite = st.floats(0, 2e9)
# an arg, a command line: never a NUL — the raw layout's separator
no_nul = st.text(st.characters(exclude_categories=("Cs",),
                               exclude_characters="\0"), max_size=8)
started = {"ts": finite, "argv": st.lists(no_nul, min_size=1, max_size=3),
           "cwd": plain, "pid": st.integers(0, 1 << 22),
           "ppid": st.integers(0, 1 << 22), "parent_cmd": no_nul,
           "stdin_kind": st.sampled_from(get_args(tracelog.StdinKind))}
stdin_path = {"stdin_path": plain}


def ended(*outputs: str) -> st.SearchStrategy:
    """Records of an invocation recorded to its end, with these outputs."""
    return st.fixed_dictionaries(
        {**started, **dict.fromkeys(outputs, plain),
         "exit": st.integers(0, 255), "ts_end": finite},
        optional={**stdin_path, "refused": st.just(True),
                  "truncated": st.lists(st.sampled_from(outputs),
                                        min_size=1, max_size=3)})


invocation_records = (  # trace.schema.json's shapes
    ended("stdout", "stderr") | ended("merged")
    | st.fixed_dictionaries({**started, "unfinished": st.just(True)},
                            optional=stdin_path))
# JSON-RPC as an odd client or server may send it: any shape where a field
# is read
odd_rpc = st.fixed_dictionaries({}, optional={
    "id": plain_json, "method": st.just("tools/call") | plain,
    "params": plain_json | st.fixed_dictionaries(
        {}, optional={"name": plain_json}),
    "result": plain_json | st.fixed_dictionaries({}, optional={
        "content": plain_json | st.lists(st.fixed_dictionaries(
            {}, optional={"type": plain_json, "text": plain_json}),
            max_size=3)})})
message_records = st.fixed_dictionaries(
    {"ts": finite, "server": plain,
     "dir": st.sampled_from([tracelog.C2S, tracelog.S2C]),
     "msg": odd_rpc | plain_json})


def written(genuine: st.SearchStrategy, schema: str) -> st.SearchStrategy:
    """Trace lines: genuine records (True), and objects the AUT wrote."""
    fields = [*tracelog.schema_of(schema)["properties"], "x"]
    junk = st.dictionaries(st.sampled_from(fields), plain_json,
                           max_size=len(fields))
    return st.lists(genuine.map(lambda r: (True, r))
                    | junk.map(lambda r: (False, r)), max_size=6)


@settings(max_examples=300)
@given(written(invocation_records, "trace"),
       written(message_records, "mcp-trace"))
def tampered_traces(invocations: list[tuple[bool, dict[str, Any]]],
                    messages: list[tuple[bool, dict[str, Any]]]):
    """Traces the AUT wrote to: their genuine records read, only valid ones,
    the turn still summarized."""
    with tempfile.TemporaryDirectory() as d:
        td = TurnDir(Path(d))
        for f, lines in ((td.trace, invocations),
                         (td.mcp_trace, messages)):
            f.write_text("".join(json.dumps(r) + "\n" for _, r in lines))
        with contextlib.redirect_stderr(io.StringIO()):
            got = {"trace": tracelog.invocations(td.trace),
                   "mcp-trace": tracelog.messages(td.mcp_trace)}
            summarize.summary(SessionDir(Path(d)), {}, td, None)
    for name, lines in (("trace", invocations), ("mcp-trace", messages)):
        records: list[Any] = got[name]
        assert all(r in records for genuine, r in lines if genuine)
        assert all(tracelog.valid(r, tracelog.schema_of(name))
                   for r in records)


def raw_write(d: Path, record: dict[str, Any]) -> None:
    """A record in the shim's raw layout (rawtrace's doc): its invocation's
    dir. Past 128, its exit as a death by signal."""
    d.mkdir()
    status = record.get("exit", 0)
    files = {
        rawtrace.START: fields(ts=record["ts"], pid=record["pid"],
                               ppid=record["ppid"],
                               stdin_kind=record["stdin_kind"]),
        rawtrace.ARGV: b"".join(a.encode() + b"\0" for a in record["argv"]),
        rawtrace.CWD: record["cwd"].encode(),
        rawtrace.PARENT_CMD: record["parent_cmd"].encode() + b"\0",
        **{k: record[k].encode() for k in tracelog.STREAMS if k in record}}
    if "stdin_path" in record:
        files[rawtrace.STDIN_PATH] = record["stdin_path"].encode()
    if "exit" in record:
        end = {"status": status if status <= 128 else 128 - status,
               "ts_end": record["ts_end"]}
        if record.get("refused"):
            end["refused"] = 1
        if record.get("truncated"):
            end["cut"] = " ".join(record["truncated"])
        files[rawtrace.END] = fields(**end)
    for name, data in files.items():
        (d / name).write_bytes(data)


def fields(**values: Any) -> bytes:
    return "".join(f"{k} {v}\n" for k, v in values.items()).encode()


def canonical(record: dict[str, Any]) -> dict[str, Any]:
    """A record as assemble makes it: `truncated` in stream order, once."""
    cut = record.get("truncated")
    if cut is None:
        return record
    return {**record, "truncated": [k for k in tracelog.STREAMS if k in cut]}


def by_start(records: list[Any]) -> list[Any]:
    return sorted(records, key=lambda r: (r["ts"], r["pid"],
                                          json.dumps(r, sort_keys=True)))


@settings(max_examples=200)
@given(st.lists(invocation_records, max_size=5))
def raw_round_trip(records: list[dict[str, Any]]):
    """The shim's raw records, assembled: the records, by their start."""
    with tempfile.TemporaryDirectory() as d:
        for i, r in enumerate(records):
            raw_write(Path(d) / str(i), r)
        got = tracelog.assemble(d, strict=True)
    assert [(r["ts"], r["pid"]) for r in got] \
        == sorted((r["ts"], r["pid"]) for r in got)
    assert by_start(got) == by_start([canonical(r) for r in records])


@settings(max_examples=10, deadline=None)
@given(st.lists(invocation_records, max_size=3))
def assemble_script(records: list[dict[str, Any]]):
    """scripts/assemble.py: a raw trace dir's records, as JSONL."""
    with tempfile.TemporaryDirectory() as d:
        raw = Path(d) / "raw"
        raw.mkdir()
        for i, r in enumerate(records):
            raw_write(raw / str(i), r)
        p = subprocess.run([*HOST_PY, SCRIPTS / "assemble.py", raw],
                           capture_output=True, timeout=20)
    assert p.returncode == 0, p.stderr
    got = [json.loads(x) for x in p.stdout.splitlines()]
    assert by_start(got) == by_start([canonical(r) for r in records])


@settings(max_examples=200)
@given(st.lists(st.binary(max_size=8), max_size=6), st.integers(0, 24),
       st.booleans())
def keep_limit(chunks: list[bytes], keep: int, cut: bool):
    """A record keeps a stream's first KEEP bytes; past them, or marked cut
    by the shim, the stream is listed `truncated`."""
    whole = b"".join(chunks)
    record = {"ts": 0.0, "argv": ["cli"], "cwd": "/", "pid": 1, "ppid": 0,
              "parent_cmd": "", "stdin_kind": "null", "stdout": "",
              "stderr": "", "exit": 0, "ts_end": 0.0}
    if cut:
        record["truncated"] = ["stdout"]
    kept, rawtrace.KEEP = rawtrace.KEEP, keep
    try:
        with tempfile.TemporaryDirectory() as d:
            raw_write(Path(d) / "x", record)
            (Path(d) / "x" / "stdout").write_bytes(whole)
            [r] = tracelog.assemble(d, strict=True)
    finally:
        rawtrace.KEEP = kept
    assert "stdout" in r and r["stdout"] == whole[:keep].decode(
        "utf-8", "replace"), r
    assert r.get("truncated", []) == (["stdout"] if cut or len(whole) > keep
                                      else []), r


# what an AUT may plant in its raw trace dir, by name: links — to a dir,
# a file — a FIFO, a file, dirs of junk
JUNK = ["link-dir", "link-file", "fifo", "file", "junk-dir", ".dot-dir"]


@settings(max_examples=100, deadline=None)
@given(st.lists(invocation_records, max_size=3),
       st.lists(st.sampled_from(JUNK), unique=True),
       st.dictionaries(st.sampled_from([*tracelog.STREAMS, rawtrace.START,
                                        rawtrace.END, rawtrace.ARGV,
                                        "x"]),
                       st.binary(max_size=30), max_size=4))
def tampered_raw(records: list[dict[str, Any]], junk: list[str],
                 files: dict[str, bytes]):
    """A raw trace dir the AUT wrote to: its genuine records assembled, only
    valid ones, nothing planted followed or blocked on; the trace written in
    place of a link planted at its path, the link's target untouched."""
    with tempfile.TemporaryDirectory() as d:
        root, outside = Path(d) / "raw", Path(d) / "outside"
        root.mkdir()
        outside.mkdir()
        (outside / "secret").write_bytes(b"secret")
        raw_write(outside / "elsewhere", records[0] if records else {
            "ts": 0.0, "argv": ["x"], "cwd": "", "pid": 0, "ppid": 0,
            "parent_cmd": "", "stdin_kind": "null"})
        for i, r in enumerate(records):
            raw_write(root / str(i), r)
        for name in junk:
            path = root / name
            if name == "link-dir":
                path.symlink_to(outside / "elsewhere")
            elif name == "link-file":
                path.symlink_to(outside / "secret")
            elif name == "fifo":
                os.mkfifo(path)
            elif name == "file":
                path.write_bytes(b"x")
            else:
                path.mkdir()
                for k, v in files.items():
                    (path / k).write_bytes(v)
                os.mkfifo(path / rawtrace.CWD)
                (path / rawtrace.PARENT_CMD).symlink_to(outside / "secret")
        got: list[Any] = []
        worker = threading.Thread(target=lambda: got.extend(
            tracelog.assemble(root)), daemon=True)
        with contextlib.redirect_stderr(io.StringIO()):
            worker.start()
            worker.join(10)
        assert not worker.is_alive(), "assemble blocked"
        trace = Path(d) / "trace.jsonl"
        trace.symlink_to(outside / "secret")
        write_trace(trace, got)
        assert (outside / "secret").read_bytes() == b"secret"
        assert tracelog.invocations(trace, strict=True) == got
    assert all(canonical(r) in got for r in records)
    assert all(tracelog.valid(r, tracelog.schema_of("trace")) for r in got)
    assert len(got) == len(records), "a planted link followed"


# a copied-out dir's archive (`docker cp SRC/.`), as the AUT can shape it:
# each path once, a dir before what is in it — files of any mode; links in,
# out, through others; a hard link to an entry before it; a FIFO, a device
TREE = ["a", "b", "d", "d/a", "d/b"]
LINK_TARGETS = ["/abs", ".", "..", "../..", "../outside/secret", "a", "d",
                "d/a", "d/b/..", "d/a/../..", "d/../../outside", "nowhere",
                "../dst/a"]
entries = st.one_of(
    st.tuples(st.just("file"),
              st.sampled_from([0o600, 0o644, 0o755, 0o4755, 0o2755, 0o6777])),
    st.tuples(st.just("dir"), st.none()),
    st.tuples(st.just("symlink"), st.sampled_from(LINK_TARGETS)),
    st.tuples(st.just("hardlink"), st.sampled_from(TREE)),
    st.tuples(st.sampled_from(["fifo", "device"]), st.none()))


def archived(tree: dict[str, tuple[str, Any]]
             ) -> tuple[bytes, list[tuple[str, str, Any]]]:
    """The tree as such an archive, and its entries as (path, kind, arg),
    in the archive's order: TREE's, an entry in a dir only if its parent
    is one, a hard link only to an entry before it."""
    buf, done = io.BytesIO(), []
    types = {"dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE,
             "hardlink": tarfile.LNKTYPE, "fifo": tarfile.FIFOTYPE,
             "device": tarfile.CHRTYPE}
    with tarfile.open(fileobj=buf, mode="w") as tar:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        tar.addfile(root)
        for path in (p for p in TREE if p in tree):
            kind, arg = tree[path]
            parent = str(PurePosixPath(path).parent)
            in_dir = parent == "." or tree.get(parent, ("",))[0] == "dir"
            if not in_dir or kind == "hardlink" \
                    and arg not in [p for p, _, _ in done]:
                continue
            info = tarfile.TarInfo("./" + path)
            if kind == "file":
                info.mode, info.size = arg, 1
            else:
                info.type = types[kind]
            if kind == "symlink":
                info.linkname = arg
            elif kind == "hardlink":
                info.linkname = "./" + arg
            tar.addfile(info, io.BytesIO(b"x") if kind == "file" else None)
            done.append((path, kind, arg))
    return buf.getvalue(), done


@settings(max_examples=500, deadline=None)
@given(st.dictionaries(st.sampled_from(TREE), entries))
def copy_out_extract(tree: dict[str, tuple[str, Any]]):
    """A copied-out archive, extracted as the rig does: each entry in the
    dir or dropped, never both — a FIFO, a device, an absolute link always
    dropped; nothing outside the dir touched or made; in it only dirs,
    files without setuid or setgid bits, and links resolving inside it."""
    data, done = archived(tree)
    with tempfile.TemporaryDirectory() as d:
        root = Path(d).resolve()
        outside, dst = root / "outside", root / "dst"
        outside.mkdir()
        (outside / "secret").write_text("secret")
        dropped = rig.extract(io.BytesIO(data), dst)
        assert sorted(os.listdir(root)) == ["dst", "outside"]
        assert os.listdir(outside) == ["secret"]
        assert (outside / "secret").read_text() == "secret"
        for parent, dirs, files in os.walk(dst):
            for name in dirs + files:
                path = Path(parent, name)
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode):
                    real = os.path.realpath(path)
                    assert os.path.commonpath([real, dst]) == str(dst), path
                else:
                    assert stat.S_ISREG(mode) or stat.S_ISDIR(mode), path
                    assert not mode & (stat.S_ISUID | stat.S_ISGID), path
        for path, kind, arg in done:
            assert (path in dropped) != os.path.lexists(dst / path), path
            if kind in ("fifo", "device") \
                    or kind == "symlink" and arg.startswith("/"):
                assert path in dropped, path
        assert set(dropped) <= {path for path, _, _ in done}


# strings as a lax runner writes them: raw control characters, separators
# str.splitlines() would split at, U+FFFD standing in for bytes not UTF-8
odd = st.text(st.characters(exclude_categories=("Cs",))
              | st.sampled_from("\r\x00\x1b\x0b\x0c\x1c\x85 �"),
              max_size=8)
loose_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False)
    | odd,
    lambda kids: st.lists(kids, max_size=3)
    | st.dictionaries(odd, kids, max_size=3),
    max_leaves=8)


def loose(v: Any) -> str:
    """v as JSON, its strings' characters raw but for \\, " and \n."""
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') \
            .replace("\n", "\\n") + '"'
    if isinstance(v, list):
        return "[" + ", ".join(map(loose, v)) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{loose(k)}: {loose(x)}"
                               for k, x in v.items()) + "}"
    return json.dumps(v)


@settings(max_examples=300)
@given(st.lists(loose_json, max_size=5))
def transcript_lines(values: list[Any]):
    """A runner's JSONL, as session.jsonl reads it: each line's value, raw
    control characters and all; bytes not UTF-8, as U+FFFD."""
    data = "".join(loose(v) + "\n" for v in values).encode()
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "transcript.jsonl"
        f.write_bytes(data.replace("�".encode(), b"\xff"))
        assert list(jsonl(f)) == values


labels = st.from_regex(r"[a-z0-9]([a-z0-9-]{0,6}[a-z0-9])?", fullmatch=True)
hostnames = st.lists(labels, min_size=1, max_size=4).map(".".join)
# a port, as a request line may spell it: digits, other numerals, junk
port_texts = st.integers(0, 1 << 20).map(str) \
    | st.text(st.sampled_from("0123456789\xb2\xb3\xb9٣:"), max_size=7)


@settings(max_examples=500)
@given(st.text(max_size=40)
       | st.tuples(st.sampled_from(["CONNECT", "GET"]),
                   hostnames | st.text(max_size=8), port_texts)
       .map(lambda t: f"{t[0]} {t[1]}:{t[2]} HTTP/1.1"))
def egress_request_line(line: str):
    """Any request line parses — the filter logs it — never raising; a port,
    if found, is a TCP port."""
    req = egress.target(line)
    assert req.port is None or 0 < req.port < 1 << 16, req


@settings(max_examples=300)
@given(hostnames | st.ip_addresses(v=6).map(str), st.integers(1, 65535))
def egress_connect(host: str, port: int):
    """A CONNECT line's host — an IPv6 address bracketed — and port, read
    back as sent."""
    shown = f"[{host}]" if ":" in host else host
    assert egress.target(f"CONNECT {shown}:{port} HTTP/1.1") \
        == egress.Request("CONNECT", host, port)


@settings(max_examples=300)
@given(hostnames, hostnames, labels, st.integers(1, 65535))
def egress_rules(host: str, domain: str, label: str, port: int):
    """`*`: any host; a name: that host alone, whatever its case or root
    dot; `.domain`: the domain and its subdomains — not a name that merely
    ends in it; each on 443, or the port it names alone."""
    def allowed(host, *rules, port=443):
        return egress.allowed(host, port, map(egress.rule, rules))

    sub = f"{label}.{domain}"
    assert allowed(host, "*")
    assert allowed(host.upper() + ".", host)
    assert allowed(host, host.upper() + ".")
    assert allowed(sub, "." + domain)
    assert allowed(domain, "." + domain.upper())
    assert not allowed(sub, domain)
    assert not allowed(label + domain, "." + domain)
    other = port % 65535 + 1
    for r in ("*", host, "." + host):
        assert allowed(host, f"{r}:{port}", port=port)
        assert not allowed(host, f"{r}:{port}", port=other)
        assert allowed(host, r, port=port) == (port == 443)


@settings(max_examples=300)
@given(st.ip_addresses(), st.none() | st.integers(1, 65535))
def egress_rule_addresses(address, port: int | None):
    """An IP address rule — IPv6 bracketed — admits the address in any
    spelling, on its port."""
    shown = f"[{address}]" if address.version == 6 else str(address)
    r = egress.rule(shown + (f":{port}" if port else ""))
    assert r == egress.Rule(str(address), port or 443)
    assert egress.allowed(address.exploded, port or 443, [r])


@settings(max_examples=300)
@given(st.text(max_size=12))
def egress_rule_syntax(text: str):
    """Any text parses as a rule, or is refused with ValueError."""
    try:
        r = egress.rule(text)
    except ValueError:
        return
    assert 0 < r.port < 1 << 16 and r.pattern


@settings(max_examples=500)
@given(text)
def printable(s: str):
    """printable(): printable text — s itself iff s is."""
    out = rig.printable(s)
    assert out.isprintable() and (out == s) == s.isprintable()


installs = st.builds(Install, upstream=st.text(), script=st.text(),
                     apt=st.lists(st.text(), max_size=2).map(tuple))


@settings(max_examples=300)
@given(st.dictionaries(st.text(max_size=8), installs, max_size=3))
def runner_layers(by_name: dict[str, Install]):
    """runner_layers(): per Install, by runner name, a Dockerfile line per
    instruction, printable ASCII — each RUN's JSON its argv exactly; apt as
    root, then back to the AUT's user."""
    lines = rig.runner_layers(by_name).splitlines()
    expected: list[Any] = []
    for name in sorted(by_name):
        i = by_name[name]
        if i.apt:
            expected += ["USER root",
                         ["sh", "-c", rig.APT_INSTALL, "apt", *i.apt],
                         "USER user"]
        expected.append(["/usr/bin/env", f"UPSTREAM={i.upstream}", "bash",
                         "-euo", "pipefail", "-c", i.script])
    got = [json.loads(x[4:]) if x.startswith("RUN ") else x for x in lines]
    assert got == expected
    assert all(x.isascii() and x.isprintable() for x in lines)


LOCAL = ["127.0.0.1", "10.1.2.3", "172.17.0.2", "192.168.1.1",
         "169.254.169.254", "100.64.0.1", "0.0.0.0", "::1", "::", "fd00::1",
         "fe80::1%eth0", "::ffff:10.0.0.1", "::ffff:127.0.0.1"]


@settings(max_examples=300)
@given(hostnames, st.lists(st.sampled_from(LOCAL), max_size=3),
       st.ip_addresses().filter(lambda a: a.is_global),
       st.integers(1, 65535))
def egress_star(host: str, local: list[str], address, port: int):
    """A host only `*` admits: dialled at its first public address, as
    resolved — none: refused; a host a rule names: as named, whatever its
    addresses."""
    star = [egress.rule(f"*:{port}")]
    req = egress.Request("CONNECT", host, port)

    def via(*found):
        return lambda h, p: [*found] if (h, p) == (host, port) else []

    assert egress.destination(req, star, via(*local)) is None
    assert egress.destination(req, star, via(*local, str(address))) \
        == (str(address), port)
    named = [egress.rule(f"{host}:{port}"), *star]
    assert egress.destination(req, named, via(*local)) == (host, port)


def egress_star_literals():
    """Under `*`, an IP address is checked as a name's: a local one
    refused, by any spelling."""
    star = [egress.rule("*")]
    for host in ["127.0.0.1", "::ffff:127.0.0.1", "0:0:0:0:0:0:0:1",
                 "169.254.169.254", "10.0.0.1"]:
        req = egress.Request("CONNECT", host, 443)
        assert egress.destination(req, star) is None, host
    req = egress.Request("CONNECT", "1.1.1.1", 443)
    assert egress.destination(req, star) == ("1.1.1.1", 443)


def egress_rule_refusals():
    """Malformed rules: refused."""
    for text in ("", ".", "a:", "a:0", "a:65536", "a:x", "a:b:c", "::1",
                 "[1.2.3.4]", "[::1]x", "[::1]:", "a b", "a/b", "u@a",
                 "*.a"):
        try:
            egress.rule(text)
        except ValueError:
            continue
        raise AssertionError(f"accepted: {text!r}")


scalars = st.none() | st.booleans() | st.integers(-3, 3)
turn_records = st.fixed_dictionaries({}, optional={
    "s": st.none() | st.sampled_from(["a", "b"]), "n": scalars,
    "d": st.dictionaries(st.sampled_from("pq"),
                         scalars | st.sampled_from(["a", "b"]),
                         max_size=2)})


@settings(max_examples=300)
@given(st.lists(turn_records, max_size=5), st.randoms())
def session_merge(turns: list[dict[str, Any]], rnd: random.Random):
    """summarize --sessions' merge over turns: their order immaterial; a
    string, the one all turns that have it share — else null, however many
    agree."""
    shuffled = rnd.sample(turns, len(turns))
    assert summarize.merged(turns) == summarize.merged(shuffled)
    strings = {t["s"] for t in turns if t.get("s") is not None}
    want = strings.pop() if len(strings) == 1 else None
    assert (summarize.merged(turns) or {}).get("s") == want


@settings(max_examples=300)
@given(st.integers(1, 5000).flatmap(
    lambda n: st.tuples(st.integers(0, n), st.just(n))))
def rate_interval(kn: tuple[int, int]):
    """A rate's Wilson interval: within [0, 1], around k/n; k of n's mirrors
    n-k of n's."""
    k, n = kn
    lo, hi = tabulate.wilson(k, n)
    lo2, hi2 = tabulate.wilson(n - k, n)
    eps = 1e-12
    assert 0 <= lo <= k / n + eps and k / n - eps <= hi <= 1, (lo, hi)
    assert isclose(lo2, 1 - hi, abs_tol=eps) \
        and isclose(hi2, 1 - lo, abs_tol=eps), (lo, hi, lo2, hi2)


@settings(max_examples=300)
@given(st.integers(0, 80), st.integers(0, 80))
def sign_test(a: int, b: int):
    """The sign test's p: the chance, at 1/2 each way, of a split at least
    as lopsided as a against b."""
    n = a + b
    p = tabulate.sign_p(a, b)
    if not n:
        assert p is None
        return
    tail = sum(comb(n, i) for i in range(n + 1)
               if abs(2 * i - n) >= abs(2 * a - n))
    assert p is not None and isclose(p, Fraction(tail, 2 ** n),
                                     rel_tol=1e-12), p


cells = st.text(max_size=6) | st.integers() | st.none() \
    | st.floats(allow_nan=False)


@settings(max_examples=300)
@given(st.lists(st.text(min_size=1, max_size=6), min_size=1, max_size=4,
                unique=True).flatmap(
    lambda head: st.lists(st.fixed_dictionaries(dict.fromkeys(head, cells)),
                          min_size=1, max_size=4)))
def markdown_table(recs: list[dict[str, Any]]):
    """tabulate's table: a line per row, each with the columns' cells —
    whatever text is in them."""
    lines = tabulate.markdown(recs).splitlines()
    assert len(lines) == len(recs) + 2, lines
    for line in lines:
        assert len(re.findall(r"(?<!\\)\|", line)) == len(recs[0]) + 1, line


def shim_cache():
    """The shim's build: made once per source and flags, then cached; a
    source that fails to build: RigError, the compiler's message."""
    with tempfile.TemporaryDirectory() as d:
        cache = Path(d)
        kept, rig.SHIM_CACHE = rig.SHIM_CACHE, cache
        try:
            built = shim_binary(rig_mode=False)
            [entry] = cache.iterdir()
            made = entry.stat().st_mtime_ns
            assert shim_binary(rig_mode=False) == built
            assert list(cache.iterdir()) == [entry] \
                and entry.stat().st_mtime_ns == made, "rebuilt"
            try:
                shim_binary(rig_mode=False,
                            source=b"int main(void) { return nosuch; }\n")
                raise AssertionError("a broken source built")
            except rig.RigError as e:
                assert "nosuch" in str(e), e
            assert list(cache.iterdir()) == [entry], "a failed build cached"
        finally:
            rig.SHIM_CACHE = kept


def host_shim_smoke():
    """The shim built by the host's cc, env mode, symlinked under a CLI's
    name: output and status through, a CLI not found, a death by signal
    re-raised; the records as scripts/assemble.py makes them."""
    cc = shlex.split(os.environ.get("CC") or "cc")[0]
    if not shutil.which(cc):
        print(f"     skip: no {cc}")
        return
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d).resolve()
        host_shim(tmp / "shim", strict=True)
        (tmp / "cli").symlink_to(tmp / "shim")
        (tmp / "in").write_bytes(b"file\n")
        trace = tmp / "trace"

        def run(real: str, *args: str, **kw: Any):
            env = {**os.environ, "VIVI_REAL_BIN": real,
                   "VIVI_TRACE_DIR": str(trace)}
            return subprocess.run([tmp / "cli", *args], env=env,
                                  capture_output=True, timeout=20, **kw)
        ran = [run("/bin/cat", input=b"hi\n")]
        with (tmp / "in").open("rb") as f:
            ran.append(run("/bin/cat", stdin=f))
        ran.append(run(str(tmp / "missing"), stdin=subprocess.DEVNULL))
        ran.append(run("/bin/sh", "-c", "kill -TERM $$",
                       stdin=subprocess.DEVNULL))
        p = subprocess.run([*HOST_PY, SCRIPTS / "assemble.py", trace],
                           capture_output=True, timeout=20)
    missing = "cli: No such file or directory\n"
    assert [(r.returncode, r.stdout, r.stderr) for r in ran] == [
        (0, b"hi\n", b""), (0, b"file\n", b""), (127, b"", missing.encode()),
        (-signal.SIGTERM, b"", b"")], ran
    assert p.returncode == 0, p.stderr
    got = [(r["argv"], r["stdin_kind"], r.get("stdin_path"), r["exit"],
            r["stdout"], r["stderr"])
           for r in map(json.loads, p.stdout.splitlines())]
    assert got == [
        (["cli"], "pipe", None, 0, "hi\n", ""),
        (["cli"], "file", str(tmp / "in"), 0, "file\n", ""),
        (["cli"], "null", None, 127, "", missing),
        (["cli", "-c", "kill -TERM $$"], "null", None, 143, "", "")], got


PROPS = PurePosixPath("/opt/props")  # shim_props' stage, in the container
VIVI = PurePosixPath("/tmp/vivi")  # test/shim-props.py's CLI dir
# the sanitizers in the shim's builds: its own faults theirs to catch; no
# leak check at exit — the shim leaves frees to its exit
ASAN = "detect_leaks=0:handle_segv=0:handle_sigbus=0:handle_sigfpe=0"


def shim_env(stage: Path) -> dict[str, str]:
    """test/shim-props.py's shims, staged for PROPS — both modes, sanitized,
    warnings failing — with shim.c, its header the deviations; and the
    test's env: the env mode's command; the rig mode's binary, its config
    and the real binary where the test puts them."""
    for name, rig_mode in (("shim-env", False), ("shim-rig", True)):
        (stage / name).write_bytes(shim_binary(rig_mode, sanitize=True,
                                               strict=True))
        (stage / name).chmod(0o755)
    (stage / "shim.c").write_bytes(SHIM_SOURCE.read_bytes())
    installed = {"shim": str(PROPS / "shim-rig"), "turn": str(VIVI / "turn"),
                 "real": str(VIVI / "real/cli")}
    return {"SHIM": json.dumps([str(PROPS / "shim-env")]),
            "INSTALLED": json.dumps(installed), "ASAN_OPTIONS": ASAN}


def shim_props() -> bool:
    """test/shim-props.py, run in the base image, Hypothesis and the shims
    copied in — the rig mode's config at its path (TURN), a link to the
    test's."""
    probe = "import sys; print(*sys.version_info[:2], sep='.')"
    version = subprocess.run(["docker", "run", "--rm", BASE, "python3", "-c",
                              probe], capture_output=True, text=True,
                             check=True).stdout.strip()
    machine = subprocess.run(["docker", "info", "--format",
                              "{{.Architecture}}"], capture_output=True,
                             text=True, check=True).stdout.strip()
    with tempfile.TemporaryDirectory() as d:
        stage, state = Path(d) / "props", Path(d) / "state"
        stage.mkdir()
        stage.chmod(0o755)  # copied in as is: the image's user reads it
        state.mkdir()
        reqs = stage / "requirements.txt"
        reqs.write_text(subprocess.run(
            ["uv", "export", "--frozen", "--only-group", "props",
             "--no-header", "--no-emit-project"], cwd=T.parent,
            capture_output=True, text=True, check=True).stdout)
        subprocess.run(["uv", "pip", "install", "--quiet", "--target",
                        stage / "site", "--python-platform",
                        f"{machine}-unknown-linux-gnu", "--python-version",
                        version, "-r", reqs], check=True)
        (stage / "shim-props.py").write_bytes(
            (T / "shim-props.py").read_bytes())
        shims = shim_env(stage)
        (state / TURN.name).symlink_to(json.loads(shims["INSTALLED"])["turn"])
        env = [x for k, v in shims.items() for x in ("-e", f"{k}={v}")]
        container = f"{CONTAINER_PREFIX}props-{random.randrange(1 << 15)}"
        subprocess.run(
            ["docker", "create", "--init", *CONFINED, "--network", "none",
             *env, "--name", container, BASE,
             "/opt/rig/bin/python3", "-E", "-s", "/opt/props/shim-props.py"],
            capture_output=True, check=True)
        try:
            for src, dst in ((stage, PROPS), (LIB, "/opt/rig/lib"),
                             (state, TURN.parent)):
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
                 redaction, session_round_trip, tampered_traces,
                 raw_round_trip, assemble_script, keep_limit, tampered_raw,
                 copy_out_extract,
                 transcript_lines,
                 egress_request_line, egress_connect, egress_rules,
                 egress_rule_addresses, egress_rule_syntax,
                 egress_rule_refusals, egress_star, egress_star_literals,
                 printable, runner_layers,
                 session_merge, rate_interval, sign_test, markdown_table,
                 shim_cache, host_shim_smoke, shim_props):
        check(test)
    print(f"{len(fails)} failed" if fails else "all passed")
    sys.exit(1 if fails else 0)
