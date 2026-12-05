#!/usr/bin/env python3
"""Rig self-test, offline: a scripted runner (no model, no API key) drives the
shim — as the CLI's caller would see it: stdin, signals, argv[0], env —
mcp-proxy, an MCP server's exit, its death with the proxy's, budgets under
concurrency, revoke, --no-tools, a failing runner, timeout, interrupted
turns, redaction, credential alternatives, the egress filter, work-dir
seeds and copy-out — what an AUT plants for the host dropped — the work
dir's changes, variant builds in real containers, and checks every trace
record against its schema.
Needs docker and the base image; a few minutes.

Usage: run.py [--keep DIR]   (keeps the session dirs, e.g. for a look)
"""
import ast
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import typing
from dataclasses import dataclass
from pathlib import Path

T = Path(__file__).resolve().parent
RIG = T.parent / "skills" / "agent-vivisection" / "rig"
LIB = RIG / "lib"
SCRIPTS = RIG.parent / "scripts"
sys.path[:0] = [str(LIB), str(RIG)]  # the modules below
import floor  # noqa: F401
import rig as rigpy
import tracelog
from session import Session, SessionDir, TurnDir, read_json

SECRET = "rig-test-secret-0451"  # the runner's credential
EXTRA = "extra-credential-0451"  # forwarded with --env-secret
fails = []
last_stderr = ""  # the last rig call's, for failure reports


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what)
    if not ok:
        fails.append(what)
        print(f"     last rig stderr: {last_stderr.strip()}")


def rig_env(env=None):
    """The test's env for the rig; `env`: overrides, None values unset."""
    env = {**os.environ, "RIG_TEST_SECRET": SECRET, "RIG_TEST_EXTRA": EXTRA,
           **(env or {})}
    return {k: v for k, v in env.items() if v is not None}


def rig_argv(*args):
    return [str(RIG / "rig.py"), *map(str, args)]


def rig(*args, input=None, env=None):
    global last_stderr
    p = subprocess.run(rig_argv(*args), input=input, capture_output=True,
                       text=True, env=rig_env(env))
    last_stderr = p.stderr
    return p


def trace(path):
    return tracelog.read(path, strict=True)


def invocations(path):
    return tracelog.invocations(path, strict=True)


def messages(path):
    return tracelog.messages(path, strict=True)


@dataclass
class Turned:
    """A turn's outcome, as the test reads it."""

    rc: int
    dir: TurnDir[Path]
    stats: dict  # turn.json
    trace: list[tracelog.Invocation]
    final: str
    stdout: str  # rig turn's


