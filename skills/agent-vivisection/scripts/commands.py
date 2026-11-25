#!/usr/bin/env python3
"""The shell commands an AUT ran, from its transcripts, as JSONL: one record
per command — session, turn, runner, command, exit (null: not reported;
claude: 1 for an error result, else 0).

The traces record only traced tools; this covers everything the AUT's shell
ran, traced or not — e.g. a command its environment lacks, reached by
absolute path or sought on the network. --grep REGEX keeps the commands
matching it (Python re, searched).

Runners: claude, codex, deepseek, opencode — transcript formats as the rig
copies them out; a turn whose format is not recognized yields nothing.

Usage: commands.py [--grep REGEX] SESSION_DIR... > out.jsonl
"""
import json
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "rig" / "lib"
if sys.version_info < (3, 11):
    sys.exit(f"{Path(__file__).name}: needs Python 3.11+, "
             f"not {sys.version.split()[0]}")
sys.path.insert(0, str(LIB))  # the module below
from session import SessionDir, TurnDir, jsonl, read_json

# a turn's commands: (command line, exit status or None)
Commands = Iterator[tuple[str, int | None]]


def claude(td: TurnDir[Path]) -> Commands:
    calls, errors = [], {}
    for e in jsonl(td.transcript):
        content = (e.get("message") or {}).get("content")
        for c in content if isinstance(content, list) else []:
            if c.get("type") == "tool_use" and c.get("name") == "Bash":
                calls.append(c)
            elif c.get("type") == "tool_result":
                errors[c.get("tool_use_id")] = bool(c.get("is_error"))
    for c in calls:  # exit: 1 for an error result — the code itself is not kept
        err = errors.get(c.get("id"))
        yield ((c.get("input") or {}).get("command", ""),
               None if err is None else int(err))


def codex(td: TurnDir[Path]) -> Commands:
    for e in jsonl(td.transcript):
        it = e.get("item") or {}
        if e.get("type") == "item.completed" and \
                it.get("type") == "command_execution":
            yield it.get("command", ""), it.get("exit_code")


def opencode(td: TurnDir[Path]) -> Commands:
    for e in jsonl(td.transcript):
        part = e.get("part") or {}
        if e.get("type") == "tool_use" and part.get("tool") == "bash":
            state = part.get("state") or {}
            yield ((state.get("input") or {}).get("command", ""),
                   (state.get("metadata") or {}).get("exit"))


def deepseek(td: TurnDir[Path]) -> Commands:
    calls = read_json(td.path / "transcript.json", [])
    for call in calls:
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
    """A deepseek `bash` result's exit status: its `[exit=N]` head, else 0;
    None for no result, or the adapter's own ERROR (e.g. timed out)."""
    if result is None or result.startswith("ERROR: "):
        return None
    m = re.match(r"\[exit=(\d+)\]", result)
    return int(m[1]) if m else 0


READERS: dict[str, Callable[[TurnDir[Path]], Commands]] = {
    "claude": claude, "codex": codex, "opencode": opencode,
    "deepseek": deepseek}


def main(argv):
    pattern = None
    if argv[:1] == ["--grep"]:
        if len(argv) < 2:
            sys.exit(__doc__)
        pattern, argv = re.compile(argv[1]), argv[2:]
    if not argv or argv[0] in ("-h", "--help"):
        sys.exit(__doc__)
    for sdir in map(SessionDir, map(Path, argv)):
        if not sdir.exists():
            continue
        runner = read_json(sdir.record).get("runner")
        read = READERS.get(runner)
        if not read:
            continue
        for td in sdir.turns():
            for command, code in read(td):
                if pattern and not pattern.search(command):
                    continue
                print(json.dumps({"session": sdir.path.name, "turn": td.n,
                                  "runner": runner, "command": command,
                                  "exit": code}))


if __name__ == "__main__":
    main(sys.argv[1:])
