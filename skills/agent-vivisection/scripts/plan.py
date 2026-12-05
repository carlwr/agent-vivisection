#!/usr/bin/env python3
"""A batch.py PLAN for a matrix: each combination of factor levels, each
replicate, one session — JSONL on stdout.

SPEC: JSON —

  {"dir": DIR, "reps": N, "labels": {KEY: VALUE, ...},
   "steps": [[COMMAND, ARG...], ...],
   "factors": {FACTOR: {LEVEL: {COMMAND: [ARG...], "reps": N}, ...}, ...}}

- sessions: DIR/LEVEL-...-rN, a level per factor
- steps: a batch.py plan's, the first a start or run; a level's args join
  each step of their COMMAND, those after `--` after it
- `{FACTOR}` in an arg: the session's level; `{rep}`: its replicate
- reps: a level's, for its combinations — the fewest where levels set
  several; else the top-level reps (default 1)
- labels: FACTOR=LEVEL, rep=N and the spec's, on the first step
- a factor's levels as a list of names: none with args or reps
- order: replicate-major, then factors as listed, the last fastest — the
  compared one last: a batch cut short leaves whole blocks of it
- relative paths: batch.py's cwd resolves them

Usage: plan.py SPEC > PLAN
"""
import argparse
import itertools
import json
import re
import sys
from pathlib import Path

TOP = {"dir", "reps", "labels", "steps", "factors"}
CREATING = {"start", "run"}
FACTOR = re.compile(r"[A-Za-z_]\w*")
LEVEL = re.compile(r"[A-Za-z0-9][\w.-]*")
SLOT = re.compile(r"\{(\w+)\}")


class SpecError(Exception):
    pass


def need(ok, message):
    if not ok:
        raise SpecError(message)


def unique(pairs):
    keys = [k for k, _ in pairs]
    dup = sorted({k for k in keys if keys.count(k) > 1})
    need(not dup, f"duplicate keys {dup}")
    return dict(pairs)


def strings(x, where):
    need(isinstance(x, list) and all(isinstance(a, str) for a in x),
         f"{where}: not a list of strings")
    return x


def count(x, where):
    need(type(x) is int and x > 0, f"{where}: not a positive integer")
    return x


def keys_in(obj, allowed, where):
    need(isinstance(obj, dict), f"{where}: not an object")
    unknown = sorted(set(obj) - allowed)
    need(not unknown, f"{where}: unknown keys {unknown}")
    return obj


def level(body, commands, where):
    keys_in(body, commands | {"reps"}, where)
    args = {c: strings(a, f"{where}.{c}") for c, a in body.items()
            if c != "reps"}
    reps = count(body["reps"], f"{where}.reps") if "reps" in body else None
    return args, reps


def levels(body, commands, factor):
    if isinstance(body, list):
        strings(body, factor)
        need(len(set(body)) == len(body), f"{factor}: duplicate levels")
        body = dict.fromkeys(body, {})
    need(isinstance(body, dict) and body,
         f"{factor}: no levels, as a list or object")
    for name in body:
        need(bool(LEVEL.fullmatch(name)), f"{factor}: bad level name {name!r}")
    return {name: level(b, commands, f"{factor}.{name}")
            for name, b in body.items()}


def filled(args, values, where):
    def one(m):
        need(m[1] in values, f"{where}: {m[0]} names no factor, nor rep")
        return values[m[1]]
    return [SLOT.sub(one, a) for a in args]


def joined(parts):
    head, tail, cut = [], [], False
    for p in parts:
        i = p.index("--") if "--" in p else len(p)
        head += p[:i]
        tail += p[i + 1:]
        cut |= i < len(p)
    return head + (["--", *tail] if cut else [])


def parsed(spec):
    keys_in(spec, TOP, "SPEC")
    missing = sorted({"dir", "steps", "factors"} - set(spec))
    need(not missing, f"SPEC: missing {missing}")
    need(isinstance(spec["dir"], str) and spec["dir"], "dir: not a path")
    steps = spec["steps"]
    need(isinstance(steps, list) and steps, "steps: none")
    for i, s in enumerate(steps):
        need(bool(strings(s, f"steps[{i}]")), f"steps[{i}]: no command")
    need(steps[0][0] in CREATING, "steps[0]: not a start or run")
    labels = spec.get("labels", {})
    need(isinstance(labels, dict)
         and all(k and "=" not in k and isinstance(v, str)
                 for k, v in labels.items()),
         "labels: not {KEY: VALUE} strings, KEY without `=`")
    factors = spec["factors"]
    need(isinstance(factors, dict) and factors,
         "factors: none, as an object")
    for f in factors:
        need(bool(FACTOR.fullmatch(f)), f"factors: bad name {f!r}")
        need(f != "rep" and f not in labels,
             f"factors: {f!r} also a label (rep is one)")
    need("rep" not in labels, "labels: rep is the replicate's")
    commands = {s[0] for s in steps}
    return (Path(spec["dir"]), steps, labels,
            {f: levels(b, commands, f) for f, b in factors.items()},
            count(spec.get("reps", 1), "reps"))


def plan(spec):
    root, steps, labels, factors, default = parsed(spec)
    cells = []
    for combo in itertools.product(*([(f, name, args, reps)
                                       for name, (args, reps) in ls.items()]
                                     for f, ls in factors.items())):
        given = [r for *_, r in combo if r is not None]
        cells.append((combo, min(given) if given else default))
    seen = set()
    for rep in range(1, max(n for _, n in cells) + 1):
        for combo, n in cells:
            if rep > n:
                continue
            chosen = {f: name for f, name, _, _ in combo}
            session = root / f"{'-'.join(chosen.values())}-r{rep}"
            need(session not in seen, f"two cells named {session}")
            seen.add(session)
            values = {**chosen, "rep": str(rep)}
            tags = [a for k, v in {**values, **labels}.items()
                    for a in ("--label", f"{k}={v}")]
            out = []
            for i, (command, *args) in enumerate(steps):
                parts = [tags] if i == 0 else []
                parts.append(filled(args, values, f"steps[{i}]"))
                parts += [filled(a.get(command, []), values,
                                 f"{f}.{name}.{command}")
                          for f, name, a, _ in combo]
                out.append([command, *joined(parts)])
            yield {"session": str(session), "steps": out}


def main():
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("spec", type=Path)
    args = p.parse_args()
    try:
        spec = json.loads(args.spec.read_text(), object_pairs_hook=unique)
        lines = [json.dumps(s, ensure_ascii=False) + "\n" for s in plan(spec)]
    except (OSError, ValueError, SpecError) as e:
        sys.exit(f"plan.py: {e}")
    sys.stdout.writelines(lines)


if __name__ == "__main__":
    main()
