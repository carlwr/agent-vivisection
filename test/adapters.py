#!/usr/bin/env python3
"""Adapter self-test, offline — no docker, no model, seconds: the agent-CLI
adapters' `collect` against recorded turns, and the deepseek-api adapter's
agent loop against a scripted API.

Also: each runner dir's RUNNER; each adapter's auth choice, and --info's
credential names and API hosts; opencode's --variant check; scripts/commands.py,
summarize.py's bypass reading each runner's transcripts.

Fixtures: fixtures/<runner>/turn-N/, recorded turns as the rig copied them
out — the transcript, and final.txt and usage.json as the adapter made them.
Re-record after a runner's transcript format changes: a cheap 2-turn
session, the second turn continuing the first, with test/tool and
test/mcp-server.py as its tools; keep each turn's transcript.jsonl, final.txt
and usage.json.

Usage: adapters.py
"""
import base64
import email.message
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from unittest import mock

T = Path(__file__).resolve().parent
RIG = T.parent / "skills" / "agent-vivisection" / "rig"
SCRIPTS = RIG.parent / "scripts"
sys.path.insert(0, str(RIG / "lib"))  # the modules below
import floor  # noqa: F401
import runner
from session import SessionDir, TurnDir, read_json

fails = []


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what)
    if not ok:
        fails.append(what)


def script(path, name):
    """A script as a module; its main left unrun."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader  # a .py path given
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def adapter(name):
    """runners/NAME/adapter.py as a module."""
    return script(RIG / "runners" / name / "adapter.py", f"{name}_adapter")


commands = script(SCRIPTS / "commands.py", "commands")
summarize = script(SCRIPTS / "summarize.py", "summarize")


def runners(tmp):
    """Each runner dir: an adapter defining RUNNER, and a README; a module
    without one refused, by its path."""
    found = sorted(runner.RUNNERS.glob("*/adapter.py"))
    check(len(found) >= 4
          and all(isinstance(runner.load(a), runner.Runner)
                  and (a.parent / "README.md").is_file() for a in found),
          "runners/*: adapter.py defines RUNNER; README.md beside it")
    bare = tmp / "bare" / "adapter.py"
    bare.parent.mkdir(parents=True)
    bare.write_text("RUNNER = {}\n")
    try:
        runner.load(bare)
        refused = ""
    except TypeError as e:
        refused = str(e)
    check(str(bare) in refused, "an adapter without a Runner: TypeError, "
          "naming it")


def recorded(tmp):
    """Each recorded turn's transcript yields its final.txt and usage.json."""
    for fixture in sorted((T / "fixtures").iterdir()):
        name = fixture.name
        collect = adapter(name).collect
        state = tmp / name / ".state"
        state.mkdir(parents=True)
        for n, td in enumerate(SessionDir(fixture).turns(), 1):
            out = TurnDir(tmp / name / td.path.name)
            shutil.copytree(td.path, out.path)
            expected = read_json(td.usage)
            turn = runner.Turn(
                model=expected["model"], prompt="", out=out, state=state,
                timeout=60, cont=n > 1, no_tools=False, system_prompt=None,
                mcp={}, extra=[])
            final, usage = collect(list(runner.events(turn)), turn)
            check((final or "") == td.final.read_text()
                  and asdict(usage) == expected,
                  f"{name} {td.path.name}: final.txt and usage.json "
                  "reproduced")
        read = adapter(name).RUNNER.commands
        ran = [c for td in SessionDir(fixture).turns()
               for c in (read(td) if read else [])]
        check(any("tool" in command for command, _ in ran)
              and all(isinstance(code, int) for _, code in ran),
              f"{name}: its reader finds the recorded turns' commands, "
              "their exit statuses")


def dispatch(tmp):
    """commands.py: a session's commands by its runner's reader; none for a
    runner given by path."""
    printed = {}
    for name in ("claude", str(T / "adapter.py")):
        sdir = SessionDir(tmp / str(len(printed)))
        shutil.copytree(T / "fixtures" / "claude", sdir.path)
        sdir.record.write_text(json.dumps({"runner": name}))
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            commands.main([str(sdir.path)])
        printed[name] = [json.loads(line)
                         for line in buf.getvalue().splitlines()]
    check(printed["claude"] and all(r["runner"] == "claude"
                                    and r["session"] == str(tmp / "0")
                                    for r in printed["claude"])
          and printed[str(T / "adapter.py")] == [],
          "commands.py: by the session's runner, labelled by its dir; none "
          "for one by path")