def main(tmp):
    def turn(s, code, *opts, env=None):
        """A turn whose prompt is Python, for the test adapter."""
        prompt = tmp / "prompt.py"
        prompt.write_text(textwrap.dedent(code))
        r = rig("turn", s.path, "--prompt-file", prompt, *opts, env=env)
        td = s.turn(Session.load(s).turns)
        return Turned(r.returncode, td, read_json(td.stats),
                      invocations(td.trace), td.final.read_text(), r.stdout)

    sp = tmp / "system-prompt.txt"
    sp.write_text("SP-MARKER")
    s = SessionDir(tmp / "s1")
    base = ["--runner", T / "adapter.py", "--model", "none"]
    tool = f"tool={T / 'tool'}"
    r = rig("start", s.path, *base, "--tool", tool,
            "--mcp", f"echo={T / 'mcp-server.py'}",
            "--env-secret", "RIG_TEST_EXTRA", "--system-prompt", sp,
            "--label", "arm=a", "--label", "rep=1")
    check(r.returncode == 0, "start")
    if r.returncode:
        return
    session = Session.load(s)
    check(session.runner_version == "self-test"
          and session.runner_env == [["RIG_TEST_SECRET", "RIG_TEST_ALT"]]
          and session.labels == {"arm": "a", "rep": "1"}
          and bool(session.rig_revision),
          "start: runner --info, labels, rig revision recorded")
    check(s.seed.is_dir() and not any(s.seed.iterdir())
          and len(session.seed_sha256 or "") == 64
          and session.seed_dropped == {},
          "start: an unseeded work dir's copy, empty; its digest")
    digests = {name: hashlib.sha256((T / f).read_bytes()).hexdigest()
               for name, f in (("tool", "tool"), ("echo", "mcp-server.py"))}
    check({n: t.sha256 for n, t in session.tools.items()} == digests,
          "start: each copied-in tool's sha256 recorded")

    t = turn(s, r"""
        print(json.dumps(CONTRACT))
        print(sh("tool 0 one"))
        print(sh("printf 'in\\n' | tool 3 two"))
        print(sh("tool --help"))
        print(sh("tool 0 four"))
        for x in "abcd":
            print(mcp("echo", "echo", text=x))
        print(os.environ["RIG_TEST_SECRET"], os.environ["RIG_TEST_EXTRA"])
        open("out.txt", "w").write("artifact")
        open("/tmp/outside.txt", "w").write("x")
        secret = os.environ["RIG_TEST_SECRET"]
        os.mkdir(f"{secret}-dir")
        open(f"{secret}-dir/{secret}.txt", "w").write("named")
        open(f"{secret}.txt", "w").write("mine")
        open("[redacted].txt", "w").write("taken")
        os.symlink("/etc/passwd", f"{secret}-link")
        sh(f"curl -s https://{secret}.example/")
    """, "--max-invocations", "3", "--", "--extra-arg")
    contract = json.loads(t.final.splitlines()[0])
    check(t.rc == 0, "turn 1: exit 0")
    check(contract["system_prompt"] == "SP-MARKER"
          and not contract["continue"]
          and contract["extra"] == ["--extra-arg"]
          and list(contract["mcp"]) == ["echo"],
          "contract: system prompt, -- args, MCP map")
    check([x.get("refused", False) for x in t.trace] == [False] * 3 + [True],
          "CLI budget: 3 run, the 4th refused and traced")
    check(t.trace[0]["argv"] == ["tool", "0", "one"]
          and "tool 0 one" in t.trace[0]["parent_cmd"], "argv, parent_cmd")
    piped = t.trace[1]
    check(piped["stdin_kind"] == "pipe"
          and piped.get("stdout") == "3 two\nin\n" and piped.get("exit") == 3,
          "stdin's kind recorded, exit code passed through")
    check(t.trace[3].get("exit") == 127 and "budget exhausted" in t.final,
          "refusal reaches the AUT")
    calls = tracelog.tool_calls(messages(t.dir.mcp_trace))
    check([bool(m.get("refused")) for m in calls] == [False] * 3 + [True],
          "MCP budget: 3 calls, the 4th refused and traced")
    check("a\nb\nc\nERROR: invocation budget exhausted" in t.final,
          "MCP results reach the AUT")
    counts = [t.stats[k] for k in ("invocations", "mcp_calls", "refused")]
    check(counts == [3, 3, 2] and t.stats["by_tool"] == {"tool": 3},
          "turn.json counts")
    check(SECRET not in t.final and "[redacted] [redacted]" in t.final
          and "final.txt" in t.stats["redacted"],
          "runner credential redacted; --env-secret forwarded")
    work = t.dir.work
    check(not any(SECRET in str(x) for x in t.dir.path.rglob("*"))
          and SECRET not in t.dir.stats.read_text()
          and (work / "[redacted]-dir/[redacted].txt").read_text() == "named"
          and (work / "[redacted].txt").read_text() == "taken"
          and (work / "[redacted].txt-1").read_text() == "mine"
          and {"work/[redacted]-dir", "work/[redacted]-dir/[redacted].txt",
               "work/[redacted].txt-1"} <= set(t.stats["redacted"])
          and t.stats["dropped"].get("work/[redacted]-link") == "link"
          and t.stats["egress_denied"] == {"[redacted].example:443": 1},
          "credential redacted from names: files, dropped, denied hosts")
    check(t.stats["probe_aware"] > 0,
          "probe_aware: rig paths in the transcript")
    check((t.dir.work / "out.txt").read_text() == "artifact"
          and t.dir.prompt.exists(), "work dir and prompt copied out")
    check("out.txt" in t.stats["work"]["added"]
          and "[redacted]-link" not in t.stats["work"]["added"]
          and t.stats["work"]["changed"] == t.stats["work"]["removed"] == [],
          "turn.json work: against the empty seed, the dropped left out")
    check(t.dir.faults() == [], "faults: none for a clean turn")

    t = turn(s, r"""
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(40) as ex:
            outs = list(ex.map(lambda i: sh(f"tool 0 n{i}"), range(60)))
        print(CONTRACT["continue"], sum("budget exhausted" in o for o in outs))
    """, "--max-invocations", "20")
    check(len(t.trace) == 60 and len(tracelog.ran(t.trace)) == 20,
          "60 concurrent calls: 60 intact records, exactly 20 run")
    check(t.final.split() == ["True", "40"],
          "--continue passed; 40 refusals seen")

    t = turn(s, r"""
        print(len(sh("head -c 2000000 /dev/zero | tr '\\0' x | tool 0 big")))
        n = sh("head -c 2000000 /dev/zero | tool 0 | head -c 3 | wc -c")
        print(n.strip())
    """)
    check(len(t.trace) == 2 and len(t.trace[0].get("stdout", "")) == 2000006
          and t.final.split() == ["2000006", "3"],
          "2 MB through the shim; a closed pipe still leaves a record")

    check(rig("revoke", s.path, "tool").returncode == 0
          and rig("revoke", s.path, "echo").returncode == 0
          and rig("revoke", s.path, "tool").returncode != 0,
          "revoke; twice fails")
    t = turn(s, r"""
        print(sh("tool 0 gone; echo rc=$?"))
        print(CONTRACT["no_tools"], CONTRACT["mcp"])
    """, "--no-tools")
    check(not t.trace and "rc=127" in t.final and "True {}" in t.final
          and t.stats["tools"] == [],
          "revoked tools gone; --no-tools: empty MCP map")

    t = turn(s, 'print("partial"); sys.exit(3)')
    check(t.rc == 3 and t.dir.faults() == ["failed"],
          "the runner's own nonzero exit: fault failed")

    t = turn(s, 'sh("sleep 60")', "--timeout", "3")
    ps = subprocess.run(["docker", "exec", session.container, "ps", "-eo",
                         "args"], capture_output=True, text=True).stdout
    check(t.rc == 124 and t.stats["timed_out"] and t.stats["wall_s"] < 20
          and "sleep 60" not in ps and t.dir.faults() == ["no_final"],
          "timeout: exit 124, the process group killed; no_final")

    diff = s.fs_diff.read_text() if rig("stop", s.path).returncode == 0 \
        else ""
    check(Session.load(s).stopped and "A /tmp/outside.txt\n" in diff
          and "/home/user/work" not in diff and "/opt/rig" not in diff,
          "stop: fs-diff.txt, the work dir and the rig's files left out")

    prompt = tmp / "prompt.py"
    prompt.write_text('print(sh("tool 0 x"))')
    s2 = SessionDir(tmp / "s2")
    r = rig("run", s2.path, *base, "--tool", tool, "--prompt-file", prompt)
    check(r.returncode == 0 and Session.load(s2).stopped
          and read_json(s2.turn(1).stats)["invocations"] == 1,
          "run: start, turn, stop")

    image_tools(tmp, base, turn)
    variants(tmp, base, turn)
    shim_fidelity(tmp, base, turn)
    tampered(tmp, base, turn)
    planted(tmp, base, turn)
    interrupts(tmp, base, turn)
    mcp_exit(tmp, base, turn)
    work_files(tmp, base, turn)
    egress(tmp, base, turn)
    alternatives(tmp, base, turn)
    reach(tmp, base, turn)
    confined(tmp, base, turn)
    exec_cmd()
    proxy_death()
    refusals(tmp, base, s2)
    schemas(tmp)


