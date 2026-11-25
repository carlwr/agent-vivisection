#!/usr/bin/env python3
"""Property tests of the shim (Hypothesis), in the rig's base image — the
shim is Linux's: test/props.py copies this in, with the rig's lib and
Hypothesis, and runs it; $SHIM: the shim's command, as the rig runs it.

A CLI run through the shim, as its caller sees it: the stdin it read and
the rest left for the next reader — a pipe, socket, file, /dev/null, closed
— fed at any pace; its output, argv, exit status or death by a signal;
signals sent to the shim, at any point; a CLI that can't start. And the
run's record, of all that, cut at the keep limit.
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
from collections.abc import Container
from dataclasses import dataclass
from pathlib import Path

sys.path[:0] = ["/opt/props/site", "/opt/rig/lib"]  # props.py's copies
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import shim
import tracelog

SHIM = json.loads(os.environ["SHIM"])
# the CLI: runs the plan in $PLAN — reads (each up to N bytes, or EOF),
# writes, sleeps, then an exit or a signal; logs what it read, its argv,
# whether its fd 0 is open
CLI = r"""#!/usr/bin/python3
import json, os, signal, sys, time
for sig in (signal.SIGINT, signal.SIGPIPE, signal.SIGXFSZ):
    signal.signal(sig, signal.SIG_DFL)  # Python's own: a C CLI's defaults
try:
    fd0 = bool(os.fstat(0))
except OSError:
    fd0 = False
plan = json.loads(os.environ["PLAN"])
with open(os.environ["SEEN_LOG"], "w") as f:
    json.dump({"argv": [os.fsencode(a).hex() for a in sys.argv],
               "fd0": fd0}, f)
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
STDIN = ["pipe", "socket", "file", "devnull", "closed", "wronly"]
# a record's stream fields, of any shape
STREAMS = ("stdin", "stdout", "stderr", "merged")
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
    merged: bool  # stderr to stdout's pipe: 2>&1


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
                    lambda b: b.replace(b"\0", b"")), max_size=4)),
                merged=draw(st.booleans()))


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


class WriteOnly(Offer):
    """A pipe's write end: the CLI's reads fail, nothing read."""

    def __init__(self):
        self.r, self.fd = os.pipe()

    def close(self):
        os.close(self.r)
        os.close(self.fd)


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
             "closed": Closed, "wronly": WriteOnly}
    return kinds[plan.stdin]()


@settings(max_examples=150, deadline=None, database=None, print_blob=True,
          suppress_health_check=[HealthCheck.too_slow])
@given(plans())
def invocation(plan: Plan):
    """The CLI reads what is offered, in order, from where its caller left
    it, and leaves the rest; its output, argv and end pass through — stdout
    and stderr merged by the caller, in the order written; the record holds
    them — merged, as one stream."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cli = tmp / "cli"
        cli.write_text(CLI)
        cli.chmod(0o755)
        trace, read_log, seen_log = tmp / "trace", tmp / "read", tmp / "seen"
        env = {**os.environ, "VIVI_REAL_BIN": str(cli),
               "VIVI_TRACE_FILE": str(trace), "VIVI_NAME": "cli",
               "PLAN": json.dumps({"ops": plan.ops, "end": plan.end}),
               "READ_LOG": str(read_log), "SEEN_LOG": str(seen_log)}
        stdin = offer(plan, tmp)
        try:
            stdin.start()
            p = subprocess.run([*SHIM, *plan.args], stdin=stdin.fd,
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT if plan.merged
                               else subprocess.PIPE,
                               env=env, timeout=60, preexec_fn=stdin.preexec)
            left = stdin.rest()
        finally:
            stdin.close()
        got = read_log.read_bytes()
        seen = json.loads(seen_log.read_text())
        argv = [bytes.fromhex(a) for a in seen["argv"]]
        records = tracelog.invocations(trace, strict=True)

    def written(*to: str) -> bytes:
        return b"".join(bytes.fromhex(a) for op, a in plan.ops if op in to)
    out, err = ((written("out", "err"), b"") if plan.merged
                else (written("out"), written("err")))
    end, arg = plan.end
    assert got == stdin.offered[:len(got)], f"read: {show(got)}"
    assert left == stdin.offered[len(got):], f"left: {show(left)}"
    assert (p.stdout, p.stderr or b"") == (out, err), \
        f"output: {show(p.stdout)}, {show(p.stderr)}"
    assert argv[1:] == plan.args, f"argv: {show(argv)}"
    assert seen["fd0"] == (plan.stdin != "closed"), f"fd 0: {seen}"
    assert p.returncode == (arg if end == "exit" else -arg), \
        f"status: {p.returncode}"
    assert len(records) == 1, f"records: {show(records)}"
    [r] = records
    streams = ({"stdin": got, "merged": out} if plan.merged
               else {"stdin": got, "stdout": out, "stderr": err})
    text = {k: v.decode("utf-8", "replace") for k, v in streams.items()}
    assert {k: v for k, v in r.items() if k in STREAMS} == text, \
        f"record: {show(r)}"
    assert "exit" in r, f"record: {show(r)}"
    assert r["argv"] == ["cli", *(a.decode("utf-8", "replace")
                                  for a in plan.args)], f"record: {show(r)}"
    assert r["exit"] == (arg if end == "exit" else 128 + arg), \
        f"record: {show(r)}"


# a CLI that catches these, and lives a while: those it got, logged
SIGNALED = [signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGUSR1,
            signal.SIGUSR2, signal.SIGALRM, signal.SIGTERM]
CATCHER = r"""#!/usr/bin/python3
import os, signal, time
got = set()
for sig in map(int, os.environ["CATCH"].split()):
    signal.signal(sig, lambda s, _: got.add(s))
