#!/usr/bin/env python3
"""Property tests of the shim (Hypothesis), in the rig's base image — the
shim is Linux's: test/props.py copies this in, with the rig's lib and
Hypothesis, and runs it.

A CLI run through the shim, as its caller sees it: the stdin it read and
the rest left for the next reader — a pipe, socket, file, /dev/null, closed
— fed at any pace; its output, argv, exit status or death by a signal. And
the run's record, of all that.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

sys.path[:0] = ["/opt/props/site", "/opt/rig/lib"]  # props.py's copies
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import tracelog

SHIM = ["/opt/rig/bin/python3", "-E", "-s", "/opt/rig/lib/shim.py"]
# the CLI: runs the plan in $PLAN — reads (each up to N bytes, or EOF),
# writes, sleeps, then an exit or a signal; logs what it read, and its argv
CLI = r"""#!/usr/bin/python3
import json, os, signal, sys, time
for sig in (signal.SIGINT, signal.SIGPIPE, signal.SIGXFSZ):
    signal.signal(sig, signal.SIG_DFL)  # Python's own: a C CLI's defaults
plan = json.loads(os.environ["PLAN"])
with open(os.environ["ARGV_LOG"], "wb") as f:
    f.write(json.dumps([os.fsencode(a).hex() for a in sys.argv]).encode())
log = open(os.environ["READ_LOG"], "wb", buffering=0)
for op, arg in plan["ops"]:
    if op == "read":
        try:
            while arg > 0 and (data := os.read(0, arg)):
                log.write(data)
                arg -= len(data)
        except OSError:  # fd 0 closed
            pass
    elif op == "sleep":
        time.sleep(arg)
    else:
        data = bytes.fromhex(arg)
        while data:
            data = data[os.write(1 if op == "out" else 2, data):]
end, arg = plan["end"]
if end == "signal":
    os.kill(os.getpid(), arg)
    time.sleep(10)
