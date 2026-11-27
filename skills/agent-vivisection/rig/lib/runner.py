"""The rig's runner-adapter contract, shared by adapters: receive the turn
the rig passes, run the agent CLI, write the turn's outputs.

An adapter wrapping an agent CLI calls `main` with its Command and Collect;
others compose the parts (`receive`, `finish`, `Mcp`)."""
import argparse
import json
import os
import signal
import subprocess
import sys
import traceback
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn, TypedDict, TypeVar

import tracelog
from session import Credential, TurnDir, jsonl, write_json

# the AUT's work dir, in the container — image/Dockerfile makes it
WORK = PurePosixPath("/home/user/work")
TIMED_OUT = 124  # exit code, as timeout(1)'s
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
    """--info's: the runner, as the rig needs it before a session's turns."""

    version: str
    env: list[Credential]  # for the rig to forward
    hosts: list[str]  # the API hosts it reaches, for the egress filter


# an adapter's parts, for `main`
Version = list[str] | str  # a string, or argv printing it
Env = list[Credential] | Callable[[str], list[Credential]]  # or by model
Hosts = Iterable[str] | Callable[[str], Iterable[str]]  # or by model
Command = Callable[[Turn], list[str]]  # the turn -> the agent CLI's argv
# transcript events -> final text, usage
Collect = Callable[[list[Any], Turn], tuple[str | None, Usage]]


def die(msg: str) -> NoReturn:
    """A usage error: exit 2."""
    print(f"{Path(sys.argv[0]).name}: {msg}", file=sys.stderr)
    sys.exit(2)


def receive(env: Env, version: Version, hosts: Hosts = ()) -> Turn:
    """The turn, from the rig's arguments. With --info instead: print Info
    as JSON and exit — `env`, `hosts` by model: --info gets --model."""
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
        reach = hosts(model) if callable(hosts) else hosts
        info: Info = {"version": version_of(version),
                      "env": env(model) if callable(env) else env,
                      "hosts": list(reach)}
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


def main(env: Env, version: Version, command: Command, collect: Collect,
         hosts: Hosts = ()) -> NoReturn:
    """An adapter around an agent CLI. `env`, `version`, `hosts`: as for
    `receive`."""
    turn = receive(env, version, hosts)
    rc = run(command(turn), turn)
    try:
        final, usage = collect(list(events(turn)), turn)
    except Exception:  # a broken transcript still yields outputs
        with open(turn.out.stderr, "a") as f:
            f.write("adapter: collecting outputs failed\n")
            f.write(traceback.format_exc())
        final, usage = "", Usage()
    finish(turn, final, usage)
    sys.exit(rc)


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
