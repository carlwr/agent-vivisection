"""The skill's scripts: summarize's merge over turns, pricing, calls past
the shim; tabulate's intervals, sign test, tables, cells' accounting,
totals' weights, band, unequal labels, join; batch's plan edits; plan's
matrix, its spec refused."""
import argparse
import itertools
import json
import random
import re
import shlex
import statistics
from collections import Counter
from fractions import Fraction
from math import comb, fsum, isclose, isfinite
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from common import SCRIPTS, json_values, script

summarize = script(SCRIPTS / "summarize.py")
tabulate = script(SCRIPTS / "tabulate.py")
batch = script(SCRIPTS / "batch.py")
planner = script(SCRIPTS / "plan.py")

scalars = st.none() | st.booleans() | st.integers(-3, 3)
turn_records = st.fixed_dictionaries({}, optional={
    "s": st.none() | st.sampled_from(["a", "b"]), "n": scalars,
    "d": st.dictionaries(st.sampled_from("pq"),
                         scalars | st.sampled_from(["a", "b"]),
                         max_size=2)})


@settings(max_examples=300)
@given(st.lists(turn_records, max_size=5), st.randoms())
def test_session_merge(turns: list[dict[str, Any]], rnd: random.Random):
    """summarize --sessions' merge over turns: their order immaterial; a
    string, the one all turns that have it share — else null, however many
    agree."""
    shuffled = rnd.sample(turns, len(turns))
    assert summarize.merged(turns) == summarize.merged(shuffled)
    strings = {t["s"] for t in turns if t.get("s") is not None}
    want = strings.pop() if len(strings) == 1 else None
    assert (summarize.merged(turns) or {}).get("s") == want


@settings(max_examples=300)
@given(st.integers(1, 5000).flatmap(
    lambda n: st.tuples(st.integers(0, n), st.just(n))))
def test_rate_interval(kn: tuple[int, int]):
    """A rate's Wilson interval: within [0, 1], around k/n; k of n's mirrors
    n-k of n's."""
    k, n = kn
    lo, hi = tabulate.wilson(k, n)
    lo2, hi2 = tabulate.wilson(n - k, n)
    eps = 1e-12
    assert 0 <= lo <= k / n + eps and k / n - eps <= hi <= 1, (lo, hi)
    assert isclose(lo2, 1 - hi, abs_tol=eps) \
        and isclose(hi2, 1 - lo, abs_tol=eps), (lo, hi, lo2, hi2)


@settings(max_examples=300)
@given(st.integers(0, 80), st.integers(0, 80))
def test_sign_test(a: int, b: int):
    """The sign test's p: the chance, at 1/2 each way, of a split at least
    as lopsided as a against b."""
    n = a + b
    p = tabulate.sign_p(a, b)
    if not n:
        assert p is None
        return
    tail = sum(comb(n, i) for i in range(n + 1)
               if abs(2 * i - n) >= abs(2 * a - n))
    assert p is not None and isclose(p, Fraction(tail, 2 ** n),
                                     rel_tol=1e-12), p


cells = st.text(max_size=6) | st.integers() | st.none() \
    | st.floats(allow_nan=False)


@settings(max_examples=300)
@given(st.lists(st.text(min_size=1, max_size=6), min_size=1, max_size=4,
                unique=True).flatmap(
    lambda head: st.lists(st.fixed_dictionaries(dict.fromkeys(head, cells)),
                          min_size=1, max_size=4)))
def test_markdown_table(recs: list[dict[str, Any]]):
    """tabulate's table: a line per row, each with the columns' cells —
    whatever text is in them."""
    lines = tabulate.markdown(recs).splitlines()
    assert len(lines) == len(recs) + 2, lines
    for line in lines:
        assert len(re.findall(r"(?<!\\)\|", line)) == len(recs[0]) + 1, line


ABSENT = "(absent)"  # a field left out of a row, not null


def row_with(f: str, v: Any, **rest: Any) -> dict[str, Any]:
    return rest if v == ABSENT else {**rest, f: v}


def is_flag(v: Any) -> bool:
    return v is None or isinstance(v, bool) or (
        isinstance(v, (int, float)) and v in (0, 1))


