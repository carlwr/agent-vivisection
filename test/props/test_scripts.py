"""The skill's scripts: summarize's merge over turns, pricing; tabulate's
intervals, sign test, tables, cells' accounting."""
import argparse
import random
import re
from fractions import Fraction
from math import comb, fsum, isclose
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from common import SCRIPTS, json_values, script

summarize = script(SCRIPTS / "summarize.py")
tabulate = script(SCRIPTS / "tabulate.py")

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
                         and not isinstance(v, bool))


flag_values = st.sampled_from([True, False, 0, 1, 0.0, 1.0, None, ABSENT])
number_values = st.none() | st.just(ABSENT) | st.integers(-100, 100) \
    | st.floats(-1e6, 1e6, allow_nan=False)


@settings(max_examples=300)
@given(st.lists(flag_values, max_size=12))
def test_rate_accounting(values: list[Any]):
    """A --rate cell: k the true (1) rows, n those true or false, missing
    the rest — null or absent; shown where any."""
    rows = [row_with("f", v) for v in values]
    rate = tabulate.metrics(rows, [("rate", "f")])["rate:f"]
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
    stat = tabulate.metrics(rows, [(kind, "f")])[f"{kind}:f"]
    nums = [v for v in values if v not in (None, ABSENT)]
    want = tabulate.AGGREGATES[kind](nums) if nums else None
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
        tabulate.metrics(rows, [("rate", "f")])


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
        tabulate.metrics(rows, [(kind, "f")])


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