time.sleep(0.25)
with open(os.environ["GOT"], "w") as f:
    f.write(" ".join(map(str, sorted(got))))
"""


@settings(max_examples=40, deadline=None, database=None, print_blob=True,
          suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(st.tuples(st.sampled_from([0, 0.002, 0.005, 0.01, 0.02,
                                           0.04, 0.08]),
                          st.sampled_from(SIGNALED)), min_size=1, max_size=3))
def signals(sends: list[tuple[float, signal.Signals]]):
    """Signals sent to the shim, at any point: before it can forward them,
    they end it, the CLI never run; after, each kind reaches the CLI. No CLI
    left running; the shim ends as the CLI did, or by a signal it got."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cli, trace, got = tmp / "catcher", tmp / "trace", tmp / "got"
        cli.write_text(CATCHER)
        cli.chmod(0o755)
        env = {**os.environ, "VIVI_REAL_BIN": str(cli),
               "VIVI_TRACE_FILE": str(trace), "VIVI_NAME": "cli",
               "CATCH": " ".join(str(int(s)) for s in SIGNALED),
               "GOT": str(got)}
        p = subprocess.Popen(SHIM, env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE)
        t0 = time.monotonic()
        for delay, sig in sorted(sends):
            time.sleep(max(t0 + delay - time.monotonic(), 0))
            p.send_signal(sig)  # none once the shim is reaped
        _, err = p.communicate(timeout=30)
        left = running(str(cli))
        for pid in left:
            os.kill(pid, signal.SIGKILL)
        records = tracelog.invocations(trace, strict=True)
        caught = ({int(x) for x in got.read_text().split()} if got.exists()
                  else None)
    sent = {sig for _, sig in sends}
    assert not left, "the CLI left running"
    if not records:  # ended before the CLI ran
        assert caught is None and (-p.returncode in sent or startup_cut(
            p.returncode, err, sent)), f"status: {p.returncode}, {show(err)}"
        return
    [r] = records
    assert b"shim" not in err, f"stderr: {show(err)}"
    assert "exit" in r, f"record: {show(r)}"
    status = r["exit"] if r["exit"] < 128 else 128 - r["exit"]
    assert p.returncode == status, f"status: {p.returncode}, {show(r)}"
    if caught is None:  # killed by one before it could catch it
        assert -status in sent, f"status: {status}"
    else:
        assert caught == sent and status == 0, f"caught: {caught}"


# a CLI that may handle SIG, once ready: what it caught, on stdout
HANDLER = r"""#!/usr/bin/python3
import os, signal, time
sig = int(os.environ["SIG"])
if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # a C CLI's default
got = []
if os.environ["HANDLE"] == "1":
    signal.signal(sig, lambda s, _: got.append(s))
open(os.environ["READY"], "w").close()
end = time.monotonic() + 3
while not got and time.monotonic() < end:
    time.sleep(0.01)
print(*got)
"""
DEFAULT_IGNORED = {signal.SIGWINCH, signal.SIGURG}


@settings(max_examples=60, deadline=None, database=None, print_blob=True,
          suppress_health_check=[HealthCheck.too_slow])
@given(st.sampled_from([*shim.FORWARDED, signal.SIGKILL]), st.booleans(),
       st.booleans())