def is_number(v: Any) -> bool:
    return v is None or (isinstance(v, (int, float))
                         and not isinstance(v, bool) and isfinite(v))


flag_values = st.sampled_from([True, False, 0, 1, 0.0, 1.0, None, ABSENT])
number_values = st.none() | st.just(ABSENT) | st.integers(-100, 100) \
    | st.floats(-1e6, 1e6, allow_nan=False)


@settings(max_examples=300)
@given(st.lists(flag_values, max_size=12))
def test_rate_accounting(values: list[Any]):
    """A --rate cell: k the true (1) rows, n those true or false, missing
    the rest — null or absent; shown where any."""
    rows = [row_with("f", v) for v in values]
    rate = tabulate.metrics([rows], [("rate", "f")])["rate:f"]
    given_ = [v for v in values if v not in (None, ABSENT)]
    assert (rate.k, rate.n, rate.missing) \
        == (sum(v == 1 for v in given_), len(given_), len(rows) - len(given_))
    assert ("missing" in rate.text()) == (rate.missing > 0), rate.text()


@settings(max_examples=300)
@given(st.lists(number_values, max_size=12),
       st.sampled_from(["median", "mean", "sum"]))
def test_stat_accounting(values: list[Any], kind: str):
    """A --median, --mean or --sum cell: over the number rows, missing the
    rest — null or absent; shown where any."""
    rows = [row_with("f", v) for v in values]
    stat = tabulate.metrics([rows], [(kind, "f")])[f"{kind}:f"]
    nums = [v for v in values if v not in (None, ABSENT)]
    aggregate = {"median": statistics.median, "mean": statistics.mean,
                 "sum": fsum}[kind]
    want = aggregate(nums) if nums else None
    assert (stat.n, stat.missing) == (len(nums), len(rows) - len(nums))
    assert stat.value == want or (want is not None
                                  and isclose(stat.value, want)), (stat, want)
    assert ("missing" in stat.text()) == (stat.missing > 0), stat.text()


@settings(max_examples=300)
@given(st.lists(flag_values, max_size=6),
       json_values.filter(lambda v: not is_flag(v)), st.randoms())
def test_rate_refuses(values: list[Any], bad: Any, rnd: random.Random):
    """A --rate value neither true, false, 1, 0 nor null: an error, not
    coerced — a "fail" string is no false."""
    rows = [row_with("f", v) for v in values]
    rows.insert(rnd.randint(0, len(rows)), {"f": bad})
    with pytest.raises(SystemExit):
        tabulate.metrics([rows], [("rate", "f")])


@settings(max_examples=300)
@given(st.lists(number_values, max_size=6),
       json_values.filter(lambda v: not is_number(v)),
       st.sampled_from(["median", "mean", "sum"]), st.randoms())
def test_stat_refuses(values: list[Any], bad: Any, kind: str,
                      rnd: random.Random):
    """A --median, --mean, --sum value neither a number nor null — a
    boolean too: an error, not left out."""
    rows = [row_with("f", v) for v in values]
    rows.insert(rnd.randint(0, len(rows)), {"f": bad})
    with pytest.raises(SystemExit):
        tabulate.metrics([rows], [(kind, "f")])


@settings(max_examples=300)
@given(st.dictionaries(st.tuples(st.integers(0, 5), st.sampled_from("ABC")),
                       st.sampled_from([True, False, None, ABSENT]),
                       max_size=18))
def test_pair_accounting(runs: dict[tuple[int, str], Any]):
    """--pair: each key with level A or B counted once — a pair, a pair
    missing its rate, or unmatched; a pair's four outcomes add up to the
    pairs."""
    rows = [row_with("r", v, k=k, lv=lv, g=k % 2)
            for (k, lv), v in runs.items()]
    args = argparse.Namespace(pair="lv=A,B", on="k", rate=["r"], by="g")
    _, out = tabulate.pair_table(rows, args)
    keys = {k for k, lv in runs if lv in "AB"}
    pairs = {k for k in keys if (k, "A") in runs and (k, "B") in runs}
    missing = {k for k in pairs
               if {runs[k, "A"], runs[k, "B"]} & {None, ABSENT}}
    got = {f: sum(o[f] for o in out) for f in ("pairs", "missing",
                                               "unmatched")}
    assert got == {"pairs": len(pairs - missing), "missing": len(missing),
                   "unmatched": len(keys - pairs)}, (got, runs)
    for o in out:
        assert o["both"] + o["A only"] + o["B only"] + o["neither"] \
            == o["pairs"], o


