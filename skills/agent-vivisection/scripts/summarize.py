#!/usr/bin/env python3
"""Summarize rig sessions as JSONL, one record per turn: the session's runner,
model, image, rig revision, seed digest and labels; tool_sha256, {tool: its
digest} — copied in, or the image's own; turn.json; usage.json, cache_miss
added (usage.cache_miss: the uncached input — the rig's README); faults; and
from the traces (refused calls left out):

  cli            {CLI name (argv[0]): its calls' signals}, each
    calls          count
    output_chars   stdout + stderr, all calls: what the CLI emitted — an
                   AUT piping it (`| head`) reads less
    subcommands    {first non-flag arg: count}
    help_calls     calls with --help / -h, or a `help` subcommand
    errors         [{argv, exit, stderr: its head}] of nonzero exits — a
                   merged call's (2>&1): merged, not stderr
    post_help      command lines after the first help call, help calls
                   dropped; shell-quoted (`put 'a b'`: one arg)
    post_help_sub  {sub: command lines of sub after its first help call}
  mcp_tools      {tool: count}
  mcp_output_chars  text content of the tool results

and from the transcripts:

  bypass         {CLI name: shell commands running its real binary by
                 path, past the shim: untraced, unbudgeted}; a heuristic
                 (`runs`); null: the runner's transcripts not read

faults: TurnDir.faults in rig/lib/session.py; [] for a clean turn.

priced_usd, with --prices FILE: the turn's tokens at the file's prices, for
one cost basis across runners (usage.cost_usd: the runner's own report,
where it has one). FILE: {model: {input, cache_read, cache_write, output}},
USD per 1M tokens; a model as given to `rig start`, else as usage.json
reports it; null: not listed.

--sessions: one record per session instead — identity and labels; turns;
exits and interrupted, a value per turn; faults, all turns'; the rest merged
over turns: numbers added, lists joined, dicts merged key by key, true if any
turn's is.

Post-help calls are informed attempts: what an AUT tries given the docs.
Pre-help calls are guesses; an AUT that never asks for help leaves little
post-help signal.

Usage: summarize.py [--prices FILE] [--sessions] SESSION_DIR... > out.jsonl
"""
import json
import re
import shlex
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LIB = Path(__file__).resolve().parent.parent / "rig" / "lib"
sys.path.insert(0, str(LIB))  # the modules below
import floor  # noqa: F401
import tracelog
from runner import dig, reader
from session import SessionDir, Tool, read_json

HELP_FLAGS = ("--help", "-h")
IDENTITY = ("runner", "model", "image_id", "runner_version", "variant",
            "rig_revision", "seed_sha256", "labels")  # session.json's
HEAD = ("session", *IDENTITY, "tool_sha256")  # a record's identity
PRICED = ("input", "cache_read", "cache_write", "output")


ERROR_HEAD = 200  # chars of an error's output kept

# shell syntax, for `runs`
OPERATORS = "();<>|&\n"
STARTS = frozenset(";&|(\n")
KEYWORDS = frozenset({"!", "{", "if", "then", "else", "elif", "while",
                      "until", "do"})
WRAPPERS = frozenset({"exec", "command", "env", "sudo", "nohup", "time",
                      "nice", "timeout", "xargs", "stdbuf"})
SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")


@dataclass
class Call:
    """A CLI invocation that ran."""

    ts: float
    argv: list[str]
    exit: int | None  # None: unfinished
    error: dict[str, str]  # its stderr's head, by field (error_head)
    output_chars: int

    @classmethod
    def of(cls, r: tracelog.Invocation) -> "Call":
        if "unfinished" in r:  # no streams, no exit
            return cls(r["ts"], r["argv"], None, {}, 0)
        if "merged" in r:
            chars = len(r["merged"])
        else:
            chars = len(r["stdout"]) + len(r["stderr"])
        return cls(r["ts"], r["argv"], r["exit"], error_head(r), chars)

    @property
    def line(self) -> str:
        return shlex.join(self.argv)

    @property
    def sub(self) -> str | None:
        """The first non-flag arg; None if there is none."""
        return next((x for x in self.argv[1:] if not x.startswith("-")), None)

    @property
    def help(self) -> str | None:
        """None: not a help call; "": top-level help; else the subcommand's."""
        args = self.argv[1:]
        if args[:1] == ["help"]:
            return args[1] if len(args) > 1 else ""
        if any(x in HELP_FLAGS for x in args):
            return self.sub or ""
        return None


def error_head(r: tracelog.Separate | tracelog.Merged) -> dict[str, str]:
    """What a call wrote to stderr, its head: {"stderr": …} — merged, the
    two as one: {"merged": …}."""
    if "merged" in r:
        return {"merged": r["merged"][:ERROR_HEAD]}
    return {"stderr": r["stderr"][:ERROR_HEAD]}


