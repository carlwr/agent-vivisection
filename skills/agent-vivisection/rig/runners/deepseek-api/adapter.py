#!/usr/bin/env python3
"""rig runner adapter: Deepseek chat-completions API direct, its own agent
loop (stdlib only) — why, its tools, knobs and stop values: its README.

`bash` runs under $SHELL (as agent CLIs do), so tools under test resolve on
PATH. Transcript: TRANSCRIPT, one entry per model call.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import runner
from runner import Usage, dig
from session import TurnDir, read_json

API_HOST = "api.deepseek.com"
API = f"https://{API_HOST}/v1/chat/completions"
KEY = "DEEPSEEK_API_KEY"
CLIP = 16000  # tool-result bytes returned to the model
TRANSCRIPT = "transcript.json"  # in the turn's out dir
# usage.json's stop: why the model calls stopped (README)
Stop = Literal["answer", "wrap_up", "round_cap", "deadline", "api_error",
               "interrupted"]
EXIT: dict[Stop, int] = {"answer": 0, "wrap_up": 0, "round_cap": 0,
                         "deadline": runner.TIMED_OUT}
WRAP_UP = ("Tool-call limit reached: no more tools. Give your final answer "
           "now, from what you have.")


def exit_code(stop: Stop, sig: int | None) -> int:
    """The adapter's: 128 + a stop signal's number, if one came; else by
    `stop` — 1 for a failure."""
    return 128 + sig if sig else EXIT.get(stop, 1)


def function(name: str, description: str,
             parameters: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": parameters or {"type": "object", "properties": {}}}}


BASH = function(
    "bash",
    "Run a single shell command and return its stdout (truncated to "
    f"{CLIP // 1000} KB). "
    "stderr is appended after a [stderr] header. "
    "The command may invoke any CLI on PATH.",
    {"type": "object", "properties": {"command": {"type": "string"}},
     "required": ["command"]})


def options(extra: list[str]) -> argparse.Namespace:
    """Pass-through options: the adapter's knobs."""
    p = argparse.ArgumentParser(prog="deepseek-api adapter")
    p.add_argument("--reasoning-effort", metavar="LEVEL",
                   help="sent as is (README)")
    p.add_argument("--max-rounds", type=int, default=20)
    p.add_argument("--wrap-up", action="store_true",
                   help="at the round cap, one more call, tools off "
                   "(README)")
    p.add_argument("--timeout-per-call", type=int, default=180)
    p.add_argument("--retries", type=int, default=2,
                   help="on transient HTTP errors")
    return p.parse_args(extra)


def bash(command: str) -> str:
    if not command.strip():
        return "ERROR: empty command"
    # a session of its own: cut short, all its processes are stopped
    with subprocess.Popen(command, shell=True,
                          executable=os.environ.get("SHELL", "/bin/sh"),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace", cwd=runner.WORK,
                          stdin=subprocess.DEVNULL,
                          start_new_session=True) as p:
        try:
            out, err = p.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            runner.stop_group(p)
            return "ERROR: command timed out"
        except runner.Interrupted:
            runner.stop_group(p)
            raise
    status = f"[exit={p.returncode}]\n" if p.returncode else ""
    stderr = f"\n[stderr]\n{err}" if err else ""
    return status + out + stderr


