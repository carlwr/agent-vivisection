#!/usr/bin/env python3
"""Property tests of the shim (Hypothesis), in the rig's base image:
test_shim.py copies this in, with the rig's lib, Hypothesis and the shim
— both modes, sanitized — and runs it; $SHIM: the env mode's command;
$INSTALLED: the rig mode's binary, where it finds its config and the real
binary.

A CLI run through the shim, as its caller sees it: the stdin it read and
the rest left for the next reader — a pipe, socket, file, /dev/null, closed
— fed at any pace; its output, argv, exit status or death by a signal;
signals sent to the shim, at any point; a CLI that can't start. And the
run's record: its stdin's kind, its output cut at the keep limit, its
end.

Differential: a scenario run direct and through the shim — installed, or
by env — all the caller and the CLI can observe compared: any difference
one shim.c's header lists (DEVIATIONS), or the property fails.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

sys.path[:0] = ["/opt/props/site", "/opt/rig/lib"]  # test_shim.py's copies
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import rawtrace
import tracelog

SHIM = json.loads(os.environ["SHIM"])
INSTALLED = json.loads(os.environ["INSTALLED"])  # shim, turn, real
# the CLI: runs the plan in $PLAN — reads (each up to N bytes, or EOF),
# writes, sleeps, then an exit or a signal; logs what it read, and what it
# finds as it starts: argv, std fds, open fds, signal masks — pending
# signals too — env, cwd
CLI = r"""#!/usr/bin/python3
import json, os, signal, stat, sys, time
def kind(fd):
    try:
        return stat.filemode(os.fstat(fd).st_mode)[0]  # p: a pipe
    except OSError:
        return "closed"
with open("/proc/self/status") as f:
    masks = dict(x.split(":") for x in f
                 if x.startswith(("SigIgn", "SigBlk", "SigPnd", "ShdPnd")))
pythons = 1 << signal.SIGPIPE - 1 | 1 << signal.SIGXFSZ - 1  # Python's own
seen = {"argv": [os.fsencode(a).hex() for a in sys.argv],
        "kinds": [kind(fd) for fd in (0, 1, 2)],
        "ttys": [os.isatty(fd) for fd in (0, 1, 2)],
        "fds": sorted(map(int, os.listdir("/proc/self/fd"))),
        "sigign": int(masks["SigIgn"], 16) & ~pythons,
        "sigblk": int(masks["SigBlk"], 16),
        "sigpnd": int(masks["SigPnd"], 16), "shdpnd": int(masks["ShdPnd"], 16),
        "env": sorted([k.hex(), v.hex()] for k, v in os.environb.items()),
        "cwd": os.getcwd()}
for sig in (signal.SIGINT, signal.SIGPIPE, signal.SIGXFSZ):
    signal.signal(sig, signal.SIG_DFL)  # Python's own: a C CLI's defaults
plan = json.loads(os.environ["PLAN"])
with open(os.environ["SEEN_LOG"], "w") as f:
    json.dump(seen, f)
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
if end == "signal":  # delivered before kill() returns — unless ignored
    signal.pthread_sigmask(signal.SIG_UNBLOCK, [arg])  # a caller's block
    os.kill(os.getpid(), arg)
