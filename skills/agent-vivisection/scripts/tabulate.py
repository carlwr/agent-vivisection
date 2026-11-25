#!/usr/bin/env python3
"""Tabulate JSONL rows — e.g. summarize's, joined with grades — as a markdown
table; every cell carries its n.

Fields are dotted paths into a row: `labels.arm`, `usage.cache_miss`,
`cli.mycli.calls`. A row missing a field is left out of that column only.
A list or dict groups by its JSON text — `faults`: `[]`, `["no_final"]`.

Groups (default):
  --rate F    share of rows with F truthy: `62% 18/29 [44–77]` — the
              bracket: Wilson 95% interval
  --median F, --mean F, --sum F    numbers; `(n 27)` where fewer rows than
                          the group have F — a sum then leaves some out

Pivot (--cols F,...): one column per level combination of the fields, plus
totals; a cell: its row count — e.g. sessions per cell of a matrix — or the
one --rate, --median, --mean or --sum asked for.

Pairs (--pair F=A,B --on KEYS --rate R): rows matched on KEYS, F's level A
against level B — both, A only, B only, neither; p: two-sided exact sign
test on the discordant pairs. A key matching several rows of one level is an
error: KEYS must name a single run per level.

Usage: tabulate.py ROWS [--by F,...] [--rate F]... [--median F]... [--mean F]...
                [--sum F]...
       tabulate ROWS --by F,... --cols F,... [--rate F | --median F | --mean F
                | --sum F]
       tabulate ROWS --pair F=A,B --on F,... --rate F [--by F,...]
       ROWS: a JSONL file, or - for stdin; --json: JSON rows instead
"""
import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from math import comb, fsum, sqrt
from typing import Any

Z95 = 1.96
AGGREGATES = {"median": statistics.median, "mean": statistics.mean,
              "sum": fsum}
NONE = "–"  # a cell with no value