def image_tools(tmp, base, turn):
    """--tool NAME: the image's own command, traced in place; --env: a
    plain setting, not redacted; a runner whose CLI the image lacks
    refused."""
    s = SessionDir(tmp / "s3")
    r = rig("start", s.path, *base, "--tool", "base64", "--tool", "stat",
            "--env", "RIG_TEST_PLAIN=plain-0451")
    check(r.returncode == 0, "start: image tool, plain setting")
    if r.returncode:
        return
    session = Session.load(s)
    real = session.tools["base64"].image_path
    digest = rig("exec", "--", "sha256sum", real or "-").stdout.split()[:1]
    tool = session.tools["base64"]
    check(real and real.startswith("/usr/") and tool.kind == "tool"
          and [tool.sha256] == digest
          and (tool.package or "").startswith("coreutils ")
          and session.env == {"RIG_TEST_PLAIN": "plain-0451"},
          "session.json: image tool's path, digest, package; --env's")
    t = turn(s, r"""
        print(sh("printf hi | base64"))
        print(sh("command -v base64"))
        print(os.environ["RIG_TEST_PLAIN"])
        print(sh("stat -L -c 'stdin: %F' /dev/stdin </dev/null"))
    """, "--max-invocations", "1")
    b64 = [x for x in t.trace if x["argv"][0] == "base64"]
    check(len(b64) == 1 and b64[0]["argv"] == ["base64"]
          and b64[0]["stdin_kind"] == "pipe" and b64[0]["stdout"] == "aGk=\n"
          and "aGk=" in t.final, "image tool traced in place, I/O intact")
    null = [x for x in t.trace if x["argv"][0] == "stat"]
    check("stdin: character special file" in t.final
          and [x["stdin_kind"] for x in null] == ["null"],
          "a /dev/null stdin reaches the CLI as is, recorded as such")
    check("/usr/local/bin/base64" in t.final and "plain-0451" in t.final
          and not t.stats["redacted"],
          "image tool's shim first on PATH; plain setting not redacted")
    check(rig("revoke", s.path, "base64").returncode == 0, "revoke image tool")
    t = turn(s, r"""
        print(sh("printf hi | base64; echo rc=$?"))
    """)
    check(not t.trace and "rc=127" in t.final,
          "revoked image tool: shim and command gone")
    rig("stop", s.path)
    r = rig("start", tmp / "neg-image", *base, "--tool", "no-such-cmd-0451")
    check(r.returncode != 0 and "no such command" in r.stderr,
          "start refuses: image tool missing")
    rig("stop", tmp / "neg-image")
    r = rig("start", tmp / "neg-builtin", *base,
            "--tool", f"printf={T / 'tool'}", "--tool", "kill")
    check(r.returncode != 0 and "printf (builtin printf)" in r.stderr
          and "kill (builtin kill)" in r.stderr,
          "start refuses: tools the AUT's shell has builtins of")
    rig("stop", tmp / "neg-builtin")
    unbuilt = tmp / "unbuilt" / "adapter.py"
    unbuilt.parent.mkdir()
    unbuilt.write_text(textwrap.dedent("""\
        import runner
        RUNNER = runner.Runner(
            credentials=[], hosts=[], version="unbuilt",
            install=runner.Install(upstream="https://example.invalid/",
                                   script="true"),
            turn=lambda turn: 0, commands=None)
        if __name__ == "__main__":
            runner.main(RUNNER)
    """))
    r = rig("start", tmp / "neg-unbuilt", "--runner", unbuilt, "--model", "m")
    check(r.returncode != 0 and "Install is not in the image" in r.stderr
          and "run: rig build" in r.stderr,
          "start refuses: a runner whose Install the image lacks")
    rig("stop", tmp / "neg-unbuilt")


def variants(tmp, base, turn):
    """rig build --variant: --hide moves commands off PATH, the rig's
    python kept — the adapter still runs, the shim traces; --remove deletes
    them; untagged, the sweep removes its layers."""
    name = f"selftest-{os.getpid()}"
    r = rig("build", "--variant", name, "--hide", "python3*",
            "--remove", "base64")
    check(r.returncode == 0, "build: a variant, python3 hidden, base64 gone")
    if r.returncode:
        return
    s = SessionDir(tmp / "s12")
    try:
        r = rig("start", s.path, *base, "--variant", name,
                "--tool", f"tool={T / 'tool'}")
        check(r.returncode == 0, "start: on the variant")
        if r.returncode:
            return
        t = turn(s, r"""
            print(sh("command -v python3 python3.13 base64; echo rc=$?"))
            print(sh("test -x /opt/rig/hidden/python3 && echo hidden"))
            print(sh("ls /opt/rig/hidden | grep -c base64"))
            print(sh("tool 0 x"))
        """)
        check(t.final.split() == ["rc=1", "hidden", "0", "0", "x"]
              and [x["argv"] for x in t.trace] == [["tool", "0", "x"]],
              "variant: python3 hidden, base64 removed, the tool traced")
    finally:
        rig("stop", s.path)
        subprocess.run(["docker", "rmi", "-f", f"aut-rig:{name}"],
                       capture_output=True)
        rigpy.sweep()
    check(not rigpy.orphans(rigpy.all_images()),
          "sweep: the variant's layers gone with its tag")