def bypassed(tmp):
    """summarize's bypass: a recorded command calling the tool by name goes
    through the shim; rewritten to its real binary's path, it bypasses it;
    a runner by path: unread."""
    tools = {"tool": {"kind": "tool", "source": "/host/tool"}}
    for fixture in sorted((T / "fixtures").iterdir()):
        td = TurnDir(tmp / fixture.name)
        shutil.copytree(fixture / "turn-1", td.path)
        session = {"runner": fixture.name, "tools": tools}
        named = summarize.bypass(session, td)
        text = td.transcript.read_text()
        td.transcript.write_text(text.replace("tool 0 hello",
                                              "/opt/rig/tools/tool 0 hello"))
        check(named == {} and summarize.bypass(session, td) == {"tool": 1}
              and summarize.bypass({**session, "runner": str(T / "adapter.py")},
                                   td) is None,
              f"{fixture.name}: bypass counts a call by the real path, not "
              "by name")


def reply(content="", calls=(), reasoning=None, hit=0, miss=0, out=0):
    """A chat-completions response; calls: (id, function, arguments)."""
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning:
        msg["reasoning_content"] = reasoning
    if calls:
        msg["tool_calls"] = [
            {"id": i, "type": "function",
             "function": {"name": f, "arguments": json.dumps(args)}}
            for i, f, args in calls]
    return {"model": "deepseek-resolved",
            "choices": [{"message": msg,
                         "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": hit + miss, "completion_tokens": out,
                      "prompt_cache_hit_tokens": hit,
                      "prompt_cache_miss_tokens": miss,
                      "completion_tokens_details": {"reasoning_tokens": 1}}}


def http_error(code, body=b""):
    return urllib.error.HTTPError("https://api", code, "scripted",
                                  email.message.Message(), io.BytesIO(body))


class Api:
    """A scripted API: each request answered by the next of `script` — a
    response, or an exception to raise. Request bodies kept."""

    def __init__(self, *script):
        self.script, self.requests = list(script), []

    def urlopen(self, req, timeout):
        self.requests.append(json.loads(req.data))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return io.BytesIO(json.dumps(step).encode())


def deepseek_api_turn(tmp, api, n=1, extra=()):
    """Run the deepseek-api adapter's main against `api` as turn n of the
    session in tmp; its exit code and out dir. MCP: test/mcp-server.py as
    `echo`."""
    out = TurnDir.of(tmp / "out", n)
    prompt, mcp, work = tmp / "prompt.txt", tmp / "mcp.json", tmp / "work"
    work.mkdir(parents=True, exist_ok=True)
    prompt.write_text("go")
    mcp.write_text(json.dumps({"echo": {"command": sys.executable,
                                        "args": [str(T / "mcp-server.py")]}}))
    argv = ["adapter", "--model", "deepseek-test", "--prompt-file", prompt,
            "--out-dir", out.path, "--mcp", mcp, "--timeout", "60",
            *(["--continue"] if n > 1 else []), "--", "--retries", "1",
            *extra]
    with mock.patch.object(sys, "argv", list(map(str, argv))), \
            mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}), \
            mock.patch.object(runner, "WORK", work), \
            mock.patch("urllib.request.urlopen", api.urlopen), \
            mock.patch("time.sleep"), \
            mock.patch("sys.stderr", io.StringIO()):  # its error reports
        r = adapter("deepseek-api").RUNNER
        rc = r.turn(runner.receive(r))
    return rc, out


