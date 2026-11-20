"""The rig's runner-adapter contract, shared by adapters: parse the rig's
arguments, run the agent CLI, write the turn's outputs.

An adapter wrapping an agent CLI calls `main` with `command` (build the CLI's
argv) and `collect` (transcript events -> final text, usage); others compose
the parts (`parse`, `finish`, `Mcp`)."""
import argparse
import json
import os
import pathlib
import signal
import subprocess
import sys
import traceback

WORK = pathlib.Path.home() / "work"
USAGE = ("model", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
         "reasoning_tokens", "cost_usd", "model_calls", "stop")


def die(msg):
    """A usage error: exit 2."""
    print(f"{pathlib.Path(sys.argv[0]).name}: {msg}", file=sys.stderr)
    sys.exit(2)


def parse():
    """The rig's arguments, plus: prompt (text), mcp_servers (dict), out and
    state (dirs; state persists across the session's turns)."""
    p = argparse.ArgumentParser()
    p.add_argument("--info", action="store_true", help="print {version, env} as JSON")
    p.add_argument("--model")
    p.add_argument("--prompt-file")
    p.add_argument("--out-dir")
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--continue", dest="cont", action="store_true")
    p.add_argument("--no-tools", action="store_true")
    p.add_argument("--system-prompt", help="file")
    p.add_argument("--mcp", help="file: {name: {command, args}}")
    argv = sys.argv[1:]
    cut = argv.index("--") if "--" in argv else len(argv)
    a = p.parse_args(argv[:cut])
    a.extra = argv[cut + 1:]
    if a.info:
        return a
    if not (a.model and a.prompt_file and a.out_dir and a.mcp):
        die("--model, --prompt-file, --out-dir and --mcp are required")
    a.prompt = pathlib.Path(a.prompt_file).read_text()
    a.mcp_servers = json.loads(pathlib.Path(a.mcp).read_text())
    a.out = pathlib.Path(a.out_dir)
    a.state = a.out.parent / ".state"
    a.out.mkdir(parents=True, exist_ok=True)
    a.state.mkdir(exist_ok=True)
    return a


def info(version, env):
    v = subprocess.run(version, capture_output=True, text=True).stdout.strip() \
        if isinstance(version, list) else version
    print(json.dumps({"version": v, "env": env}))


def run(cmd, a):
    """Run the agent CLI in the work dir: stdout -> transcript.jsonl, stderr ->
    stderr.txt. The exit code; 124 on timeout, the process group killed."""
    with open(a.out / "transcript.jsonl", "wb") as out, open(a.out / "stderr.txt", "wb") as err:
        p = subprocess.Popen(cmd, cwd=WORK, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                             start_new_session=True)
        try:
            rc = p.wait(timeout=a.timeout)
        except subprocess.TimeoutExpired:
            killpg(p.pid, signal.SIGTERM)
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                killpg(p.pid, signal.SIGKILL)
                p.wait()
            return 124
    return rc if rc >= 0 else 128 - rc


def killpg(pid, sig):
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass


def events(a):
    """The transcript's JSON lines; raw control bytes in strings tolerated,
    other unparsable lines skipped."""
    for line in (a.out / "transcript.jsonl").read_bytes().splitlines():
        try:
            yield json.loads(line, strict=False)
        except ValueError:
            pass


def finish(a, final, usage):
    """Write final.txt and usage.json, the latter normalized: every key of
    USAGE, null where the runner reports nothing."""
    (a.out / "final.txt").write_text(final or "")
    (a.out / "usage.json").write_text(json.dumps({k: usage.get(k) for k in USAGE}, indent=2))


def main(env, version, command, collect):
    """env: credential names the rig forwards; version: argv or a string."""
    a = parse()
    if a.info:
        return info(version, env)
    rc = run(command(a), a)
    try:
        final, usage = collect(list(events(a)), a)
    except Exception:  # noqa: BLE001 - a broken transcript still yields outputs
        with open(a.out / "stderr.txt", "a") as f:
            f.write("adapter: collecting outputs failed\n" + traceback.format_exc())
        final, usage = "", {}
    finish(a, final, usage)
    sys.exit(rc)


def last(items, default=None):
    return items[-1] if items else default


class Mcp:
    """Minimal stdio MCP client, for adapters that are their own agent loop."""

    def __init__(self, command, args):
        self.p = subprocess.Popen([command, *args], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.id = 0
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "client", "version": "0"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.tools = self.request("tools/list", {}).get("tools", [])

    def send(self, msg):
        self.p.stdin.write((json.dumps(msg) + "\n").encode())
        self.p.stdin.flush()

    def request(self, method, params):
        self.id += 1
        self.send({"jsonrpc": "2.0", "id": self.id, "method": method, "params": params})
        for line in self.p.stdout:
            msg = json.loads(line)
            if msg.get("id") == self.id:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message"))
                return msg.get("result", {})
        raise RuntimeError("MCP server closed")

    def call(self, tool, arguments):
        """The tool's text content; "ERROR: ..." on failure."""
        try:
            r = self.request("tools/call", {"name": tool, "arguments": arguments})
        except Exception as e:  # noqa: BLE001
            return f"ERROR: {e}"
        text = "\n".join(c.get("text", "") for c in r.get("content", []) if c.get("type") == "text")
        return ("ERROR: " if r.get("isError") else "") + text

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=5)
