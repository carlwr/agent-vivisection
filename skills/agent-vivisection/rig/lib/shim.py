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

The CLI runs as its caller would run it — fds, env, argv[0], exit status,
death by a signal — but for:
- stdout and stderr: pipes, streamed through (Output); their writes,
  merged by the caller (2>&1), may reorder within a burst
- stdin, a pipe or socket: a pipe, fed as the CLI reads (PipeStdin)
- signals sent to the shim: forwarded (Child)
- children it leaves holding stdout or stderr: passed through after its
  exit, unrecorded (handoff)
- a script: the kernel hands its interpreter the real path, its $0
- a signal during the shim's own startup: kills it before the CLI runs,
  untraced

Record: trace.schema.json, beside this file.
"""
import errno
import fcntl
import os
import resource
import select
import signal
import socket
import stat
import subprocess
import sys
import termios
import time

import tracelog

NOT_FOUND, CANNOT_RUN = 127, 126  # the shell's exit statuses
KEEP = 16 << 20  # bytes per stream a record keeps; past it, `truncated`
CHUNK = 1 << 16
# signals a caller may send the CLI, by the shim's PID — neither the
# uncatchable nor job control's
FORWARDED = [signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT,
             signal.SIGUSR1, signal.SIGUSR2, signal.SIGALRM, signal.SIGWINCH]
# once the CLI exits, what its children write is recorded until they idle
# this long, or this long in all
QUIET_S, DRAIN_S = 0.1, 2.0
# Linux-only, absent elsewhere: getattr keeps the shim importable there
F_GETPIPE_SZ = getattr(fcntl, "F_GETPIPE_SZ", None)
PIDFD_OPEN = getattr(os, "pidfd_open", None)
PIDFD_SEND = getattr(signal, "pidfd_send_signal", None)


# --- the record's fields ---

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


def clean(s):
    """A str from argv or the filesystem, its undecodable bytes replaced."""
    return s.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def cwd():
    try:
        return os.getcwd()
    except OSError:  # removed while in it
        return os.environ.get("PWD", "")


class Kept:
    """A stream's bytes for the record, up to KEEP."""

    def __init__(self):
        self.data, self.cut = bytearray(), False

    def add(self, data):
        room = max(KEEP - len(self.data), 0)
        self.cut |= len(data) > room
        self.data += data[:room]

    def text(self):
        return self.data.decode("utf-8", "replace")


# --- fds ---

def is_closed(fd):
    try:
        os.fstat(fd)
        return False
    except OSError:
        return True


def hold(fds):
    """Occupy closed std fds with close-on-exec placeholders: the shim's own
    fds can't land there, and the CLI still finds them closed."""
    for _ in fds:  # an open takes the lowest free fd: one of fds
        os.open(os.devnull, os.O_RDWR | os.O_CLOEXEC)


def emit(fd, data):
    """Write all of data; False once fd takes no more (no reader)."""
    try:
        while data:
            data = data[os.write(fd, data):]
        return True
    except OSError:
        return False


def read_exactly(read, n):
    """n bytes from `read(n)`, fewer at EOF."""
    got = bytearray()
    while len(got) < n:
        data = read(n - len(got))
        if not data:
            break
        got += data
    return bytes(got)


def fionread(fd):
    """Bytes waiting in a pipe."""
    buf = bytearray(4)
    fcntl.ioctl(fd, termios.FIONREAD, buf)
    return int.from_bytes(buf, sys.byteorder)


def pipe_size(fd):
    try:
        return fcntl.fcntl(fd, F_GETPIPE_SZ) if F_GETPIPE_SZ else 4096
    except OSError:
        return 4096


def open_fds():
    try:
        return [int(fd) for fd in os.listdir("/proc/self/fd")]
    except OSError:  # no /proc
        return range(256)


class Poller:
    """poll(2) over fds, each with its handler."""

    def __init__(self):
        self.handlers = {}

    def watch(self, fd, handler=lambda: None):
        self.handlers[fd] = handler

    def wait(self, timeout_s=None):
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


def pumping(outputs):
    """A Poller over the outputs still open."""
    poller = Poller()
    for o in outputs:
        if o.open:
            poller.watch(o.r, o.pump)
    return poller


# --- stdin: as the CLI gets it, and what it read of it ---

class Inherited:
    """fd 0 as is — a TTY, /dev/null, closed: nothing to record."""

    child_fd = None  # the CLI's fd 0; None: the shim's own
    fed = 0  # bytes in the CLI's own pipe, unread

    def wants_data(self):
        return False

    def feed(self):
        pass

    def close(self):
        return Kept()