def deepseek_api(tmp):
    """The deepseek-api agent loop: tool calls routed and answered, usage
    summed, the conversation kept across turns, errors retried if
    transient."""
    api = Api(reply(reasoning="plan", hit=64, miss=36, out=20, calls=[
                  ("c1", "bash", {"command": "printf hi"}),
                  ("c2", "echo__echo", {"text": "yo"}),
                  ("c3", "nope", {}),
                  ("c4", "bash", {"command": r"printf '\267x'"})]),
              reply("done", hit=128, miss=22, out=10))
    rc, out = deepseek_api_turn(tmp, api)
    log = read_json(out.path / "transcript.json")
    check(rc == 0 and out.final.read_text() == "done", "answer: exit 0, final")
    read = adapter("deepseek-api").RUNNER.commands
    check(list(read(out)) == [("printf hi", 0), (r"printf '\267x'", 0)],
          "its reader: the transcript's bash commands")
    functions = [f["function"]["name"] for f in api.requests[0]["tools"]]
    check(functions == ["bash", "echo__echo", "echo__env", "echo__exit"],
          "functions: bash, MCP tools as <server>__<tool>")
    check([r["content"] for r in log[0]["tool_results"]]
          == ["hi", "yo", "ERROR: unknown tool 'nope'", "\ufffdx"],
          "tool calls routed: bash, MCP, unknown; non-UTF-8 output replaced")
    sent = api.requests[1]["messages"]
    check([m["role"] for m in sent] == ["user", "assistant"] + ["tool"] * 4
          and sent[1]["reasoning_content"] == "plan"
          and [m["tool_call_id"] for m in sent[2:]] == ["c1", "c2", "c3", "c4"],
          "results back: the assistant turn echoed, a tool message per call")
    check(read_json(out.usage) == {
              "model": "deepseek-resolved", "input_tokens": 58,
              "output_tokens": 30, "cache_read_tokens": 192,
              "cache_write_tokens": None, "reasoning_tokens": 2,
              "cost_usd": None, "model_calls": 2, "stop": "answer"},
          "usage.json: summed, cache hit/miss split")

    api = Api(http_error(503), reply("again"))
    rc, out = deepseek_api_turn(tmp, api, n=2)
    sent = api.requests[1]["messages"]
    check(rc == 0 and len(api.requests) == 2
          and out.final.read_text() == "again" and len(sent) == 8
          and sent[-1] == {"role": "user", "content": "go"},
          "--continue: the conversation so far; a 503 retried")

    api = Api(reply(calls=[("c1", "bash", {"command": "true"})]),
              reply("late", hit=5, miss=5, out=3))
    rc, out = deepseek_api_turn(tmp / "wrap", api,
                                extra=["--max-rounds", "1", "--wrap-up"])
    last = api.requests[1]
    check(rc == 0 and out.final.read_text() == "late"
          and last["tool_choice"] == "none"
          and last["messages"][-1]["role"] == "user"
          and read_json(out.usage)["stop"] == "wrap_up"
          and read_json(out.usage)["model_calls"] == 2,
          "--wrap-up: at the round cap, one tools-off call; stop wrap_up")

    api = Api(reply(calls=[("c1", "bash", {"command": "printf x; exit 3"}),
                           ("c2", "bash", {"command": " "})]),
              reply("ok"))
    rc, out = deepseek_api_turn(tmp / "commands", api)
    check(list(read(out)) == [("printf x; exit 3", 3), (" ", None)],
          "its reader: an exit status; none for the adapter's own ERROR")

    api = Api(http_error(400, b'{"error": {"message": "unknown variant"}}'))
    rc, out = deepseek_api_turn(tmp / "fresh", api)
    check(rc == 1 and len(api.requests) == 1
          and read_json(out.usage)["stop"] == "api_error"
          and "unknown variant" in out.stderr.read_text(),
          "a 400: not retried, its body in stderr.txt; stop api_error, "
          "exit 1")


def plain_turn(tmp, model="m"):
    out = TurnDir(tmp / "turn-1")
    state = tmp / ".state"
    for d in (out.path, state):
        d.mkdir(parents=True, exist_ok=True)
    return runner.Turn(model=model, prompt="p", out=out, state=state,
                       timeout=60, cont=False, no_tools=False,
                       system_prompt=None, mcp={}, extra=[])


def info(r, model):
    """--info's JSON, as `runner.receive` prints it; the version not run."""
    buf = io.StringIO()
    argv = ["adapter", "--info", "--model", model]
    with mock.patch.object(sys, "argv", argv), \
            mock.patch.object(sys, "stdout", buf):
        try:
            runner.receive(replace(r, version="v"))
        except SystemExit:
            pass
    return json.loads(buf.getvalue())


def jwt(exp):
    body = json.dumps({"exp": exp}).encode()
    return "h." + base64.urlsafe_b64encode(body).decode().rstrip("=") + ".s"


