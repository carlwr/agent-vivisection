#!/usr/bin/env python3
"""Trace shim: runs a noninteractive CLI in its caller's place, streams its
I/O through, and appends one JSONL record per invocation to a trace.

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
  past the pipe (ENOSPC: a full disk, /dev/full) is not the CLI's — its
  writes succeed, and once the shim's fail, its next ones get SIGPIPE
- stdin, a pipe or socket: a pipe, fed as the CLI reads (PipeStdin); read
  by another process at the same time, both may get the same bytes, and
  miss others
- signals sent to the shim: forwarded (Child); sent to its process group,
  they reach the CLI twice — a CLI that counts them (a second Ctrl-C:
  quit at once) counts two
- the shim killed by a signal it doesn't forward (SIGKILL): the CLI
  SIGKILLed with it, its end unrecorded (tracelog.underway)
- SIGPIPE and SIGXFSZ: at their defaults, a caller's ignoring them lost
  (Python's subprocess resets them)
- children it leaves holding stdout or stderr: passed through after its
  exit, unrecorded (handoff); reading its stdin: they get EOF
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

import ctypes
import errno
import fcntl
import os
import resource
import select
import socket
import stat
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Collection, Iterable
from typing import Any, NamedTuple, NoReturn, Protocol, cast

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
PR_SET_PDEATHSIG = 1  # prctl(2)
# once the CLI exits, what its children write is recorded until they idle
# this long, or this long in all
QUIET_S, DRAIN_S = 0.1, 2.0
# Linux-only, absent elsewhere: getattr keeps the shim importable there
F_GETPIPE_SZ = getattr(fcntl, "F_GETPIPE_SZ", None)
PIDFD_OPEN = getattr(os, "pidfd_open", None)
PIDFD_SEND = getattr(signal, "pidfd_send_signal", None)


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
    stdin: Kept  # what it read
    outputs: dict[tracelog.Output, Kept]  # what it wrote (Outputs.kept)
    refused: bool = False  # past the budget: not run


def caller_of(argv: list[str]) -> tracelog.Caller:
    """Taken first: by the CLI's exit, its caller may be gone, its cwd too."""
    ppid = os.getppid()
    return {"argv": [*map(clean, argv)], "cwd": clean(cwd()),
            "pid": os.getpid(), "ppid": ppid, "parent_cmd": parent_cmd(ppid)}


