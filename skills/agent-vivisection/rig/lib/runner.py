"""The rig's runner-adapter contract, shared by adapters: receive the turn
the rig passes, run the agent CLI, write the turn's outputs.

An adapter — a runner dir's: the rig's README, Runners — defines `RUNNER`,
a Runner, and runs `main(RUNNER)` as a script. One wrapping an agent CLI
takes its turns with `cli`; others compose the parts (`finish`, `Mcp`)."""
import argparse
import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import traceback
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn, TypedDict, TypeVar

import tracelog
from session import TIMED_OUT, Credential, TurnDir, jsonl, write_json

# the AUT's work dir, in the container — image/Dockerfile makes it
WORK = PurePosixPath("/home/user/work")
RUNNERS = Path(__file__).resolve().parent.parent / "runners"  # on the host
# a request to stop the turn early — e.g. the rig's, itself interrupted:
# what has run is still recorded
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
T = TypeVar("T")
D = TypeVar("D")


@dataclass(kw_only=True)
class McpServer:
    command: str
    args: list[str]

    @property
    def argv(self) -> list[str]:
        return [self.command, *self.args]


@dataclass(kw_only=True)
class Turn:
    """A turn, as the rig passes it."""

    model: str
    prompt: str
    out: TurnDir[Path]  # outputs; copied out as the session's turn dir
    state: Path  # persists across the session's turns
    timeout: int  # seconds
    cont: bool  # continues the session's conversation
    no_tools: bool  # none at all, where the runner supports it
    system_prompt: Path | None  # replaces the runner's own
    mcp: dict[str, McpServer]  # MCP servers, by name
    extra: list[str]  # pass-through args, from after `--`


@dataclass(kw_only=True)
class Usage:
    """usage.json, normalized across runners; None: not reported."""

    model: str | None = None  # resolved where reported, else the requested
    input_tokens: int | None = None  # not served from cache
    output_tokens: int | None = None  # incl. reasoning
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    cost_usd: float | None = None
    # not normalized: each runner's own unit (its README) — compare within
    # a runner only
    model_calls: int | None = None
    stop: str | None = None  # runner-native stop reason


class Info(TypedDict):
    """--info's: the runner, as the rig needs it before a session's turns —
    its Runner's fields, for the session's model."""

    version: str
    env: list[Credential]  # credentials
    hosts: list[str]
    install: str | None  # digest(install)


# a Runner's parts; Env, Hosts by model: --info gets --model
Version = list[str] | str  # a string, or argv printing it
Env = list[Credential] | Callable[[str], list[Credential]]
Hosts = Iterable[str] | Callable[[str], Iterable[str]]
TakeTurn = Callable[[Turn], int]  # runs the turn, writes its outputs; exit
# a copied-out turn's shell commands, from its transcript: (command line,
# exit status or None)
Commands = Iterator[tuple[str, int | None]]
Reader = Callable[[TurnDir[Path]], Commands]
Command = Callable[[Turn], list[str]]  # the turn -> the agent CLI's argv
# transcript events -> final text, usage
Collect = Callable[[list[Any], Turn], tuple[str | None, Usage]]


@dataclass(frozen=True, kw_only=True)
class Install:
    """A runner's agent CLI, as `rig build` installs it: a layer of the
    image, for the runners in runners/ (rig.py runner_layers)."""

    # where the CLI comes from, its latest at each build: the script's
    # $UPSTREAM
    upstream: str
    # bash, -euo pipefail, as the AUT's user: puts the CLI in ~/.local/bin
    script: str
    apt: tuple[str, ...] = ()  # Debian packages it needs, installed first


@dataclass(frozen=True, kw_only=True)
class Runner:
    """An adapter's RUNNER. No defaults: each runner decides each."""

    credentials: Env  # for the rig to forward
    hosts: Hosts  # the API hosts it reaches, for the egress filter
    version: Version
    install: Install | None  # None: nothing to install
    turn: TakeTurn  # `cli(...)`, or the runner's own
    commands: Reader | None  # for scripts/commands.py; None: not read


