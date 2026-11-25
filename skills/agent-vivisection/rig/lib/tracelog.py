"""Trace logs and invocation budgets: written by the shim and mcp-proxy, read
by the rig and summarize. Records: trace.schema.json (Invocation),
mcp-trace.schema.json (Message) — the self-test holds the types to them.

Writers take an exclusive lock on the file they write: concurrent
invocations neither tear records nor overspend a budget."""
import fcntl
import json
import sys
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

Stream = Literal["stdin", "stdout", "stderr"]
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


class Invocation(Caller):
    """A CLI invocation, by the shim."""

    ts: float
    stdin: str
    stdout: str
    stderr: str
    exit: int
    refused: NotRequired[Literal[True]]
    truncated: NotRequired[list[Stream]]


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


def read(trace: str | Path, strict: bool = False) -> list[dict[str, Any]]:
    """A trace's records; none if it is missing. A line that is not a JSON
    object raises if `strict`, else is skipped with a warning — the AUT can
    write to its traces."""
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
        if isinstance(record, dict):
            records.append(record)
        elif strict:
            raise ValueError(f"{trace}: not a JSON object: {line[:80]!r}")
        else:
            bad += 1
    if bad:
        print(f"warning: {trace}: {bad} malformed line(s) skipped",
              file=sys.stderr)
    return records


# Typed reads: each record as its schema has it, checked only as an object
# — the AUT can write to its traces.

def invocations(trace: str | Path, strict: bool = False) -> list[Invocation]:
    return cast(list[Invocation], read(trace, strict))


def messages(trace: str | Path, strict: bool = False) -> list[Message]:
    return cast(list[Message], read(trace, strict))


def ran(records: list[Record]) -> list[Record]:
    return [r for r in records if not r.get("refused")]


def refused(records: list[Record]) -> list[Record]:
    return [r for r in records if r.get("refused")]


def tool_calls(messages: list[Message]) -> list[Message]:
    """The MCP `tools/call` requests, refused ones included."""
    return [m for m in messages
            if m.get("dir") == C2S and is_tool_call(m.get("msg"))]