# a pivot's rows: g by c cells, each some flags, a value, the cell's weight
grids = st.dictionaries(
    st.tuples(st.sampled_from("xy"), st.sampled_from("abc")),
    st.tuples(st.lists(st.booleans(), min_size=1, max_size=6),
              st.integers(1, 4)),
    min_size=1)


def pivot(grid: dict[tuple[str, str], tuple[list[bool], int]],
          kind: str = "rate", weight: str | None = None,
          band: tuple[float, float] | None = None) -> list[Any]:
    rows = [{"g": g, "c": c, "f": f if kind == "rate" else int(f), "w": w}
            for (g, c), (flags, w) in grid.items() for f in flags]
    args = argparse.Namespace(by="g", cols="c", weight=weight, band=band,
                              **{k: ["f"] if k == kind else []
                                 for k in ("rate", *tabulate.STATS)})
    return tabulate.pivot_table(rows, args)[1]


@settings(max_examples=300)
@given(grids, st.booleans())
def test_total_weights(grid: dict[tuple[str, str], tuple[list[bool], int]],
                       by_weight: bool):
    """A total's rate: its cells' rates, each cell weighted equally — or by
    --weight; its interval at the effective n; k/n pooled; equal to the
    pooled rate where weights per row are, unmarked; a cell empty: none."""
    out = pivot(grid, weight="w" if by_weight else None)
    total = out[-1]["total"]
    full = len({g for g, _ in grid}) * len({c for _, c in grid})
    if len(grid) < full:
        assert total.rate is None and total.empty == full - len(grid), total
        assert "empty" in total.text()
        return
    cs = [(f, Fraction(w if by_weight else 1)) for f, w in grid.values()]
    ws = sum(w for _, w in cs)
    rate = sum(w * Fraction(sum(f), len(f)) for f, w in cs) / ws
    n_eff = ws ** 2 / sum(w * w / len(f) for f, w in cs)
    k, n = sum(sum(f) for f, _ in cs), sum(len(f) for f, _ in cs)
    assert (total.k, total.n) == (k, n)
    assert total.rate == float(rate)
    assert (total.lo, total.hi) == tabulate.wilson(float(rate * n_eff),
                                                   float(n_eff))
    even = len({w / len(f) for f, w in cs}) == 1
    assert (total.weights is None) == even, total
    assert ("weighted" in total.text()) == (not even), total.text()
    if even:
        assert total.rate == k / n and n_eff == n


@settings(max_examples=300)
@given(grids, st.integers(0, 99), st.integers(1, 100))
def test_band(grid: dict[tuple[str, str], tuple[list[bool], int]], lo: int,
              width: int):
    """--band: each rate cell's worth as rows at 50%, n·4p(1−p) — n
    effective where weighted, a total at its pooled rate — and a rate
    outside the band, its side; shown."""
    band = lo / 100, min(lo + width, 100) / 100
    for rec in pivot(grid, band=band):
        for v in rec.values():
            if not isinstance(v, tabulate.Rate) or v.rate is None:
                continue
            if v.weights is None:
                assert isclose(v.at_half, v.n * 4 * v.rate * (1 - v.rate),
                               abs_tol=1e-9)
            assert 0 <= v.at_half <= v.n + 1e-9
            side = "below" if v.rate < band[0] else \
                "above" if v.rate > band[1] else None
            assert v.side == side, (v, band)
            assert "at 50%" in v.text()
            assert (side is not None and side in v.text()) \
                == (v.side is not None), v.text()


@pytest.mark.parametrize("arg", ["80-20", "x-50", "50", "-1-50", "0-101",
                                 "20-20"])
def test_band_refuses(arg: str):
    """--band LO-HI: percentages, LO below HI; else an error."""
    with pytest.raises(SystemExit):
        tabulate.parse_band(arg)
    assert tabulate.parse_band("20-80") == (0.2, 0.8)