def auth(tmp):
    claude, codex, opencode = (adapter(n) for n in
                               ("claude", "codex", "opencode"))
    unset = {claude.KEY: "", claude.TOKEN: "", codex.KEY: "",
             codex.LOGIN: "", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "",
             "DISABLE_AUTOUPDATER": ""}
    with mock.patch.dict(os.environ, {**unset, claude.KEY: "k"}):
        keyed = claude.command(plain_turn(tmp / "c1"))
        pinned = os.environ["DISABLE_AUTOUPDATER"]
    with mock.patch.dict(os.environ, {**unset, claude.TOKEN: "t"}):
        tokened = claude.command(plain_turn(tmp / "c2"))
        memory = os.environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"]
    check("--bare" in keyed and "--bare" not in tokened and memory == "1"
          and pinned == "1",
          "claude: an API key runs --bare; a token without, auto-memory off; "
          "the autoupdater off")

    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.123456789Z", time.gmtime(now))
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 8 * 86400))
    fresh = {"last_refresh": stamp,
             "tokens": {"access_token": jwt(now + 86400)}}
    stale = [{**fresh, "last_refresh": old},
             {**fresh, "tokens": {"access_token": jwt(now + 60)}}]
    refused = 0
    for doc in stale:
        try:
            codex.check_fresh(doc, 300)
        except SystemExit:
            refused += 1
    home = tmp / "home"
    home.mkdir()
    login = json.dumps(fresh)
    with mock.patch.dict(os.environ, {**unset, codex.LOGIN: login,
                                      "HOME": str(home)}):
        codex.login(plain_turn(tmp / "x1"))
    written = home / ".codex/auth.json"
    check(refused == 2 and written.read_text() == login
          and written.stat().st_mode & 0o777 == 0o600,
          "codex: a ChatGPT login copied in; one due for refresh refused")

    shown = info(claude.RUNNER, "haiku")
    routed = info(opencode.RUNNER, "deepseek/deepseek-flash")
    free = info(opencode.RUNNER, "opencode/big-pickle")
    check(shown["env"] == [[claude.KEY, claude.TOKEN]]
          and shown["hosts"] == ["api.anthropic.com"]
          and routed["hosts"] == ["models.opencode.ai", "api.deepseek.com"]
          and routed["env"] == ["DEEPSEEK_API_KEY"] and free["env"] == [],
          "--info: credential alternatives; API hosts, keys, by model")
    own = info(adapter("deepseek-api").RUNNER, "deepseek-chat")
    check(shown["install"] == runner.digest(claude.RUNNER.install)
          and len(shown["install"]) == 64 and own["install"] is None,
          "--info: the Install's digest; none for a runner without")


def opencode_variant(tmp):
    oc = adapter("opencode")
    listing = "".join(f"deepseek/{m}\n{json.dumps(meta, indent=2)}\n"
                      for m, meta in [("a", {"variants": {"low": {},
                                                          "max": {}}}),
                                      ("b", {})])
    check(oc.variants(listing, "deepseek/a") == ["low", "max"]
          and oc.variants(listing, "deepseek/b") == []
          and oc.variants(listing, "deepseek/c") is None,
          "opencode: a model's variants, from its listing")
    listed = mock.Mock(return_value=mock.Mock(stdout=listing))
    cmds = {}
    with mock.patch.object(oc.subprocess, "run", listed), \
            mock.patch.dict(os.environ):
        for level in ("max", "high"):
            turn = replace(plain_turn(tmp / level, "deepseek/a"),
                           extra=["--variant", level])
            try:
                cmds[level] = oc.command(turn)
            except SystemExit:
                cmds[level] = None
    cmd = cmds["max"] or []
    check(cmds["high"] is None and "--variant" in cmd
          and cmd[cmd.index("--variant") + 1] == "max",
          "opencode: --variant passed on; one not the model's refused")


def digests():
    """digest(): equal Installs alike; any field changed, another."""
    i = runner.Install(upstream="u", script="s", apt=("a",))
    changed = [replace(i, upstream="u2"), replace(i, script="s2"),
               replace(i, apt=())]
    same = runner.Install(upstream="u", script="s", apt=("a",))
    check(runner.digest(i) == runner.digest(same)
          and len({runner.digest(x) for x in [i, *changed]}) == 4
          and runner.digest(None) is None,
          "digest: an Install's fields, all of them")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="rig-adapters-") as d:
        runners(Path(d) / "runners")
        recorded(Path(d) / "recorded")
        dispatch(Path(d) / "dispatch")
        bypassed(Path(d) / "bypassed")
        deepseek_api(Path(d) / "deepseek-api")
        auth(Path(d) / "auth")
        opencode_variant(Path(d) / "opencode-variant")
        digests()
    print(f"{len(fails)} failed" if fails else "all passed")
    sys.exit(1 if fails else 0)
