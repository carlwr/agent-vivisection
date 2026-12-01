"""The property tests' shared setup — Hypothesis; no model, no API: the
rig's modules on sys.path, behind the floor guard — conftest.py imports this
first; strategies more than one test module draws on."""
import importlib.util
import sys
from pathlib import Path
from typing import Any

from hypothesis import strategies as st

T = Path(__file__).resolve().parent
ROOT = T.parents[1]
RIG = ROOT / "skills" / "agent-vivisection" / "rig"
LIB = RIG / "lib"
SCRIPTS = RIG.parent / "scripts"
sys.path[:0] = [str(LIB), str(RIG)]  # the modules below
import floor  # noqa: F401
from rig import PY

HOST_PY = [sys.executable, *PY[1:]]  # as the rig runs its lib


def script(path: Path) -> Any:
    """A script, imported — its name may not be a module's."""
    spec = importlib.util.spec_from_file_location(
        path.stem.replace("-", "_"), path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# any text: lone surrogates too — an MCP message's JSON may escape them
text = st.text(st.characters(exclude_categories=()), max_size=20)
json_values = st.recursive(
    st.none() | st.booleans() | st.integers()
    | st.floats(allow_nan=False) | text,
    lambda kids: st.lists(kids, max_size=4)
    | st.dictionaries(text, kids, max_size=4),
    max_leaves=12)


def paired(x: Any) -> Any:
    """x, a high surrogate before a low one in a string as the pair they
    spell: JSON reads their escapes back so."""
    if isinstance(x, str):
        return x.encode("utf-16", "surrogatepass").decode("utf-16",
                                                          "surrogatepass")
    if isinstance(x, list):
        return [paired(v) for v in x]
    if isinstance(x, dict):
        return {paired(k): paired(v) for k, v in x.items()}
    return x


# JSON values as session.json and transcripts hold them: no lone surrogates
plain = st.text(max_size=8)
plain_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False)
    | plain,
    lambda kids: st.lists(kids, max_size=3)
    | st.dictionaries(plain, kids, max_size=3),
    max_leaves=8)
