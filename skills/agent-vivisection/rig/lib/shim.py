#!/usr/bin/env python3
"""Trace shim: runs a noninteractive CLI in its caller's place — its stdin
the caller's, its output streamed through — and appends one JSONL record
per invocation to a trace.

Install as a symlink under the CLI's name, or exec from a wrapper that sets
VIVI_NAME.

Env — VIVI_* reach neither the CLI nor its children:
  VIVI_REAL_BIN         the real binary (required)
  VIVI_TRACE_FILE       the trace, created if missing (required)
  VIVI_MAX_INVOCATIONS  budget per trace and CLI name; past it, exit
                        127 and a refused record (default 0: none)
  VIVI_NAME             the CLI's argv[0], and in records (default: the
                        invoked name)
  VIVI_STDIN_FD         where a wrapper moved fd 0, put back first:
                        Python won't start with a directory as its stdin

The CLI runs as its caller would run it — fds, env, argv[0], exit status,
death by a signal, signals it ignores — but for:
- stdout and stderr: pipes, streamed through (Output) — one for both
  where the caller's reach one file (Outputs), its order kept; a write error
  past the pipe (ENOSPC: a full disk, /dev/full; ECONNRESET: a socket's
  reader gone, bytes unread) is not the CLI's — its writes succeed, and
  once the shim's fail, its next ones get SIGPIPE
- signals sent to the shim: forwarded (Child); sent to its process group,
  they reach the CLI twice — a CLI that counts them (a second Ctrl-C:
  quit at once) counts two
- the shim killed by a signal it doesn't forward (SIGKILL): the CLI
  SIGKILLed with it, its end unrecorded (tracelog.underway)
- SIGPIPE and SIGXFSZ: at their defaults, a caller's ignoring them lost
  (Python's subprocess resets them)
- children it leaves holding stdout or stderr: passed through after its
  exit, unrecorded (handoff)
- a script: the kernel hands its interpreter the real path, its $0
- a signal during the shim's own startup, before it can forward one: kills
  it before the CLI runs, untraced — a SIGINT during Python's own may end
  it with exit 1, a KeyboardInterrupt reported on stderr

Record: trace.schema.json, beside this file.
"""
import signal

# first: Python's own SIGINT handler, not the caller's — the default, so an
# early SIGINT kills the shim as it would the CLI, no KeyboardInterrupt
if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
    signal.signal(signal.SIGINT, signal.SIG_DFL)

import errno
import fcntl
import os
import resource
import select
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Iterable
from typing import Any, NamedTuple, NoReturn, cast

import proc
import tracelog

NOT_FOUND, CANNOT_RUN = 127, 126  # the shell's exit statuses
KEEP = 16 << 20  # bytes per stream a record keeps; past it, `truncated`
CHUNK = 1 << 16
# signals a caller may send the CLI, by the shim's PID: all but the
# uncatchable, job control's, those the shim's own I/O and limits raise,
# and faults — the shim's own would loop through a handler
FORWARDED = sorted(signal.valid_signals() - {
    signal.SIGKILL, signal.SIGSTOP,
    signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU, signal.SIGCONT,
    signal.SIGCHLD, signal.SIGPIPE, signal.SIGXFSZ, signal.SIGXCPU,
    signal.SIGSEGV, signal.SIGBUS, signal.SIGFPE, signal.SIGILL,
    signal.SIGTRAP, signal.SIGSYS})
# once the CLI exits, what its children write is recorded until they idle
# this long, or this long in all
QUIET_S, DRAIN_S = 0.1, 2.0
POLL_S = 0.01  # the CLI's exit, polled for lacking a pidfd
# absent elsewhere — pidfds: Linux's; F_GETPATH: macOS's — getattr keeps the
# shim importable
PIDFD_OPEN = getattr(os, "pidfd_open", None)
PIDFD_SEND = getattr(signal, "pidfd_send_signal", None)
F_GETPATH = getattr(fcntl, "F_GETPATH", None)


