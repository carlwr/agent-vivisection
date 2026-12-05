#!/usr/bin/env python3
"""Tabulate JSONL rows — e.g. summarize's, joined with grades — as a markdown
table; every cell carries its n.

Join (--join FILE): FILE's JSONL rows — e.g. grades — each naming a session
dir (`session`), and a turn (`turn`) or not; its other fields added to the
rows of that session, and turn; session dirs compared as resolved paths. A
field a row holds already, with another value: an error; FILE rows matching
no row: counted on stderr.

Fields are dotted paths into a row: `labels.arm`, `usage.cache_miss`,
`cli.mycli.calls`. A list or dict groups by its JSON text — `faults`: `[]`,
`["no_final"]`.

Groups (default):
  --rate F    share of rows with F true: `62% 18/29 [44–77]` — the
              bracket: Wilson 95% interval; F true or false (1 or 0)
  --median F, --mean F, --sum F    F a number

F null or missing: the row left out, counted — `(3 missing)`; another kind:
an error.

Band (--band [LO-HI], percentages, 20-80 bare): each --rate cell adds what
its rows are worth as rows at 50% — n·4p(1−p), n effective as for the
interval: a row near 0% or 100% tells levels apart little — and, a rate
outside LO–HI, which side: `97% 30/31 [84–99] (≈4 at 50%; above 20–80%)`.
A total: at its pooled rate — the one to tune an item by.

Pivot (--cols F,...): one column per level combination of the fields, plus
totals; a cell: its row count — e.g. sessions per cell of a matrix — or the
one --rate, --median, --mean or --sum asked for. A total's rate, median or
mean weights its cells equally — or by --weight W, a number per cell; the
interval: at the effective n; a cell empty: no value.

Pairs (--pair F=A,B --on KEYS --rate R): rows matched on KEYS, F's level A
against level B — both, A only, B only, neither; p: two-sided exact sign
test on the discordant pairs; counted apart: missing (R null in either) and
unmatched (one level only). A key matching several rows of one level is an
error: KEYS must name a single run per level.

Usage: tabulate.py ROWS [--by F,...] [--rate F]... [--median F]... [--mean F]...
                [--sum F]...
       tabulate ROWS --by F,... --cols F,... [--rate F | --median F | --mean F
                | --sum F] [--weight W]
       tabulate ROWS --pair F=A,B --on F,... --rate F [--by F,...]
       ROWS: a JSONL file, or - for stdin; --json: JSON rows instead;
       --join FILE: before any of these; --band [LO-HI]: with --rate
"""
import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from fractions import Fraction
from itertools import accumulate
from math import comb, fsum, isfinite, sqrt
from typing import Any, NoReturn

Z95 = 1.96
STATS = ("median", "mean", "sum")
NONE = "–"  # a cell with no value
Cells = list[list[Any]]
Band = tuple[float, float]


def get(row: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(row, dict) or part not in row:
            return None
        row = row[part]
    return row


def fail(message: str) -> NoReturn:
    sys.exit(f"tabulate: {message}")


def as_flag(v: Any, f: str, row: Any) -> bool | None:
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return v == 1
    fail(f"--rate {f} wants true or false (1 or 0), not {json.dumps(v)}: "
         f"{json.dumps(row)[:120]}")


def is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and isfinite(v)


def as_number(v: Any, f: str, row: Any) -> float | None:
    if v is None or is_number(v):
        return v
    fail(f"{f} wants a number, not {json.dumps(v)}: {json.dumps(row)[:120]}")


def fields(arg: str | None) -> list[str]:
    return [f for f in arg.split(",") if f] if arg else []


def hashable(v: Any) -> Any:
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False, sort_keys=True)
    return v


def levels_of(row, fs):
    return tuple(hashable(get(row, f)) for f in fs)


def order(key):
    """Group keys sorted with numbers as numbers, missing values last."""
    def one(v):
        if v is None:
            return (2, "")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return (0, v)
        return (1, str(v))
    return tuple(one(v) for v in key)


def wilson(k: float, n: float) -> tuple[float, float] | tuple[None, None]:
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


def parse_band(arg: str | None) -> Band | None:
    if arg is None:
        return None
    lo, sep, hi = arg.partition("-")
    try:
        band = float(lo) / 100, float(hi) / 100
    except ValueError:
        band = None
    if not sep or band is None or not 0 <= band[0] < band[1] <= 1:
        fail(f"--band wants LO-HI, percentages, LO below HI: not {arg}")
    return band