def forwarded(sig: int, ignored: bool, handles: bool):
    """A signal sent to the shim once the CLI runs, as if sent to the CLI:
    one its caller ignores, ignored by it still — unless it handles it;
    else its default. The shim killed outright: the CLI with it, the call
    settled as unfinished."""
    killed = sig == signal.SIGKILL  # neither ignored nor handled
    ignored, handles = ignored and not killed, handles and not killed
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cli, ready, trace = tmp / "handler", tmp / "ready", tmp / "trace"
        cli.write_text(HANDLER)
        cli.chmod(0o755)
        env = {**os.environ, "VIVI_REAL_BIN": str(cli),
               "VIVI_TRACE_FILE": str(trace), "VIVI_NAME": "cli",
               "SIG": str(sig), "HANDLE": str(int(handles)),
               "READY": str(ready)}

        def as_caller():
            if ignored:
                signal.signal(sig, signal.SIG_IGN)

        p = subprocess.Popen(SHIM, env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, preexec_fn=as_caller)
        end = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < end:
            time.sleep(0.005)
        p.send_signal(sig)
        out, _ = p.communicate(timeout=30)
        end = time.monotonic() + 2
        while (left := running(str(cli))) and time.monotonic() < end:
            time.sleep(0.01)
        for pid in left:
            os.kill(pid, signal.SIGKILL)
        settled = tracelog.settle(trace)
        [r] = tracelog.invocations(trace, strict=True)
    assert not left, "the CLI left running"
    assert (settled, "unfinished" in r, "exit" in r) == (
        killed, killed, not killed), f"settled {settled}: {show(r)}"
    if handles:
        expected = (0, f"{sig}\n".encode())
    elif ignored or sig in DEFAULT_IGNORED:
        expected = (0, b"\n")
    else:
        expected = (-sig, b"")
    assert (p.returncode, out) == expected, f"{p.returncode}, {show(out)}"


def startup_cut(status: int, err: bytes, sent: Container[int]) -> bool:
    """A SIGINT cut Python's own startup short: the shim's docstring."""
    return status == 1 and signal.SIGINT in sent \
        and b"KeyboardInterrupt" in err


def running(path: str) -> list[int]:
    """The processes whose command line names path."""
    pids = []
    for d in Path("/proc").iterdir():
        try:
            if d.name.isdigit() \
                    and path.encode() in (d / "cmdline").read_bytes():
                pids.append(int(d.name))
        except OSError:  # gone meanwhile
            pass
    return pids


def not_run():
    """A CLI that can't start: its shell's status and message — 127: not
    found; 126: not executable — and a record of that."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "plain").write_text("text\n")
        (tmp / "script").write_text("echo no shebang\n")
        (tmp / "script").chmod(0o755)
        cases = {"missing": (127, "No such file or directory"),
                 "plain": (126, "Permission denied"),
                 "script": (126, "Exec format error")}
        for name, (status, why) in cases.items():
            trace = tmp / f"{name}.trace"
            env = {**os.environ, "VIVI_REAL_BIN": str(tmp / name),
                   "VIVI_TRACE_FILE": str(trace), "VIVI_NAME": "cli"}
            p = subprocess.run(SHIM, env=env, capture_output=True,
                               stdin=subprocess.DEVNULL)
            [r] = tracelog.invocations(trace, strict=True)
            msg = f"cli: {why}\n"
            assert "stderr" in r, f"{name}: {show(r)}"
            assert (p.returncode, p.stderr, r["exit"], r["stderr"]) == (
                status, msg.encode(), status, msg), f"{name}: {show(r)}"


@settings(max_examples=200, database=None)
@given(st.lists(st.binary(max_size=8), max_size=6), st.integers(0, 24))
def keep_limit(chunks: list[bytes], keep: int):
    """A record keeps a stream's first KEEP bytes; past them, the stream is
    listed `truncated`."""
    kept, shim.KEEP = shim.KEEP, keep
    try:
        stdin = shim.Kept()
        for chunk in chunks:
            stdin.add(chunk)
        ran = shim.Ran(0, stdin, {"stdout": shim.Kept(),
                                  "stderr": shim.Kept()})
        caller: tracelog.Caller = {"argv": ["cli"], "cwd": "/", "pid": 1,
                                   "ppid": 0, "parent_cmd": ""}
        r = shim.invocation(caller, 0.0, ran)
    finally:
        shim.KEEP = kept
    whole = b"".join(chunks)
    assert r["stdin"] == whole[:keep].decode("utf-8", "replace"), show(r)
    assert r.get("truncated", []) == (["stdin"] if len(whole) > keep
                                      else []), show(r)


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
    for test in (invocation, signals, forwarded, not_run, keep_limit):
        check(test)
    sys.exit(1 if fails else 0)