# --- the record's fields ---

def parent_cmd(ppid: int) -> str:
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


def clean(s: str) -> str:
    """A str from argv or the filesystem, its undecodable bytes replaced."""
    return s.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def cwd() -> str:
    try:
        return os.getcwd()
    except OSError:  # removed while in it
        return os.environ.get("PWD", "")


class Kept:
    """A stream's bytes for the record, up to KEEP."""

    def __init__(self, data: bytes = b""):
        self.data, self.cut = bytearray(), False
        self.add(data)

    def add(self, data: bytes) -> None:
        room = max(KEEP - len(self.data), 0)
        self.cut |= len(data) > room
        self.data += data[:room]

    def text(self) -> str:
        return self.data.decode("utf-8", "replace")


class Ran(NamedTuple):
    """An invocation's outcome."""

    status: int  # the CLI's exit status; negative: killed by that signal
    outputs: dict[tracelog.Output, Kept]  # what it wrote (Outputs.kept)
    refused: bool = False  # past the budget: not run


def caller_of(argv: list[str]) -> tracelog.Caller:
    """Taken first: by the CLI's exit, its caller may be gone, its cwd too."""
    ppid = os.getppid()
    return {"argv": [*map(clean, argv)], "cwd": clean(cwd()),
            "pid": os.getpid(), "ppid": ppid, "parent_cmd": parent_cmd(ppid)}


def stdin_of() -> tracelog.Stdin:
    """fd 0's kind, by fstat — never a read: the CLI's to read; a file's or
    directory's path, best-effort."""
    try:
        st = os.fstat(0)
    except OSError:
        return {"stdin_kind": "closed"}
    kind = kind_of(st.st_mode)
    if kind == "chardev":
        if os.isatty(0):
            kind = "tty"
        elif st.st_rdev == os.stat(os.devnull).st_rdev:
            kind = "null"
    stdin: tracelog.Stdin = {"stdin_kind": kind}
    if kind in ("file", "dir") and (path := fd_path(0)):
        stdin["stdin_path"] = path
    return stdin


def kind_of(mode: int) -> tracelog.StdinKind:
    for test, kind in KINDS:
        if test(mode):
            return kind
    return "other"


KINDS: list[tuple[Callable[[int], bool], tracelog.StdinKind]] = [
    (stat.S_ISFIFO, "pipe"), (stat.S_ISSOCK, "socket"), (stat.S_ISREG, "file"),
    (stat.S_ISDIR, "dir"), (stat.S_ISCHR, "chardev")]


def fd_path(fd: int) -> str | None:
    try:
        if F_GETPATH is None:
            path = os.readlink(f"/proc/self/fd/{fd}")
        else:
            path = fcntl.fcntl(fd, F_GETPATH, bytes(1024)).rstrip(b"\0")
            path = os.fsdecode(path)
    except OSError:
        return None
    return clean(path)


def invocation(started: tracelog.Started,
               ran: Ran) -> tracelog.Separate | tracelog.Merged:
    """The record: Separate or Merged, as `ran.outputs`' streams."""
    streams = ran.outputs
    record: dict[str, Any] = {
        **started, **{k: v.text() for k, v in streams.items()},
        "exit": tracelog.shell_status(ran.status)}
    if ran.refused:
        record["refused"] = True
    cut = [k for k, v in streams.items() if v.cut]
    if cut:
        record["truncated"] = cut
    return cast(tracelog.Separate | tracelog.Merged, record)


def told(msg: bytes) -> dict[tracelog.Output, Kept]:
    """The outputs of a CLI that did not run: the shim's message on
    stderr."""
    return {"stdout": Kept(), "stderr": Kept(msg)}


# --- fds ---

def is_closed(fd: int) -> bool:
    try:
        os.fstat(fd)
        return False
    except OSError:
        return True


def stdin_back(moved: str | None) -> None:
    """fd 0, which a wrapper moved to fd `moved` (VIVI_STDIN_FD), in place
    again."""
    if moved:
        os.dup2(int(moved), 0)
        os.close(int(moved))


