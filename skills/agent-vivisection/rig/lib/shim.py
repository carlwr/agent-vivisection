#!/usr/bin/env python3
"""Trace shim: runs a noninteractive CLI in its caller's place — its stdin
the caller's, its output streamed through — and records each invocation in
a trace dir, raw: rawtrace's layout, for the host to assemble.

Install as a symlink under the CLI's name, or exec from a wrapper that sets
VIVI_NAME.

Env — VIVI_* reach neither the CLI nor its children:
  VIVI_REAL_BIN         the real binary (required)
  VIVI_TRACE_DIR        the trace dir, made if missing — not its parent
                        (required)
  VIVI_MAX_INVOCATIONS  budget per trace dir and CLI name; past it, exit
                        127, recorded refused (default 0: none)
  VIVI_NAME             the CLI's argv[0], and in records (default: the
                        invoked name)
  VIVI_STDIN_FD         where a wrapper moved fd 0, put back first:
                        Python won't start with a directory as its stdin
  VIVI_SIGIGN           the caller's ignored signals, as /proc's SigIgn: a
                        wrapper's, read before Python's start ignores
                        SIGPIPE and SIGXFSZ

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
  SIGKILLed with it, its end unrecorded — unfinished
- SIGPIPE and SIGXFSZ: at their defaults, a caller's ignoring them lost
  — unless a wrapper passes it (VIVI_SIGIGN)
- children it leaves holding stdout or stderr: passed through after its
  exit, unrecorded (handoff)
- a script: the kernel hands its interpreter the real path, its $0
- a signal during the shim's own startup, before it can forward one: kills
  it before the CLI runs, untraced — a SIGINT during Python's own may end
  it with exit 1, a KeyboardInterrupt reported on stderr

Recording is best-effort: a trace dir it can't write leaves the CLI as it
would run, unrecorded — its budget unkept.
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
import sys
import time
from collections.abc import Callable, Collection, Iterable

import proc
import rawtrace

NOT_FOUND, CANNOT_RUN = 127, 126  # the shell's exit statuses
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


# --- the record ---

def parent_cmd(ppid: int) -> bytes:
    """The caller's command line, its args NUL-separated — or as ps shows
    it."""
    try:
        with open(f"/proc/{ppid}/cmdline", "rb") as f:
            return f.read()
    except OSError:  # no /proc, e.g. macOS
        pass
    import subprocess  # off the hot path: Linux has /proc
    try:
        ps = ["ps", "-o", "command=", "-p", str(ppid)]
        return subprocess.run(ps, capture_output=True).stdout.strip()
    except OSError:
        return b""


def cwd() -> bytes:
    try:
        return os.getcwdb()
    except OSError:  # removed while in it
        return os.environb.get(b"PWD", b"")


def stdin_of() -> tuple[str, bytes | None]:
    """fd 0's kind (tracelog.StdinKind), by fstat — never a read: the CLI's
    to read; a file's or directory's path, best-effort."""
    try:
        st = os.fstat(0)
    except OSError:
        return "closed", None
    kind = next((k for test, k in KINDS if test(st.st_mode)), "other")
    if kind == "chardev":
        if os.isatty(0):
            kind = "tty"
        elif st.st_rdev == os.stat(os.devnull).st_rdev:
            kind = "null"
    return kind, fd_path(0) if kind in ("file", "dir") else None


KINDS = [(stat.S_ISFIFO, "pipe"), (stat.S_ISSOCK, "socket"),
         (stat.S_ISREG, "file"), (stat.S_ISDIR, "dir"),
         (stat.S_ISCHR, "chardev")]


def fd_path(fd: int) -> bytes | None:
    try:
        if F_GETPATH is None:
            return os.fsencode(os.readlink(f"/proc/self/fd/{fd}"))
        return fcntl.fcntl(fd, F_GETPATH, bytes(1024)).rstrip(b"\0")
    except OSError:
        return None


def started(argv: list[str], stdin: tuple[str, bytes | None],
            ts: float) -> dict[str, bytes]:
    """The record's start, by file — taken first: by the CLI's exit, its
    caller may be gone, its cwd too."""
    ppid = os.getppid()
    kind, path = stdin
    files = {rawtrace.START: fields(ts=ts, pid=os.getpid(), ppid=ppid,
                                    stdin_kind=kind),
             rawtrace.ARGV: b"".join(os.fsencode(a) + b"\0" for a in argv),
             rawtrace.CWD: cwd(), rawtrace.PARENT_CMD: parent_cmd(ppid)}
    if path is not None:
        files[rawtrace.STDIN_PATH] = path
    return files


def fields(**values: object) -> bytes:
    return "".join(f"{k} {v}\n" for k, v in values.items()).encode()


def put(path: str, data: bytes) -> None:
    """A new file of data; OSError unless written whole."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                 0o644)
    try:
        while data:
            data = data[os.write(fd, data):]
    finally:
        os.close(fd)


