#!/usr/bin/env python3
"""Run planned rig sessions in parallel; resumable.

PLAN: JSONL, one session per line:

  {"session": DIR, "steps": [[COMMAND, ARG...], ...]}

Each step runs `rig COMMAND DIR ARG...`, in order — e.g. start, turn, revoke,
turn; or one run — then `rig stop DIR` if the session is still up.

- done (session.json stopped): skipped — delete a dir to rerun it
- left half-run by an earlier batch: stopped, moved aside to a hidden
  `.NAME.aborted-<time>` beside it, rerun
- a failing step (nonzero exit) ends its session, unless --keep-going; a
  failing start always does
- failed: a failing step, or a turn with faults (TurnDir.faults in
  rig/lib/session.py)
- plans start in file order — interleave factors (e.g. replicate-major) so a
  batch cut short leaves a balanced part of the matrix
- PLAN is re-read before each session starts: a session gone from it is
  dropped, not started; lines added wait for the next batch; a PLAN not
  parsing (mid-write) trims nothing
- credentials: the batch's environment, as for rig itself

Out: one JSONL record per plan, as each ends: {session, status (done |
skipped | failed | not_started | dropped), steps: [{step, exit}], faults:
{turn: [...]}, wall_s, stderr: the last failing step's, its tail}.

Usage: batch.py PLAN [-j N] [--keep-going] [--max-failures N]
"""
import argparse
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RIG = Path(__file__).resolve().parent.parent / "rig"
sys.path.insert(0, str(RIG / "lib"))  # the modules below
import floor  # noqa: F401
from session import SessionDir, read_json

STDERR_TAIL = 500


def rig(*args):
    return subprocess.run([str(RIG / "rig.py"), *map(str, args)],
                          capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)


def stopped(sdir):
    return bool(read_json(sdir.record, {}).get("stopped"))


def set_aside(sdir):
    """An earlier batch's half-run session: stopped, moved aside."""
    rig("stop", sdir.path)
    dead = sdir.path.with_name(f".{sdir.path.name}.aborted-{int(time.time())}")
    sdir.path.rename(dead)


def session_path(plan) -> Path:
    return Path(plan["session"]).expanduser().resolve()


def read_plans(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]


def dropped(path: Path, plan) -> bool:
    """Whether PLAN, as it is now, no longer holds this plan's session —
    not if it does not parse."""
    try:
        now = {session_path(p) for p in read_plans(path)}
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"batch: {path} unread, nothing trimmed: {e}", file=sys.stderr)
        return False
    return session_path(plan) not in now


def faults(sdir):
    return {td.path.name: f for td in sdir.turns() if (f := td.faults())}


def run_plan(plan, keep_going):
    sdir = SessionDir(session_path(plan))
    if stopped(sdir):
        return {"session": str(sdir.path), "status": "skipped"}
    if sdir.exists():
        set_aside(sdir)
    t0 = time.monotonic()
    steps, failed_stderr = [], None
    for step in plan["steps"]:
        p = rig(step[0], sdir.path, *step[1:])
        steps.append({"step": step[0], "exit": p.returncode})
        if p.returncode:
            failed_stderr = p.stderr[-STDERR_TAIL:]
            if not keep_going or step[0] == "start":
                break
    if sdir.exists() and not stopped(sdir):
        rig("stop", sdir.path)
    found = faults(sdir) if sdir.exists() else {}
    failed = failed_stderr is not None or bool(found)
    return {"session": str(sdir.path), "status": "failed" if failed else "done",
            "steps": steps, "faults": found,
            "wall_s": round(time.monotonic() - t0, 1),
            "stderr": failed_stderr}


def main():
    p = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0],
        epilog="Plan format and semantics: this script's header.")
    p.add_argument("plan", type=Path)
    p.add_argument("-j", "--jobs", type=int, default=4, metavar="N",
                   help="sessions at once (default 4) — mind the engine's "
                        "memory")
    p.add_argument("--keep-going", action="store_true",
                   help="run a session's remaining steps past a failing one")
    p.add_argument("--max-failures", type=int, default=0, metavar="N",
                   help="after N failed sessions, start no more (default 0: "
                        "no limit) — e.g. a capped key failing every turn")
    args = p.parse_args()
    plans = read_plans(args.plan)
    lock, failures = threading.Lock(), [0]

    def one(plan):
        with lock:
            cut = args.max_failures and failures[0] >= args.max_failures
        if cut:
            record = {"session": plan["session"], "status": "not_started"}
        elif dropped(args.plan, plan):
            record = {"session": plan["session"], "status": "dropped"}
        else:
            record = run_plan(plan, args.keep_going)
        with lock:
            failures[0] += record["status"] == "failed"
            print(json.dumps(record, ensure_ascii=False), flush=True)

    with ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(one, plans))
    return 1 if failures[0] else 0


if __name__ == "__main__":
    sys.exit(main())
