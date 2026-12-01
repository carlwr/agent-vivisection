#!/usr/bin/env python3
"""Self-test runner adapter: no model. The prompt is Python, run with `sh(cmd)`
(output of a shell command) and `mcp(server, tool, **args)` (a tool call via
the turn's servers) in scope, and `CONTRACT`: the rig's arguments as received.
Its stdout: final.txt."""
import json
import os
import pathlib
import sys
from dataclasses import asdict

import runner
from runner import Usage

PRELUDE = """\
import json, os, subprocess, sys
sys.path.insert(0, os.environ["RIG_TEST_LIB"])
import runner
CONTRACT = json.loads(os.environ["RIG_TEST_CONTRACT"])
_clients = {}
def sh(cmd):
    r = subprocess.run(cmd, shell=True, executable=os.environ["SHELL"],
                       capture_output=True, text=True)
    return r.stdout + r.stderr
def mcp(server, tool, **args):
    if server not in _clients:
        spec = runner.McpServer(**CONTRACT["mcp"][server])
        _clients[server] = runner.Mcp(spec)
    return _clients[server].call(tool, args)
"""


def command(turn):
    sp = turn.system_prompt
    os.environ["RIG_TEST_LIB"] = str(pathlib.Path(runner.__file__).parent)
    os.environ["RIG_TEST_CONTRACT"] = json.dumps({
        "continue": turn.cont, "no_tools": turn.no_tools, "extra": turn.extra,
        "mcp": {name: asdict(s) for name, s in turn.mcp.items()},
        "system_prompt": sp.read_text() if sp else None})
    return [sys.executable, "-c", PRELUDE + turn.prompt]


def collect(events, turn):
    final = turn.out.transcript.read_text()
    return final, Usage(model=turn.model, stop="done")


RUNNER = runner.Runner(
    credentials=[["RIG_TEST_SECRET", "RIG_TEST_ALT"]], hosts=[],
    version="self-test", install=None, turn=runner.cli(command, collect),
    commands=None)

if __name__ == "__main__":
    runner.main(RUNNER)