def digest(install: Install | None) -> str | None:
    """An Install's identity, as the image's labels record it."""
    if install is None:
        return None
    text = json.dumps(asdict(install), sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def load(adapter: Path) -> Runner:
    """An adapter's RUNNER, its module run — not as __main__; TypeError if
    it defines none."""
    spec = importlib.util.spec_from_file_location(
        f"{adapter.parent.name}_adapter", adapter)
    assert spec and spec.loader  # a .py path given
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    found = getattr(module, "RUNNER", None)
    if not isinstance(found, Runner):
        raise TypeError(f"{adapter}: defines no RUNNER, a runner.Runner")
    return found


@cache
def reader(name: str) -> Reader | None:
    """The transcript reader of a runner in RUNNERS, by name; None for
    another, or one reading none — one given by path is never loaded on
    the host."""
    known = {a.parent.name: a for a in RUNNERS.glob("*/adapter.py")}
    return load(known[name]).commands if name in known else None


def die(msg: str) -> NoReturn:
    """A usage error: exit 2."""
    print(f"{Path(sys.argv[0]).name}: {msg}", file=sys.stderr)
    sys.exit(2)


def receive(r: Runner) -> Turn:
    """The turn, from the rig's arguments. With --info instead: print Info
    as JSON and exit."""
    p = argparse.ArgumentParser()
    p.add_argument("--info", action="store_true")
    for opt in ("--model", "--prompt-file", "--out-dir", "--mcp"):
        p.add_argument(opt)
    p.add_argument("--timeout", type=int)
    p.add_argument("--continue", dest="cont", action="store_true")
    p.add_argument("--no-tools", action="store_true")
    p.add_argument("--system-prompt", type=Path)
    argv = sys.argv[1:]
    cut = argv.index("--") if "--" in argv else len(argv)
    args = p.parse_args(argv[:cut])
    if args.info:
        model = args.model or ""
        env, hosts = r.credentials, r.hosts
        info: Info = {"version": version_of(r.version),
                      "env": env(model) if callable(env) else env,
                      "hosts": list(hosts(model) if callable(hosts)
                                    else hosts),
                      "install": digest(r.install)}
        print(json.dumps(info))
        sys.exit(0)
    if not (args.model and args.prompt_file and args.out_dir and args.mcp) \
            or args.timeout is None:
        die("--model, --prompt-file, --out-dir, --mcp and --timeout are "
            "required")
    out = TurnDir(Path(args.out_dir))
    state = out.path.parent / ".state"
    out.path.mkdir(parents=True, exist_ok=True)
    state.mkdir(exist_ok=True)
    servers = json.loads(Path(args.mcp).read_text())
    return Turn(
        model=args.model,
        prompt=Path(args.prompt_file).read_text(),
        out=out,
        state=state,
        timeout=args.timeout,
        cont=args.cont,
        no_tools=args.no_tools,
        system_prompt=args.system_prompt,
        mcp={name: McpServer(**s) for name, s in servers.items()},
        extra=argv[cut + 1:],
    )


def version_of(version: Version) -> str:
    if isinstance(version, str):
        return version
    p = subprocess.run(version, capture_output=True, text=True)
    return p.stdout.strip()


class Interrupted(BaseException):
    """A stop signal, raised where the main thread is (`interruptible`).
    BaseException, as KeyboardInterrupt: `except Exception` passes it on."""

    def __init__(self, sig: int):
        super().__init__(sig)
        self.sig = sig


@contextmanager
def interruptible() -> Iterator[None]:
    """Within: the first stop signal raises Interrupted. From then on, and
    after the block however it ends, stop signals are ignored: what follows
    — stopping what ran, recording it — runs undisturbed."""
    def handler(sig, _frame):
        ignore_stop_signals()
        raise Interrupted(sig)
    for sig in STOP_SIGNALS:
        signal.signal(sig, handler)
    try:
        yield
    finally:
        ignore_stop_signals()


def ignore_stop_signals() -> None:
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)


def run(cmd: list[str], turn: Turn) -> int:
    """Run the agent CLI in the work dir: stdout -> transcript.jsonl, stderr
    -> stderr.txt. Its exit code; on timeout, TIMED_OUT, on a stop signal
    128 + it — either way its process group stopped."""
    with open(turn.out.transcript, "wb") as out, \
            open(turn.out.stderr, "wb") as err:
        p: subprocess.Popen[bytes] | None = None
        try:
            with interruptible():
                p = subprocess.Popen(cmd, cwd=WORK, stdin=subprocess.DEVNULL,
                                     stdout=out, stderr=err,
                                     start_new_session=True)
                return tracelog.shell_status(p.wait(timeout=turn.timeout))
        except subprocess.TimeoutExpired:
            rc = TIMED_OUT
        except Interrupted as e:
            rc = 128 + e.sig
        if p is not None:  # None: stopped before it started
            stop_group(p)
        return rc