sys.exit(arg)
"""
STDIN = ["pipe", "socket", "file", "devnull", "closed"]
# fatal by default — the shim, too, dies by them
FATAL = [signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGILL,
         signal.SIGABRT, signal.SIGBUS, signal.SIGFPE, signal.SIGKILL,
         signal.SIGUSR1, signal.SIGSEGV, signal.SIGUSR2, signal.SIGPIPE,
         signal.SIGALRM, signal.SIGTERM, signal.SIGSYS]
fails = []


@dataclass
class Plan:
    stdin: str  # STDIN's
    data: bytes  # what the caller offers on stdin
    skip: int  # a file's bytes the caller read before
    chunks: list[tuple[int, float]]  # a pipe's or socket's: size, delay
    ops: list[list]  # the CLI's
    end: tuple[str, int]  # ("exit", status) or ("signal", number)
    args: list[bytes]


@st.composite
def plans(draw) -> Plan:
    # sizes past a pipe's 64 KiB too
    size = draw(st.integers(0, 300) | st.integers(60_000, 200_000))
    seed = draw(st.binary(min_size=1, max_size=64))
    data = (seed * (size // len(seed) + 1))[:size]
    chunks = draw(st.lists(st.tuples(st.integers(1, 100_000),
                                     st.sampled_from([0, 0.001, 0.02])),
                           max_size=4))
    hexes = st.binary(max_size=200).map(bytes.hex)
    ops = draw(st.lists(st.one_of(
        st.tuples(st.just("read"), st.integers(1, 100_000)),
        st.tuples(st.just("sleep"), st.sampled_from([0, 0.001, 0.02])),
        st.tuples(st.sampled_from(["out", "err"]), hexes)), max_size=8))
    end = draw(st.one_of(st.tuples(st.just("exit"), st.integers(0, 255)),
                         st.tuples(st.just("signal"), st.sampled_from(FATAL))))
    return Plan(stdin=draw(st.sampled_from(STDIN)), data=data,
                skip=draw(st.integers(0, len(data))), chunks=chunks,
                ops=[list(op) for op in ops], end=end,
                args=draw(st.lists(st.binary(max_size=12).map(
                    lambda b: b.replace(b"\0", b"")), max_size=4)))


class Offer:
    """Stdin as the caller offers it: the shim's fd 0; what is on offer;
    after the run, what is left of it."""

    fd: int = subprocess.DEVNULL
    offered = b""
    preexec = None  # for the shim's process

    def start(self):
        pass

    def rest(self) -> bytes:
        return b""

    def close(self):
        pass


class Closed(Offer):
    def preexec(self):  # after the shim's fd 0 is set: closed
        os.close(0)


class File(Offer):
    """A file, the caller's offset past `skip` bytes — shared with the
    CLI, so the rest follows it."""

    def __init__(self, path: Path, plan: Plan):
        path.write_bytes(plan.data)
        self.fd = os.open(path, os.O_RDONLY)
        os.lseek(self.fd, plan.skip, os.SEEK_SET)
        self.offered = plan.data[plan.skip:]

    def rest(self):
        return read_to_eof(lambda: os.read(self.fd, 1 << 16))

    def close(self):
        os.close(self.fd)


class Stream(Offer):
    """A pipe's or socket's: written by a producer, a chunk at a time,
    each after its delay — the rest at once, then EOF."""

    def __init__(self, plan: Plan):
        self.offered, self.chunks = plan.data, plan.chunks
        self.producer = threading.Thread(target=self.produce)

    def produce(self):
        data = self.offered
        for size, delay in self.chunks:
            time.sleep(delay)
            self.write(data[:size])
            data = data[size:]
        self.write(data)
        self.eof()

    def start(self):
        self.producer.start()

    def rest(self):
        data = read_to_eof(self.read)
        self.producer.join()
        return data

    def write(self, data: bytes): ...
    def eof(self): ...
    def read(self) -> bytes: ...


class Pipe(Stream):
    def __init__(self, plan: Plan):
        super().__init__(plan)
        self.fd, self.w = os.pipe()

    def write(self, data):
        while data:
            data = data[os.write(self.w, data):]

    def eof(self):
        os.close(self.w)

    def read(self):
        return os.read(self.fd, 1 << 16)

    def close(self):
        os.close(self.fd)


class Socket(Stream):
    def __init__(self, plan: Plan):
        super().__init__(plan)
        self.ours, self.theirs = socket.socketpair()
        self.fd = self.ours.fileno()

    def write(self, data):
        self.theirs.sendall(data)

    def eof(self):
        self.theirs.shutdown(socket.SHUT_WR)

    def read(self):
        return self.ours.recv(1 << 16)

    def close(self):
        self.ours.close()
        self.theirs.close()


def offer(plan: Plan, tmp: Path) -> Offer:
    kinds = {"pipe": lambda: Pipe(plan), "socket": lambda: Socket(plan),
             "file": lambda: File(tmp / "stdin", plan), "devnull": Offer,
             "closed": Closed}
    return kinds[plan.stdin]()


@settings(max_examples=150, deadline=None, database=None, print_blob=True,
          suppress_health_check=[HealthCheck.too_slow])
@given(plans())
def invocation(plan: Plan):
    """The CLI reads what is offered, in order, from where its caller left
    it, and leaves the rest; its output, argv and end pass through; the
    record holds them."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cli = tmp / "cli"
        cli.write_text(CLI)
        cli.chmod(0o755)
        trace, read_log, argv_log = tmp / "trace", tmp / "read", tmp / "argv"
        env = {**os.environ, "VIVI_REAL_BIN": str(cli),
               "VIVI_TRACE_FILE": str(trace), "VIVI_NAME": "cli",
               "PLAN": json.dumps({"ops": plan.ops, "end": plan.end}),
               "READ_LOG": str(read_log), "ARGV_LOG": str(argv_log)}
        stdin = offer(plan, tmp)
        try:
            stdin.start()
            p = subprocess.run([*SHIM, *plan.args], stdin=stdin.fd,
                               capture_output=True, env=env, timeout=60,
                               preexec_fn=stdin.preexec)
            left = stdin.rest()
        finally:
            stdin.close()
        got = read_log.read_bytes()
        argv = [bytes.fromhex(a) for a in json.loads(argv_log.read_text())]
        records = tracelog.invocations(trace, strict=True)

    out = b"".join(bytes.fromhex(a) for op, a in plan.ops if op == "out")
    err = b"".join(bytes.fromhex(a) for op, a in plan.ops if op == "err")
    end, arg = plan.end
    assert got == stdin.offered[:len(got)], f"read: {show(got)}"
    assert left == stdin.offered[len(got):], f"left: {show(left)}"
    assert (p.stdout, p.stderr) == (out, err), \
        f"output: {show(p.stdout)}, {show(p.stderr)}"
    assert argv[1:] == plan.args, f"argv: {show(argv)}"
    assert p.returncode == (arg if end == "exit" else -arg), \
        f"status: {p.returncode}"
    assert len(records) == 1, f"records: {show(records)}"
    [r] = records
    text = {k: v.decode("utf-8", "replace") for k, v in
            {"stdin": got, "stdout": out, "stderr": err}.items()}
    assert {k: r[k] for k in text} == text, f"record: {show(r)}"
    assert r["argv"] == ["cli", *(a.decode("utf-8", "replace")
                                  for a in plan.args)], f"record: {show(r)}"
    assert r["exit"] == (arg if end == "exit" else 128 + arg), \
        f"record: {show(r)}"


def show(x) -> str:
    r = repr(x)
    return r if len(r) <= 300 else r[:300] + "..."


def read_to_eof(read) -> bytes:
    data = bytearray()
    while chunk := read():
        data += chunk
    return bytes(data)


def check(test):
    name = test.__name__.replace("_", " ")
    try:
        test()
        ok = True
    except Exception:
        traceback.print_exc()
        ok = False
    print(("ok   " if ok else "FAIL ") + "shim: " + name, flush=True)
    if not ok:
        fails.append(name)


if __name__ == "__main__":
    check(invocation)
    sys.exit(1 if fails else 0)