def informed(calls: list[Call], sub: str | None = None) -> list[str]:
    """The calls after the first help call, help calls dropped — of `sub`,
    after its own first help call, if given."""
    def boundary(c):
        return c.help is not None if sub is None else c.help == sub

    def attempt(c):
        return c.help is None and (sub is None or c.sub == sub)

    start = next((c.ts for c in calls if boundary(c)), None)
    if start is None:
        return []
    return [c.line for c in calls if c.ts > start and attempt(c)]


def words(line: str) -> list[str]:
    """A shell line's words, quotes removed, its operators apart; with
    unbalanced quotes, split on blanks."""
    lex = shlex.shlex(line, posix=True, punctuation_chars=OPERATORS)
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    try:
        return list(lex)
    except ValueError:
        return line.split()


def runs(line: str, paths: set[str]) -> bool:
    """Whether a shell line runs one of these paths as a command: a word in
    a command's place — first, or after an operator, a keyword or
    assignments — or any after a wrapper (env, xargs…), or so in a shell's
    -c string. A heuristic: what a variable, eval or script runs goes
    unseen; a wrapped command's argument (`xargs ls PATH`) counts."""
    place, wrapped, shell, script = True, False, False, False
    for w in (w.strip("`") for w in words(line)):
        if w and set(w) <= STARTS:
            place, wrapped, shell, script = True, False, False, False
        elif script:
            if not w.startswith("-"):
                if runs(w, paths):
                    return True
                script = False
        elif shell:
            if w.startswith("-") and not w.startswith("--") and "c" in w:
                script = True
            elif not w.startswith("-"):
                shell = False
        elif place or wrapped:
            if w in paths:
                return True
            if w.rsplit("/", 1)[-1] in SHELLS:
                place, wrapped, shell = False, False, True
            elif w in WRAPPERS:
                wrapped = True
            elif not (ASSIGNMENT.match(w) or w in KEYWORDS):
                place = False
    return False


def spellings(path: str) -> set[str]:
    """A path, and its twin across the image's merged /usr: /bin is
    /usr/bin, /sbin /usr/sbin."""
    for short in ("/bin/", "/sbin/"):
        if path.startswith("/usr" + short):
            return {path, path.removeprefix("/usr")}
        if path.startswith(short):
            return {path, "/usr" + path}
    return {path}


def bypass(session: dict[str, Any], td) -> dict[str, int] | None:
    """The turn's `bypass` entry."""
    name = session.get("runner")
    read = reader(name) if isinstance(name, str) else None
    if read is None:
        return None
    paths = {cli: spellings(str(Tool(kind="tool", source=t["source"])
                                .real_path(cli)))
             for cli, t in (session.get("tools") or {}).items()
             if t.get("kind") == "tool"}
    lines = [line for line, _ in read(td)]
    found = {cli: sum(runs(line, ps) for line in lines)
             for cli, ps in paths.items()}
    return {cli: n for cli, n in found.items() if n}


def tool_name(record: tracelog.Message) -> str | None:
    name = dig(record["msg"], "params", "name")
    return name if isinstance(name, str) else None


def request_id(msg: Any) -> str | int | None:
    rid = dig(msg, "id")
    return rid if isinstance(rid, (str, int)) else None


def text_chars(content: Any) -> int:
    if not isinstance(content, list):
        return 0
    return sum(len(c["text"]) for c in content
               if isinstance(c, dict) and isinstance(c.get("text"), str))


def cli_signals(calls: list[Call]) -> dict[str, Any]:
    """One CLI's calls, in time order, as its `cli` entry."""
    helps = {c.help for c in calls if c.help is not None}
    return {
        "calls": len(calls),
        "output_chars": sum(c.output_chars for c in calls),
        "subcommands": dict(Counter(c.sub or "(none)" for c in calls)),
        "help_calls": sum(c.help is not None for c in calls),
        "errors": [{"argv": c.argv, "exit": c.exit, **c.error}
                   for c in calls if c.exit],
        "post_help": informed(calls),
        "post_help_sub": {s: informed(calls, s) for s in sorted(helps - {""})},
    }


def by_cli(records: list[tracelog.Invocation]) -> dict[str, Any]:
    """The trace's records that ran, as {CLI name: its `cli` entry}."""
    calls: dict[str, list[Call]] = {}
    for r in sorted(tracelog.ran(records), key=lambda r: r["ts"]):
        calls.setdefault(r["argv"][0], []).append(Call.of(r))
    return {name: cli_signals(cs) for name, cs in calls.items()}


def result_chars(records: list[tracelog.Message],
                 calls: list[tracelog.Message]) -> int:
    """Text content of the results answering these tools/call requests."""
    ids = {request_id(r["msg"]) for r in calls} - {None}
    return sum(text_chars(dig(r["msg"], "result", "content"))
               for r in records
               if r["dir"] == tracelog.S2C and request_id(r["msg"]) in ids)