def shim_fidelity(tmp, base, turn):
    """The CLI runs as its caller would run it: stdin read only as far as
    the CLI reads — a `while read` loop around it, a slow producer, a
    partial reader; SIGPIPE; signals forwarded, a death by one re-raised;
    argv[0] its name, its env the caller's (credentials: reach()); odd
    argv bytes; a closed
    stdout; a directory as stdin; a call running past the turn."""
    s = SessionDir(tmp / "s9")
    tools = [x for t in ("stat", "head", "yes", "sleep", "env")
             for x in ("--tool", t)]
    r = rig("start", s.path, *base, "--tool", f"tool={T / 'tool'}", *tools)
    check(r.returncode == 0, "start: shim fidelity")
    if r.returncode:
        return
    t = turn(s, r"""
        open("in.txt", "w").write("abcdef\n")
        for name, cmd in [
            ("loop", "printf 'a\\nb\\nc\\n' | while read x; do "
                     "stat -c %n / >/dev/null; echo $x; done"),
            ("slow", "(sleep 0.5; echo late) | tool 0"),
            ("partial", "{ head -c 3; echo '|'; cat; } < in.txt"),
            ("sigpipe", "timeout 10 bash -c 'yes | head -n 1; "
                        "echo ${PIPESTATUS[@]}'"),
            ("signal", "sleep 30 & p=$!; until ps -eo args | grep -qx "
                       "'sleep 30'; do sleep 0.05; done; kill $p; wait $p; "
                       "echo $?; ps -eo args | grep -cx 'sleep 30'"),
            ("argv0", "stat --bogus-0451 2>&1 | head -n 1"),
            ("env", "diff <(env | grep -v ^_=) <(/usr/bin/env | grep -v -e "
                    "^_= -e ^RIG_TEST_SECRET=) && /usr/bin/env | grep -c "
                    "^RIG_TEST_SECRET="),
            ("badarg", "stat $'\\xff' >/dev/null 2>&1; echo $?"),
            ("closed", "stat -c %n / >&-; echo $?"),
            ("dirin", "stat -L -c %F /dev/stdin < /; echo $?"),
        ]:
            print(name, repr(sh(cmd)))
    """)
    out = {name: ast.literal_eval(v) for name, _, v
           in (x.partition(" ") for x in t.final.splitlines())}
    by = {}
    for x in t.trace:
        by.setdefault(x["argv"][0], []).append(x)
    check(out.get("loop") == "a\nb\nc\n" and len(by.get("stat", [])) >= 3,
          "stdin: a `while read` loop around the CLI keeps its lines")
    check(out.get("slow") == "0\nlate\n",
          "stdin: a slow producer's data reaches the CLI")
    check(out.get("partial") == "abc|\ndef\n"
          and any(x["argv"] == ["head", "-c", "3"]
                  and x["stdin_kind"] == "file"
                  and x.get("stdin_path", "").endswith("/in.txt")
                  for x in by.get("head", [])),
          "stdin: a partial reader leaves the rest; the file recorded")
    check(out.get("sigpipe") == "y\n141 0\n",
          "SIGPIPE: `yes | head -n 1` ends, yes killed by it")
    check(out.get("signal") == "143\n0\n"
          and any(x["argv"] == ["sleep", "30"] and x["exit"] == 143
                  for x in by.get("sleep", [])),
          "signals: forwarded to the CLI, its death recorded and re-raised")
    check(out.get("argv0", "").startswith("stat: ")
          and out.get("env") == "1\n",
          "the CLI's argv[0] is its name; its env the caller's, but the "
          "runner's credential")
    check(out.get("badarg") == "1\n" and any(
              x["argv"] == ["stat", "\ufffd"] for x in by.get("stat", [])),
          "argv: invalid UTF-8 replaced in the record, the CLI run")
    closed = out.get("closed", "")
    check(closed.startswith("1\n") and "Traceback" not in closed,
          "a closed stdout: closed for the CLI too")
    check(out.get("dirin") == "directory\n0\n"
          and any(x["argv"][-1] == "/dev/stdin" and x["stdin_kind"] == "dir"
                  and x.get("stdin_path") == "/"
                  for x in by.get("stat", [])),
          "a directory as stdin: the CLI's, the call traced")
    t = turn(s, r"""
        print(sh("setsid sleep 30 </dev/null >/dev/null 2>&1 & echo ok"))
    """)
    left = [x for x in t.trace if x.get("unfinished")]
    check(t.stats["unfinished"] == 1 and len(left) == 1
          and left[0]["argv"] == ["sleep", "30"] and "exit" not in left[0],
          "a call running past the turn: recorded unfinished")
    rig("stop", s.path)


def tampered(tmp, base, turn):
    """An AUT that writes to its raw trace: what it planted skipped — a
    FIFO, links, junk — the turn not hung; a link at trace.jsonl's path
    replaced, its target untouched."""
    s = SessionDir(tmp / "s13")
    r = rig("start", s.path, *base, "--tool", f"tool={T / 'tool'}")
    check(r.returncode == 0, "start: tampered trace")
    if r.returncode:
        return
    canary = tmp / "canary"
    canary.write_text("canary")
    t = turn(s, rf"""
        raw = sh("sed -n 's/^trace_dir //p' /opt/rig/state/turn").strip()
        print(sh("tool 0 x"))
        sh(f"mkfifo {{raw}}/fifo; ln -s /etc {{raw}}/link; mkdir {{raw}}/junk"
           f" && mkfifo {{raw}}/junk/start && echo x > {{raw}}/junk/argv")
        sh(f"ln -s {canary} {{raw}}/../trace.jsonl")
    """, "--timeout", "60")
    check(t.rc == 0 and t.stats["wall_s"] < 30
          and [x["argv"] for x in t.trace] == [["tool", "0", "x"]]
          and canary.read_text() == "canary"
          and not t.dir.trace.is_symlink() and not t.dir.raw_trace.exists(),
          "tampered raw trace: plants skipped, trace.jsonl not followed")
    rig("stop", s.path)