sys.exit(arg)
"""
STDIN = ["pipe", "socket", "file", "devnull", "closed", "wronly"]
# a record's stream fields, of any shape
STREAMS = ("stdout", "stderr", "merged")
# the record's stdin_kind, by STDIN's kind
STDIN_KIND = {"pipe": "pipe", "socket": "socket", "file": "file",
              "devnull": "null", "closed": "closed", "wronly": "pipe"}
# fatal by default — the shim, too, dies by them
FATAL = [signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGILL,
         signal.SIGABRT, signal.SIGBUS, signal.SIGFPE, signal.SIGKILL,
         signal.SIGUSR1, signal.SIGSEGV, signal.SIGUSR2, signal.SIGPIPE,
         signal.SIGALRM, signal.SIGTERM, signal.SIGSYS]
# signals the shim forwards to the CLI: all but the uncatchable, job
# control's, those its own I/O and limits raise, and faults
FORWARDED = sorted(signal.valid_signals() - {
    signal.SIGKILL, signal.SIGSTOP,
    signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU, signal.SIGCONT,
    signal.SIGCHLD, signal.SIGPIPE, signal.SIGXFSZ, signal.SIGXCPU,
    signal.SIGSEGV, signal.SIGBUS, signal.SIGFPE, signal.SIGILL,
    signal.SIGTRAP, signal.SIGSYS})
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
               "VIVI_TRACE_DIR": str(trace), "VIVI_NAME": "cli",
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
        records = tracelog.assemble(trace, strict=True)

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
    assert (seen["kinds"][0] != "closed") == (plan.stdin != "closed"), \
        f"fd 0: {seen}"
    assert p.returncode == (arg if end == "exit" else -arg), \
        f"status: {p.returncode}"
    assert len(records) == 1, f"records: {show(records)}"
    [r] = records
    streams = ({"merged": out} if plan.merged
               else {"stdout": out, "stderr": err})
    text = {k: v.decode("utf-8", "replace") for k, v in streams.items()}
    assert {k: v for k, v in r.items() if k in STREAMS} == text, \
        f"record: {show(r)}"
    assert r["stdin_kind"] == STDIN_KIND[plan.stdin] and r.get(
        "stdin_path") == (str(tmp / "stdin") if plan.stdin == "file"
                          else None), f"record: {show(r)}"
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
               "VIVI_TRACE_DIR": str(trace), "VIVI_NAME": "cli",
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
        records = tracelog.assemble(trace, strict=True)
        caught = ({int(x) for x in got.read_text().split()} if got.exists()
                  else None)
    sent = {sig for _, sig in sends}
    assert not left, "the CLI left running"
    if not records or "unfinished" in records[0]:  # ended before the CLI ran
        assert caught is None and -p.returncode in sent, \
            f"status: {p.returncode}, {show(err)}"
        return
    [r] = records
    assert b"shim" not in err, f"stderr: {show(err)}"
    assert "exit" in r, f"record: {show(r)}"
    status = r["exit"] if r["exit"] < 128 else 128 - r["exit"]
    assert p.returncode == status, f"status: {p.returncode}, {show(r)}"
    if caught is None:  # ended by one before it could catch it — a SIGINT
        # in Python's start, by its own handler: KeyboardInterrupt
        assert -status in sent or status == 1 and signal.SIGINT in sent \
            and b"KeyboardInterrupt" in err, f"status: {status}, {show(err)}"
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
@given(st.sampled_from([*FORWARDED, signal.SIGKILL]), st.booleans(),
       st.booleans())
def forwarded(sig: int, ignored: bool, handles: bool):
    """A signal sent to the shim once the CLI runs, as if sent to the CLI:
    one its caller ignores, ignored by it still — unless it handles it;
    else its default. The shim killed outright: the CLI with it, the call
    unfinished."""
    killed = sig == signal.SIGKILL  # neither ignored nor handled
    ignored, handles = ignored and not killed, handles and not killed
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cli, ready, trace = tmp / "handler", tmp / "ready", tmp / "trace"
        cli.write_text(HANDLER)
        cli.chmod(0o755)
        env = {**os.environ, "VIVI_REAL_BIN": str(cli),
               "VIVI_TRACE_DIR": str(trace), "VIVI_NAME": "cli",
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
        [r] = tracelog.assemble(trace, strict=True)
    assert not left, "the CLI left running"
    assert ("unfinished" in r, "exit" in r) == (killed, not killed), \
        f"record: {show(r)}"
    if handles:
        expected = (0, f"{sig}\n".encode())
    elif ignored or sig in DEFAULT_IGNORED:
        expected = (0, b"\n")
    else:
        expected = (-sig, b"")
    assert (p.returncode, out) == expected, f"{p.returncode}, {show(out)}"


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
    found, the shim installed but its config naming no real binary too;
    126: not executable — and a record of that."""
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
                   "VIVI_TRACE_DIR": str(trace), "VIVI_NAME": "cli"}
            p = subprocess.run(SHIM, env=env, capture_output=True,
                               stdin=subprocess.DEVNULL)
            [r] = tracelog.assemble(trace, strict=True)
            msg = f"cli: {why}\n"
            assert "stderr" in r, f"{name}: {show(r)}"
            assert (p.returncode, p.stderr, r["exit"], r["stderr"]) == (
                status, msg.encode(), status, msg), f"{name}: {show(r)}"
        trace = tmp / "unlisted.trace"
        Path(INSTALLED["turn"]).write_text(f"trace_dir {trace}\n")
        p = subprocess.run([CLI_DIR / "bin-shim/cli"], capture_output=True,
                           stdin=subprocess.DEVNULL)
        [r] = tracelog.assemble(trace, strict=True)
        msg = "cli: No such file or directory\n"
        assert "stderr" in r, f"unlisted: {show(r)}"
        assert (p.returncode, p.stderr, r["exit"], r["stderr"]) == (
            127, msg.encode(), 127, msg), f"unlisted: {show(r)}"