def at_half(rate: float, n: float) -> float:
    return n * 4 * rate * (1 - rate)


def side_of(rate: float, band: Band) -> str | None:
    return "below" if rate < band[0] else "above" if rate > band[1] else None


def notes(weights: str | None, empty: int, missing: int) -> str:
    return "".join([f" (cells weighted {weights})" if weights else "",
                    f" ({empty} cells empty)" if empty else "",
                    f" ({missing} missing)" if missing else ""])


def weighted(cells: Cells, weights: list[Fraction]
             ) -> list[tuple[Fraction, Fraction]]:
    return [(Fraction(x), w / len(c))
            for c, w in zip(cells, weights, strict=True) for x in c]


def reweighted(pairs: list[tuple[Fraction, Fraction]], how: str
               ) -> str | None:
    return how if len({u for _, u in pairs}) > 1 else None


def empties(cells: Cells) -> int:
    return sum(not c for c in cells) if len(cells) > 1 else 0


def weighted_median(pairs: list[tuple[Fraction, Fraction]]) -> Fraction:
    ranked = sorted(pairs)
    below = list(accumulate(u for _, u in ranked))
    i = next(i for i, b in enumerate(below) if b >= below[-1] / 2)
    x = ranked[i][0]
    return (x + ranked[i + 1][0]) / 2 if below[i] == below[-1] / 2 else x


@dataclass
class Rate:
    """A --rate cell: k of n rows with the field true."""

    k: int
    n: int
    missing: int
    rate: float | None
    lo: float | None
    hi: float | None
    weights: str | None
    empty: int
    band: Band | None = None
    at_half: float | None = None
    side: str | None = None

    @classmethod
    def of(cls, cells: Cells, weights: list[Fraction], how: str,
           missing: int, band: Band | None = None) -> "Rate":
        pairs = weighted(cells, weights)
        k, n, empty = int(sum(x for x, _ in pairs)), len(pairs), empties(cells)
        if empty or not n:
            return cls(k, n, missing, None, None, None, None, empty)
        total = sum(u for _, u in pairs)
        rate = sum(x * u for x, u in pairs) / total
        n_eff = total ** 2 / sum(u * u for _, u in pairs)
        lo, hi = wilson(float(rate * n_eff), float(n_eff))
        r = float(rate)
        return cls(k, n, missing, r, lo, hi, reweighted(pairs, how), 0, band,
                   *((at_half(r, float(n_eff)), side_of(r, band)) if band
                     else (None, None)))

    def text(self) -> str:
        if self.rate is None or self.lo is None or self.hi is None:
            return NONE + notes(None, self.empty, self.missing)
        return (f"{100 * self.rate:.0f}% {self.k}/{self.n} "
                f"[{100 * self.lo:.0f}–{100 * self.hi:.0f}]"
                + notes(self.weights, 0, self.missing) + self.band_note())

    def band_note(self) -> str:
        if self.band is None or self.at_half is None:
            return ""
        lo, hi = self.band
        side = f"; {self.side} {100 * lo:.0f}–{100 * hi:.0f}%" if self.side \
            else ""
        return f" (≈{self.at_half:.0f} at 50%{side})"


@dataclass
class Stat:
    """A --median, --mean or --sum cell, over the n rows with the field a
    number."""

    value: float | None
    n: int
    missing: int
    weights: str | None
    empty: int

    @classmethod
    def of(cls, kind: str, cells: Cells, weights: list[Fraction], how: str,
           missing: int) -> "Stat":
        pairs, empty = weighted(cells, weights), empties(cells)
        if kind == "sum":
            value = fsum(x for c in cells for x in c) if pairs else None
            return cls(value, len(pairs), missing, None, 0)
        if empty or not pairs:
            return cls(None, len(pairs), missing, None, empty)
        value = weighted_median(pairs) if kind == "median" else \
            sum(x * u for x, u in pairs) / sum(u for _, u in pairs)
        return cls(float(value), len(pairs), missing, reweighted(pairs, how),
                   0)

    def text(self) -> str:
        value = NONE if self.value is None else f"{self.value:.4g}"
        return value + notes(self.weights, self.empty, self.missing)