class Kept:
    """A stream's bytes for the record, up to KEEP: appended to its file as
    they pass. A write that fails ends it, the rest cut."""

    def __init__(self, path: str | None = None):
        self.fd: int | None = None
        self.n, self.cut = 0, False
        if path is not None:
            try:
                self.fd = os.open(path, os.O_WRONLY | os.O_APPEND
                                  | os.O_CLOEXEC)
            except OSError:
                self.cut = True

    def add(self, data: bytes) -> None:
        room = max(rawtrace.KEEP - self.n, 0)
        self.cut |= len(data) > room
        data = data[:room]
        while data and self.fd is not None:
            try:
                n = os.write(self.fd, data)
            except OSError:
                self.cut = True
                self.stop()
            else:
                self.n += n
                data = data[n:]

    def stop(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class Ran:
    """An invocation's outcome."""

    def __init__(self, status: int, outputs: dict[str, Kept], ended: float,
                 refused: bool = False):
        self.status = status  # the CLI's exit status; negative: by a signal
        self.outputs = outputs  # what it wrote, by stream (Outputs.streams)
        self.ended = ended  # epoch seconds
        self.refused = refused  # past the budget: not run


class Record:
    """The invocation's raw record in the trace dir — rawtrace's layout.
    Best-effort: a write that fails leaves it unrecorded, the CLI run as
    is."""

    def __init__(self, trace_dir: str, argv: list[str],
                 stdin: tuple[str, bytes | None]):
        ts = time.time()
        self.trace_dir, self.key = trace_dir, f"{ts:.6f}-{os.getpid()}"
        self.files = started(argv, stdin, ts)
        self.dir: str | None = None  # once started
        try:
            os.mkdir(trace_dir)
        except OSError:  # made already — or not to be: unrecorded
            pass

    def start(self, streams: Iterable[str]) -> dict[str, Kept]:
        """Its start, in place at once — written aside, renamed in — its
        streams' files empty: the shape. Each stream's Kept."""
        aside = os.path.join(self.trace_dir, "." + self.key)
        final = os.path.join(self.trace_dir, self.key)
        try:
            os.mkdir(aside)
            for name, data in {**self.files,
                               **dict.fromkeys(streams, b"")}.items():
                put(os.path.join(aside, name), data)
            os.rename(aside, final)
            self.dir = final
        except OSError:
            pass
        return {k: Kept(os.path.join(final, k) if self.dir else None)
                for k in streams}

    def end(self, ran: Ran) -> None:
        """Its end, written aside, renamed in last: the record whole."""
        if self.dir is None:
            return
        values: dict[str, object] = {"status": ran.status,
                                     "ts_end": ran.ended}
        if ran.refused:
            values["refused"] = 1
        cut = [k for k, v in ran.outputs.items() if v.cut]
        if cut:
            values["cut"] = " ".join(cut)
        aside = os.path.join(self.dir, "." + rawtrace.END)
        try:
            put(aside, fields(**values))
            os.rename(aside, os.path.join(self.dir, rawtrace.END))
        except OSError:
            pass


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
        self.kept = Kept()  # Outputs.keep's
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
        # the record's streams — a closed one's empty — and stderr's
        self.streams = ["merged"] if self.merged else ["stdout", "stderr"]
        self.err = self.streams[-1]

    def child_fds(self) -> dict[int, int]:
        """The CLI's fd 1 and 2, as dup2 sources — a closed one: absent,
        closed as the caller's."""
        return {fd: o.w for fd, o in self.by_fd.items()}

    def keep(self, kept: dict[str, Kept]) -> None:
        """Each Output's bytes into its stream's Kept."""
        for fd, o in self.by_fd.items():
            o.kept = kept[self.streams[0] if fd == 1 else self.err]


def handoff(outputs: Iterable[Output]) -> None:
    """Outputs open past the CLI's exit — children it left hold them: a
    forked forwarder passes them through to EOF, so the shim exits as the
    CLI did; unrecorded."""
    live = [o for o in outputs if o.open]
    if not live or os.fork():
        for o in live:
            o.close()
        return
    for o in live:  # past the record's end
        o.kept.stop()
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


def caller_ignores(sigign: str | None) -> Collection[int]:
    """The signals the caller ignores, of those the CLI gets ignored: the
    forwarded, SIGCHLD — SIGPIPE and SIGXFSZ by VIVI_SIGIGN's mask, Python's
    start ignoring them."""
    try:
        mask = int(sigign or "0", 16)
    except ValueError:
        mask = 0
    return {sig for sig in (*FORWARDED, signal.SIGCHLD)
            if signal.getsignal(sig) is signal.SIG_IGN} \
        | {sig for sig in (signal.SIGPIPE, signal.SIGXFSZ)
           if mask >> (sig - 1) & 1}


def handed(ignored: Collection[int]) -> Callable[[], None]:
    """The CLI's setup, in its process before exec: the dispositions the
    shim changed — to forward, to reap, Python's start — the caller's
    again; and its death with the shim's, by SIGKILL too."""
    dies = proc.dies_with_parent()

    def setup() -> None:
        for sig in (*FORWARDED, signal.SIGCHLD, signal.SIGPIPE,
                    signal.SIGXFSZ):
            signal.signal(sig, signal.SIG_IGN if sig in ignored
                          else signal.SIG_DFL)
        dies()
    return setup


def spawn(real: str, argv: list[str], fds: dict[int, int],
          env: dict[bytes, bytes], setup: Callable[[], None]) -> int:
    """The CLI's process, its PID: forked, signals blocked meanwhile — none
    handled in it by the shim's handlers — `fds` dup'd in, setup run, the
    caller's mask back, real exec'd. OSError: exec's, the CLI not run."""
    r, w = os.pipe()  # close-on-exec: EOF once exec'd; else exec's errno
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
    try:
        pid = os.fork()
    except OSError:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        os.close(r)
        os.close(w)
        raise
    if pid == 0:
        try:
            for fd, src in fds.items():
                os.dup2(src, fd)
            setup()
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            os.execve(real, argv, env)
        except OSError as e:
            os.write(w, str(e.errno).encode())
        finally:
            os._exit(CANNOT_RUN)
    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    os.close(w)
    with open(r, "rb") as f:
        failed = f.read()
    if failed:
        os.waitpid(pid, 0)
        raise OSError(int(failed), os.strerror(int(failed)))
    return pid


class Child:
    """The CLI's process. Signals sent to the shim, forwarded to it: caught
    from before its start — held meanwhile, none lost. One its caller
    ignores reaches it ignored, as without the shim — unless it handles
    it."""

    def __init__(self, real: str, argv: list[str], fds: dict[int, int],
                 ignored: Collection[int]):
        self.held: list[int] | None = []  # None once the CLI runs
        self.returncode: int | None = None  # once reaped
        # SIGCHLD ignored, the kernel would reap the CLI, its status lost:
        # the shim's at its default — the CLI's, ignored still
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        for sig in FORWARDED:
            signal.signal(sig, self.forward)
        try:
            # the caller's fds reach the CLI, e.g. a `<(...)`; the shim's own
            # are close-on-exec
            self.pid = spawn(real, argv, fds, environ(), handed(ignored))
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
            self.pidfd = PIDFD_OPEN(self.pid) if PIDFD_OPEN else None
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
            elif self.returncode is None:
                os.kill(self.pid, sig)
        except ProcessLookupError:
            pass

    def exited(self) -> bool:
        if self.returncode is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode is not None

    @property
    def status(self) -> int:
        """Its exit status; negative: killed by that signal."""
        assert self.returncode is not None
        return self.returncode


def run(real: str, argv: list[str], shut: Collection[int],
        ignored: Collection[int], record: Record) -> Ran:
    """Run the CLI, its output streamed through until it exits, recorded
    from just before its start; one that can't start: as its shell would
    say. `shut`: std fds closed — the CLI's too; `ignored`: signals ignored
    — the CLI's too (caller_ignores)."""
    outputs = Outputs(shut)
    kept = record.start(outputs.streams)
    outputs.keep(kept)
    try:
        child = Child(real, argv, outputs.child_fds(), ignored)
    except NotRun as e:
        msg = f"{argv[0]}: {e.why}\n".encode()
        emit(2, msg)
        kept[outputs.err].add(msg)
        return Ran(e.status, kept, time.time())
    finally:
        for o in outputs.all:
            o.started()
    while not child.exited():
        poller = pumping(outputs.all)
        if child.pidfd is not None:
            poller.watch(child.pidfd)
        poller.wait(None if child.pidfd is not None else POLL_S)
    ended = time.time()

    end = time.monotonic() + DRAIN_S
    while time.monotonic() < end:
        poller = pumping(outputs.all)
        if not (poller.handlers and poller.wait(QUIET_S)):
            break
    handoff(outputs.all)
    return Ran(child.status, kept, ended)


def refusal(name: str, cap: int, record: Record) -> Ran:
    """Past the budget: not run, the caller told."""
    msg = f"{name}: {rawtrace.exhausted(cap)}\n".encode()
    emit(2, msg)
    kept = record.start(["stdout", "stderr"])
    kept["stderr"].add(msg)
    return Ran(NOT_FOUND, kept, time.time(), refused=True)


def die_by(sig: int):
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
    # one the caller blocks — the CLI unblocked it — pending else
    signal.pthread_sigmask(signal.SIG_UNBLOCK, [sig])
    os.kill(os.getpid(), sig)
    sys.exit(128 + sig)  # a signal not fatal by default


def main() -> int:
    env = os.environ
    stdin_back(env.get("VIVI_STDIN_FD"))
    stdin = stdin_of()  # before hold(): a closed fd 0 held is /dev/null
    ignored = caller_ignores(env.get("VIVI_SIGIGN"))
    shut = [fd for fd in (0, 1, 2) if is_closed(fd)]
    hold(shut)
    name = env.get("VIVI_NAME") or os.path.basename(sys.argv[0])
    real, trace_dir = env["VIVI_REAL_BIN"], env["VIVI_TRACE_DIR"]
    cap = int(env.get("VIVI_MAX_INVOCATIONS") or 0)
    argv = [name, *sys.argv[1:]]
    record = Record(trace_dir, argv, stdin)
    if rawtrace.reserve(rawtrace.count_file(trace_dir, name), cap):
        ran = run(real, argv, shut, ignored, record)
    else:
        ran = refusal(name, cap, record)
    record.end(ran)
    if ran.status < 0:
        die_by(-ran.status)
    return ran.status


if __name__ == "__main__":
    sys.exit(main())