class FileStdin(Inherited):
    """A file, inherited — its offset shared with the CLI: what the CLI read
    lies between the offset at its start and at its exit."""

    def __init__(self, start):
        self.start = start

    def close(self):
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

    def __init__(self, source):
        self.source = source
        self.child_fd, self.w = os.pipe()
        self.room = pipe_size(self.w)
        self.fed = 0
        self.eof = False
        self.kept = Kept()

    def unread(self):
        """Bytes fed the CLI it has not read; those it has, taken."""
        if self.fed:
            left = fionread(self.child_fd)
            self.kept.add(self.source.take(self.fed - left))
            self.fed = left
        return self.fed

    def wants_data(self):
        """fd 0's next chunk: once the CLI has read all of the last."""
        return not self.eof and self.unread() == 0

    def feed(self):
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

    def close(self):
        self.unread()
        os.close(self.child_fd)
        if not self.eof:
            os.close(self.w)
        return self.kept


class TeeSource:
    """A pipe, peeked by tee(2): a copy, fd 0 left as is."""

    def __init__(self, tee):
        self.tee = tee

    def peek(self, w, n):
        return self.tee(0, w, n)

    def take(self, n):
        return read_exactly(lambda k: os.read(0, k), n)


class SockSource:
    """A socket, peeked by MSG_PEEK."""

    def __init__(self, sock):
        self.sock = sock

    def peek(self, w, n):
        data = self.sock.recv(n, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        emit(w, data)  # fits: the pipe is empty, n its size
        return len(data)

    def take(self, n):
        return read_exactly(self.sock.recv, n)


class ReadSource:
    """No way to peek: read — a chunk the CLI did not read all of, consumed
    all the same."""

    def __init__(self):
        self.held = bytearray()  # read, not yet read by the CLI

    def peek(self, w, n):
        data = os.read(0, n)
        self.held += data
        emit(w, data)
        return len(data)

    def take(self, n):
        data = bytes(self.held[:n])
        del self.held[:n]
        return data


def tee_func():
    """tee(2), non-blocking, by ctypes; None where libc lacks it."""
    try:
        import ctypes
        f = ctypes.CDLL(None, use_errno=True).tee
    except (ImportError, OSError, AttributeError):
        return None
    f.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_size_t, ctypes.c_uint)
    f.restype = ctypes.c_ssize_t

    def tee(src, dst, n):
        got = f(src, dst, n, 2)  # SPLICE_F_NONBLOCK
        if got < 0:
            e = ctypes.get_errno()
            raise OSError(e, os.strerror(e))
        return got
    return tee


def stdin_of():
    """fd 0's handling, by its kind."""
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

    def __init__(self, fd):
        self.fd = fd  # the shim's: the stream's destination
        self.r, self.w = os.pipe()  # the CLI writes w
        self.kept = Kept()
        self.open = True

    def started(self):
        """The CLI holds w now: the shim lets go of it, for EOF."""
        os.close(self.w)

    def pump(self):
        """A chunk through. At EOF, or once the shim's fd has no reader:
        closed — the CLI's next write gets SIGPIPE, as a CLI under
        `| head -1`."""
        data = os.read(self.r, CHUNK)
        self.kept.add(data)
        if not data or not emit(self.fd, data):
            self.close()

    def close(self):
        if self.open:
            os.close(self.r)
            self.open = False


def handoff(outputs):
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
    for sig in FORWARDED:
        signal.signal(sig, signal.SIG_DFL)
    while (poller := pumping(live)).handlers:
        poller.wait()
    os._exit(0)


# --- the CLI ---

class NotRun(Exception):
    """The CLI could not start: errno, text."""