def hold(fds: Iterable[int]) -> None:
    """Occupy closed std fds with close-on-exec placeholders: the shim's own
    fds can't land there, and the CLI still finds them closed."""
    for _ in fds:  # an open takes the lowest free fd: one of fds
        os.open(os.devnull, os.O_RDWR | os.O_CLOEXEC)


def emit(fd: int, data: bytes) -> bool:
    """Write all of data — to a non-blocking fd too, as it drains; False
    once fd takes no more (no reader)."""
    while data:
        try:
            data = data[os.write(fd, data):]
        except BlockingIOError:
            drained = select.poll()
            drained.register(fd, select.POLLOUT)
            drained.poll()
        except OSError:
            return False
    return True


def open_fds() -> Iterable[int]:
    try:
        return [int(fd) for fd in os.listdir("/proc/self/fd")]
    except OSError:  # no /proc
        return range(256)


class Poller:
    """poll(2) over fds, each with its handler."""

    def __init__(self):
        self.handlers: dict[int, Callable[[], None]] = {}

    def watch(self, fd: int, handler: Callable[[], None] = lambda: None
              ) -> None:
        self.handlers[fd] = handler

    def wait(self, timeout_s: float | None = None) -> bool:
        """Run the handlers of the fds ready within timeout_s; False if none
        was."""
        poll = select.poll()
        for fd in self.handlers:
            poll.register(fd, select.POLLIN)
        ms = None if timeout_s is None else max(timeout_s, 0) * 1000
        ready = poll.poll(ms)
        for fd, _ in ready:
            self.handlers[fd]()
        return bool(ready)


def pumping(outputs: Iterable["Output"]) -> Poller:
    """A Poller over the outputs still open."""
    poller = Poller()
    for o in outputs:
        if o.open:
            poller.watch(o.r, o.pump)
    return poller


# --- stdout, stderr ---

class Output:
    """The CLI's stdout or stderr: a pipe, streamed to the shim's own fd and
    kept for the record."""

    def __init__(self, fd: int):
        self.fd = fd  # the shim's: the stream's destination
        self.r, self.w = os.pipe()  # the CLI writes w
        self.kept = Kept()
        self.open = True

    def started(self) -> None:
        """The CLI holds w now: the shim lets go of it, for EOF."""
        os.close(self.w)

    def pump(self) -> None:
        """A chunk through. At EOF, or once the shim's fd has no reader:
        closed — the CLI's next write gets SIGPIPE, as a CLI under
        `| head -1`."""
        data = os.read(self.r, CHUNK)
        self.kept.add(data)
        if not data or not emit(self.fd, data):
            self.close()

    def close(self) -> None:
        if self.open:
            os.close(self.r)
            self.open = False


def one_file(a: int, b: int) -> bool:
    """Whether fds a and b reach one file — a pipe, tty, socket. Not whether
    they share an open file description (kcmp(2): seccomp denies it)."""
    sa, sb = os.fstat(a), os.fstat(b)
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


class Outputs:
    """The CLI's stdout and stderr, a pipe each; one for both when the
    caller's reach one file — 2>&1, one tty: their writes keep the order the
    caller would see, recorded as one stream (merged)."""

    def __init__(self, shut: Collection[int]):
        fds = [fd for fd in (1, 2) if fd not in shut]
        self.merged = fds == [1, 2] and one_file(1, 2)
        if self.merged:
            both = Output(1)
            self.by_fd = {1: both, 2: both}
        else:
            self.by_fd = {fd: Output(fd) for fd in fds}
        self.all = list(dict.fromkeys(self.by_fd.values()))

    def child_fd(self, fd: int) -> int | None:
        """The CLI's fd 1 or 2; None: closed, as the caller's."""
        o = self.by_fd.get(fd)
        return o.w if o else None

    def kept(self) -> dict[tracelog.Output, Kept]:
        """What the CLI wrote, by stream: stdout and stderr — a closed one
        empty — or merged."""
        if self.merged:
            return {"merged": self.by_fd[1].kept}
        return {"stdout": self.of(1), "stderr": self.of(2)}

    def of(self, fd: int) -> Kept:
        o = self.by_fd.get(fd)
        return o.kept if o else Kept()