def groups(rows, by):
    g = defaultdict(list)
    for r in rows:
        g[levels_of(r, by)].append(r)
    return sorted(g.items(), key=lambda kv: order(kv[0]))


def asked(args: argparse.Namespace) -> list[tuple[str, str]]:
    """The aggregates asked for, as (rate | median | mean | sum, field), in
    column order."""
    return [(kind, f) for kind in ("rate", *STATS)
            for f in getattr(args, kind)]


def cell_weights(cells: Cells, field: str | None) -> list[Fraction]:
    if field is None:
        return [Fraction(1)] * len(cells)
    found = []
    for rs in cells:
        ws = {hashable(get(r, field)) for r in rs}
        w = next(iter(ws), 1)
        if len(ws) > 1 or not is_number(w) or w <= 0:
            fail(f"--weight {field} wants one positive number per cell, not "
                 f"{', '.join(sorted(map(json.dumps, ws)))}: {field}'s "
                 "factor in --by or --cols")
        found.append(Fraction(w))
    return found


def metrics(cells: Cells, aggregates: list[tuple[str, str]],
            weight: str | None = None, band: Band | None = None
            ) -> dict[str, Rate | Stat]:
    """The cells' aggregates, by column name."""
    weights = cell_weights(cells, weight)
    how = f"by {weight}" if weight else "equally"
    rows = sum(map(len, cells))
    rec: dict[str, Rate | Stat] = {}
    for kind, f in aggregates:
        check = as_flag if kind == "rate" else as_number
        vals = [[x for r in c if (x := check(get(r, f), f, r)) is not None]
                for c in cells]
        missing = rows - sum(map(len, vals))
        rec[f"{kind}:{f}"] = Rate.of(vals, weights, how, missing, band) \
            if kind == "rate" else Stat.of(kind, vals, weights, how, missing)
    return rec


def unequal_labels(cells: Cells, fixed: list[str]) -> list[str]:
    found = set()
    for rs in cells:
        labels = [get(r, "labels") for r in rs]
        labels = [x if isinstance(x, dict) else {} for x in labels]
        for key in {k for x in labels for k in x} - {
                f.removeprefix("labels.") for f in fixed}:
            counts = Counter(hashable(x.get(key)) for x in labels)
            if len(set(counts.values())) > 1:
                found.add(f"labels.{key}")
    return sorted(found)


def warn_unequal(cells: Cells, fixed: list[str]) -> None:
    found = unequal_labels(cells, fixed)
    if found:
        print(f"tabulate: warning: a cell pools rows unequally across the "
              f"levels of {', '.join(found)}: leaning to those with more "
              "rows — to weight a factor's levels equally, add it to --cols",
              file=sys.stderr)


def group_table(rows, args):
    by = fields(args.by)
    grouped = groups(rows, by)
    if asked(args):
        warn_unequal([rs for _, rs in grouped], by)
    return by, [dict(zip(by, key, strict=True), n=len(rs),
                     **metrics([rs], asked(args), band=args.band))
                for key, rs in grouped]


def pivot_table(rows, args):
    by, cols, aggregates = fields(args.by), fields(args.cols), asked(args)
    if len(aggregates) > 1:
        fail("--cols takes at most one --rate, --median, --mean, --sum")
    levels = sorted({levels_of(r, cols) for r in rows}, key=order)
    names = [" / ".join(NONE if v is None else str(v) for v in k)
             for k in levels]
    grid = [(key, [[r for r in rs if levels_of(r, cols) == k]
                   for k in levels])
            for key, rs in groups(rows, by)]
    if aggregates:
        warn_unequal([c for _, cells in grid for c in cells], by + cols)

    def value(cells: Cells):
        if not any(cells):
            return None
        if not aggregates:
            return sum(map(len, cells))
        return next(iter(metrics(cells, aggregates, args.weight,
                                 args.band).values()))

    def line(head, row_cells: list[Cells]):
        return {**head, **{name: value([cs[i] for cs in row_cells])
                           for i, name in enumerate(names)},
                "total": value([c for cs in row_cells for c in cs])}

    out = [line(dict(zip(by, key, strict=True)), [cells])
           for key, cells in grid]
    if by:
        out.append(line({f: "total" if i == 0 else "" for i, f in
                         enumerate(by)}, [cells for _, cells in grid]))
    return by, out


