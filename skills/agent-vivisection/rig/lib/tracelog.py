"""Traces and invocation budgets: written by the shim and mcp-proxy, read by
the rig and summarize. Records: trace.schema.json (Invocation),
mcp-trace.schema.json (Message) — the self-test holds the types to them,
and typed reads the records.

The shim records raw; the host assembles its records (assemble). A trace
dir (VIVI_TRACE_DIR) — the AUT's to write, so read as untrusted — holds:

  NAME.count        NAME's budget spent: a byte per invocation (reserve)
  TS-PID/           an invocation, renamed in once its start is written:
    start             lines `KEY VALUE`: ts, pid, ppid, stdin_kind
    argv              bytes, each arg NUL-terminated
    cwd, stdin_path   bytes; stdin_path: a file's or directory's, if known
    parent_cmd        bytes, its args NUL-separated
    stdout, stderr    bytes as written, up to KEEP — or merged, in their
                      place: the shape
    end               lines, written last, renamed in: status (negative:
                      killed by that signal), ts_end; refused; cut STREAM...

No end: unfinished. Bytes not UTF-8: the host's to replace.

JSONL and count writers take an exclusive lock on the file: concurrent
invocations neither tear records nor overspend a budget."""
import fcntl
import json
import math
import os
import stat
import sys
from functools import cache
from pathlib import Path
from typing import (
    Any,
    Final,
    Literal,
    NotRequired,
    TypedDict,
    TypeGuard,
    TypeVar,
    cast,
)

Output = Literal["stdout", "stderr", "merged"]  # a record's, by shape
StdinKind = Literal["closed", "tty", "null", "chardev", "pipe", "socket",
                    "file", "dir", "other"]
KEEP = 16 << 20  # bytes per stream a record keeps; past them, `truncated`
FIELD_MAX = 16 << 20  # bytes of a raw field file read: ARG_MAX bounds argv
# a raw invocation's files (the module doc)
START, END, ARGV, CWD, PARENT_CMD, STDIN_PATH = (
    "start", "end", "argv", "cwd", "parent_cmd", "stdin_path")
STREAMS: tuple[Output, ...] = ("stdout", "stderr", "merged")
# an MCP message's direction: client to server, back
Direction = Literal["c2s", "s2c"]
C2S: Final = "c2s"
S2C: Final = "s2c"


class Started(TypedDict):
    """A CLI invocation as it starts: who invoked it, where, on what."""

    ts: float
    argv: list[str]
    cwd: str
    pid: int
    ppid: int
    parent_cmd: str
    stdin_kind: StdinKind
    stdin_path: NotRequired[str]


class Ended(Started):
    """A CLI invocation recorded to its end: Separate or Merged."""

    exit: int
    ts_end: float
    refused: NotRequired[Literal[True]]
    truncated: NotRequired[list[Output]]


class Separate(Ended):
    stdout: str
    stderr: str


class Merged(Ended):
    merged: str  # stdout and stderr, one stream


class Unfinished(Started):
    unfinished: Literal[True]


# a CLI invocation, by the shim — trace.schema.json's shapes (oneOf), in
# order; a reader tells them apart by key: `"merged" in r`
Invocation = Separate | Merged | Unfinished


class Message(TypedDict):
    """An MCP message, by mcp-proxy."""

    ts: float
    server: str
    dir: Direction
    msg: Any  # parsed JSON; the raw line, as text, if not JSON
    refused: NotRequired[Literal[True]]


Record = TypeVar("Record", bound=Invocation | Message)


def append(trace: str | Path, record: Invocation | Message) -> None:
    """Append one JSON record as a line."""
    with open(trace, "ab") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(line(record))


def line(record: Invocation | Message) -> bytes:
    """A record as a JSONL line. A lone surrogate — e.g. an MCP message's
    `\\udcff` escape — UTF-8 can't encode: written as that JSON escape
    again, the line still valid."""
    text = json.dumps(record, ensure_ascii=False) + "\n"
    return text.encode("utf-8", "backslashreplace")