def handoff(outputs: Iterable[Output]) -> None:
    """Outputs open past the CLI's exit — children it left hold them: a
    forked forwarder passes them through to EOF, so the shim exits as the
    CLI did; unrecorded."""
    live = [o for o in outputs if o.open]
    if not live or os.fork():
        for o in live:
            o.close()
        return
    # the forwarder holds nothing else: another fd held open would keep its
    # pipe from EOF, a reader's or a writer's
    keep = {o.r for o in live} | {o.fd for o in live}
    for fd in open_fds():
        if fd not in keep:
            try:
                os.close(fd)
            except OSError:
                pass
    # signals to the shim's group, ignored: the children whose output it
    # passes may outlive them
    for sig in FORWARDED:
        signal.signal(sig, signal.SIG_IGN)
    while (poller := pumping(live)).handlers:
        poller.wait()
    os._exit(0)


# --- the CLI ---

class NotRun(Exception):
    """The CLI could not start: its shell's status for that, and why."""

    def __init__(self, e: OSError):
        self.status = NOT_FOUND if e.errno == errno.ENOENT else CANNOT_RUN
        self.why = e.strerror or str(e)
        super().__init__(self.why)


def environ() -> dict[bytes, bytes]:
    """The env the shim started with, less VIVI_*: the CLI's. Not
    os.environ — Python adds to it (LC_CTYPE, coercing a C locale)."""
    try:
        with open("/proc/self/environ", "rb") as f:
            entries = f.read().split(b"\0")
    except OSError:  # no /proc
        entries = [k + b"=" + v for k, v in os.environb.items()]
    env = {}
    for entry in entries:
        k, _, v = entry.partition(b"=")
        if k and not k.startswith(b"VIVI_"):
            env[k] = v
    return env


def handed(ignored: Collection[int]) -> Callable[[], None]:
    """The CLI's setup, in its process before exec: the signals its caller
    ignores, ignored again — the shim catches them, to forward; and its
    death with the shim's, by SIGKILL too."""
    dies = proc.dies_with_parent()

    def setup() -> None:
        for sig in ignored:
            signal.signal(sig, signal.SIG_IGN)
        dies()
    return setup


class Child:
    """The CLI's process. Signals sent to the shim, forwarded to it: caught
    from before its start — held meanwhile, none lost. One its caller
    ignores reaches it ignored, as without the shim — unless it handles
    it."""

    def __init__(self, real: str, argv: list[str], stdout: int | None,
                 stderr: int | None):
        self.held: list[int] | None = []  # None once the CLI runs
        ignored = {sig for sig in (*FORWARDED, signal.SIGCHLD)
                   if signal.getsignal(sig) is signal.SIG_IGN}
        # SIGCHLD ignored, the kernel would reap the CLI, its status lost:
        # the shim's at its default — the CLI's, ignored still
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        for sig in FORWARDED:
            signal.signal(sig, self.forward)
        try:
            # close_fds off: the caller's fds reach the CLI, e.g. a `<(...)`;
            # the shim's own are close-on-exec
            self.p = subprocess.Popen(argv, executable=real,
                                      stdout=stdout, stderr=stderr,
                                      env=environ(), close_fds=False,
                                      preexec_fn=handed(ignored))
        except OSError as e:
            # not run: a signal held ends the shim, as before the CLI's
            # start — or, one its caller ignores, does nothing
            for sig in FORWARDED:
                signal.signal(sig, signal.SIG_IGN if sig in ignored
                              else signal.SIG_DFL)
            for sig in self.held:
                os.kill(os.getpid(), sig)
            raise NotRun(e) from e
        self.pidfd: int | None = None
        try:
            self.pidfd = PIDFD_OPEN(self.p.pid) if PIDFD_OPEN else None
        except OSError:
            pass
        held, self.held = self.held, None
        for sig in held:
            self.send(sig)

    def forward(self, sig: int, _frame: object) -> None:
        if self.held is not None:
            self.held.append(sig)
        else:
            self.send(sig)

    def send(self, sig: int) -> None:
        try:
            if self.pidfd is not None and PIDFD_SEND:  # safe from PID reuse
                PIDFD_SEND(self.pidfd, sig)
            elif self.p.returncode is None:
                os.kill(self.p.pid, sig)
        except ProcessLookupError:
            pass

    def exited(self) -> bool:
        return self.p.poll() is not None

    @property
    def status(self) -> int:
        """Its exit status; negative: killed by that signal."""
        assert self.p.returncode is not None
        return self.p.returncode