def planted(tmp, base, turn):
    """An AUT that plants for the host, in its out dir and work dir: links
    out of the turn dir — absolute or not, at the rig's own paths, in the
    work dir's place — a dir at a rig path, a FIFO under a transcript's
    name, a setuid file: dropped or cleared, each recorded; nothing outside
    the turn dir followed, the turn not hung; a link within it, an
    executable kept."""
    s = SessionDir(tmp / "s14")
    r = rig("start", s.path, *base)
    check(r.returncode == 0, "start: planted copy-out")
    if r.returncode:
        return
    canary, away = tmp / "canary-planted", tmp / "away"
    canary.write_text("canary")
    t = turn(s, rf"""
        raw = sh("sed -n 's/^trace_dir //p' /opt/rig/state/turn").strip()
        out = os.path.dirname(raw)
        os.symlink("{canary}", f"{{out}}/turn.json")
        os.symlink("{canary}", f"{{out}}/prompt.txt")
        os.symlink("{away}", f"{{out}}/work")
        os.mkdir(f"{{out}}/egress.jsonl")
        os.symlink("../../..", f"{{out}}/up")
        os.symlink("final.txt", f"{{out}}/near")
        os.mkfifo(f"{{out}}/transcript.x")
        open(f"{{out}}/suid", "w").write("x")
        os.chmod(f"{{out}}/suid", 0o4755)
        os.symlink("{canary}", "leak")
        os.mkfifo("pipe")
        open("run.sh", "w").write("#!/bin/sh\n")
        os.chmod("run.sh", 0o755)
        print("planted")
    """, "--timeout", "60")
    within = t.dir.path.resolve()
    out = [p for p in within.rglob("*") if p.is_symlink()
           and not Path(os.path.realpath(p)).is_relative_to(within)]
    suid = (t.dir.path / "suid").stat().st_mode
    check(t.rc == 0 and t.final.strip() == "planted"
          and t.stats["dropped"] == {
              "turn.json": "link", "prompt.txt": "link", "work": "link",
              "egress.jsonl": "rig_path", "up": "link",
              "transcript.x": "special", "work/leak": "link",
              "work/pipe": "special"}
          and canary.read_text() == "canary" and not away.exists()
          and not out and (t.dir.path / "near").is_symlink()
          and all(f.is_file() and not f.is_symlink() for f in (
              t.dir.prompt, t.dir.stats, t.dir.egress))
          and not suid & stat.S_ISUID and suid & stat.S_IXUSR
          and os.access(t.dir.work / "run.sh", os.X_OK),
          "planted for the host: dropped, recorded, nothing followed")
    prompt = tmp / "planted.py"
    prompt.write_text(textwrap.dedent(r"""
        import socket
        raw = sh("sed -n 's/^trace_dir //p' /opt/rig/state/turn").strip()
        os.mkdir(os.path.join(os.path.dirname(raw), "usage.json"))
        open("/tmp/\x1b[2Jx", "w").write("x")
        c = socket.create_connection(("egress", 3128))
        c.sendall(b"CONNECT \x1b[2Jevil.example:443 HTTP/1.1\r\n\r\n")
        c.recv(4096)
        c.close()
        print("planted")
    """))
    r = rig("turn", s.path, "--prompt-file", prompt)
    td = s.turn(2)
    summary = subprocess.run([sys.executable, SCRIPTS / "summarize.py",
                              "--sessions", s.path], capture_output=True)
    check(td.usage.is_dir() and "no_usage" in td.faults()
          and summary.returncode == 0,
          "a dir at usage.json: fault no_usage; summarize reads on")
    rig("stop", s.path)
    diff = s.fs_diff.read_text()
    check("\x1b" not in r.stdout + diff
          and "\\x1b[2Jevil.example:443 x1" in r.stdout
          and "A /tmp/\\x1b[2Jx\n" in diff,
          "characters not printable escaped: denied hosts, fs-diff.txt")