def keep_cut():
    """A stream past the keep limit: its reader gets all of it, the record
    its first KEEP bytes — the stream listed `truncated`."""
    n = rawtrace.KEEP + 1
    with tempfile.TemporaryDirectory() as d:
        trace = Path(d) / "trace"
        env = {**os.environ, "VIVI_REAL_BIN": "/usr/bin/head",
               "VIVI_TRACE_DIR": str(trace), "VIVI_NAME": "head"}
        p = subprocess.run([*SHIM, "-c", str(n), "/dev/zero"], env=env,
                           capture_output=True, stdin=subprocess.DEVNULL)
        [r] = tracelog.assemble(trace, strict=True)
    assert len(p.stdout) == n, f"stdout: {len(p.stdout)}"
    assert "stdout" in r and len(r["stdout"]) == rawtrace.KEEP \
        and r.get("truncated") == ["stdout"], show(r)


# --- differential: direct vs through the shim ---

OUT_KINDS = ["pipe", "socket", "file", "devnull", "full", "closed", "tty"]
# signal dispositions a caller may hand the CLI: ignored, blocked
IGNORABLE = [signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGUSR1,
             signal.SIGALRM, signal.SIGTERM, signal.SIGPIPE, signal.SIGXFSZ,
             signal.SIGCHLD, signal.SIGTSTP, signal.SIGWINCH]
BLOCKABLE = [signal.SIGHUP, signal.SIGINT, signal.SIGUSR2, signal.SIGTERM,
             signal.SIGPIPE, signal.SIGCHLD]
EXTRA_FD = 100  # the caller's, past the std fds — e.g. a `<(...)`
CHUNK = 1 << 16


@dataclass
class Scenario:
    plan: Plan  # its stdin, and the scripted CLI's
    cli: str  # "script": CLI; "grep": a C CLI printing its signal masks;
    #           "yes": one writing without end
    stdout: str  # OUT_KINDS'
    stderr: str  # OUT_KINDS', or "stdout": 2>&1
    ignored: frozenset[int]
    blocked: frozenset[int]
    pending: frozenset[int]  # of the blocked: sent before the CLI's start
    keep: int | None  # stdout's reader closes past this many bytes
    recorded: bool  # False: a trace dir the shim can't make
    installed: bool  # the shim's rig mode: its PATH entry


@st.composite
def scenarios(draw) -> Scenario:
    plan = replace(draw(plans()), stdin=draw(st.sampled_from([*STDIN,
                                                              "tty"])))
    cli = draw(st.sampled_from(["script", "grep", "yes"]))
    if cli == "yes":  # ended by its reader only
        stdout = draw(st.sampled_from(["pipe", "socket"]))
        keep = draw(st.integers(0, 200_000))
    else:
        stdout, keep = draw(st.sampled_from(OUT_KINDS)), None
    stderr = draw(st.sampled_from([*OUT_KINDS, "stdout"]))
    if stderr == "stdout" and stdout == "closed":
        stderr = "closed"
    ignored = draw(st.frozensets(st.sampled_from(IGNORABLE)))
    blocked = draw(st.frozensets(st.sampled_from(BLOCKABLE)))
    pending = draw(st.frozensets(st.sampled_from(sorted(blocked)))
                   if blocked else st.just(frozenset()))
    return Scenario(plan, cli, stdout, stderr, ignored, blocked, pending,
                    keep, draw(st.booleans()), draw(st.booleans()))


