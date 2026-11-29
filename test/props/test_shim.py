"""The shim: its build cache, its host build (skipped without cc) and, in
the rig's base image, its properties — shim-props.py. The docker tests need
the base and builder images (rig build), and uv: it installs the locked
props group for the image's Python — from PyPI on a cold cache."""
import json
import os
import random
import shlex
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

import rig
from common import HOST_PY, LIB, ROOT, SCRIPTS, T
from rig import (
    BASE,
    CONFINED,
    CONTAINER_PREFIX,
    SHIM_SOURCE,
    TURN,
    host_shim,
    shim_binary,
)


@pytest.mark.docker
def test_shim_cache():
    """The shim's build: made once per source and flags, then cached; a
    source that fails to build: RigError, the compiler's message."""
    with tempfile.TemporaryDirectory() as d:
        cache = Path(d)
        kept, rig.SHIM_CACHE = rig.SHIM_CACHE, cache
        try:
            built = shim_binary(rig_mode=False)
            [entry] = cache.iterdir()
            made = entry.stat().st_mtime_ns
            assert shim_binary(rig_mode=False) == built
            assert list(cache.iterdir()) == [entry] \
                and entry.stat().st_mtime_ns == made, "rebuilt"
            try:
                shim_binary(rig_mode=False,
                            source=b"int main(void) { return nosuch; }\n")
                raise AssertionError("a broken source built")
            except rig.RigError as e:
                assert "nosuch" in str(e), e
            assert list(cache.iterdir()) == [entry], "a failed build cached"
        finally:
            rig.SHIM_CACHE = kept


def test_host_shim_smoke():
    """The shim built by the host's cc, env mode, symlinked under a CLI's
    name: output and status through, a CLI not found, a death by signal
    re-raised; the records as scripts/assemble.py makes them."""
    cc = shlex.split(os.environ.get("CC") or "cc")[0]
    if not shutil.which(cc):
        pytest.skip(f"no {cc}")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d).resolve()
        host_shim(tmp / "shim", strict=True)
        (tmp / "cli").symlink_to(tmp / "shim")
        (tmp / "in").write_bytes(b"file\n")
        trace = tmp / "trace"

        def run(real: str, *args: str, **kw: Any):
            env = {**os.environ, "VIVI_REAL_BIN": real,
                   "VIVI_TRACE_DIR": str(trace)}
            return subprocess.run([tmp / "cli", *args], env=env,
                                  capture_output=True, timeout=20, **kw)
        ran = [run("/bin/cat", input=b"hi\n")]
        with (tmp / "in").open("rb") as f:
            ran.append(run("/bin/cat", stdin=f))
        ran.append(run(str(tmp / "missing"), stdin=subprocess.DEVNULL))
        ran.append(run("/bin/sh", "-c", "kill -TERM $$",
                       stdin=subprocess.DEVNULL))
        p = subprocess.run([*HOST_PY, SCRIPTS / "assemble.py", trace],
                           capture_output=True, timeout=20)
    missing = "cli: No such file or directory\n"
    assert [(r.returncode, r.stdout, r.stderr) for r in ran] == [
        (0, b"hi\n", b""), (0, b"file\n", b""), (127, b"", missing.encode()),
        (-signal.SIGTERM, b"", b"")], ran
    assert p.returncode == 0, p.stderr
    got = [(r["argv"], r["stdin_kind"], r.get("stdin_path"), r["exit"],
            r["stdout"], r["stderr"])
           for r in map(json.loads, p.stdout.splitlines())]
    assert got == [
        (["cli"], "pipe", None, 0, "hi\n", ""),
        (["cli"], "file", str(tmp / "in"), 0, "file\n", ""),
        (["cli"], "null", None, 127, "", missing),
        (["cli", "-c", "kill -TERM $$"], "null", None, 143, "", "")], got


PROPS = PurePosixPath("/opt/props")  # shim_props' stage, in the container
VIVI = PurePosixPath("/tmp/vivi")  # shim-props.py's CLI dir
# the sanitizers in the shim's builds: its own faults theirs to catch; no
# leak check at exit — the shim leaves frees to its exit
ASAN = "detect_leaks=0:handle_segv=0:handle_sigbus=0:handle_sigfpe=0"


def shim_env(stage: Path) -> dict[str, str]:
    """shim-props.py's shims, staged for PROPS — both modes, sanitized,
    warnings failing — with shim.c, its header the deviations; and the
    test's env: the env mode's command; the rig mode's binary, its config
    and the real binary where the test puts them."""
    for name, rig_mode in (("shim-env", False), ("shim-rig", True)):
        (stage / name).write_bytes(shim_binary(rig_mode, sanitize=True,
                                               strict=True))
        (stage / name).chmod(0o755)
    (stage / "shim.c").write_bytes(SHIM_SOURCE.read_bytes())
    installed = {"shim": str(PROPS / "shim-rig"), "turn": str(VIVI / "turn"),
                 "real": str(VIVI / "real/cli")}
    return {"SHIM": json.dumps([str(PROPS / "shim-env")]),
            "INSTALLED": json.dumps(installed), "ASAN_OPTIONS": ASAN}


@pytest.mark.docker
def test_shim_props():
    """shim-props.py, run in the base image, Hypothesis and the shims
    copied in — the rig mode's config at its path (TURN), a link to the
    test's."""
    probe = "import sys; print(*sys.version_info[:2], sep='.')"
    version = subprocess.run(["docker", "run", "--rm", BASE, "python3", "-c",
                              probe], capture_output=True, text=True,
                             check=True).stdout.strip()
    machine = subprocess.run(["docker", "info", "--format",
                              "{{.Architecture}}"], capture_output=True,
                             text=True, check=True).stdout.strip()
    with tempfile.TemporaryDirectory() as d:
        stage, state = Path(d) / "props", Path(d) / "state"
        stage.mkdir()
        stage.chmod(0o755)  # copied in as is: the image's user reads it
        state.mkdir()
        reqs = stage / "requirements.txt"
        reqs.write_text(subprocess.run(
            ["uv", "export", "--frozen", "--only-group", "props",
             "--no-header", "--no-emit-project"], cwd=ROOT,
            capture_output=True, text=True, check=True).stdout)
        subprocess.run(["uv", "pip", "install", "--quiet", "--target",
                        stage / "site", "--python-platform",
                        f"{machine}-unknown-linux-gnu", "--python-version",
                        version, "-r", reqs], check=True)
        (stage / "shim-props.py").write_bytes(
            (T / "shim-props.py").read_bytes())
        shims = shim_env(stage)
        (state / TURN.name).symlink_to(json.loads(shims["INSTALLED"])["turn"])
        env = [x for k, v in shims.items() for x in ("-e", f"{k}={v}")]
        container = f"{CONTAINER_PREFIX}props-{random.randrange(1 << 15)}"
        subprocess.run(
            ["docker", "create", "--init", *CONFINED, "--network", "none",
             *env, "--name", container, BASE,
             "/opt/rig/bin/python3", "-E", "-s", "/opt/props/shim-props.py"],
            capture_output=True, check=True)
        try:
            for src, dst in ((stage, PROPS), (LIB, "/opt/rig/lib"),
                             (state, TURN.parent)):
                subprocess.run(["docker", "cp", "-q", f"{src}/.",
                                f"{container}:{dst}"], check=True)
            assert subprocess.run(["docker", "start", "-a",
                                   container]).returncode == 0
        finally:
            subprocess.run(["docker", "rm", "-f", container],
                           capture_output=True)
