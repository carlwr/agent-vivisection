#!/usr/bin/env python3
"""rig runner adapter: OpenAI Codex CLI — auth, tools, outputs: its README."""
import base64
import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import runner
from runner import Usage, last, select, total
from session import TurnDir, jsonl

KEY, LOGIN = "OPENAI_API_KEY", "CODEX_AUTH_JSON"
# the API's, and ChatGPT's — why: README
HOSTS = ["api.openai.com", "chatgpt.com", "ab.chatgpt.com", "auth.openai.com"]
ENDS = ("turn.completed", "turn.failed", "error")  # a turn's last event
# a login this old is refused: codex would refresh it (README)
STALE_S = 7 * 86400


def thread(turn):
    return turn.state / "codex-thread"


def login(turn):
    auth = Path.home() / ".codex/auth.json"
    if auth.exists():
        return
    if os.environ.get(KEY):
        subprocess.run(["codex", "login", "--with-api-key"],
                       input=os.environ[KEY], text=True,
                       capture_output=True, check=True)
        return
    seed = os.environ[LOGIN]
    check_fresh(json.loads(seed), turn.timeout)
    auth.parent.mkdir(exist_ok=True)
    auth.write_text(seed)
    auth.chmod(0o600)


def check_fresh(doc, timeout):
    """Refuse a login codex would refresh — README."""
    when = re.sub(r"(\.\d{6})\d+", r"\1", doc.get("last_refresh") or "")
    try:
        age = time.time() - datetime.fromisoformat(when).timestamp()
    except ValueError:
        age = None
    exp = token_exp((doc.get("tokens") or {}).get("access_token") or "")
    if age is not None and age > STALE_S or \
            exp is not None and exp < time.time() + timeout + 600:
        runner.die(f"{LOGIN}: the login is due for a refresh (last "
                   f"{when or 'unknown'}) — refresh it where it came from, "
                   "e.g. `codex login` again, then pass the new auth.json")


def token_exp(jwt):
    """A JWT's `exp`; None if it isn't one."""
    try:
        payload = jwt.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * 4))
        return float(claims["exp"])
    except (IndexError, ValueError, KeyError, TypeError):
        return None


def config(key, value):
    """A `-c` override; TOML values, which JSON strings and arrays are."""
    return ["-c", f"{key}={json.dumps(value)}"]


def command(turn: runner.Turn) -> list[str]:
    if turn.no_tools:
        runner.die("--no-tools unsupported (codex has no flag to drop its "
                   "shell)")
    login(turn)
    cmd = ["codex", "exec"]
    if turn.cont:
        cmd += ["resume", thread(turn).read_text()]
    # The container is the sandbox: codex's own (bubblewrap) needs
    # privileges containers lack. Web search off: README.
    cmd += ["--model", turn.model, "--json", "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            *config("web_search", "disabled"),
            *config("cli_auth_credentials_store", "file"),
            "--output-last-message", str(turn.out.final)]
    for name, server in turn.mcp.items():
        cmd += config(f"mcp_servers.{name}.command", server.command)
        cmd += config(f"mcp_servers.{name}.args", server.args)
    if turn.system_prompt:  # replaces the base instructions only
        cmd += config("model_instructions_file", str(turn.system_prompt))
    return cmd + turn.extra + ["--", turn.prompt]


COUNTS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
          "output_tokens", "reasoning_output_tokens")


def this_turn(done, turn):
    """This turn's usage: `turn.completed` reports the thread's running
    totals (README) — the previous turn's, kept in the state dir,
    are subtracted."""
    kept = turn.state / "codex-usage.json"
    now = {k: total(done, k) for k in COUNTS}
    before = (json.loads(kept.read_text())
              if turn.cont and kept.exists() else {})
    if done:  # a turn without one leaves the totals where they were
        kept.write_text(json.dumps(now))
    return {k: max(0, now[k] - before.get(k, 0)) for k in COUNTS}


def collect(events: list[Any], turn: runner.Turn
            ) -> tuple[str | None, Usage]:
    started = select(events, type="thread.started")
    if started and not turn.cont:
        thread(turn).write_text(started[0]["thread_id"])
    completed = select(events, type="turn.completed")
    done = [e.get("usage") or {} for e in completed]
    used = this_turn(done, turn)
    # cached and cache-write input are parts of input here, not additions
    cached = used["cached_input_tokens"]
    written = used["cache_write_input_tokens"]
    reports_writes = any("cache_write_input_tokens" in u for u in done)
    out = turn.out.final  # codex writes it: --output-last-message
    final = out.read_text() if out.exists() else ""
    return final, Usage(
        model=turn.model,
        input_tokens=used["input_tokens"] - cached - written,
        output_tokens=used["output_tokens"],
        cache_read_tokens=cached,
        cache_write_tokens=written if reports_writes else None,
        reasoning_tokens=used["reasoning_output_tokens"],
        stop=last([e["type"] for e in events if e.get("type") in ENDS]),
    )


def commands(td: TurnDir[Path]) -> runner.Commands:
    for e in jsonl(td.transcript):
        it = e.get("item") or {}
        if e.get("type") == "item.completed" and \
                it.get("type") == "command_execution":
            yield it.get("command", ""), it.get("exit_code")


# the package, not the bare binary: the shell tool needs its sibling helpers
INSTALL = """\
d=$HOME/.local/share/codex
mkdir -p "$d"
curl -fsSL "$UPSTREAM/codex-package-$(uname -m)-unknown-linux-musl.tar.gz" \\
  | tar -xz -C "$d" --exclude=codex-resources/voice
ln -s "$d/bin/codex" ~/.local/bin/
"""

RUNNER = runner.Runner(
    credentials=[[KEY, LOGIN]], hosts=HOSTS, version=["codex", "--version"],
    install=runner.Install(
        upstream="https://github.com/openai/codex/releases/latest/download",
        script=INSTALL),
    turn=runner.cli(command, collect), commands=commands)

if __name__ == "__main__":
    runner.main(RUNNER)
