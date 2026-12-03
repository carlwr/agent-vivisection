#!/usr/bin/env python3
"""rig runner adapter: opencode CLI — credentials, pass-through, caveats:
its README."""
import argparse
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import runner
from runner import Usage, dig, first, last, select, total
from session import TurnDir, jsonl

# by the model's `provider/` prefix (README): the egress filter's host, the
# key the provider's SDK reads
PROVIDERS = {
    "deepseek": ("api.deepseek.com", ["DEEPSEEK_API_KEY"]),
    "anthropic": ("api.anthropic.com", ["ANTHROPIC_API_KEY"]),
    "openai": ("api.openai.com", ["OPENAI_API_KEY"]),
    "google": ("generativelanguage.googleapis.com",
               ["GOOGLE_GENERATIVE_AI_API_KEY"]),
    "opencode": ("opencode.ai", []),  # free models: no key
}
CATALOG = "models.opencode.ai"


def provider(model):
    return PROVIDERS.get(model.partition("/")[0])


def hosts(model):
    p = provider(model)
    return [CATALOG, *([p[0]] if p else [])]


def credentials(model):
    p = provider(model)
    return p[1] if p else []


def session(turn):
    return turn.state / "opencode-session"


def agent(turn, tools):
    """`run`'s agent config: system prompt and tools."""
    build = {}
    if turn.system_prompt:
        build["prompt"] = turn.system_prompt.read_text()
    if turn.no_tools:
        build["tools"] = {"*": False}
    elif tools:  # the listed built-ins, plus every MCP server's tools
        build["tools"] = {"*": False,
                          **dict.fromkeys(tools.split(","), True),
                          **{f"{name}_*": True for name in turn.mcp}}
    return build


def variants(listing: str, model: str) -> list[str] | None:
    """In `opencode models --verbose`'s listing: each model's id, then its
    JSON; None: not listed."""
    at = ("\n" + listing).find(f"\n{model}\n")
    if at < 0:
        return None
    meta, _ = json.JSONDecoder().raw_decode(
        listing[at + len(model):].lstrip())
    return list(meta.get("variants") or {})


def check_variant(model: str, level: str) -> None:
    """opencode runs an unknown level, unwarned."""
    listing = subprocess.run(
        ["opencode", "models", model.partition("/")[0], "--verbose"],
        capture_output=True, text=True, timeout=120).stdout
    known = variants(listing, model)
    if known is None:
        runner.die(f"--variant: {model} not in `opencode models`")
    if level not in known:
        runner.die(f"--variant {level}: not one of {model}'s: "
                   f"{', '.join(known) or 'none'}")


def command(turn: runner.Turn) -> list[str]:
    p = argparse.ArgumentParser(prog="opencode adapter", allow_abbrev=False)
    p.add_argument("--tools")
    p.add_argument("--variant")
    own, extra = p.parse_known_args(turn.extra)
    if own.variant is not None:
        check_variant(turn.model, own.variant)
        extra = ["--variant", own.variant, *extra]
    # MCP servers, system prompt, tools: a config file outside the AUT's
    # work dir (README).
    mcp = {name: {"type": "local", "command": s.argv, "enabled": True}
           for name, s in turn.mcp.items()}
    config = turn.state / "opencode.json"
    config.write_text(json.dumps({"mcp": mcp,
                                  "agent": {"build": agent(turn, own.tools)}}))
    os.environ["OPENCODE_CONFIG"] = str(config)
    # --pure: no external plugins. --auto: approve tool calls. Unknown flags
    # parse silently: README.
    cmd = ["opencode", "run", "--pure", "--auto", "--model", turn.model,
           "--format", "json", "--dir", str(runner.WORK)]
    if turn.cont:
        cmd += ["--session", session(turn).read_text()]
    return cmd + extra + ["--", turn.prompt]


def collect(events: list[Any], turn: runner.Turn
            ) -> tuple[str | None, Usage]:
    sid = first(e["sessionID"] for e in events if e.get("sessionID"))
    if sid and not turn.cont:
        session(turn).write_text(sid)
    texts = [dig(e, "part", "text") or "" for e in select(events, type="text")]
    steps = [e.get("part") or {} for e in select(events, type="step_finish")]
    return last(texts, ""), Usage(
        model=turn.model,
        input_tokens=total(steps, "tokens", "input"),
        # opencode counts reasoning apart from output; Usage's includes it
        output_tokens=(total(steps, "tokens", "output")
                       + total(steps, "tokens", "reasoning")),
        cache_read_tokens=total(steps, "tokens", "cache", "read"),
        cache_write_tokens=total(steps, "tokens", "cache", "write"),
        reasoning_tokens=total(steps, "tokens", "reasoning"),
        cost_usd=total(steps, "cost"),
        model_calls=len(steps),
        stop=last(steps, {}).get("reason"),
    )


def commands(td: TurnDir[Path]) -> runner.Commands:
    for e in jsonl(td.transcript):
        part = e.get("part") or {}
        if e.get("type") == "tool_use" and part.get("tool") == "bash":
            state = part.get("state") or {}
            yield ((state.get("input") or {}).get("command", ""),
                   (state.get("metadata") or {}).get("exit"))


# its installer's dir is fixed: ~/.opencode/bin
INSTALL = """\
curl -fsSL "$UPSTREAM" | bash -s -- --no-modify-path
ln -s ~/.opencode/bin/opencode ~/.local/bin/
"""

RUNNER = runner.Runner(
    credentials=credentials, hosts=hosts, version=["opencode", "--version"],
    install=runner.Install(upstream="https://opencode.ai/install",
                           script=INSTALL),
    turn=runner.cli(command, collect), commands=commands)

if __name__ == "__main__":
    runner.main(RUNNER)