@settings(max_examples=300)
@given(st.lists(st.tuples(st.integers(-5, 5), st.integers(1, 4)), min_size=1,
                max_size=8))
def test_weighted_median(pairs: list[tuple[int, int]]):
    """A weighted median: at most half the weight below it, at most half
    above; with equal weights, the plain median."""
    ws = [(Fraction(x), Fraction(w)) for x, w in pairs]
    m = tabulate.weighted_median(ws)
    half = sum(w for _, w in ws) / 2
    assert sum(w for x, w in ws if x < m) <= half
    assert sum(w for x, w in ws if x > m) <= half
    plain = [(x, Fraction(1)) for x, _ in ws]
    assert tabulate.weighted_median(plain) \
        == statistics.median(Fraction(x) for x, _ in ws)


@settings(max_examples=300)
@given(st.fixed_dictionaries({(g, c): st.tuples(
    st.lists(st.booleans(), min_size=1, max_size=6), st.just(1))
    for g in "xy" for c in "abc"}), st.sampled_from(["median", "mean"]))
def test_stat_total_weights(grid: dict[tuple[str, str],
                                       tuple[list[bool], int]], kind: str):
    """A total's mean: the mean of its cells' means; a median, the plain one
    where cells' n are equal."""
    total = pivot(grid, kind)[-1]["total"]
    cells = [[float(f) for f in flags] for flags, _ in grid.values()]
    if kind == "mean":
        want = statistics.mean(statistics.mean(c) for c in cells)
        assert total.value is not None and isclose(total.value, want)
    elif len({len(c) for c in cells}) == 1:
        assert total.value == statistics.median(x for c in cells for x in c)


@settings(max_examples=300)
@given(st.lists(st.tuples(st.sampled_from("ab"), st.sampled_from("pq")),
                min_size=1, max_size=10))
def test_unequal_labels(rows: list[tuple[str, str]]):
    """A label is flagged just when a cell holds its levels unequally — not
    one fixed by the table."""
    recs = [{"labels": {"cell": c, "item": i}} for c, i in rows]
    cells = [[r for r in recs if r["labels"]["cell"] == c] for c in "ab"]
    want = any(len(set(Counter(r["labels"]["item"] for r in rs).values())) > 1
               for rs in cells)
    found = tabulate.unequal_labels(cells, ["labels.cell"])
    assert found == (["labels.item"] if want else []), (found, rows)


dir_spellings = st.sampled_from(["{}", "{}/", "./{}", "./{}/"])


@settings(max_examples=300)
@given(st.lists(st.tuples(st.sampled_from("abc"), st.integers(1, 2),
                          dir_spellings), max_size=6),
       st.dictionaries(st.sampled_from("abcd"),
                       st.tuples(st.booleans(), dir_spellings,
                                 st.sampled_from([None, 1, 2])),
                       max_size=4))
def test_join(rows_spec: list[tuple[str, int, str]],
              grades: dict[str, tuple[bool, str, int | None]]):
    """--join: a row takes its session's joined fields, however either
    spells the dir — a joined row naming a turn, that turn's only; row
    order kept; joined rows matching no row counted."""
    rows = [{"session": sp.format(s), "turn": t, "i": i}
            for i, (s, t, sp) in enumerate(rows_spec)]
    extra = [{"session": sp.format(s), "pass": p}
             | ({} if t is None else {"turn": t})
             for s, (p, sp, t) in grades.items()]
    out, unmatched = tabulate.joined(rows, extra)
    assert [r["i"] for r in out] == list(range(len(rows)))

    def hit(s, t):
        return s in grades and grades[s][2] in (None, t)

    for (s, t, _), r in zip(rows_spec, out, strict=True):
        assert r.get("pass", ABSENT) == (grades[s][0] if hit(s, t)
                                         else ABSENT), (r, grades)
    assert unmatched == sum(not any(hit(s, t) for s2, t, _ in rows_spec
                                    if s2 == s) for s in grades)


def test_join_refuses():
    """--join: a field a row holds with another value, or two joined rows
    for one session and turn: an error, not overwritten."""
    with pytest.raises(SystemExit):
        tabulate.joined([{"session": "a", "pass": True}],
                        [{"session": "a/", "pass": False}])
    with pytest.raises(SystemExit):
        tabulate.joined([], [{"session": "a"}, {"session": "./a"}])