def priced(prices: dict[str, dict[str, float]], models: Iterable[Any],
           usage: dict[str, Any]) -> float | None:
    """USD at the first listed model's prices; None if none is listed, or
    input or output is not reported."""
    rate = next((prices[m] for m in models if m in prices), None)
    if rate is None or any(usage.get(f"{k}_tokens") is None
                           for k in ("input", "output")):
        return None
    tokens = [usage.get(f"{k}_tokens") or 0 for k in PRICED]
    return sum(n * rate[k] for n, k in zip(tokens, PRICED, strict=True)) / 1e6


def summary(sdir, session, td, prices):
    stats, usage = read_json(td.stats, {}), read_json(td.usage, {})
    if usage.get("input_tokens") is not None:
        writes = usage.get("cache_write_tokens") or 0
        usage["cache_miss"] = usage["input_tokens"] + writes
    mcp_records = tracelog.messages(td.mcp_trace)
    mcp = tracelog.ran(tracelog.tool_calls(mcp_records))
    tools = session.get("tools") or {}
    return {
        "session": str(sdir.path), "turn": stats.get("turn"),
        **{k: session.get(k) for k in IDENTITY},
        "tool_sha256": {name: t["sha256"] for name, t in tools.items()
                        if t.get("sha256")},
        **{k: v for k, v in stats.items() if k != "turn"},
        "usage": usage,
        "faults": td.faults(),
        "priced_usd": priced(prices, (session.get("model"), usage.get("model")),
                             usage) if prices else None,
        "cli": by_cli(tracelog.invocations(td.trace)),
        "mcp_tools": dict(Counter(tool_name(r) for r in mcp)),
        "mcp_output_chars": result_chars(mcp_records, mcp),
        "bypass": bypass(session, td),
    }


def merged(values: list[Any]) -> Any:
    """Turns' values as one, missing ones (None) left out: numbers added,
    lists joined, dicts merged key by key, booleans or'ed; else the value
    they share — None if they differ, in value or kind."""
    present = [v for v in values if v is not None]
    if not present:
        return None
    if all(isinstance(v, dict) for v in present):
        keys = dict.fromkeys(k for v in present for k in v)
        return {k: merged([v.get(k) for v in present]) for k in keys}
    if all(isinstance(v, bool) for v in present):
        return any(present)
    if all(isinstance(v, (int, float)) and not isinstance(v, bool)
           for v in present):
        return sum(present)
    if all(isinstance(v, list) for v in present):
        return [x for v in present for x in v]
    first = present[0]
    return first if all(type(v) is type(first) and v == first
                        for v in present) else None


def per_session(turns: list[dict[str, Any]]) -> dict[str, Any]:
    """A session's turn records as one."""
    rec = {k: turns[0][k] for k in HEAD}
    rec.update(turns=len(turns), exits=[t.get("exit") for t in turns],
               interrupted=[t.get("interrupted") for t in turns],
               faults=sorted({f for t in turns for f in t["faults"]}))
    rest = merged([{k: v for k, v in t.items()
                    if k not in (*rec, "turn", "exit", "tools")}
                   for t in turns])
    if rest.get("wall_s") is not None:
        rest["wall_s"] = round(rest["wall_s"], 1)
    return {**rec, **rest}


def load_prices(path):
    prices = read_json(Path(path))
    if not isinstance(prices, dict):
        sys.exit(f"summarize: --prices wants a JSON object file: {path}")
    def number(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool)

    bad = [m for m, rate in prices.items()
           if not (isinstance(rate, dict)
                   and all(number(rate.get(k)) for k in PRICED))]
    if bad:
        sys.exit(f"summarize: {path}: each model wants numbers for "
                 f"{', '.join(PRICED)}: " + ", ".join(bad))
    return prices


def main(argv):
    prices, sessions = None, False
    while argv[:1] in (["--prices"], ["--sessions"]):
        if argv[0] == "--sessions":
            sessions, argv = True, argv[1:]
        elif len(argv) > 1:
            prices, argv = load_prices(argv[1]), argv[2:]
        else:
            break
    if not argv or argv[0].startswith("-"):
        sys.exit((__doc__ or "").rsplit("\n\n", 1)[1].strip())  # its Usage line
    for sdir in map(SessionDir, map(Path, argv)):
        if not sdir.exists():
            sys.exit(f"summarize: not a rig session: {sdir.path}")
        session = read_json(sdir.record)
        turns = [summary(sdir, session, td, prices) for td in sdir.turns()]
        for rec in [per_session(turns)] if sessions and turns else turns:
            print(json.dumps(rec, ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1:])