def function_name(server: str, tool: str) -> str:
    """`<server>__<tool>`, in the API's function-name alphabet and length."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", f"{server}__{tool}")[:64]


class Tools:
    """The model's tools, as API functions, and their dispatch."""

    def __init__(self, turn: runner.Turn):
        self.bash = not turn.no_tools
        self.functions: list[dict[str, Any]] = [BASH] if self.bash else []
        # function name -> (MCP client, its tool's name)
        self.routes: dict[str, tuple[runner.Mcp, str]] = {}
        self.clients: list[runner.Mcp] = []
        for server, spec in turn.mcp.items():
            client = runner.Mcp(spec)
            self.clients.append(client)
            for tool in client.tools:
                name = function_name(server, tool["name"])
                self.routes[name] = (client, tool["name"])
                self.functions.append(function(
                    name, tool.get("description", ""), tool.get("inputSchema")))

    def call(self, name: str, arguments: Any) -> str:
        if name in self.routes:
            client, tool = self.routes[name]
            return client.call(tool, arguments)
        if name == "bash" and self.bash:
            return bash(arguments.get("command") or "")
        return f"ERROR: unknown tool '{name}'"

    def run(self, calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The model's tool calls run: a result per call."""
        results = []
        for c in calls:
            try:
                text = self.call(c["function"]["name"], arguments(c))
            except Exception as e:  # a tool's failure is the model's to see
                text = f"ERROR: {type(e).__name__}: {e}"
            results.append({"id": c["id"], "content": text[:CLIP]})
        return results

    def close(self) -> None:
        for client in self.clients:
            client.close()


def reason(e: BaseException) -> str:
    """An API call's failure, as a line: an HTTP error with its body's head
    — the API's account of a refusal (an unknown model, a bad value)."""
    if not isinstance(e, urllib.error.HTTPError):
        return str(e)
    try:
        body = e.read(500).decode("utf-8", "replace").strip()
    except Exception:  # unreadable: the status alone
        body = ""
    return f"{e}: {body}" if body else str(e)


def reporter(path: Path) -> Callable[[str], None]:
    """Error lines: on stderr, and appended to the turn's stderr.txt."""
    def report(line: str) -> None:
        print(line, file=sys.stderr)
        with open(path, "a") as f:
            f.write(line + "\n")
    return report


def transient(e: BaseException) -> bool:
    """Worth a retry: a network error, a timeout, or HTTP 429 / 5xx."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or e.code >= 500
    return isinstance(e, OSError)


def poster(key: str, opts: argparse.Namespace, deadline: float
           ) -> Callable[[dict[str, Any]], Any]:
    """POST a request body, the JSON response back; transient errors retried
    with backoff, within the turn's deadline."""
    headers = {"Authorization": f"Bearer {key}",
               "Content-Type": "application/json"}

    def post(body: dict[str, Any]) -> Any:
        for attempt in range(opts.retries + 1):
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("turn deadline")
            req = urllib.request.Request(API, json.dumps(body).encode(),
                                         headers)
            timeout = min(opts.timeout_per_call, left)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.load(r)
            except OSError as e:
                if attempt == opts.retries or not transient(e):
                    raise
                time.sleep(2 ** attempt)

    return post


def reasoning_tokens(usage: dict[str, Any]) -> int:
    return dig(usage, "completion_tokens_details", "reasoning_tokens") or 0


@dataclass
class Tally:
    """A turn's usage, summed over its model calls."""

    model: str | None = None  # the API's echo, the last one's
    input_tokens: int = 0  # cache misses
    cache_read_tokens: int = 0  # cache hits
    output_tokens: int = 0
    reasoning_tokens: int = 0
    model_calls: int = 0

    def add(self, resp: dict[str, Any]) -> None:
        u = resp.get("usage") or {}
        self.model = resp.get("model") or self.model
        self.input_tokens += u.get("prompt_cache_miss_tokens") or 0
        self.cache_read_tokens += u.get("prompt_cache_hit_tokens") or 0
        self.output_tokens += u.get("completion_tokens") or 0
        self.reasoning_tokens += reasoning_tokens(u)
        self.model_calls += 1

    def usage(self, stop: Stop) -> Usage:
        return Usage(model=self.model, input_tokens=self.input_tokens,
                     output_tokens=self.output_tokens,
                     cache_read_tokens=self.cache_read_tokens,
                     reasoning_tokens=self.reasoning_tokens,
                     model_calls=self.model_calls, stop=stop)


def entry(i: int, choice: dict[str, Any], usage: dict[str, Any]
          ) -> dict[str, Any]:
    """A model call, as the transcript records it."""
    msg = choice["message"]
    calls = msg.get("tool_calls") or []
    return {
        "round": i,
        "content": msg.get("content"),
        "reasoning_content": msg.get("reasoning_content"),
        "finish_reason": choice.get("finish_reason"),
        "tool_calls": [{"id": c["id"], **c["function"]} for c in calls],
        "usage": {"prompt_tokens": usage.get("prompt_tokens"),
                  "completion_tokens": usage.get("completion_tokens"),
                  "reasoning_tokens": reasoning_tokens(usage)},
    }


def echo(msg: dict[str, Any]) -> dict[str, Any]:
    """The assistant message as the API takes it back: `content` a string
    (even empty), `tool_calls` verbatim, `reasoning_content` after thinking
    (else 400)."""
    back = {"role": "assistant", "content": msg.get("content") or ""}
    if msg.get("reasoning_content"):
        back["reasoning_content"] = msg["reasoning_content"]
    if msg.get("tool_calls"):
        back["tool_calls"] = msg["tool_calls"]
    return back


def arguments(call: dict[str, Any]) -> Any:
    try:
        return json.loads(call["function"]["arguments"] or "{}")
    except ValueError:
        return {}


class Conversation:
    """A turn's model calls: each extends `messages` — the conversation, kept
    across turns — and `log`, the transcript; their usage tallied."""

    def __init__(self, model: str, messages: list[dict[str, Any]],
                 tools: "Tools", post: Callable[[dict[str, Any]], Any],
                 opts: argparse.Namespace, report: Callable[[str], None]):
        self.messages, self.tools, self.post, self.report = \
            messages, tools, post, report
        self.log: list[dict[str, Any]] = []
        self.tally = Tally()
        self.body: dict[str, Any] = {"model": model, "messages": messages}
        if tools.functions:
            self.body["tools"] = tools.functions
        if opts.reasoning_effort:
            self.body["reasoning_effort"] = opts.reasoning_effort

    def call(self, **body: Any) -> dict[str, Any]:
        """One model call, `body` overriding the turn's: its message. A
        malformed response raises before anything is recorded."""
        resp = self.post({**self.body, **body})
        choice = resp["choices"][0]
        record = entry(len(self.log), choice, resp.get("usage") or {})
        self.tally.add(resp)
        self.log.append(record)
        self.messages.append(echo(choice["message"]))
        return choice["message"]

    def rounds(self, max_rounds: int, deadline: float) -> tuple[str, Stop]:
        """Calls, each answered with its tool calls' results, until an
        answer, the round cap or the deadline: the answer, and why the calls
        stopped."""
        for _ in range(max_rounds):
            try:
                msg = self.call()
            except Exception as e:
                self.report(f"ERROR: API call failed: {reason(e)}")
                past = time.monotonic() >= deadline
                return "", "deadline" if past else "api_error"
            calls = msg.get("tool_calls") or []
            if not calls:
                return msg.get("content") or "", "answer"
            results = self.tools.run(calls)
            self.log[-1]["tool_results"] = results
            self.messages.extend({"role": "tool", "tool_call_id": r["id"],
                                  "content": r["content"]} for r in results)
            if time.monotonic() >= deadline:
                return "", "deadline"
        return "", "round_cap"

    def wrap_up(self) -> str | None:
        """At the round cap: one call with tools off (`tool_choice: none`)
        and a nudge to answer — the answer; None if that call fails."""
        self.messages.append({"role": "user", "content": WRAP_UP})
        try:
            msg = self.call(tool_choice="none")
        except Exception as e:
            self.report(f"ERROR: wrap-up call failed: {reason(e)}")
            return None
        return msg.get("content") or ""


def converse(conv: Conversation, opts: argparse.Namespace, deadline: float
             ) -> tuple[str, Stop, int | None]:
    """The turn's model calls, until an answer, the round cap, the deadline
    or a stop signal: the final answer, why the calls stopped, the stop
    signal if one came."""
    sig = None
    try:
        with runner.interruptible():
            final, stop = conv.rounds(opts.max_rounds, deadline)
    except runner.Interrupted as e:
        final, stop, sig = "", "interrupted", e.sig
    if stop == "round_cap" and opts.wrap_up and conv.tools.functions:
        answer = conv.wrap_up()
        if answer is not None:
            final, stop = answer, "wrap_up"
    return final, stop, sig


def history(turn: runner.Turn, saved: Path) -> list[dict[str, Any]]:
    """The conversation so far, plus this turn's prompt."""
    messages = []
    if turn.cont and saved.exists():
        messages = json.loads(saved.read_text())
    if not messages and turn.system_prompt:
        messages.append({"role": "system",
                         "content": turn.system_prompt.read_text()})
    messages.append({"role": "user", "content": turn.prompt})
    return messages


def take(turn: runner.Turn) -> int:
    opts = options(turn.extra)
    key = os.environ.get(KEY) or runner.die(f"{KEY} not set")
    deadline = time.monotonic() + turn.timeout
    saved = turn.state / "deepseek-messages.json"
    messages = history(turn, saved)
    post = poster(key, opts, deadline)
    tools = Tools(turn)
    conv = Conversation(turn.model, messages, tools, post, opts,
                        reporter(turn.out.stderr))
    try:
        final, stop, sig = converse(conv, opts, deadline)
    finally:
        tools.close()
    # an interrupted turn leaves the conversation as it was: its last
    # message may be tool calls without their results
    if sig is None:
        saved.write_text(json.dumps(messages))
    transcript = turn.out.path / TRANSCRIPT
    transcript.write_text(json.dumps(conv.log, indent=2, ensure_ascii=False))
    runner.finish(turn, final, conv.tally.usage(stop))
    return exit_code(stop, sig)


def commands(td: TurnDir[Path]) -> runner.Commands:
    for call in read_json(td.path / TRANSCRIPT, []):
        results = {r["id"]: r["content"]
                   for r in call.get("tool_results") or []}
        for c in call.get("tool_calls") or []:
            if c.get("name") != "bash":
                continue
            try:
                args = json.loads(c.get("arguments") or "{}")
            except ValueError:
                continue
            yield args.get("command", ""), bash_status(results.get(c.get("id")))


def bash_status(result: str | None) -> int | None:
    """A `bash` result's exit status: its `[exit=N]` head, else 0; None for
    no result, or the adapter's own ERROR (e.g. timed out)."""
    if result is None or result.startswith("ERROR: "):
        return None
    m = re.match(r"\[exit=(\d+)\]", result)
    return int(m[1]) if m else 0


RUNNER = runner.Runner(
    credentials=[KEY], hosts=[API_HOST],
    version="chat-completions API (stdlib adapter)", install=None,
    turn=take, commands=commands)

if __name__ == "__main__":
    runner.main(RUNNER)