@settings(max_examples=100)
@given(grids, st.sampled_from([0, -1, True, "1", None]))
def test_weight_refuses(grid: dict[tuple[str, str], tuple[list[bool], int]],
                        bad: Any):
    """--weight: one positive number per cell, else an error — a cell whose
    rows differ in it too."""
    (g, c), (flags, _) = next(iter(grid.items()))
    grid[g, c] = (flags, bad)
    with pytest.raises(SystemExit):
        pivot(grid, weight="w")
    rows = [{"g": g, "c": c, "f": True, "w": w} for w in (1, 2)]
    args = argparse.Namespace(by="g", cols="c", weight="w", rate=["f"],
                              median=[], mean=[], sum=[], band=None)
    with pytest.raises(SystemExit):
        tabulate.pivot_table(rows, args)


token_counts = st.none() | st.integers(0, 10**6)


@settings(max_examples=300)
@given(st.fixed_dictionaries({f"{k}_tokens": token_counts
                              for k in summarize.PRICED}),
       st.booleans())
def test_priced(usage: dict[str, Any], listed: bool):
    """priced_usd: the tokens at the model's prices — none if the model is
    not listed, or input or output is not reported; a cache count not
    reported, none billed."""
    rate = dict(zip(summarize.PRICED, (3.0, 0.3, 3.75, 15.0), strict=True))
    prices = {"m": rate} if listed else {}
    got = summarize.priced(prices, ["x", "m"], usage)
    if not listed or usage["input_tokens"] is None \
            or usage["output_tokens"] is None:
        assert got is None, got
        return
    want = fsum((usage[f"{k}_tokens"] or 0) * rate[k]
                for k in summarize.PRICED) / 1e6
    assert got is not None and isclose(got, want), (got, want)


@settings(max_examples=300)
@given(st.lists(st.none() | st.booleans() | st.integers(-3, 3), max_size=6))
def test_merge_kinds(values: list[Any]):
    """summarize --sessions' merge of scalars: booleans or'ed, numbers
    added — a boolean among numbers, neither: they differ in kind."""
    present = [v for v in values if v is not None]
    bools = [isinstance(v, bool) for v in present]
    got = summarize.merged(values)
    if not present:
        assert got is None
    elif all(bools):
        assert got is any(present)
    elif not any(bools):
        assert got == sum(present) and not isinstance(got, bool)
    else:
        assert got is None, (values, got)


cli_paths = st.sampled_from(["/usr/bin/tar", "/bin/tar", "/usr/sbin/x",
                             "/opt/rig/tools/my-cli"])
# what may come before a command, leaving the path in a command's place
call_heads = st.lists(st.sampled_from(
    ["A=1", "B=", "then", "!", "do", "env -u V", "timeout 5", "xargs -0 -n 1",
     "sudo -u root", "(", "x=$("]), max_size=3)
# commands taking the path as an argument
looks = st.sampled_from(["ls -l", "file --", "echo", "stat -c %s", "[ -x",
                         "type -a"])
separators = st.sampled_from([";", "&&", "||", "|", "\n", "&"])


@settings(max_examples=300)
@given(st.lists(st.tuples(st.booleans(), call_heads, looks), min_size=1,
                max_size=4),
       separators, cli_paths, st.data(), st.booleans())
def test_bypass_calls(segments: list[tuple[bool, list[str], str]], sep: str,
                      path: str, data: st.DataObject, wrapped: bool):
    """summarize's bypass: a binary's path in a command's place, in either
    spelling across the merged /usr, is a call to it — after operators,
    keywords, assignments, a wrapper, in a shell's -c string; another
    command's argument is not."""
    spellings = summarize.spellings(path)
    named = data.draw(st.sampled_from(sorted(spellings)))
    parts = [" ".join([*head, named, "-x", "f"]) if call
             else f"{look} {named}" for call, head, look in segments]
    line = f" {sep} ".join(parts)
    if wrapped:
        line = "/bin/bash -lc " + shlex.quote(line)
    want = any(call for call, _, _ in segments)
    assert summarize.runs(line, spellings) is want, line