def pair_table(rows, args):
    field, _, levels = args.pair.partition("=")
    a, _, b = levels.partition(",")
    if not (field and a and b and args.on and len(args.rate) == 1):
        fail("--pair F=A,B wants --on KEYS and one --rate")
    on, by, rate = fields(args.on), fields(args.by), args.rate[0]
    matched = defaultdict(dict)
    for r in rows:
        level = get(r, field)
        if str(level) not in (a, b):
            continue
        key = levels_of(r, on)
        if str(level) in matched[key]:
            ids = dict(zip(on, key, strict=True))
            fail(f"several rows for {ids}, {field}={level}: add fields to "
                 f"--on")
        matched[key][str(level)] = r
    g = defaultdict(lambda: {"pairs": [], "missing": 0, "unmatched": 0})
    for p in matched.values():
        cell = g[levels_of(p[a] if a in p else p[b], by)]
        if len(p) < 2:
            cell["unmatched"] += 1
            continue
        x, y = (as_flag(get(p[lv], rate), rate, p[lv]) for lv in (a, b))
        if x is None or y is None:
            cell["missing"] += 1
        else:
            cell["pairs"].append((x, y))
    out = []
    for key in sorted(g, key=order):
        ps = g[key]["pairs"]
        a_only = sum(x and not y for x, y in ps)
        b_only = sum(y and not x for x, y in ps)
        both = sum(x and y for x, y in ps)
        out.append(dict(zip(by, key, strict=True), pairs=len(ps), both=both,
                        **{f"{a} only": a_only, f"{b} only": b_only},
                        neither=len(ps) - both - a_only - b_only,
                        missing=g[key]["missing"],
                        unmatched=g[key]["unmatched"],
                        p=sign_p(a_only, b_only)))
    return by, out


def where(row: Any, what: str) -> tuple[str, Any]:
    """A row's (session dir resolved, turn)."""
    s = row.get("session") if isinstance(row, dict) else None
    if not isinstance(s, str):
        fail(f"--join: {what} without a session: {json.dumps(row)[:120]}")
    return os.path.realpath(s), row.get("turn")


def joined(rows: list[Any], extra: list[Any]) -> tuple[list[Any], int]:
    """Rows with extra's fields added (Join, above); and how many extra rows
    matched none."""
    index: dict[tuple[str, Any], dict[str, Any]] = {}
    for e in extra:
        key = where(e, "a joined row")
        if key in index:
            fail(f"--join: several rows for session {key[0]}, turn {key[1]}")
        index[key] = {k: v for k, v in e.items()
                      if k not in ("session", "turn")}
    used, out = set(), []
    for r in rows:
        s, turn = where(r, "a row")
        r = dict(r)
        for key in dict.fromkeys([(s, turn), (s, None)]):
            for k, v in index.get(key, {}).items():
                if k in r and r[k] != v:
                    fail(f"--join: {k} is {json.dumps(r[k])[:40]} in a row, "
                         f"{json.dumps(v)[:40]} joined: {s}")
                r[k] = v
            used.add(key)
        out.append(r)
    return out, len(index.keys() - used)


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
    p.add_argument("--weight", metavar="W")
    p.add_argument("--pair", metavar="F=A,B")
    p.add_argument("--on", metavar="F,...")
    p.add_argument("--json", action="store_true")
    p.add_argument("--join", metavar="FILE")
    p.add_argument("--band", nargs="?", const="20-80", metavar="LO-HI")
    args = p.parse_args()
    args.band = parse_band(args.band)
    src = sys.stdin if args.rows == "-" else open(args.rows)
    rows = [json.loads(line) for line in src if line.strip()]
    if args.join:
        with open(args.join) as f:
            extra = [json.loads(line) for line in f if line.strip()]
        rows, unmatched = joined(rows, extra)
        if unmatched:
            print(f"tabulate: --join: {unmatched} of {len(extra)} rows of "
                  f"{args.join} matched no row", file=sys.stderr)
    table = pair_table if args.pair else pivot_table if args.cols \
        else group_table
    if args.weight and table is not pivot_table:
        fail("--weight weights the cells of --cols totals")
    if args.band and (table is pair_table or not args.rate):
        fail("--band marks the cells of --rate, without --pair")
    _, recs = table(rows, args)
    if args.json:
        for rec in recs:
            print(json.dumps(rec, ensure_ascii=False, default=asdict))
    else:
        print(markdown(recs))


if __name__ == "__main__":
    main()
