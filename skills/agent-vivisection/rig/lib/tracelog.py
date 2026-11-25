"""Trace logs and invocation budgets: written by the shim and mcp-proxy, read
by the rig and summarize. Records: trace.schema.json, mcp-trace.schema.json.

Writers take an exclusive lock on the file they write: concurrent
invocations neither tear records nor overspend a budget."""
import fcntl
import json
import sys
from pathlib import Path

C2S, S2C = "c2s", "s2c"  # an MCP message's direction: client to server, back


def append(trace: str, record: dict) -> None:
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


def read(trace, strict: bool = False) -> list[dict]:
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


def ran(records: list[dict]) -> list[dict]:
    return [r for r in records if not r.get("refused")]


def refused(records: list[dict]) -> list[dict]:
    return [r for r in records if r.get("refused")]


def tool_calls(mcp_records: list[dict]) -> list[dict]:
    """The MCP `tools/call` requests, refused ones included."""
    return [r for r in mcp_records if r.get("dir") == C2S
            and isinstance(r.get("msg"), dict)
            and r["msg"].get("method") == "tools/call"]