def invocation(caller: tracelog.Caller, ts: float,
               ran: Ran) -> tracelog.Separate | tracelog.Merged:
    """The record: Separate or Merged, as `ran.outputs`' streams."""
    streams: dict[tracelog.Stream, Kept] = {"stdin": ran.stdin, **ran.outputs}
    record: dict[str, Any] = {
        "ts": ts, **caller, **{k: v.text() for k, v in streams.items()},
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


def read_exactly(read: Callable[[int], bytes], n: int) -> bytes:
    """n bytes from `read(n)`, fewer at EOF."""
    got = bytearray()
    while len(got) < n:
        data = read(n - len(got))
        if not data:
            break
        got += data
    return bytes(got)


def fionread(fd: int) -> int:
    """Bytes waiting in a pipe."""
    buf = bytearray(4)
    fcntl.ioctl(fd, termios.FIONREAD, buf)
    return int.from_bytes(buf, sys.byteorder)


def pipe_size(fd: int) -> int:
    try:
        return fcntl.fcntl(fd, F_GETPIPE_SZ) if F_GETPIPE_SZ else 4096
    except OSError:
        return 4096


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


# --- stdin: as the CLI gets it, and what it read of it ---

class Stdin(Protocol):
    """fd 0's handling, by its kind (stdin_of)."""

    @property
    def child_fd(self) -> int | None:
        """The CLI's fd 0; None: the shim's own."""
        ...

    def sync(self) -> None:
        """Take from fd 0 what the CLI has read so far."""
        ...

    def pending(self) -> bool:
        """Whether the CLI's pipe holds bytes it has yet to read: its reads,
        unseen by poll, are polled for."""
        ...

    def wants_data(self) -> bool:
        """Whether to feed() once fd 0 is readable."""
        ...

    def feed(self) -> None: ...

    def close(self) -> Kept:
        """Once the CLI has exited: what it read."""
        ...


class Inherited:
    """fd 0 as is — a TTY, /dev/null, closed: nothing to record."""

    child_fd = None

    def sync(self) -> None:
        pass

    def pending(self) -> bool:
        return False

    def wants_data(self) -> bool:
        return False

    def feed(self) -> None:
        pass

    def close(self) -> Kept:
        return Kept()


class FileStdin(Inherited):
    """A file, inherited — its offset shared with the CLI: what the CLI read
    lies between the offset at its start and at its exit."""

    def __init__(self, start: int):
        self.start = start

    def close(self) -> Kept:
        kept = Kept()
        try:
            n = os.lseek(0, 0, os.SEEK_CUR) - self.start
            if n > 0:
                kept.add(os.pread(0, min(n, KEEP + 1), self.start))
        except OSError:
            pass
        return kept


class PipeStdin:
    """A pipe or socket: the CLI gets a pipe of its own, fed a chunk of what
    fd 0 holds at a time — peeked, so it stays in fd 0 until the CLI has
    read it, then taken. The rest stays for the next reader, e.g. a
    `while read` loop around the CLI."""

    def __init__(self, source: "Source"):
        self.source = source
        self.child_fd, self.w = os.pipe()
        self.room = pipe_size(self.w)
        self.fed = 0  # bytes in the CLI's pipe, unread
        self.eof = False
        self.kept = Kept()

    def sync(self) -> None:
        if self.fed:
            left = fionread(self.child_fd)
            self.kept.add(self.source.take(self.fed - left))
            self.fed = left

    def pending(self) -> bool:
        return self.fed > 0

    def wants_data(self) -> bool:
        """fd 0's next chunk: once the CLI has read all of the last."""
        return not self.eof and self.fed == 0

    def feed(self) -> None:
        """fd 0 is readable: its next chunk into the CLI's pipe."""
        try:
            self.fed = self.source.peek(self.w, self.room)
        except BlockingIOError:
            return
        except OSError:  # unreadable after all: as at EOF
            self.fed = 0
        if self.fed == 0:
            self.eof = True
            os.close(self.w)  # the CLI's EOF

    def close(self) -> Kept:
        self.sync()
        if not self.eof:
            os.close(self.w)
        # what the CLI left unread, dropped: a child it left reading its
        # stdin gets EOF, not bytes the next reader gets too
        while os.read(self.child_fd, CHUNK):
            pass
        os.close(self.child_fd)
        return self.kept


class Source(Protocol):
    """fd 0's data, for PipeStdin."""

    def peek(self, w: int, n: int) -> int:
        """Up to n bytes of what fd 0 holds, copied into w; how many — 0:
        EOF. BlockingIOError: none yet."""
        ...

    def take(self, n: int) -> bytes:
        """The next n bytes, consumed: the CLI has read them. Never waits:
        fewer if another reader of fd 0 took some."""
        ...


Tee = Callable[[int, int, int], int]


class TeeSource:
    """A pipe, peeked by tee(2): a copy, fd 0 left as is."""

    def __init__(self, tee: Tee):
        self.tee = tee

    def peek(self, w: int, n: int) -> int:
        return self.tee(0, w, n)

    def take(self, n: int) -> bytes:
        return read_exactly(lambda k: os.read(0, min(k, fionread(0))), n)


class SockSource:
    """A socket, peeked by MSG_PEEK."""

    def __init__(self, sock: socket.socket):
        self.sock = sock

    def peek(self, w: int, n: int) -> int:
        data = self.sock.recv(n, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        emit(w, data)  # fits: the pipe is empty, n its size
        return len(data)

    def take(self, n: int) -> bytes:
        def recv(k: int) -> bytes:
            try:
                return self.sock.recv(k, socket.MSG_DONTWAIT)
            except BlockingIOError:
                return b""
        return read_exactly(recv, n)


class ReadSource:
    """No way to peek: read — a chunk the CLI did not read all of, consumed
    all the same."""

    def __init__(self):
        self.held = bytearray()  # read, not yet read by the CLI

    def peek(self, w: int, n: int) -> int:
        data = os.read(0, n)
        self.held += data
        emit(w, data)
        return len(data)

    def take(self, n: int) -> bytes:
        data = bytes(self.held[:n])
        del self.held[:n]
        return data


def libc(name: str, restype: type, *argtypes: type
         ) -> Callable[..., int] | None:
    """A libc call Python lacks, by ctypes, raising OSError on failure;
    None where libc lacks it."""
    try:
        f = getattr(ctypes.CDLL(None, use_errno=True), name)
    except (OSError, AttributeError):
        return None
    f.argtypes = argtypes
    f.restype = restype

    def call(*args: int) -> int:
        got = f(*args)
        if got < 0:
            e = ctypes.get_errno()
            raise OSError(e, os.strerror(e))
        return got
    return call


def tee_func() -> Tee | None:
    """tee(2), non-blocking; None where libc lacks it."""
    f = libc("tee", ctypes.c_ssize_t, ctypes.c_int, ctypes.c_int,
             ctypes.c_size_t, ctypes.c_uint)
    return None if f is None \
        else lambda src, dst, n: f(src, dst, n, 2)  # SPLICE_F_NONBLOCK


def stdin_of() -> Stdin:
    """fd 0's handling, by its kind; one not open for reading, as is: the
    CLI's reads fail, as they would."""
    if fcntl.fcntl(0, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY:
        return Inherited()
    mode = os.fstat(0).st_mode
    if stat.S_ISREG(mode):
        try:
            return FileStdin(os.lseek(0, 0, os.SEEK_CUR))
        except OSError:
            return Inherited()
    if stat.S_ISFIFO(mode):
        tee = tee_func()
        return PipeStdin(TeeSource(tee) if tee else ReadSource())
    if stat.S_ISSOCK(mode):
        fd = os.dup(0)
        try:
            return PipeStdin(SockSource(socket.socket(fileno=fd)))
        except OSError:  # a kind Python can't wrap
            os.close(fd)
            return PipeStdin(ReadSource())
    return Inherited()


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
    death with the shim's (PDEATHSIG), the shim's death by SIGKILL too."""
    prctl = libc("prctl", ctypes.c_int, ctypes.c_int, ctypes.c_ulong)
    shim = os.getpid()

    def setup() -> None:
        for sig in ignored:
            signal.signal(sig, signal.SIG_IGN)
        if prctl:
            prctl(PR_SET_PDEATHSIG, signal.SIGKILL)
            if os.getppid() != shim:  # gone already
                os.kill(os.getpid(), signal.SIGKILL)
    return setup


class Child:
    """The CLI's process. Signals sent to the shim, forwarded to it: caught
    from before its start — held meanwhile, none lost. One its caller
    ignores reaches it ignored, as without the shim — unless it handles
    it."""

    def __init__(self, real: str, argv: list[str], stdin: int | None,
                 stdout: int | None, stderr: int | None):
        self.held: list[int] | None = []  # None once the CLI runs
        ignored = {sig for sig in FORWARDED
                   if signal.getsignal(sig) is signal.SIG_IGN}
        for sig in FORWARDED:
            signal.signal(sig, self.forward)
        try:
            # close_fds off: the caller's fds reach the CLI, e.g. a `<(...)`;
            # the shim's own are close-on-exec
            self.p = subprocess.Popen(argv, executable=real, stdin=stdin,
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


class Backoff:
    """Poll intervals, doubling from fast to a ceiling."""

    def __init__(self, first: float = 0.001, most: float = 0.05):
        self.first, self.most = first, most
        self.reset()

    def reset(self) -> None:
        self.next_s = self.first

    def next(self) -> float:
        s, self.next_s = self.next_s, min(self.next_s * 2, self.most)
        return s


def run(real: str, argv: list[str], stdin: Stdin,
        shut: Collection[int]) -> Ran:
    """Run the CLI, I/O streamed through until it exits. `shut`: std fds
    closed — the CLI's too, nothing recorded."""
    outputs = Outputs(shut)
    try:
        child = Child(real, argv, stdin.child_fd, outputs.child_fd(1),
                      outputs.child_fd(2))
    finally:
        for o in outputs.all:
            o.started()
    # polled, not signalled: the CLI's reads of its stdin pipe; its exit,
    # lacking a pidfd
    backoff = Backoff()
    while not child.exited():
        stdin.sync()
        poller = pumping(outputs.all)
        if child.pidfd is not None:
            poller.watch(child.pidfd)
        if stdin.wants_data():
            poller.watch(0, stdin.feed)
            backoff.reset()
        polled = stdin.pending() or child.pidfd is None
        poller.wait(backoff.next() if polled else None)
    stdin_kept = stdin.close()

    end = time.monotonic() + DRAIN_S
    while time.monotonic() < end:
        poller = pumping(outputs.all)
        if not (poller.handlers and poller.wait(QUIET_S)):
            break
    handoff(outputs.all)
    return Ran(child.status, stdin_kept, outputs.kept())


def attempt(real: str, argv: list[str], stdin: Stdin,
            shut: Collection[int]) -> Ran:
    """run(); a CLI that could not start: as its shell would say."""
    try:
        return run(real, argv, stdin, shut)
    except NotRun as e:
        msg = f"{argv[0]}: {e.why}\n".encode()
        emit(2, msg)
        return Ran(e.status, stdin.close(), told(msg))


def refusal(name: str, cap: int) -> Ran:
    """Past the budget: not run, the caller told."""
    msg = f"{name}: {tracelog.exhausted(cap)}\n".encode()
    emit(2, msg)
    return Ran(NOT_FOUND, Kept(), told(msg), refused=True)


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
    shut = [fd for fd in (0, 1, 2) if is_closed(fd)]
    hold(shut)
    name = env.get("VIVI_NAME") or os.path.basename(sys.argv[0])
    real, trace = env["VIVI_REAL_BIN"], env["VIVI_TRACE_FILE"]
    cap = int(env.get("VIVI_MAX_INVOCATIONS") or 0)
    argv = [name, *sys.argv[1:]]
    caller = caller_of(argv)
    note = None
    if tracelog.reserve(trace, name, cap):
        stdin = stdin_of()  # a closed fd 0, held: inherited, still closed
        ts = time.time()
        note = tracelog.underway(trace, {**caller, "ts": ts})
        ran = attempt(real, argv, stdin, shut)
    else:
        ts, ran = time.time(), refusal(name, cap)
    tracelog.append(trace, invocation(caller, ts, ran))
    if note:
        note.unlink()
    if ran.status < 0:
        die_by(-ran.status)
    return ran.status


if __name__ == "__main__":
    sys.exit(main())