def stop_group(p: subprocess.Popen) -> None:
    """SIGTERM the process group; SIGKILL it if still there after 10s."""
    signal_group(p, signal.SIGTERM)
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        signal_group(p, signal.SIGKILL)
        p.wait()


def signal_group(p: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(p.pid, sig)
    except ProcessLookupError:
        pass


def events(turn: Turn) -> Iterator[Any]:
    """The transcript's JSON lines, read leniently: session.jsonl."""
    return jsonl(turn.out.transcript)


def finish(turn: Turn, final: str | None, usage: Usage) -> None:
    """Write final.txt and usage.json."""
    turn.out.final.write_text(final or "")
    write_json(turn.out.usage, asdict(usage))


def cli(command: Command, collect: Collect) -> TakeTurn:
    """A turn of an agent CLI: `command`'s argv run, `collect` reading its
    transcript."""
    def take(turn: Turn) -> int:
        rc = run(command(turn), turn)
        try:
            final, usage = collect(list(events(turn)), turn)
        except Exception:  # a broken transcript still yields outputs
            with open(turn.out.stderr, "a") as f:
                f.write("adapter: collecting outputs failed\n")
                f.write(traceback.format_exc())
            final, usage = "", Usage()
        finish(turn, final, usage)
        return rc
    return take


def main(r: Runner) -> NoReturn:
    """An adapter run by the rig: --info, or a turn."""
    sys.exit(r.turn(receive(r)))


# --- for `collect`: transcript events are runner-native JSON ---

def select(events: list[dict], **fields) -> list[dict]:
    """The events with these field values: select(ev, type="result")."""
    return [e for e in events
            if all(e.get(k) == v for k, v in fields.items())]


def first(items: Iterable[T], default: D = None) -> T | D:
    return next(iter(items), default)


def last(items: Sequence[T], default: D = None) -> T | D:
    return items[-1] if items else default


def dig(obj: Any, *keys: str) -> Any:
    """obj[k1][k2]...; None where a level is missing or not a dict."""
    for k in keys:
        obj = obj.get(k) if isinstance(obj, dict) else None
    return obj


def total(items: Iterable[Any], *keys: str) -> Any:  # a JSON number
    """The sum of dig(item, *keys) over items, missing as 0."""
    return sum(dig(item, *keys) or 0 for item in items)


class Mcp:
    """Minimal stdio MCP client, for adapters that are their own agent loop."""

    def __init__(self, server: McpServer):
        p = subprocess.Popen(server.argv, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert p.stdin and p.stdout  # PIPEs
        self.proc, self.stdin, self.stdout = p, p.stdin, p.stdout
        self.id = 0
        self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "client", "version": "0"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.tools: list[dict[str, Any]] = \
            self.request("tools/list", {}).get("tools", [])

    def send(self, msg: dict[str, Any]) -> None:
        self.stdin.write((json.dumps(msg) + "\n").encode())
        self.stdin.flush()

    def request(self, method: str, params: dict[str, Any]) -> Any:
        self.id += 1
        self.send({"jsonrpc": "2.0", "id": self.id, "method": method,
                   "params": params})
        for msg in self.messages():
            if msg.get("id") == self.id:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message"))
                return msg.get("result", {})
        raise RuntimeError("MCP server closed")

    def messages(self) -> Iterator[dict[str, Any]]:
        """The server's JSON-RPC messages, bytes not UTF-8 replaced; other
        stdout lines — a banner, a stray log line — skipped, as agent CLIs'
        clients do."""
        for line in self.stdout:
            try:
                msg = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(msg, dict):
                yield msg

    def call(self, tool: str, arguments: Any) -> str:
        """The tool's text content; "ERROR: ..." on failure."""
        try:
            r = self.request("tools/call", {"name": tool,
                                            "arguments": arguments})
        except Exception as e:
            return f"ERROR: {e}"
        texts = [c.get("text", "") for c in r.get("content", [])
                 if c.get("type") == "text"]
        return ("ERROR: " if r.get("isError") else "") + "\n".join(texts)

    def close(self) -> None:
        """Close its stdin; kill it if it has not exited 5s on."""
        self.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
