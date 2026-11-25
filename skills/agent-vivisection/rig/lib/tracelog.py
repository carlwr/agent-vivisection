"""Trace logs, invocation budgets, notes of invocations under way: written by
the shim and mcp-proxy, read by the rig and summarize. Records:
trace.schema.json (Invocation), mcp-trace.schema.json (Message) — the
self-test holds the types to them, and typed reads the records.

Writers take an exclusive lock on the file they write: concurrent
invocations neither tear records nor overspend a budget."""
import fcntl
import json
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
# an MCP message's direction: client to server, back
Direction = Literal["c2s", "s2c"]
C2S: Final = "c2s"
S2C: Final = "s2c"


class Caller(TypedDict):
    """Who invoked a CLI, and where: an Invocation's first part."""

    argv: list[str]
    cwd: str
    pid: int
    ppid: int
    parent_cmd: str


class Stdin(TypedDict):
    """A CLI's stdin, as it starts."""

    stdin_kind: StdinKind
    stdin_path: NotRequired[str]


class Started(Caller, Stdin):
    """A CLI invocation as it starts."""

    ts: float


class Ended(Started):
    """A CLI invocation recorded to its end: Separate or Merged."""

    exit: int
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
    """Append one JSON record as a line. A lone surrogate — e.g. an MCP
    message's `\\udcff` escape — UTF-8 can't encode: written as that JSON
    escape again, the line still valid."""
    with open(trace, "a", encoding="utf-8", errors="backslashreplace") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


UNDERWAY = ".underway."  # a note's infix, after the trace's name


def underway(trace: str | Path, started: Started) -> Path:
    """Note an invocation under way, beside the trace: its shim removes the
    note once the record is appended — or settle() makes one of it."""
    note = Path(f"{trace}{UNDERWAY}{started['pid']}-{started['ts']}")
    note.write_text(json.dumps(started))
    return note


def settle(trace: Path) -> int:
    """The invocations still under way, as Unfinished records appended to
    the trace, their notes removed; how many. Under way when the trace is
    taken: the shim killed outright, or the CLI still running."""
    settled = 0
    for note in sorted(trace.parent.glob(f"{trace.name}{UNDERWAY}*")):
        try:
            started = json.loads(note.read_bytes())
        except ValueError:  # the AUT can write to its traces
            started = None
        if isinstance(started, dict):
            append(trace, cast(Unfinished, {**started, "unfinished": True}))
            settled += 1
        note.unlink()
    return settled


def reserve(trace: str, name: str, cap: int) -> bool:
    """Spend one of `name`'s `cap` invocations (0: unlimited); False once
    spent. The count is a file beside the trace, a byte per invocation:
    deleting it resets the budget."""
    if cap <= 0:
        return True
    with open(f"{trace}.{name}.count", "ab") as f:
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
