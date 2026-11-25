"""Process helpers the shim and mcp-proxy share."""
import ctypes
import os
import signal
from collections.abc import Callable

PR_SET_PDEATHSIG = 1  # prctl(2)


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


def dies_with_parent() -> Callable[[], None]:
    """A child's setup, in its process before exec: SIGKILLed once this
    process dies, by SIGKILL too (PDEATHSIG; Linux only) — at once if it
    has died already. Its Popen on a thread that outlives the child: the
    death watched is that thread's."""
    prctl = libc("prctl", ctypes.c_int, ctypes.c_int, ctypes.c_ulong)
    parent = os.getpid()

    def setup() -> None:
        if prctl:
            prctl(PR_SET_PDEATHSIG, signal.SIGKILL)
            if os.getppid() != parent:
                os.kill(os.getpid(), signal.SIGKILL)
    return setup
