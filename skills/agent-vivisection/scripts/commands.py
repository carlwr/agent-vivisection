#!/usr/bin/env python3
"""The shell commands an AUT ran, from its transcripts, as JSONL: one record
per command — session, turn, runner, command, exit (null: not reported;
what else a runner reports: its adapter's `commands`).

The traces record only traced tools; this covers everything the AUT's shell
ran, traced or not — e.g. a command its environment lacks, reached by
absolute path or sought on the network. --grep REGEX keeps the commands
matching it (Python re, searched).

Runners: those in rig/runners whose RUNNER reads their transcripts
(`Runner.commands`), as the rig copies them out; a turn whose format is not
recognized yields nothing; a runner given by path, a warning.

Usage: commands.py [--grep REGEX] SESSION_DIR... > out.jsonl
"""
import json
import re
import sys
from functools import cache
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "rig" / "lib"
sys.path.insert(0, str(LIB))  # the modules below
import floor  # noqa: F401
import runner
from session import SessionDir, read_json


@cache
def reader(name: str) -> runner.Reader | None:
    """The reader of a runner in rig/runners, by name; None for another —
    one given by path is never loaded here."""
    known = {a.parent.name: a for a in runner.RUNNERS.glob("*/adapter.py")}
    return runner.load(known[name]).commands if name in known else None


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
            sys.exit(f"commands: not a rig session: {sdir.path}")
        name = read_json(sdir.record).get("runner")
        read = reader(name) if isinstance(name, str) else None
        if not read:
            print(f"warning: {sdir.path}: runner {name}: transcripts not "
                  f"read", file=sys.stderr)
            continue
        for td in sdir.turns():
            for command, code in read(td):
                if pattern and not pattern.search(command):
                    continue
                print(json.dumps({"session": sdir.path.name, "turn": td.n,
                                  "runner": name, "command": command,
                                  "exit": code}))


if __name__ == "__main__":
    main(sys.argv[1:])
