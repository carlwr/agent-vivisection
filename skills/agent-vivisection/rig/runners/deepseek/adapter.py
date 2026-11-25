#!/usr/bin/env python3
"""rig runner adapter: Deepseek chat-completions API direct, its own agent
loop (stdlib only) — why, its tools, knobs and stop values: its README.

`bash` runs under $SHELL (as agent CLIs do), so tools under test resolve on
PATH. Transcript: transcript.json, one entry per model call.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import runner
from runner import Usage, dig

API = "https://api.deepseek.com/v1/chat/completions"
KEY = "DEEPSEEK_API_KEY"
CLIP = 16000  # tool-result bytes returned to the model
EXIT: dict[str | None, int] = {"answer": 0, "wrap_up": 0, "round_cap": 0,
        "deadline": runner.TIMED_OUT}  # interrupted: 128 + its signal; else 1
WRAP_UP = ("Tool-call limit reached: no more tools. Give your final answer "
           "now, from what you have.")


def function(name, description, parameters=None):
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


def options(extra):
    """Pass-through options: the adapter's knobs."""
    p = argparse.ArgumentParser(prog="deepseek adapter")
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


def bash(command):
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


def function_name(server, tool):
    """`<server>__<tool>`, in the API's function-name alphabet and length."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", f"{server}__{tool}")[:64]


class Tools:
    """The model's tools, as API functions, and their dispatch."""

    def __init__(self, turn):
        self.functions = [] if turn.no_tools else [BASH]
        self.routes = {}  # function name -> (MCP client, its tool's name)
        self.clients = []
        for server, spec in turn.mcp.items():
            client = runner.Mcp(spec)
            self.clients.append(client)
            for tool in client.tools:
                name = function_name(server, tool["name"])
                self.routes[name] = (client, tool["name"])
                self.functions.append(function(
                    name, tool.get("description", ""), tool.get("inputSchema")))

    def call(self, name, arguments):
        if name in self.routes:
            client, tool = self.routes[name]
            return client.call(tool, arguments)
        if name == "bash" and BASH in self.functions:
            return bash(arguments.get("command") or "")
        return f"ERROR: unknown tool '{name}'"

    def run(self, calls):
        """The model's tool calls run: a result per call."""
        results = []
        for c in calls:
            try:
                text = self.call(c["function"]["name"], arguments(c))
            except Exception as e:  # a tool's failure is the model's to see
                text = f"ERROR: {type(e).__name__}: {e}"
            results.append({"id": c["id"], "content": text[:CLIP]})
        return results

    def close(self):
        for client in self.clients:
            client.close()


def reason(e):
    """An API call's failure, as a line: an HTTP error with its body's head
    — the API's account of a refusal (an unknown model, a bad value)."""
    if not isinstance(e, urllib.error.HTTPError):
        return str(e)
    try:
        body = e.read(500).decode("utf-8", "replace").strip()
    except Exception:  # unreadable: the status alone
        body = ""
    return f"{e}: {body}" if body else str(e)


def reporter(path):
    """Error lines: on stderr, and appended to the turn's stderr.txt."""
    def report(line):
        print(line, file=sys.stderr)
        with open(path, "a") as f:
            f.write(line + "\n")
    return report


def transient(e):
    """Worth a retry: a network error, a timeout, or HTTP 429 / 5xx."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or e.code >= 500
    return isinstance(e, OSError)


def poster(key, opts, deadline):
    """POST a request body, the JSON response back; transient errors retried
    with backoff, within the turn's deadline."""
    headers = {"Authorization": f"Bearer {key}",
               "Content-Type": "application/json"}

    def post(body):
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


def reasoning_tokens(usage):
    return dig(usage, "completion_tokens_details", "reasoning_tokens") or 0


def add_usage(total, resp):
    """Add one response's usage into the turn's."""
    u = resp.get("usage") or {}
    total.model = resp.get("model") or total.model
    total.input_tokens += u.get("prompt_cache_miss_tokens") or 0
    total.cache_read_tokens += u.get("prompt_cache_hit_tokens") or 0
    total.output_tokens += u.get("completion_tokens") or 0
    total.reasoning_tokens += reasoning_tokens(u)


def entry(i, choice, usage):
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