def test_spellings():
    """A path's twin across the merged /usr; elsewhere, the path alone."""
    pair = {"/usr/bin/tar", "/bin/tar"}
    assert summarize.spellings("/usr/bin/tar") == pair
    assert summarize.spellings("/bin/tar") == pair
    assert summarize.spellings("/sbin/x") == {"/usr/sbin/x", "/sbin/x"}
    assert summarize.spellings("/opt/rig/tools/x") == {"/opt/rig/tools/x"}


def test_batch_plan_edits(tmp_path):
    """batch: a session gone from PLAN is dropped; a PLAN not parsing
    trims nothing."""
    plan = tmp_path / "plan.jsonl"
    keep, gone = ({"session": str(tmp_path / n), "steps": []}
                  for n in ("a", "b"))
    plan.write_text(json.dumps(keep) + "\n" + json.dumps(gone) + "\n")
    assert not batch.dropped(plan, keep) and not batch.dropped(plan, gone)
    plan.write_text(json.dumps(keep) + "\n")
    assert not batch.dropped(plan, keep) and batch.dropped(plan, gone)
    plan.write_text("")
    assert batch.dropped(plan, keep)
    plan.write_text(json.dumps(keep)[:-3])
    assert not batch.dropped(plan, gone)


matrices = st.dictionaries(
    st.sampled_from("fgh"),
    st.dictionaries(st.sampled_from("abc"), st.none() | st.integers(1, 3),
                    min_size=1, max_size=3),
    min_size=1, max_size=3)


@settings(max_examples=200)
@given(matrices, st.integers(1, 3))
def test_plan_matrix(matrix: dict[str, dict[str, int | None]], default: int):
    """plan: a session per cell and replicate, up to the fewest reps its
    levels set, else the default; replicate-major; labelled with its levels;
    their args joined around `--`, their names in slots."""
    spec = {"dir": "d", "reps": default, "labels": {"k": "v"},
            "steps": [["start", "-s", "--", "+s"],
                      ["turn", *(f"{{{f}}}" for f in matrix), "{rep}"]],
            "factors": {f: {name: {"start": [f"-{f}{name}", "--",
                                             f"+{f}{name}"],
                                   **({"reps": r} if r else {})}
                            for name, r in levels.items()}
                        for f, levels in matrix.items()}}
    want = {}
    for combo in itertools.product(*(ls.items() for ls in matrix.values())):
        given = [r for _, r in combo if r]
        for rep in range(1, (min(given) if given else default) + 1):
            names = [name for name, _ in combo]
            want[f"d/{'-'.join(names)}-r{rep}"] = (names, rep)
    rows = list(planner.plan(spec))
    assert sorted(r["session"] for r in rows) == sorted(want)
    reps = [want[r["session"]][1] for r in rows]
    assert reps == sorted(reps)
    for row in rows:
        names, rep = want[row["session"]]
        (start, *rest), turn = row["steps"]
        tags = {**dict(zip(matrix, names, strict=True)), "rep": str(rep),
                "k": "v"}
        cut = 2 * len(tags)
        assert rest[:cut] == [a for k, v in tags.items()
                              for a in ("--label", f"{k}={v}")]
        own = [f"{f}{name}" for f, name in zip(matrix, names, strict=True)]
        assert rest[cut:] == [
            "-s", *(f"-{x}" for x in own), "--", "+s", *(f"+{x}" for x in own)]
        assert start == "start" and turn == ["turn", *names, str(rep)]


def test_plan_refused():
    """plan: a spec it cannot read as meant is refused whole — a slot naming
    no factor, two cells one name, a level's unknown step, the first step
    not a session's start, a key unknown or given twice."""
    base = {"dir": "d", "steps": [["start"]], "factors": {"x": ["a"]}}
    for spec in [{**base, "steps": [["start", "{y}"]]},
                 {**base, "factors": {"x": ["a-b", "a"], "y": ["c", "b-c"]}},
                 {**base, "factors": {"x": {"a": {"turn": []}}}},
                 {**base, "steps": [["turn"]]},
                 {**base, "rep": 2}]:
        with pytest.raises(planner.SpecError):
            list(planner.plan(spec))
    with pytest.raises(planner.SpecError):
        json.loads('{"a": 1, "a": 2}', object_pairs_hook=planner.unique)