def count_file(trace_dir: str | Path, name: str) -> str:
    """Where a trace dir keeps a CLI's budget (the module doc)."""
    return os.path.join(trace_dir, f"{name}.count")


def reserve(count: str | Path, cap: int) -> bool:
    """Spend one of `cap` invocations (0: unlimited); False once spent.
    The count is a file, a byte per invocation: deleting it resets the
    budget; one that can't be written, none."""
    if cap <= 0:
        return True
    try:
        f = open(count, "ab")
    except OSError:
        return True
    with f:
        fcntl.flock(f, fcntl.LOCK_EX)
        if f.seek(0, 2) >= cap:
            return False
        f.write(b".")
        return True


def exhausted(cap: int) -> str:
    """The refusal past a budget, as the AUT sees it."""
    return f"invocation budget exhausted ({cap}/{cap}); refusing"


def shell_status(returncode: int) -> int:
    """A process's status as its shell reports it: a returncode, death by
    signal N (returncode -N) as 128+N."""
    return returncode if returncode >= 0 else 128 - returncode


def is_tool_call(msg: Any) -> TypeGuard[dict[str, Any]]:
    """Whether an MCP message is a `tools/call` request."""
    return isinstance(msg, dict) and msg.get("method") == "tools/call"


def read(trace: str | Path, strict: bool = False,
         schema: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """A trace's records; none if it is missing. A line that is not a JSON
    object, or not valid against `schema`, raises if `strict`, else is
    skipped with a warning — the AUT can write to its traces."""
    try:
        lines = Path(trace).read_bytes().splitlines()
    except FileNotFoundError:
        return []
    records, bad = [], 0
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if isinstance(record, dict) and (schema is None
                                         or valid(record, schema)):
            records.append(record)
        elif strict:
            raise ValueError(f"{trace}: not a valid record: {line[:80]!r}")
        else:
            bad += 1
    if bad:
        print(f"warning: {trace}: {bad} malformed line(s) skipped",
              file=sys.stderr)
    return records


def invocations(trace: str | Path, strict: bool = False) -> list[Invocation]:
    return cast(list[Invocation], read(trace, strict, schema_of("trace")))


def assemble(trace_dir: str | Path, strict: bool = False) -> list[Invocation]:
    """A trace dir's invocations, by their start; none if it is missing.
    One not valid — the AUT can write there — raises if `strict`, else is
    skipped with a warning."""
    records, bad = [], 0
    for d in invocation_dirs(Path(trace_dir)):
        record = raw_invocation(d)
        if record is not None and valid(record, schema_of("trace")):
            records.append(record)
        elif strict:
            raise ValueError(f"{d}: not a valid invocation")
        else:
            bad += 1
    if bad:
        print(f"warning: {trace_dir}: {bad} malformed invocation(s) skipped",
              file=sys.stderr)
    records.sort(key=lambda r: (r["ts"], r["pid"]))
    return cast(list[Invocation], records)


def invocation_dirs(trace_dir: Path) -> list[Path]:
    """A trace dir's invocations' dirs: dirs, not links to one; not a
    start under way (a dot name)."""
    try:
        if not stat.S_ISDIR(os.lstat(trace_dir).st_mode):
            return []
        entries = list(os.scandir(trace_dir))
    except OSError:
        return []
    return [Path(e.path) for e in entries if not e.name.startswith(".")
            and e.is_dir(follow_symlinks=False)]


def raw_invocation(d: Path) -> dict[str, Any] | None:
    """A raw invocation's record (the module doc); None if malformed."""
    raw = {name: read_raw(d / name, FIELD_MAX) for name in (
        START, END, ARGV, CWD, PARENT_CMD, STDIN_PATH)}
    raw |= {name: read_raw(d / name, KEEP + 1) for name in STREAMS}
    start, argv, cwd, parent = (raw[k] for k in (START, ARGV, CWD,
                                                  PARENT_CMD))
    if start is None or argv is None or cwd is None or parent is None:
        return None
    try:
        fields = lines(start)
        record: dict[str, Any] = {
            "ts": finite(fields["ts"]),
            "argv": [text(a) for a in argv.split(b"\0")[:-1]],
            "cwd": text(cwd), "pid": int(fields["pid"]),
            "ppid": int(fields["ppid"]),
            "parent_cmd": text(parent.rstrip(b"\0").replace(b"\0", b" ")),
            "stdin_kind": fields["stdin_kind"]}
        if (path := raw[STDIN_PATH]) is not None:
            record["stdin_path"] = text(path)
        if (ending := raw[END]) is None:
            return {**record, "unfinished": True}
        end = lines(ending)
        streams = ["merged"] if raw["merged"] is not None \
            else ["stdout", "stderr"]
        cut = set(end.get("cut", "").split())
        for k in streams:
            data = raw[k] or b""
            if len(data) > KEEP:
                cut.add(k)
            record[k] = text(data[:KEEP])
        record["exit"] = shell_status(int(end["status"]))
        record["ts_end"] = finite(end["ts_end"])
    except (KeyError, ValueError):
        return None
    if "refused" in end:
        record["refused"] = True
    truncated = [k for k in streams if k in cut]
    if truncated:
        record["truncated"] = truncated
    return record


def read_raw(path: Path, limit: int) -> bytes | None:
    """A raw trace file's first `limit` bytes; None if missing, or not a
    regular file — the AUT's to plant: a link, a FIFO that would block."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with open(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return f.read(limit)


def lines(data: bytes) -> dict[str, str]:
    """`KEY VALUE` lines, by key."""
    return {k: v for k, _, v in (x.partition(" ") for x in
                                 text(data).splitlines())}


def text(data: bytes) -> str:
    return data.decode("utf-8", "replace")


def finite(x: str) -> float:
    f = float(x)
    if not math.isfinite(f):
        raise ValueError(x)
    return f


def messages(trace: str | Path, strict: bool = False) -> list[Message]:
    return cast(list[Message], read(trace, strict, schema_of("mcp-trace")))


@cache
def schema_of(name: str) -> dict[str, Any]:
    return json.loads(Path(__file__).with_name(f"{name}.schema.json")
                      .read_text())


TYPES = {"object": dict, "array": list, "string": str, "integer": int,
         "number": (int, float), "boolean": bool}
KEYWORDS = {"$schema", "title", "description", "type", "required",
            "properties", "additionalProperties", "items", "minItems", "enum",
            "const", "oneOf"}


def valid(x: Any, schema: dict[str, Any] | bool) -> bool:
    """x against a JSON Schema: the draft-07 keywords the trace schemas use;
    another keyword raises, so a schema edit can't pass unchecked."""
    if isinstance(schema, bool):  # true: anything; false: nothing
        return schema
    unknown = set(schema) - KEYWORDS
    if unknown:
        raise ValueError(f"schema keywords unsupported: {unknown}")
    t = schema.get("type")
    if t and (not isinstance(x, TYPES[t])
              or isinstance(x, bool) and t != "boolean"):
        return False
    if "const" in schema:
        const = schema["const"]
        if type(x) is not type(const) or x != const:
            return False
    if "enum" in schema and x not in schema["enum"]:
        return False
    if "oneOf" in schema \
            and sum(valid(x, s) for s in schema["oneOf"]) != 1:
        return False
    if isinstance(x, dict):
        props = schema.get("properties", {})
        if not set(schema.get("required", [])) <= set(x):
            return False
        if schema.get("additionalProperties") is False \
                and not set(x) <= set(props):
            return False
        return all(valid(v, props[k]) for k, v in x.items() if k in props)
    if isinstance(x, list):
        return len(x) >= schema.get("minItems", 0) \
            and all(valid(v, schema.get("items", {})) for v in x)
    return True


def ran(records: list[Record]) -> list[Record]:
    return [r for r in records if not r.get("refused")]


def refused(records: list[Record]) -> list[Record]:
    return [r for r in records if r.get("refused")]


def tool_calls(messages: list[Message]) -> list[Message]:
    """The MCP `tools/call` requests, refused ones included."""
    return [m for m in messages
            if m.get("dir") == C2S and is_tool_call(m.get("msg"))]
