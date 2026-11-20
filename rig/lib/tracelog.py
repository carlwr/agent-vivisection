"""Trace log and invocation budget, shared by the shim and mcp-proxy. Both
take an exclusive lock on the file they write: concurrent invocations neither
tear records nor overspend a budget."""
import fcntl
import json


def append(path, record):
    """Append one JSON record as a line."""
    with open(path, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def reserve(path, cap):
    """Spend one invocation of a budget of `cap` (0: unlimited); False when
    spent. The file's size is the count: delete it to reset."""
    if cap <= 0:
        return True
    with open(path, "ab") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        if f.seek(0, 2) >= cap:
            return False
        f.write(b".")
        return True
