"""Raw traces and invocation budgets: the layout the shim (rig/shim.c)
writes — these constants its defines, by rig.py — and mcp-proxy's budget.
tracelog assembles the records.

A trace dir (the shim's trace_dir) — the AUT's to write, so read as
untrusted — holds:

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

A count's writer takes an exclusive lock on its file: concurrent
invocations never overspend a budget."""
import fcntl
import os

KEEP = 16 << 20  # bytes per stream a record keeps; past them, `truncated`
# a raw invocation's files (the module doc)
START, END, ARGV, CWD, PARENT_CMD, STDIN_PATH = (
    "start", "end", "argv", "cwd", "parent_cmd", "stdin_path")
COUNT = ".count"  # a budget's file: NAME + COUNT
# the refusal past a budget, as the AUT sees it; printf's: cap, cap
EXHAUSTED = "invocation budget exhausted (%ld/%ld); refusing"


def count_file(trace_dir: str, name: str) -> str:
    """Where a trace dir keeps a CLI's budget (the module doc)."""
    return os.path.join(trace_dir, name + COUNT)


def reserve(count: str, cap: int) -> bool:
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
    return EXHAUSTED % (cap, cap)
