"""The skill's scripts: summarize's merge over turns; tabulate's
intervals, sign test and tables."""
import random
import re
from fractions import Fraction
from math import comb, isclose
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from common import SCRIPTS, script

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