def run(real: str, argv: list[str], shut: Collection[int]) -> Ran:
    """Run the CLI, its output streamed through until it exits. `shut`: std
    fds closed — the CLI's too, nothing recorded."""
    outputs = Outputs(shut)
    try:
        child = Child(real, argv, outputs.child_fd(1), outputs.child_fd(2))
    finally:
        for o in outputs.all:
            o.started()
    while not child.exited():
        poller = pumping(outputs.all)
        if child.pidfd is not None:
            poller.watch(child.pidfd)
        poller.wait(None if child.pidfd is not None else POLL_S)

    end = time.monotonic() + DRAIN_S
    while time.monotonic() < end:
        poller = pumping(outputs.all)
        if not (poller.handlers and poller.wait(QUIET_S)):
            break
    handoff(outputs.all)
    return Ran(child.status, outputs.kept())


def attempt(real: str, argv: list[str], shut: Collection[int]) -> Ran:
    """run(); a CLI that could not start: as its shell would say."""
    try:
        return run(real, argv, shut)
    except NotRun as e:
        msg = f"{argv[0]}: {e.why}\n".encode()
        emit(2, msg)
        return Ran(e.status, told(msg))


def refusal(name: str, cap: int) -> Ran:
    """Past the budget: not run, the caller told."""
    msg = f"{name}: {tracelog.exhausted(cap)}\n".encode()
    emit(2, msg)
    return Ran(NOT_FOUND, told(msg), refused=True)


def die_by(sig: int) -> NoReturn:
    """The CLI's death by a signal, as its caller would see it — bash's
    report, a pipeline's status — without a core dump of the shim's."""
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ValueError, OSError):
        pass
    try:
        signal.signal(sig, signal.SIG_DFL)
    except OSError:  # uncatchable, SIGKILL: default already
        pass
    os.kill(os.getpid(), sig)
    sys.exit(128 + sig)  # a signal not fatal by default


def main() -> int:
    env = os.environ
    stdin_back(env.get("VIVI_STDIN_FD"))
    stdin = stdin_of()  # before hold(): a closed fd 0 held is /dev/null
    shut = [fd for fd in (0, 1, 2) if is_closed(fd)]
    hold(shut)
    name = env.get("VIVI_NAME") or os.path.basename(sys.argv[0])
    real, trace = env["VIVI_REAL_BIN"], env["VIVI_TRACE_FILE"]
    cap = int(env.get("VIVI_MAX_INVOCATIONS") or 0)
    argv = [name, *sys.argv[1:]]
    caller = caller_of(argv)
    note = None
    if tracelog.reserve(trace, name, cap):
        started: tracelog.Started = {"ts": time.time(), **caller, **stdin}
        note = tracelog.underway(trace, started)
        ran = attempt(real, argv, shut)
    else:
        started = {"ts": time.time(), **caller, **stdin}
        ran = refusal(name, cap)
    tracelog.append(trace, invocation(started, ran))
    if note:
        note.unlink()
    if ran.status < 0:
        die_by(-ran.status)
    return ran.status


if __name__ == "__main__":
    sys.exit(main())