class Tty(Offer):
    """A terminal, nothing typed: a read returns at once, empty."""

    def __init__(self):
        self.master, self.fd = os.openpty()
        attrs = termios.tcgetattr(self.fd)
        attrs[3] &= ~(termios.ICANON | termios.ECHO)
        attrs[6][termios.VMIN] = attrs[6][termios.VTIME] = 0
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)

    def close(self):
        os.close(self.fd)
        os.close(self.master)


class Sink:
    """Where a caller points the CLI's stdout or stderr: the fd it hands
    over; after the run, what reached it — None: nothing to see."""

    fd: int = subprocess.DEVNULL

    def start(self):
        pass

    def got(self) -> bytes | None:
        return None

    def close(self):
        pass


class DevFull(Sink):
    def __init__(self):
        self.fd = os.open("/dev/full", os.O_WRONLY)

    def close(self):
        os.close(self.fd)


class OutFile(Sink):
    def __init__(self, path: Path):
        self.path = path
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)

    def got(self):
        return self.path.read_bytes()

    def close(self):
        os.close(self.fd)


class Drained(Sink):
    """A pipe's, socket's or terminal's far end, read on a thread to EOF
    — or to `keep` bytes, then closed: a reader that quits early."""

    def __init__(self, ours: int, theirs: int, keep: int | None):
        self.ours, self.fd, self.keep = ours, theirs, keep
        self.data = bytearray()
        self.reader = threading.Thread(target=self.drain)

    def start(self):
        os.close(self.fd)  # the CLI's: EOF once it lets go
        self.reader.start()

    def drain(self):
        while self.keep is None or len(self.data) < self.keep:
            want = CHUNK if self.keep is None \
                else min(CHUNK, self.keep - len(self.data))
            try:
                chunk = os.read(self.ours, want)
            except OSError:  # a terminal's, its last writer gone: EIO
                break
            if not chunk:
                break
            self.data += chunk
        os.close(self.ours)

    def got(self):
        self.reader.join(timeout=60)
        return bytes(self.data)


def sink(kind: str, path: Path, keep: int | None) -> Sink:
    if kind == "pipe":
        return Drained(*os.pipe(), keep)
    if kind == "socket":
        ours, theirs = socket.socketpair()
        return Drained(ours.detach(), theirs.detach(), keep)
    if kind == "tty":
        return Drained(*os.openpty(), keep)
    if kind == "file":
        return OutFile(path)
    if kind == "full":
        return DevFull()
    return Sink()  # /dev/null; closed: by the caller's setup


def caller(sc: Scenario) -> Callable[[], None]:
    """The caller's setup of the process it starts: the std fds it closed,
    the signals it ignores and blocks, those pending."""
    kinds = (sc.plan.stdin, sc.stdout, sc.stderr)
    shut = [fd for fd, kind in enumerate(kinds) if kind == "closed"]

    def setup():
        for fd in shut:
            os.close(fd)
        for sig in sc.ignored:
            signal.signal(sig, signal.SIG_IGN)
        signal.pthread_sigmask(signal.SIG_BLOCK, sc.blocked)
        for sig in sc.pending:
            os.kill(os.getpid(), sig)
    return setup


REAL = Path(INSTALLED["real"])  # the real binary, wherever the shim runs it
# the CLI's dir: bin/cli, the script run direct; bin-shim/cli, the shim
# installed
CLI_DIR = REAL.parents[1]


def command(sc: Scenario) -> tuple[str, list[bytes]]:
    """The CLI: its path as the caller finds it direct, its args; the real
    binary put in place."""
    REAL.unlink(missing_ok=True)
    if sc.cli == "script":
        REAL.write_text(CLI)
        REAL.chmod(0o755)
        return str(CLI_DIR / "bin/cli"), sc.plan.args
    binary = f"/usr/bin/{sc.cli}"
    REAL.symlink_to(binary)
    args = ["-E", "^(Sig(Blk|Ign|Cgt|Pnd)|ShdPnd):", "/proc/self/status"] \
        if sc.cli == "grep" else []
    return binary, [a.encode() for a in args]


