"""Traces: records' JSONL round trip; the shim's raw records, assembled —
by tracelog, by scripts/assemble.py — and kept to its limit; traces and raw
trace dirs the AUT wrote to."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, get_args

from hypothesis import given, settings
from hypothesis import strategies as st

import rawtrace
import tracelog
from common import (
    HOST_PY,
    SCRIPTS,
    json_values,
    paired,
    plain,
    plain_json,
    script,
    text,
)
from rig import write_trace
from session import SessionDir, TurnDir

summarize = script(SCRIPTS / "summarize.py")

messages = st.builds(tracelog.Message, ts=st.floats(0, 2e9), server=text,
                     dir=st.sampled_from([tracelog.C2S, tracelog.S2C]),
                     msg=json_values)


@settings(max_examples=300)
@given(st.lists(messages, max_size=4))
def test_trace_round_trip(records: list[tracelog.Message]):
    """What a trace's writer appends, its reader reads back."""
    with tempfile.TemporaryDirectory() as d:
        trace = Path(d) / "trace.jsonl"
        for r in records:
            tracelog.append(trace, r)
        assert tracelog.messages(trace, strict=True) == paired(records)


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
def test_tampered_traces(invocations: list[tuple[bool, dict[str, Any]]],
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
def test_raw_round_trip(records: list[dict[str, Any]]):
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
def test_assemble_script(records: list[dict[str, Any]]):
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
def test_keep_limit(chunks: list[bytes], keep: int, cut: bool):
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
def test_tampered_raw(records: list[dict[str, Any]], junk: list[str],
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