def get(row: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(row, dict) or part not in row:
            return None
        row = row[part]
    return row


def fields(arg: str | None) -> list[str]:
    return [f for f in arg.split(",") if f] if arg else []


def levels_of(row, fs):
    """The row's levels of fields fs, hashable: a list or dict as its JSON
    text."""
    def one(v):
        if isinstance(v, (list, dict)):
            return json.dumps(v, ensure_ascii=False, sort_keys=True)
        return v
    return tuple(one(get(row, f)) for f in fs)


def order(key):
    """Group keys sorted with numbers as numbers, missing values last."""
    def one(v):
        if v is None:
            return (2, "")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return (0, v)
        return (1, str(v))
    return tuple(one(v) for v in key)


def wilson(k: int, n: int) -> tuple[float, float] | tuple[None, None]:
    """The Wilson 95% interval of k successes in n."""
    if not n:
        return None, None
    p = k / n
    d = 1 + Z95 ** 2 / n
    mid = (p + Z95 ** 2 / (2 * n)) / d
    half = Z95 * sqrt(p * (1 - p) / n + Z95 ** 2 / (4 * n * n)) / d
    return max(0.0, mid - half), min(1.0, mid + half)


def sign_p(a: int, b: int) -> float | None:
    """Two-sided exact binomial p for discordant counts a vs b."""
    n = a + b
    if not n:
        return None
    tail = sum(comb(n, i) for i in range(min(a, b) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


@dataclass
class Rate:
    """A --rate cell: k of n rows with the field truthy."""

    k: int
    n: int

    def text(self) -> str:
        lo, hi = wilson(self.k, self.n)
        if lo is None or hi is None:  # n == 0
            return NONE
        return (f"{100 * self.k / self.n:.0f}% {self.k}/{self.n} "
                f"[{100 * lo:.0f}–{100 * hi:.0f}]")


@dataclass
class Stat:
    """A --median, --mean or --sum cell, over the n rows with the field a
    number; `short`: fewer than the group's rows."""

    value: float | None
    n: int
    short: bool

    def text(self) -> str:
        value = NONE if self.value is None else f"{self.value:.4g}"
        return value + (f" (n {self.n})" if self.short else "")


def groups(rows, by):
    g = defaultdict(list)
    for r in rows:
        g[levels_of(r, by)].append(r)
    return sorted(g.items(), key=lambda kv: order(kv[0]))


def asked(args: argparse.Namespace) -> list[tuple[str, str]]:
    """The aggregates asked for, as (rate | median | mean | sum, field), in
    column order."""
    return [(kind, f) for kind in ("rate", *AGGREGATES)
            for f in getattr(args, kind)]


def metrics(rs: list[Any], aggregates: list[tuple[str, str]]
            ) -> dict[str, Rate | Stat]:
    """The rows' aggregates, by column name."""
    rec: dict[str, Rate | Stat] = {}
    for kind, f in aggregates:
        if kind == "rate":
            flags = [bool(v) for r in rs if (v := get(r, f)) is not None]
            rec[f"rate:{f}"] = Rate(sum(flags), len(flags))
        else:
            vals = [v for r in rs if isinstance(v := get(r, f), (int, float))
                    and not isinstance(v, bool)]
            rec[f"{kind}:{f}"] = Stat(AGGREGATES[kind](vals) if vals else None,
                                      len(vals), len(vals) < len(rs))
    return rec


def group_table(rows, args):
    by = fields(args.by)
    return by, [dict(zip(by, key, strict=True), n=len(rs),
                     **metrics(rs, asked(args)))
                for key, rs in groups(rows, by)]


def pivot_table(rows, args):
    by, cols, aggregates = fields(args.by), fields(args.cols), asked(args)
    if len(aggregates) > 1:
        sys.exit("tabulate: --cols takes at most one --rate, --median, "
                 "--mean, --sum")

    def value(rs):
        if not rs:
            return None
        found = metrics(rs, aggregates)
        return next(iter(found.values())) if found else len(rs)

    def level(r):
        return levels_of(r, cols)

    levels = sorted({level(r) for r in rows}, key=order)
    names = [" / ".join(NONE if v is None else str(v) for v in k)
             for k in levels]

    def line(head, rs):
        return {**head, **{name: value([r for r in rs if level(r) == k])
                           for k, name in zip(levels, names, strict=True)},
                "total": value(rs)}

    out = [line(dict(zip(by, key, strict=True)), rs)
           for key, rs in groups(rows, by)]
    if by:
        out.append(line({f: "total" if i == 0 else "" for i, f in
                         enumerate(by)}, rows))
    return by, out


def pair_table(rows, args):
    field, _, levels = args.pair.partition("=")
    a, _, b = levels.partition(",")
    if not (field and a and b and args.on and len(args.rate) == 1):
        sys.exit("tabulate: --pair F=A,B wants --on KEYS and one --rate")
    on, by, rate = fields(args.on), fields(args.by), args.rate[0]
    matched = defaultdict(dict)
    for r in rows:
        level = get(r, field)
        if str(level) not in (a, b):
            continue
        key = levels_of(r, on)
        if str(level) in matched[key]:
            ids = dict(zip(on, key, strict=True))
            sys.exit(f"tabulate: several rows for {ids}, "
                     f"{field}={level}: add fields to --on")
        matched[key][str(level)] = r
    pairs = [(p[a], p[b]) for p in matched.values() if len(p) == 2
             and get(p[a], rate) is not None and get(p[b], rate) is not None]
    g = defaultdict(list)
    for ra, rb in pairs:
        g[levels_of(ra, by)].append((bool(get(ra, rate)),
                                     bool(get(rb, rate))))
    out = []
    for key in sorted(g, key=order):
        ps = g[key]
        a_only = sum(x and not y for x, y in ps)
        b_only = sum(y and not x for x, y in ps)
        both = sum(x and y for x, y in ps)
        out.append(dict(zip(by, key, strict=True), pairs=len(ps), both=both,
                        **{f"{a} only": a_only, f"{b} only": b_only},
                        neither=len(ps) - both - a_only - b_only,
                        p=sign_p(a_only, b_only)))
    return by, out


def cell(v: Any) -> str:
    if isinstance(v, (Rate, Stat)):
        return v.text()
    if isinstance(v, float):
        return f"{v:.3g}"
    return NONE if v is None else str(v)


def escaped(text: str) -> str:
    """Text as a markdown table cell: on one line, its pipes not column
    breaks."""
    return " ".join(text.splitlines()).replace("|", "\\|")


def markdown(recs: list[dict[str, Any]]) -> str:
    if not recs:
        return "(no rows)"
    head = list(recs[0])

    def row(cells: list[str]) -> str:
        return "| " + " | ".join(map(escaped, cells)) + " |"

    return "\n".join([row(head), "|" + "---|" * len(head),
                      *(row([cell(r[h]) for h in head]) for r in recs)])


def main():
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0],
                                epilog="Cell formats: this script's header.")
    p.add_argument("rows")
    p.add_argument("--by", metavar="F,...")
    p.add_argument("--rate", action="append", default=[], metavar="F")
    p.add_argument("--median", action="append", default=[], metavar="F")
    p.add_argument("--mean", action="append", default=[], metavar="F")
    p.add_argument("--sum", action="append", default=[], metavar="F")
    p.add_argument("--cols", metavar="F,...")
    p.add_argument("--pair", metavar="F=A,B")
    p.add_argument("--on", metavar="F,...")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()
    src = sys.stdin if args.rows == "-" else open(args.rows)
    rows = [json.loads(line) for line in src if line.strip()]
    table = pair_table if args.pair else pivot_table if args.cols \
        else group_table
    _, recs = table(rows, args)
    if args.json:
        for rec in recs:
            print(json.dumps(rec, ensure_ascii=False, default=asdict))
    else:
        print(markdown(recs))


if __name__ == "__main__":
    main()
