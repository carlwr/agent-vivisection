#!/usr/bin/env python3
"""Trace shim: runs a noninteractive CLI, passes its I/O through, and appends
one JSONL record per invocation to a trace.

Install as a symlink under the CLI's name, or exec from a wrapper that sets
VIVI_NAME.

Env:
  VIVI_REAL_BIN         the real binary (required)
  VIVI_TRACE_FILE       the trace, created if missing (required)
  VIVI_MAX_INVOCATIONS  budget per trace and CLI name; past it, exit
                        127 and a refused record (default 0: none)
  VIVI_NAME             argv[0] in records (default: invoked name)

Record: trace.schema.json, beside this file. I/O is buffered: no stream
timing, no stdout/stderr interleaving.
"""
import os
import select
import stat
import subprocess
import sys
import time

import tracelog

NOT_RUN = 127  # the shell's "command not found"


def parent_cmd(ppid):
    try:
        with open(f"/proc/{ppid}/cmdline", "rb") as f:
            argv = f.read().rstrip(b"\0").replace(b"\0", b" ")
            return argv.decode("utf-8", "replace")
    except OSError:  # no /proc, e.g. macOS
        pass
    try:
        ps = ["ps", "-o", "command=", "-p", str(ppid)]
        return subprocess.run(ps, capture_output=True, text=True).stdout.strip()
    except OSError:
        return ""


def pending_stdin():
    """Stdin for the real binary: None to inherit fd 0 as is — a TTY,
    /dev/null or a closed fd carry nothing to trace, and a pipe in their
    place changes what a CLI does (rg searches a piped stdin, not the work
    dir); a pipe or file: its data if it arrives within 0.2s — agent
    harnesses may leave it an open, silent pipe, which a read would block
    on."""
    try:
        mode = os.fstat(0).st_mode
    except OSError:  # fd 0 closed
        return None
    if not (stat.S_ISFIFO(mode) or stat.S_ISREG(mode) or stat.S_ISSOCK(mode)):
        return None
    try:
        if not select.select([0], [], [], 0.2)[0]:
            return b""
        return sys.stdin.buffer.read()
    except (OSError, ValueError):
        return b""


def emit(fd, data):
    try:
        while data:
            data = data[os.write(fd, data):]
    except BrokenPipeError:  # e.g. `cli | head -1`: the record still lands
        pass


def text(data):
    return data.decode("utf-8", "replace")


def main():
    env = os.environ
    name = env.get("VIVI_NAME") or os.path.basename(sys.argv[0])
    real, trace = env["VIVI_REAL_BIN"], env["VIVI_TRACE_FILE"]
    cap = int(env.get("VIVI_MAX_INVOCATIONS") or 0)
    args = sys.argv[1:]
    ppid = os.getppid()
    record = {"ts": time.time(), "argv": [name, *args], "cwd": os.getcwd(),
              "pid": os.getpid(), "ppid": ppid, "parent_cmd": parent_cmd(ppid)}

    if not tracelog.reserve(trace, name, cap):
        msg = f"{name}: {tracelog.exhausted(cap)}\n"
        emit(2, msg.encode())
        tracelog.append(trace, {**record, "stdin": "", "stdout": "",
                                "stderr": msg, "exit": NOT_RUN,
                                "refused": True})
        return NOT_RUN

    stdin = pending_stdin()
    record["ts"] = time.time()
    try:
        p = subprocess.run([real, *args], input=stdin, capture_output=True)
        out, err, rc = p.stdout, p.stderr, p.returncode
    except OSError as e:
        out, err, rc = b"", f"{name}: {e.strerror}: {real}\n".encode(), NOT_RUN
    rc = rc if rc >= 0 else 128 - rc  # killed by a signal: the shell's way
    emit(1, out)
    emit(2, err)
    tracelog.append(trace, {**record, "stdin": text(stdin or b""),
                            "stdout": text(out), "stderr": text(err),
                            "exit": rc})
    return rc


if __name__ == "__main__":
    sys.exit(main())
