#!/usr/bin/env python3
"""rig runner adapter: Claude Code CLI — auth, tools, outputs: its README."""
import json
import os
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

import runner
from runner import Usage, first, last, select
from session import TurnDir, jsonl

KEY, TOKEN = "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"
HOSTS = ["api.anthropic.com"]


def command(turn: runner.Turn) -> list[str]:
    # --bare: no OAuth, hooks, CLAUDE.md discovery, auto-memory — on top of
    # the container, whose disk holds nothing for them anyway. A token turn
    # runs without it (README), auto-memory off by env.
    # --setting-sources and --strict-mcp-config: same, belt and braces.
    # --disable-slash-commands keeps bundled skills out of the AUT's prompt.
    if os.environ.get(KEY):
        bare = ["--bare"]
    else:
        bare = []
        os.environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    os.environ["DISABLE_AUTOUPDATER"] = "1"  # the image's build is the one run
    cmd = ["claude", "-p", *bare, "--model", turn.model,
           "--output-format", "stream-json", "--verbose",
           "--setting-sources", "", "--strict-mcp-config",
           "--disable-slash-commands",
           "--permission-mode", "bypassPermissions",
           "--tools", "" if turn.no_tools else "Bash,Read"]
    if turn.mcp:  # the rig's map is claude's mcpServers shape
        servers = {name: asdict(s) for name, s in turn.mcp.items()}
        cmd += ["--mcp-config", json.dumps({"mcpServers": servers})]
    if turn.system_prompt:
        cmd += ["--system-prompt-file", str(turn.system_prompt)]
    session = turn.state / "claude-session"
    if turn.cont:
        cmd += ["--resume", session.read_text()]
    else:
        session.write_text(str(uuid.uuid4()))
        cmd += ["--session-id", session.read_text()]
    # --tools is variadic: the prompt follows `--`
    return cmd + turn.extra + ["--", turn.prompt]


def turn_cost(cost, turn):
    """This turn's cost: `total_cost_usd` is the session's running total
    (README) — the previous total, kept in the state dir, is
    subtracted."""
    if cost is None:
        return None
    kept = turn.state / "claude-cost"
    before = float(kept.read_text()) if turn.cont and kept.exists() else 0.0
    kept.write_text(repr(cost))
    return max(0.0, cost - before)


def collect(events: list[Any], turn: runner.Turn
            ) -> tuple[str | None, Usage]:
    init = first(select(events, type="system", subtype="init"), {})
    result = last(select(events, type="result"), {})
    tokens = result.get("usage") or {}
    return result.get("result"), Usage(
        model=init.get("model"),
        input_tokens=tokens.get("input_tokens"),
        output_tokens=tokens.get("output_tokens"),
        cache_read_tokens=tokens.get("cache_read_input_tokens"),
        cache_write_tokens=tokens.get("cache_creation_input_tokens"),
        cost_usd=turn_cost(result.get("total_cost_usd"), turn),
        model_calls=result.get("num_turns"),
        stop=result.get("subtype"),
    )


def commands(td: TurnDir[Path]) -> runner.Commands:
    """Its Bash calls; exit: 1 for an error result, else 0 — the code itself
    is not kept."""
    calls, errors = [], {}
    for e in jsonl(td.transcript):
        content = (e.get("message") or {}).get("content")
        for c in content if isinstance(content, list) else []:
            if c.get("type") == "tool_use" and c.get("name") == "Bash":
                calls.append(c)
            elif c.get("type") == "tool_result":
                errors[c.get("tool_use_id")] = bool(c.get("is_error"))
    for c in calls:
        err = errors.get(c.get("id"))
        yield ((c.get("input") or {}).get("command", ""),
               None if err is None else int(err))


RUNNER = runner.Runner(
    credentials=[[KEY, TOKEN]], hosts=HOSTS, version=["claude", "--version"],
    install=runner.Install(upstream="https://claude.ai/install.sh",
                           script='curl -fsSL "$UPSTREAM" | bash -s latest'),
    turn=runner.cli(command, collect), commands=commands)

if __name__ == "__main__":
    runner.main(RUNNER)