def install():
    """The script, run direct; the shim installed — a copy: its name, the
    file's; the real binary's dir."""
    REAL.parent.mkdir(parents=True, exist_ok=True)
    for path, data in ((CLI_DIR / "bin/cli", CLI.encode()),
                       (CLI_DIR / "bin-shim/cli",
                        Path(INSTALLED["shim"]).read_bytes())):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o755)


def observe(sc: Scenario, tmp: Path, shimmed: bool) -> dict[str, Any]:
    """A run's observables, by name: the caller's — exit status, what
    reached it per stream, the stdin left — and the CLI's own view."""
    installed, args = command(sc)
    seen_log, read_log = tmp / "seen", tmp / "read"
    env = {**os.environ, "SEEN_LOG": str(seen_log), "READ_LOG": str(read_log),
           "PLAN": json.dumps({"ops": sc.plan.ops, "end": sc.plan.end}),
           "RIG_CUT": "cut-me", "RIG_CUT_KEPT": "keep-me",
           # the script's tracebacks uncoloured: else coloured on a tty
           # direct, not through the shim's pipe — its tty deviation again
           "PYTHON_COLORS": "0"}
    trace = tmp / ("trace" if sc.recorded else "ro/trace")
    argv, exe = [b"cli", *args], installed
    if sc.installed:  # the caller's own, direct too: passed through
        env["VIVI_TRACE_DIR"] = str(tmp / "elsewhere")
    if shimmed and sc.installed:
        Path(INSTALLED["turn"]).write_text(f"real cli {REAL}\n"
                                           f"trace_dir {trace}\n"
                                           "unset RIG_CUT\n")
        exe = str(CLI_DIR / "bin-shim/cli")
    elif shimmed:
        argv, exe = [*SHIM, *args], None
        env |= {"VIVI_REAL_BIN": str(REAL), "VIVI_TRACE_DIR": str(trace),
                "VIVI_NAME": "cli"}
    stdin = Tty() if sc.plan.stdin == "tty" else offer(sc.plan, tmp)
    out = sink(sc.stdout, tmp / "out", sc.keep)
    shared = sc.stderr == "stdout" or sc.stdout == sc.stderr == "tty"
    err = out if shared else sink(sc.stderr, tmp / "err", None)
    try:
        p = subprocess.Popen(argv, executable=exe, stdin=stdin.fd,
                             stdout=out.fd,
                             stderr=subprocess.STDOUT if shared else err.fd,
                             env=env, pass_fds=(EXTRA_FD,),
                             preexec_fn=caller(sc))
        for x in dict.fromkeys((out, err)):
            x.start()
        stdin.start()
        try:
            status = p.wait(timeout=60)
        except subprocess.TimeoutExpired:
            p.kill()
            raise
        seen = {"status": status, "stdin.rest": stdin.rest(),
                "out.1": out.got()}
        if not shared:
            seen["out.2"] = err.got()
    finally:
        stdin.close()
        for x in dict.fromkeys((out, err)):
            x.close()
    masks = {}
    if sc.cli == "grep" and seen["out.1"] is not None:
        masks = {f"cli.{k[:-1].lower()}": int(v, 16) for k, v in (
            x.split() for x in seen.pop("out.1").decode().splitlines() if x)}
    if seen_log.exists():
        view = json.loads(seen_log.read_text())
        masks = {f"cli.{k}": view.pop(k)
                 for k in ("sigign", "sigblk", "sigpnd", "shdpnd")}
        seen |= {f"cli.{k}": v for k, v in view.items()
                 if k not in ("kinds", "ttys", "env")}
        seen |= {f"cli.env.{bytes.fromhex(k).decode(errors='replace')}":
                 bytes.fromhex(v) for k, v in view["env"]}
        for fd in (0, 1, 2):
            seen[f"cli.kind.{fd}"] = view["kinds"][fd]
            seen[f"cli.tty.{fd}"] = view["ttys"][fd]
        seen["cli.read"] = read_log.read_bytes()
        seen_log.unlink()
        read_log.unlink()
    for k, mask in masks.items():  # a signal each: cli.sigign.SIGPIPE
        seen |= {f"{k}.{signame(n)}": True for n in range(1, 65)
                 if mask >> (n - 1) & 1}
    return seen