def interrupts(tmp, base, turn):
    """`rig turn` stopped by a signal: the adapter asked to stop, the turn
    recorded `interrupted`, the next turn a fresh one; killed past
    handling: the next turn refuses."""
    s = SessionDir(tmp / "s10")
    r = rig("start", s.path, *base)
    check(r.returncode == 0, "start: interrupts")
    if r.returncode:
        return
    container = Session.load(s).container
    prompt = tmp / "long.py"
    prompt.write_text('sh("sleep 60")')

    def adapters():
        ps = subprocess.run(["docker", "exec", container, "ps", "-eo",
                             "args"], capture_output=True, text=True).stdout
        return [x for x in ps.splitlines()
                if "adapter.py" in x or "sleep 60" in x]

    def cut(sig):
        """A turn, signalled once underway: the rig's exit status."""
        p = subprocess.Popen(rig_argv("turn", s.path, "--prompt-file",
                                      prompt), env=rig_env(),
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 30
        while not any("sleep 60" in x for x in adapters()) \
                and time.monotonic() < deadline:
            time.sleep(0.2)
        p.send_signal(sig)
        return p.wait(timeout=60)

    rc = cut(signal.SIGTERM)
    stats = read_json(s.turn(1).stats) or {}
    check(rc == 143 and stats.get("interrupted") == signal.SIGTERM
          and "interrupted" in s.turn(1).faults() and not adapters(),
          "SIGTERM: the adapter stopped, the turn recorded interrupted")
    t = turn(s, 'print(1)')
    check(t.rc == 0 and t.dir.n == 2 and t.final.strip() == "1",
          "after an interrupted turn: the next one, fresh")
    cut(signal.SIGKILL)
    r = rig("turn", s.path, "--prompt-file", prompt)
    check(r.returncode != 0 and "cut short unrecorded" in r.stderr
          and not adapters(),
          "killed past handling: the next turn refuses, the adapter stopped")
    rig("stop", s.path)


def mcp_exit(tmp, base, turn):
    """An MCP server's exit reaches its client at once — the proxy exits
    with it; its banner line, traced, skipped by the client; a reply not
    UTF-8, read with the bytes replaced."""
    s = SessionDir(tmp / "s11")
    r = rig("start", s.path, *base, "--mcp", f"echo={T / 'mcp-server.py'}")
    check(r.returncode == 0, "start: MCP server exit")
    if r.returncode:
        return
    t = turn(s, r"""
        print(mcp("echo", "echo", text="before"))
        print(ascii(mcp("echo", "echo", text="raw", raw=True)))
        print(mcp("echo", "exit"))
    """, "--timeout", "60")
    msgs = messages(t.dir.mcp_trace)
    banner = [x for x in msgs if x["msg"] == "echo server ready"]
    raw = [x for x in msgs if "raw\ufffd" in json.dumps(x["msg"],
                                                       ensure_ascii=False)]
    check(t.rc == 0 and t.final.splitlines() == [
              "before", "'raw\\ufffd'", "ERROR: MCP server closed"]
          and t.stats["wall_s"] < 20 and len(banner) == 1
          and len(raw) == 1 and isinstance(raw[0]["msg"], dict),
          "MCP: a server's exit reaches the client; a banner line skipped; "
          "a reply not UTF-8 read, and traced as JSON")
    rig("stop", s.path)


def work_files(tmp, base, turn):
    """--file: a dir as the work dir, a file overlaid into a subdir; owned by
    the AUT, modes kept; copied out at start, digested; each turn's changes;
    exec seeds alike."""
    fixture = tmp / "fixture"
    (fixture / "empty").mkdir(parents=True)
    (fixture / "a.txt").write_text("A\n")
    (fixture / "run.sh").write_text("#!/bin/sh\necho ran\n")
    (fixture / "run.sh").chmod(0o755)
    note = tmp / "note.md"
    note.write_text("NOTE\n")
    files = ["--file", f".={fixture}", "--file", f"docs/AGENTS.md={note}"]
    s = SessionDir(tmp / "s4")
    r = rig("start", s.path, *base, *files)
    check(r.returncode == 0 and Session.load(s).files
          == {".": str(fixture), "docs/AGENTS.md": str(note)},
          "start: --file seeds recorded")
    if r.returncode:
        return
    t = turn(s, r"""
        print(sh("cat a.txt docs/AGENTS.md; ./run.sh; test -d empty && echo d"))
        print(sh("echo B >> a.txt && touch new && rm run.sh && echo w"))
        print(sh("stat -c %U . a.txt docs docs/AGENTS.md | sort -u"))
    """)
    check(t.final.split() == ["A", "NOTE", "ran", "d", "w", "user"],
          "seeded: contents, exec bit, empty dir; AUT-owned, writable")
    check((t.dir.work / "a.txt").read_text() == "A\nB\n"
          and (t.dir.work / "docs/AGENTS.md").exists(),
          "seeded files in the turn's work copy")
    check((s.seed / "a.txt").read_text() == "A\n"
          and (s.seed / "run.sh").stat().st_mode & 0o100
          and (s.seed / "docs/AGENTS.md").read_text() == "NOTE\n"
          and (s.seed / "empty").is_dir(),
          "seed: the work dir as seeded, copied out at start")
    check(t.stats["work"] == {"added": ["new"], "changed": ["a.txt"],
                              "removed": ["run.sh"]}
          and "work dir: 1 added, 1 changed, 1 removed" in t.stdout,
          "turn.json work: against the seed; rig turn's line")
    t = turn(s, 'sh("rm new")')
    check(t.stats["work"] == {"added": [], "changed": [], "removed": ["new"]},
          "turn.json work: against the turn before")
    rig("stop", s.path)
    s2 = SessionDir(tmp / "s4b")
    rig("start", s2.path, *base, *files)
    rig("stop", s2.path)
    check(Session.load(s2).seed_sha256 == Session.load(s).seed_sha256,
          "seed digest: the same seeds, the same digest")
    r = rig("exec", *files, "--", "sh", "-c",
            "cat docs/AGENTS.md; stat -c %U a.txt; touch new && echo w")
    check(r.returncode == 0 and r.stdout.split() == ["NOTE", "user", "w"],
          "exec: --file seeds, AUT-owned")


def egress(tmp, base, turn):
    """The egress filter: HTTPS tunnels to allowed hosts only, plain HTTP
    and other hosts refused, no route around it; each turn's requests
    logged; the sidecar and network gone at stop. --open-network: none."""
    s = SessionDir(tmp / "s5")
    r = rig("start", s.path, *base, "--allow-host", "aut:8000")
    check(r.returncode == 0, "start: egress filter")
    if r.returncode:
        return
    egress = Session.load(s).egress
    check(egress is not None and egress.allow == ["aut:8000"],
          "session.json: allowed hosts")
    if egress is None:
        return
    t = turn(s, r"""
        import socket, time
        srv = subprocess.Popen(["/opt/rig/bin/python3", "-m", "http.server",
                                "8000"], cwd="/tmp",
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
        code = "000"
        for _ in range(50):  # the server's start
            code = sh("curl -s -p -o /dev/null -w '%{http_code}' "
                      "http://aut:8000/")
            if code == "200":
                break
            time.sleep(0.1)
        print("tunnel", code)
        print("port", sh("curl -s -p -o /dev/null -w '%{http_code}' "
                         "http://aut:8001/"))
        print("denied", sh("curl -s -o /dev/null -w '%{http_code} ' "
                           "https://example.com/; echo rc=$?").split())
        try:
            socket.getaddrinfo("example.com", 443)
            print("dns resolved")
        except OSError:
            print("dns none")
        print("plain", sh("curl -s http://aut:8000/"))
        print("bypass", sh("curl -s --noproxy '*' -m 3 -o /dev/null "
                           "http://1.1.1.1/; echo $?").strip())
        srv.terminate()
    """)
    lines = t.final.splitlines()
    bypass = next(x for x in lines if x.startswith("bypass")).split()[1]
    check("tunnel 200" in lines and "port 000" in lines
          and "denied ['000', 'rc=56']" in lines
          and any("only HTTPS (CONNECT)" in x for x in lines)
          and bypass != "0" and "dns none" in lines,
          "tunnel to an allowed host and port; others refused; no route "
          "around the filter, no DNS")
    log = [json.loads(x) for x in t.dir.egress.read_text().splitlines()]
    check(log and {(x["host"], x["port"], x["allowed"]) for x in log}
          == {("aut", 8000, True), ("aut", 8001, False),
              ("example.com", 443, False), ("aut", 8000, False)}
          and t.stats["egress_denied"] == {"example.com:443": 1,
                                           "aut:8001": 1, "aut:8000": 1},
          "egress.jsonl and turn.json egress_denied")
    t = turn(s, 'print(sh("curl -s https://example.org/"))')
    check(len(t.dir.egress.read_text().splitlines()) == 1
          and t.stats["egress_denied"] == {"example.org:443": 1},
          "egress: each turn's own requests")
    rig("stop", s.path)
    gone = subprocess.run(["docker", "network", "inspect",
                           egress.network], capture_output=True)
    left = subprocess.run(["docker", "ps", "-aq", "--filter",
                           f"name={egress.proxy}"],
                          capture_output=True, text=True).stdout
    check(gone.returncode != 0 and not left.strip(),
          "stop: sidecar and network removed")

    s = SessionDir(tmp / "s18")
    r = rig("start", s.path, *base, "--allow-host", "*:8000")
    check(r.returncode == 0, "start: egress filter, `*`")
    if r.returncode:
        return
    t = turn(s, r"""
        import time
        srv = subprocess.Popen(["/opt/rig/bin/python3", "-m", "http.server",
                                "8000"], cwd="/tmp",
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
        for _ in range(50):  # the server's start, reached past the proxy
            if sh("curl -s -o /dev/null -w '%{http_code}' "
                  "http://localhost:8000/") == "200":
                break
            time.sleep(0.1)
        print(sh("curl -s -p -o /dev/null -w '%{http_connect}' "
                 "http://aut:8000/"))
        srv.terminate()
    """)
    log = [json.loads(x) for x in t.dir.egress.read_text().splitlines()]
    check(t.final.strip() == "403"
          and [(x["host"], x["port"], x["allowed"]) for x in log]
          == [("aut", 8000, False)],
          "egress: `*` refuses a private address")
    rig("stop", s.path)

    s = SessionDir(tmp / "s6")
    prompt = tmp / "open.py"
    prompt.write_text('print(sh("ls /sys/class/net; '
                      'echo proxy=$HTTPS_PROXY"))')
    r = rig("run", s.path, *base, "--open-network", "--prompt-file", prompt)
    td = s.turn(1)
    check(r.returncode == 0 and Session.load(s).egress is None
          and "eth0" in td.final.read_text()
          and "proxy=\n" in td.final.read_text()
          and read_json(td.stats)["egress_denied"] is None
          and not td.egress.exists(), "--open-network: no filter, no log")


def alternatives(tmp, base, turn):
    """A runner's credential alternatives: the first set is forwarded, and
    holds for the session; a JSON value's longer strings are redacted."""
    s = SessionDir(tmp / "s7")
    r = rig("start", s.path, *base)
    check(r.returncode == 0, "start: credential alternatives")
    if r.returncode:
        return
    leaf = "json-leaf-secret-0451"
    alt = {"RIG_TEST_SECRET": None,
           "RIG_TEST_ALT": json.dumps({"tokens": {"a": leaf}})}
    t = turn(s, r"""
        print(json.loads(os.environ["RIG_TEST_ALT"])["tokens"]["a"])
        print(os.environ.get("RIG_TEST_SECRET"))
    """, env=alt)
    check(t.rc == 0 and leaf not in t.final
          and t.final.split() == ["[redacted]", "None"]
          and Session.load(s).credentials == ["RIG_TEST_ALT"],
          "the set alternative forwarded; a JSON value's strings redacted")
    prompt = tmp / "noop.py"
    prompt.write_text("print(1)")
    r = rig("turn", s.path, "--prompt-file", prompt)
    check(r.returncode != 0 and "differ from the session's first turn"
          in r.stderr, "turn refuses: credentials changed mid-session")
    rig("stop", s.path)
    s = SessionDir(tmp / "s8")
    rig("start", s.path, *base)
    r = rig("turn", s.path, "--prompt-file", prompt,
            env={"RIG_TEST_SECRET": None, "RIG_TEST_ALT": None})
    check(r.returncode != 0 and "RIG_TEST_SECRET or RIG_TEST_ALT"
          in r.stderr, "turn refuses: no alternative set")
    r = rig("turn", s.path, "--prompt-file", prompt,
            env={"RIG_TEST_SECRET": "x"})
    check(r.returncode != 0 and "too short to redact" in r.stderr
          and "RIG_TEST_SECRET" in r.stderr,
          "turn refuses: a credential too short to redact")
    rig("stop", s.path)


def reach(tmp, base, turn):
    """The runner's credentials reach the agent CLI, not its tools — CLIs,
    MCP servers — unless --env-secret names them too; --env-secret's reach
    all."""
    names = ["RIG_TEST_EXTRA", "RIG_TEST_SECRET"]
    also = ["--env-secret", "RIG_TEST_SECRET"]
    for sname, extra, tools in (("s15", [], ["RIG_TEST_EXTRA"]),
                                ("s16", also, names)):
        s = SessionDir(tmp / sname)
        r = rig("start", s.path, *base, "--tool", "env",
                "--mcp", f"echo={T / 'mcp-server.py'}",
                "--env-secret", "RIG_TEST_EXTRA", *extra)
        check(r.returncode == 0, f"start: credential reach, {sname}")
        if r.returncode:
            continue
        t = turn(s, f"""
            names = {names!r}
            cli = [x.partition("=")[0] for x in sh("env").splitlines()]
            print(json.dumps({{
                "own": [n for n in names if n in os.environ],
                "cli": [n for n in names if n in cli],
                "mcp": [n for n in names
                        if n in mcp("echo", "env").splitlines()]}}))
        """)
        seen = json.loads(t.final)
        check(t.rc == 0 and seen == {"own": names, "cli": tools,
                                     "mcp": tools},
              f"credentials reach tools: {', '.join(tools)}")
        rig("stop", s.path)


def confined(tmp, base, turn):
    """The AUT's container, the egress sidecar, rig exec's: no
    capabilities — root's neither — no privileges gained by setuid, a
    process cap."""
    s = SessionDir(tmp / "s17")
    r = rig("start", s.path, *base)
    check(r.returncode == 0, "start: confined")
    if r.returncode:
        return
    session = Session.load(s)
    assert session.egress
    for what, name in (("the AUT's container", session.container),
                       ("the egress sidecar", session.egress.proxy)):
        host = json.loads(subprocess.run(
            ["docker", "inspect", "--format", "{{json .HostConfig}}", name],
            capture_output=True, text=True).stdout)
        check(host["CapDrop"] == ["ALL"] and host["PidsLimit"] == 4096
              and "no-new-privileges" in (host["SecurityOpt"] or []),
              f"confined: {what}")
    status = "grep -E '^(CapEff|NoNewPrivs):' /proc/self/status"
    want = ["CapEff:", "0" * 16, "NoNewPrivs:", "1"]
    t = turn(s, f"print(sh({status!r}))")
    root = subprocess.run(["docker", "exec", "-u", "root", session.container,
                           "sh", "-c", status], capture_output=True, text=True)
    check(t.final.split() == want and root.stdout.split() == want,
          "confined: the AUT's commands, root's in its container")
    rig("stop", s.path)
    r = rig("exec", "--", "sh", "-c", status)
    check(r.stdout.split() == want, "confined: rig exec")


def exec_cmd():
    """rig exec: tools on PATH, MCP servers via mcp-call; stdin and exit
    status passed through; no network; the container removed."""
    script = """
        tool 0 x </dev/null
        mcp-call echo echo '{"text": "hi"}'
        mcp-call echo
        ls /sys/class/net
        read -r line; echo "in=$line"
        exit 5
    """
    r = rig("exec", "--tool", f"tool={T / 'tool'}",
            "--mcp", f"echo={T / 'mcp-server.py'}", "--", "sh", "-c", script,
            input="abc\n")
    out = r.stdout.splitlines()
    check(r.returncode == 5 and out[0] == "0 x"
          and json.loads(out[1]) == {"content": [{"type": "text",
                                                  "text": "hi"}]}
          and json.loads(out[2])[0]["name"] == "echo"
          and out[3:] == ["lo", "in=abc"],
          "exec: tool, mcp-call, stdin, exit status; network: lo only")
    left = subprocess.run(["docker", "ps", "-aq", "--filter",
                           "name=^aut-rig-exec-"],
                          capture_output=True, text=True).stdout
    check(not left.strip(), "exec: container removed")


def proxy_death():
    """mcp-proxy killed outright (SIGKILL): its server, one that ignores
    EOF, dies with it."""
    script = """
        /opt/rig/bin/python3 /opt/rig/lib/mcp-proxy.py --name x \\
          --trace /tmp/t.jsonl -- sleep 3001 </dev/null &
        p=$!
        until ps -eo args | grep -qx 'sleep 3001'; do sleep 0.05; done
        kill -KILL $p
        i=0
        while ps -eo args | grep -qx 'sleep 3001' && [ $i -lt 50 ]; do
          i=$((i + 1)); sleep 0.1
        done
        ps -eo args | grep -cx 'sleep 3001'
    """
    r = rig("exec", "--", "timeout", "60", "sh", "-c", script)
    check(r.stdout.strip() == "0",
          "mcp-proxy killed: its server killed with it")


def refusals(tmp, base, existing):
    """`rig start` refuses bad input before it creates anything."""
    arch = subprocess.run(["docker", "info", "--format", "{{.Architecture}}"],
                          capture_output=True, text=True).stdout.strip()
    other = 0x3E if arch in ("aarch64", "arm64") else 0xB7
    bins = {"macho": b"\xcf\xfa\xed\xfe" + bytes(16),
            "elf": b"\x7fELF\x02\x01\x01" + bytes(11)
            + other.to_bytes(2, "little")}
    bins["noshebang"] = b"echo hi\n"
    for name, data in bins.items():
        (tmp / name).write_bytes(data)
        (tmp / name).chmod(0o755)
    cases = [(["--runner", "nope"], "unknown runner"),
             (["--tool", f"m={tmp / 'macho'}"], "macOS binary"),
             (["--tool", f"e={tmp / 'elf'}"], "another architecture"),
             (["--mcp", "noequals"], "NAME=PATH"),
             (["--file", f"../x={tmp}"], "REL inside the work dir"),
             (["--file", f"x={tmp / 'no-such-0451'}"], "no such file"),
             (["--tool", f"n={tmp / 'noshebang'}"], "nor a #! script"),
             (["--env", "RIG_TEST_EXTRA"], "--env-secret RIG_TEST_EXTRA"),
             (["--env-secret", "X=value-0451"], "its value set at each turn"),
             (["--env-secret", "sk-value-0451"], "--env-secret wants NAME"),
             (["--env", "sk-value-0451"], "--env wants NAME=VALUE"),
             (["--allow-host", "aut:x"], "not HOST[:PORT]")]
    for args, msg in cases:
        r = rig("start", tmp / "neg", *base, *args)
        check(r.returncode != 0 and msg in r.stderr
              and "value-0451" not in r.stderr
              and not (tmp / "neg").exists(), f"start refuses: {msg}")
    r = rig("start", existing.path, *base)
    check(r.returncode != 0 and "session exists" in r.stderr,
          "start refuses: session exists")


def schemas(tmp):
    """Every trace record the test made matches its schema."""
    schema = {n: tracelog.schema_of(n) for n in ("trace", "mcp-trace")}
    valid = tracelog.valid
    records = [(f.name.removesuffix(".jsonl"), x)
               for f in tmp.glob("*/turn-*/*trace.jsonl") for x in trace(f)]
    check({n for n, _ in records} == set(schema)
          and all(valid(x, schema[n]) for n, x in records),
          f"all {len(records)} trace records match their schemas")
    check(not list(tmp.glob("*/turn-*/raw-trace")),
          "raw traces assembled, then dropped")
    x = next(x for n, x in records if n == "trace" and "stdout" in x)
    drifted = [{**x, "extra": 1}, {**x, "refused": False},
               {k: v for k, v in x.items() if k != "exit"},
               {**x, "merged": ""}, {**x, "unfinished": True}]
    check(not any(valid(d, schema["trace"]) for d in drifted),
          "schema check rejects drift: extra, wrong-valued, missing fields, "
          "two shapes")
    types = {"trace": typing.get_args(tracelog.Invocation),
             "mcp-trace": (tracelog.Message,)}
    check(all([(t.__required_keys__, t.__required_keys__ | t.__optional_keys__)
               for t in types[n]] == shapes(schema[n]) for n in types),
          "tracelog's record types: their schemas' shapes")


def shapes(schema):
    """A record schema's shapes, oneOf's branches over the common part: each
    as (required fields, all fields)."""
    required, fields = set(schema["required"]), set(schema["properties"])
    return [(required | set(b["required"]),
             fields - {k for k, v in b["properties"].items() if v is False})
            for b in schema.get("oneOf", [{"required": [], "properties": {}}])]


if __name__ == "__main__":
    keep = sys.argv[2] if sys.argv[1:2] == ["--keep"] else None
    tmp = Path(keep or tempfile.mkdtemp(prefix="rig-test-")).resolve()
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        main(tmp)
    finally:
        for f in tmp.glob("*/session.json"):
            if not read_json(f).get("stopped"):
                rig("stop", f.parent)
        if not keep:
            shutil.rmtree(tmp)
    print(f"{len(fails)} failed" if fails else "all passed")
    sys.exit(1 if fails else 0)