class Child:
    """The CLI's process; signals sent to the shim, forwarded to it."""

    def __init__(self, real, argv, stdin, stdout, stderr):
        env = {k: v for k, v in os.environb.items()
               if not k.startswith(b"VIVI_")}
        try:
            # close_fds off: the caller's fds reach the CLI, e.g. a `<(...)`;
            # the shim's own are close-on-exec
            self.p = subprocess.Popen(argv, executable=real, stdin=stdin,
                                      stdout=stdout, stderr=stderr, env=env,
                                      close_fds=False)
        except OSError as e:
            raise NotRun(e.errno, e.strerror) from e
        try:
            self.pidfd = PIDFD_OPEN(self.p.pid) if PIDFD_OPEN else None
        except OSError:
            self.pidfd = None
        for sig in FORWARDED:
            signal.signal(sig, self.forward)

    def forward(self, sig, _frame):
        try:
            if self.pidfd is not None and PIDFD_SEND:  # safe from PID reuse
                PIDFD_SEND(self.pidfd, sig)
            elif self.p.returncode is None:
                os.kill(self.p.pid, sig)
        except ProcessLookupError:
            pass

    def exited(self):
        return self.p.poll() is not None

    @property
    def status(self) -> int:
        """Its exit status; negative: killed by that signal."""
        assert self.p.returncode is not None
        return self.p.returncode


class Backoff:
    """Poll intervals, doubling from fast to a ceiling."""

    def __init__(self, first=0.001, most=0.05):
        self.first, self.most = first, most
        self.reset()

    def reset(self):
        self.next_s = self.first

    def next(self):
        s, self.next_s = self.next_s, min(self.next_s * 2, self.most)
        return s


def run(real, argv, stdin, shut):
    """Run the CLI, I/O streamed through until it exits: its status, and
    its stdout's and stderr's Kept. `shut`: std fds closed — the CLI's
    too, nothing recorded."""
    outputs = {fd: Output(fd) for fd in (1, 2) if fd not in shut}
    out, err = (outputs[fd].w if fd in outputs else None for fd in (1, 2))
    try:
        child = Child(real, argv, stdin.child_fd, out, err)
    finally:
        for o in outputs.values():
            o.started()
    # polled, not signalled: the CLI's reads of its stdin pipe; its exit,
    # lacking a pidfd
    backoff = Backoff()
    while not child.exited():
        poller = pumping(outputs.values())
        if child.pidfd is not None:
            poller.watch(child.pidfd)
        if stdin.wants_data():
            poller.watch(0, stdin.feed)
            backoff.reset()
        polled = stdin.fed or child.pidfd is None
        poller.wait(backoff.next() if polled else None)
    stdin_kept = stdin.close()

    end = time.monotonic() + DRAIN_S
    while time.monotonic() < end:
        poller = pumping(outputs.values())
        if not (poller.handlers and poller.wait(QUIET_S)):
            break
    handoff(outputs.values())
    kept = [outputs[fd].kept if fd in outputs else Kept() for fd in (1, 2)]
    return child.status, stdin_kept, *kept


def die_by(sig):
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


def main():
    shut = [fd for fd in (0, 1, 2) if is_closed(fd)]
    hold(shut)
    env = os.environ
    name = env.get("VIVI_NAME") or os.path.basename(sys.argv[0])
    real, trace = env["VIVI_REAL_BIN"], env["VIVI_TRACE_FILE"]
    cap = int(env.get("VIVI_MAX_INVOCATIONS") or 0)
    args = sys.argv[1:]
    ppid = os.getppid()
    record = {"ts": time.time(), "argv": [clean(name), *map(clean, args)],
              "cwd": clean(cwd()), "pid": os.getpid(), "ppid": ppid,
              "parent_cmd": parent_cmd(ppid)}

    if not tracelog.reserve(trace, name, cap):
        msg = f"{name}: {tracelog.exhausted(cap)}\n"
        emit(2, msg.encode())
        tracelog.append(trace, {**record, "stdin": "", "stdout": "",
                                "stderr": msg, "exit": NOT_FOUND,
                                "refused": True})
        return NOT_FOUND

    stdin = stdin_of()  # a closed fd 0, held: inherited, still closed
    record["ts"] = time.time()
    try:
        rc, *kept = run(real, [name, *args], stdin, shut)
    except NotRun as e:
        code, text = e.args
        msg = f"{name}: {text}\n"
        emit(2, msg.encode())
        rc = NOT_FOUND if code == errno.ENOENT else CANNOT_RUN
        kept = [stdin.close(), Kept(), Kept()]
        kept[2].add(msg.encode())
    streams = dict(zip(("stdin", "stdout", "stderr"), kept, strict=True))
    record.update({k: v.text() for k, v in streams.items()})
    record["exit"] = rc if rc >= 0 else 128 - rc  # by signal: the shell's way
    cut = [k for k, v in streams.items() if v.cut]
    if cut:
        record["truncated"] = cut
    tracelog.append(trace, record)
    if rc < 0:
        die_by(-rc)
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:  # before the CLI started
        sys.exit(128 + signal.SIGINT)