def echo(msg):
    """The assistant message as the API takes it back: `content` a string
    (even empty), `tool_calls` verbatim, `reasoning_content` after thinking
    (else 400)."""
    back = {"role": "assistant", "content": msg.get("content") or ""}
    if msg.get("reasoning_content"):
        back["reasoning_content"] = msg["reasoning_content"]
    if msg.get("tool_calls"):
        back["tool_calls"] = msg["tool_calls"]
    return back


def arguments(call):
    try:
        return json.loads(call["function"]["arguments"] or "{}")
    except ValueError:
        return {}


def converse(model, messages, tools, post, opts, deadline, report):
    """Model calls, each extending `messages`, until an answer, the round
    cap, the deadline or a stop signal: the transcript, the final answer,
    the usage, the stop signal if one came."""
    log = []
    usage = Usage(input_tokens=0, output_tokens=0, cache_read_tokens=0,
                  reasoning_tokens=0)
    body = {"model": model, "messages": messages}
    if tools.functions:
        body["tools"] = tools.functions
    if opts.reasoning_effort:
        body["reasoning_effort"] = opts.reasoning_effort

    def rounds():
        """The final answer, and why the calls stopped."""
        for i in range(opts.max_rounds):
            try:
                resp = post(body)
            except Exception as e:
                report(f"ERROR: API call failed: {reason(e)}")
                past = time.monotonic() >= deadline
                return "", "deadline" if past else "api_error"
            add_usage(usage, resp)
            choice = resp["choices"][0]
            msg = choice["message"]
            log.append(entry(i, choice, resp.get("usage") or {}))
            messages.append(echo(msg))
            calls = msg.get("tool_calls") or []
            if not calls:
                return msg.get("content") or "", "answer"
            results = tools.run(calls)
            log[-1]["tool_results"] = results
            messages.extend({"role": "tool", "tool_call_id": r["id"],
                             "content": r["content"]} for r in results)
            if time.monotonic() >= deadline:
                return "", "deadline"
        return "", "round_cap"

    sig = None
    try:
        with runner.interruptible():
            final, usage.stop = rounds()
    except runner.Interrupted as e:
        final, usage.stop, sig = "", "interrupted", e.sig
    if usage.stop == "round_cap" and opts.wrap_up and tools.functions:
        final = wrap_up(body, messages, post, log, usage, report)
    usage.model_calls = len(log)
    return log, final, usage, sig


def wrap_up(body, messages, post, log, usage, report):
    """At the round cap: one call with tools off (`tool_choice: none`) and
    a nudge to answer — the answer, or "" if that call fails."""
    messages.append({"role": "user", "content": WRAP_UP})
    try:
        resp = post({**body, "tool_choice": "none"})
    except Exception as e:
        report(f"ERROR: wrap-up call failed: {reason(e)}")
        return ""
    add_usage(usage, resp)
    choice = resp["choices"][0]
    log.append(entry(len(log), choice, resp.get("usage") or {}))
    messages.append(echo(choice["message"]))
    usage.stop = "wrap_up"
    return choice["message"].get("content") or ""


def history(turn, saved):
    """The conversation so far, plus this turn's prompt."""
    messages = []
    if turn.cont and saved.exists():
        messages = json.loads(saved.read_text())
    if not messages and turn.system_prompt:
        messages.append({"role": "system",
                         "content": turn.system_prompt.read_text()})
    messages.append({"role": "user", "content": turn.prompt})
    return messages


def main():
    host = urllib.parse.urlsplit(API).hostname
    assert host  # API: a constant URL
    turn = runner.receive([KEY], "chat-completions API (stdlib adapter)",
                          [host])
    opts = options(turn.extra)
    key = os.environ.get(KEY) or runner.die(f"{KEY} not set")
    deadline = time.monotonic() + turn.timeout
    saved = turn.state / "deepseek-messages.json"
    messages = history(turn, saved)
    post = poster(key, opts, deadline)
    tools = Tools(turn)
    try:
        log, final, usage, sig = converse(turn.model, messages, tools, post,
                                          opts, deadline,
                                          reporter(turn.out.stderr))
    finally:
        tools.close()
    # an interrupted turn leaves the conversation as it was: its last
    # message may be tool calls without their results
    if sig is None:
        saved.write_text(json.dumps(messages))
    transcript = turn.out.path / "transcript.json"
    transcript.write_text(json.dumps(log, indent=2, ensure_ascii=False))
    runner.finish(turn, final, usage)
    return 128 + sig if sig else EXIT.get(usage.stop, 1)


if __name__ == "__main__":
    sys.exit(main())