def signame(n: int) -> str:
    try:
        return signal.Signals(n).name
    except ValueError:  # a real-time signal's
        return f"SIG{n}"


@dataclass(frozen=True)
class Deviation:
    """A difference shim.c's header lists — `item`: its words before the
    first colon: in the observables named by these prefixes, where
    `allows(scenario, direct, shimmed)`."""

    item: str
    observables: tuple[str, ...]
    allows: Callable[[Scenario, Any, Any], bool]


def write_error(sc: Scenario, direct: Any, shimmed: Any) -> bool:
    """A write error past the shim's pipe: /dev/full's; a socket's, its
    reader gone, bytes unread (ECONNRESET)."""
    return "full" in (sc.stdout, sc.stderr) \
        or sc.stdout == "socket" and sc.keep is not None


DEVIATIONS = [
    Deviation("stdout and stderr", ("cli.kind.1", "cli.kind.2"),
              lambda sc, d, s: s == "p"),
    Deviation("stdout and stderr", ("cli.tty.1", "cli.tty.2"),
              lambda sc, d, s: s is False),
    Deviation("stdout and stderr",
              ("status", "out.", "stdin.rest", "cli.read"), write_error),
    Deviation("a script", ("cli.argv",), lambda sc, d, s: d[1:] == s[1:]),
    Deviation("the env, in rig mode", ("cli.env.RIG_CUT",),
              lambda sc, d, s: sc.installed and d == b"cut-me" and s is None),
    Deviation("a script", ("out.",), lambda sc, d, s: sc.cli == "script"
              and s.replace(b"/real/cli", b"/bin/cli") == d),
]
TRIGGERED: set[int] = set()  # DEVIATIONS' indices, once seen


@settings(max_examples=200, deadline=None, database=None, print_blob=True,
          suppress_health_check=[HealthCheck.too_slow])
@given(scenarios())
def differential(sc: Scenario):
    """A CLI run through the shim as its caller would run it direct: no
    difference the caller or the CLI can see but DEVIATIONS'."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "ro").mkdir(0o555)
        direct = observe(sc, tmp, shimmed=False)
        shimmed = observe(sc, tmp, shimmed=True)
    unexplained = []
    for k in sorted(direct.keys() | shimmed.keys()):
        a, b = direct.get(k), shimmed.get(k)
        if a == b:
            continue
        why = [i for i, e in enumerate(DEVIATIONS)
               if k.startswith(e.observables) and e.allows(sc, a, b)]
        TRIGGERED.update(why)
        if not why:
            unexplained.append(f"{k}: {show(a)} direct, {show(b)} shimmed")
    assert not unexplained, "\n".join(unexplained)


def documented() -> list[str]:
    """The deviations shim.c's header lists after "but for:", each by its
    words before the first colon."""
    header = Path("/opt/props/shim.c").read_text()
    items = header.split("but for:\n", 1)[1].split("\n\n", 1)[0]
    return [x.split(":", 1)[0].strip()
            for x in ("\n" + items).split("\n- ")[1:]]


def deviations_documented():
    """Each allowed deviation is one shim.c's header lists."""
    stray = {e.item for e in DEVIATIONS} - set(documented())
    assert not stray, f"not in the docs: {stray}"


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
    extra = os.open(os.devnull, os.O_RDONLY)
    os.dup2(extra, EXTRA_FD, inheritable=False)
    os.close(extra)
    install()
    for test in (invocation, signals, forwarded, not_run, keep_cut,
                 deviations_documented, differential):
        check(test)
    for i, e in enumerate(DEVIATIONS):
        if i not in TRIGGERED:
            print(f"info shim: deviation never seen: {e.item}: "
                  f"{', '.join(e.observables)}")
    sys.exit(1 if fails else 0)
