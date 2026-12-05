#!/usr/bin/env python3
"""rig — run agents-under-test (AUTs) in throwaway containers.

A session is one container plus one AUT conversation, each turn continuing
it; its tools are traced, and can be revoked between turns. Requirements,
what the AUT sees, the network, the records: the rig's README.
"""
import argparse
import hashlib
import io
import json
import os
import random
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import IO, Any, Literal, overload

RIG = Path(__file__).resolve().parent
sys.path.insert(0, str(RIG / "lib"))  # the modules below
import floor  # noqa: F401  # first: the version guard

# isort: split
import egress
import rawtrace
import tracelog
from runner import (
    RUNNERS,
    WORK,
    Info,
    Install,
    Interrupted,
    digest,
    interruptible,
)
from runner import load as load_runner
from session import (
    ROOT,
    TIMED_OUT,
    TOOLS,
    Credential,
    Dropped,
    Egress,
    Session,
    SessionDir,
    Tool,
    ToolKind,
    TurnDir,
    TurnStats,
    jsonl,
    write_file,
)

IMAGE = os.environ.get("RIG_IMAGE", "aut-rig")
BASE = f"{IMAGE}:latest"
BUILDER = f"{IMAGE}-builder:latest"  # image/Dockerfile's builder stage
KEPT = f"{IMAGE}-base"  # a tag per base build kept: KEPT:<its short id>
GENERATIONS = 2  # base builds kept, the current one first, with their variants
CONTAINER_PREFIX = "aut-rig-"

# image labels — on the base, and so its variants: the runners built in,
# {name: digest(Install)}; on a variant: its spec, the build args that made
# it, the id of the base it was built on; on each layer the rig builds, its
# builder's too: IMAGE_LABEL (image/Dockerfile)
IMAGE_LABEL = "rig.image"
RUNNERS_LABEL = "rig.runners"
SPEC_LABEL = "rig.variant"
BUILD_LABEL = "rig.build"
BASE_LABEL = "rig.base"

# in the container
LIB = ROOT / "lib"
STATE = ROOT / "state"
OUT = ROOT / "out"  # a dir per turn
ADAPTER_PID = OUT / "adapter.pid"  # the running turn's adapter, which writes it
TURN = STATE / "turn"  # the shim's config (shim.c; turn_config)
MCP_MAP = STATE / "mcp.json"
PROMPT = STATE / "prompt.txt"
SYSTEM_PROMPT = STATE / "system-prompt.txt"
EGRESS_LOG = PurePosixPath("/tmp/egress.jsonl")  # in the egress sidecar
BIN = PurePosixPath("/usr/local/bin")  # where the AUT finds a CLI
# the rig's python survives a variant hiding python3; -E -s -S: the AUT's
# env can't reach it, nor site dirs' hooks — and it starts faster
PY = [str(ROOT / "bin/python3"), "-E", "-s", "-S"]

# Stops the turn's adapter: SIGTERM — it stops its agent and writes what
# it has (runner.STOP_SIGNALS) — then SIGKILL, past a grace. A PID no
# longer the adapter's — reused — is left alone.
STOP_ADAPTER = f"""\
pid=$(cat {ADAPTER_PID} 2>/dev/null) || exit 0
grep -qF lib/adapter.py /proc/"$pid"/cmdline 2>/dev/null || exit 0
kill -TERM "$pid"
i=0
while kill -0 "$pid" 2>/dev/null; do
  [ $i -ge 100 ] && exec kill -KILL "$pid"
  i=$((i + 1)); sleep 0.2
done
"""

SHIM_SOURCE = RIG / "shim.c"
# built shims, by what made them (shim_binary)
SHIM_CACHE = Path(os.environ.get("XDG_CACHE_HOME")
                  or Path.home() / ".cache") / "agent-vivisection"
# the builder's: source on stdin, the binary on stdout, cc's flags as args
COMPILE = 'cat >/tmp/s.c && cc "$@" -o /tmp/s /tmp/s.c >&2 && cat /tmp/s'
SANITIZE = ["-fsanitize=address,undefined", "-fno-sanitize-recover=all",
            "-static-libasan", "-static-libubsan", "-g", "-O1"]

# a runner's Install.apt, as root: sh -c APT_INSTALL apt PACKAGE...
APT_INSTALL = ('apt-get update && apt-get install -y --no-install-recommends '
               '"$@" && rm -rf /var/lib/apt/lists/*')

MCP_CALL = f"""\
#!/bin/sh
exec {" ".join(PY)} {LIB / "mcp-call.py"} "$@"
"""

# The egress filter, as the AUT's container reaches it: proxy env for the
# agent CLI and the AUT's commands alike — the internal network gives
# nothing else a route out.
EGRESS_HOST, EGRESS_PORT = "egress", 3128
EGRESS_URL = f"http://{EGRESS_HOST}:{EGRESS_PORT}"
PROXY_ENV = {**dict.fromkeys(("HTTPS_PROXY", "https_proxy", "HTTP_PROXY",
                              "http_proxy"), EGRESS_URL),
             **dict.fromkeys(("NO_PROXY", "no_proxy"), "localhost,127.0.0.1")}
AUT_HOST = "aut"  # the AUT container's name on the session network
# where the AUT's commands run, and the egress sidecar: no capabilities —
# the rig's root steps touch only root's own files — no privileges gained
# by setuid, a process cap against fork bombs; no core dumps, as in a
# typical login shell — the engine's default lets a crashing CLI drop core
# files in the work dir
CONFINED = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "4096", "--ulimit", "core=0"]

# an AUT that read the shim (its strings) or the rig's files leaves their
# internals in its transcript
PROBE_MARKS = [str(ROOT).encode(), b"VIVI_", b"mcp-proxy"]
REDACTED = b"[redacted]"  # a credential's place in copied-out files
# a credential value's least length, in bytes: a shorter one occurs in the
# turn's files by chance — its redaction would garble them
SECRET_MIN = 8

MACHO = {b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe",
         b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"}
ELF_MACHINE = {"x86_64": 0x3E, "amd64": 0x3E, "aarch64": 0xB7, "arm64": 0xB7}

TOOL_NAME = re.compile(r"[A-Za-z0-9._-]+")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
VARIANT = re.compile(r"[a-z0-9][a-z0-9._-]*")


class RigError(Exception):
    """Reported as `rig: MESSAGE`, exit 1."""


# --- docker ---

@overload
def docker(*args, input=None, check: Literal[True] = True) -> str: ...
@overload
def docker(*args, input=None, check: bool) -> str | None: ...
def docker(*args, input=None, check=True):
    """`docker ARGS`' stdout; on failure, RigError — or None, unless
    `check`."""
    p = subprocess.run(["docker", *map(str, args)], input=input,
                       capture_output=True)
    if p.returncode == 0:
        return p.stdout.decode(errors="replace").strip()
    if check:
        err = p.stderr.decode(errors="replace").strip()
        raise RigError(f"docker {args[0]}: {err or f'exit {p.returncode}'}")
    return None


def engine():
    """The docker engine's info."""
    out = docker("info", "--format", "{{json .}}", check=False)
    if out is None:
        raise RigError("no docker engine reachable via `docker` "
                       "(e.g. `colima start`)")
    return json.loads(out)


def inspect(kind, name):
    """`docker KIND inspect NAME` as a dict; None if there is no NAME."""
    out = docker(kind, "inspect", name, check=False)
    return json.loads(out)[0] if out else None


def tag_of(variant=None):
    return f"{IMAGE}:{variant}" if variant else BASE


def image(variant=None):
    """The base image's inspect dict, or a variant's."""
    tag = tag_of(variant)
    info = inspect("image", tag)
    if not info:
        hint = f" --variant {variant} ..." if variant else ""
        raise RigError(f"image {tag} missing; run: rig build{hint}")
    return info


def kept_tag(image_id: str) -> str:
    return f"{KEPT}:{image_id.removeprefix('sha256:')[:12]}"


def tags(repo: str) -> list[str]:
    out = docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}", repo)
    return [t for t in out.splitlines() if not t.endswith(":<none>")]


def kept_bases() -> dict[str, str]:
    """The base builds kept, by id: when each was built."""
    found = (inspect("image", t) for t in tags(KEPT))
    return {i["Id"]: i["Created"] for i in found if i}


def variant_bases() -> dict[str, str | None]:
    """Each variant's tag: the id of the base it was built on."""
    found = {t: inspect("image", t) for t in tags(IMAGE) if t != BASE}
    return {t: (i["Config"].get("Labels") or {}).get(BASE_LABEL)
            for t, i in found.items() if i}


def unkept(bases: dict[str, str], current: str,
           variants: dict[str, str | None],
           keep: int) -> tuple[list[str], list[str]]:
    """Of these base builds ({id: built}), those past the `keep` newest —
    the current one counted first, whenever built; and the variants not on
    a base kept."""
    newest = [current, *sorted(bases.keys() - {current},
                               key=bases.__getitem__, reverse=True)]
    kept = set(newest[:keep])
    return newest[keep:], sorted(t for t, b in variants.items()
                                 if b not in kept)


def drop(ref: str) -> None:
    """Untag an image the rig no longer keeps; one in use stays, noted."""
    try:
        docker("rmi", ref)
        print(f"rig build: removed {ref}", file=sys.stderr)
    except RigError as e:
        print(f"rig build: kept {ref}: {e}", file=sys.stderr)


def prune() -> None:
    """Keep GENERATIONS base builds and the variants on them (unkept)."""
    old, stale = unkept(kept_bases(), image()["Id"], variant_bases(),
                        GENERATIONS)
    for ref in [*stale, *map(kept_tag, old)]:
        drop(ref)
    sweep()


def orphans(images: list[dict[str, Any]]) -> list[str]:
    """Of these images (inspect dicts), the rig's no tag needs: untagged,
    and no tagged image's ancestor — each before its parent."""
    by_id = {i["Id"]: i for i in images}

    def chain(i: dict[str, Any] | None) -> Iterator[str]:
        while i is not None:
            yield i["Id"]
            i = by_id.get(i.get("Parent") or "")

    live = {x for i in images if i.get("RepoTags") for x in chain(i)}
    dead = [i for i in images if i["Id"] not in live
            and IMAGE_LABEL in (i["Config"].get("Labels") or {})]
    return [i["Id"] for i in sorted(dead, key=lambda i: -len([*chain(i)]))]


def all_images() -> list[dict[str, Any]]:
    """The engine's images, intermediate ones too: their inspect dicts."""
    ids = docker("image", "ls", "-a", "-q", "--no-trunc").split()
    return json.loads(docker("image", "inspect", *dict.fromkeys(ids))) \
        if ids else []


def sweep() -> None:
    """Remove orphans: a replaced build, a dropped one's layers — docker's
    own removal can leave a build's parent layers behind, `docker image
    prune` takes a kept one's (its build cache). One in use stays, noted."""
    gone = 0
    for i in orphans(all_images()):
        try:
            docker("rmi", "--no-prune", i)
            gone += 1
        except RigError as e:
            print(f"rig build: kept {i}: {e}", file=sys.stderr)
    if gone:
        print(f"rig build: removed {gone} untagged rig images",
              file=sys.stderr)


# files to copy in: {container path: (bytes, mode)}
Files = dict[PurePosixPath, tuple[bytes, int]]


def put(container: str, files: Files) -> None:
    """Copy files in, root-owned."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path, (data, mode) in files.items():
            member = tarfile.TarInfo(str(path).lstrip("/"))
            member.size = len(data)
            member.mode = mode
            member.mtime = time.time()
            tar.addfile(member, io.BytesIO(data))
    docker("cp", "-q", "-", f"{container}:/", input=buf.getvalue())


def work_owner(container):
    """The work dir's uid and gid: the AUT's, as the image made it. Read from
    a copy-out, which needs no running container."""
    p = subprocess.run(["docker", "cp", f"{container}:{WORK}", "-"],
                       capture_output=True)
    if p.returncode:
        raise RigError(f"docker cp: {p.stderr.decode(errors='replace')}")
    with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
        top = tar.next()
    if top is None:
        raise RigError("docker cp: an empty archive")
    return top.uid, top.gid


def seed(container, files):
    """Copy --file sources into the work dir, in order, owned like it: the
    AUT can edit them."""
    uid, gid = work_owner(container)

    def owned(member):
        member.uid, member.gid, member.uname, member.gname = uid, gid, "", ""
        return member

    def member(path):
        return str(WORK / path).lstrip("/")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        made = set()
        for rel, source in files.items():
            # docker cp makes missing parents root-owned: add them first
            for parent in reversed(PurePosixPath(rel).parents[:-1]):
                if parent not in made:
                    made.add(parent)
                    d = tarfile.TarInfo(member(parent))
                    d.type, d.mode = tarfile.DIRTYPE, 0o755
                    d.mtime = time.time()
                    tar.addfile(owned(d))
            tar.add(source, arcname=member(rel), filter=owned)
    # -a: the members' owner, not root
    docker("cp", "-a", "-q", "-", f"{container}:/", input=buf.getvalue())


def flags(flag, values):
    """flags("-e", ["A", "B"]) == ["-e", "A", "-e", "B"]"""
    return [x for v in values for x in (flag, v)]


def assignments(mapping):
    return [f"{k}={v}" for k, v in mapping.items()]


# --- the shim ---

def shim_flags(rig_mode: bool, sanitize: bool = False,
               strict: bool = False) -> list[str]:
    """cc's flags for shim.c: rawtrace's layout as defines; rig mode:
    static, configured by TURN; sanitize: ASan and UBSan; strict: warnings
    fail — not at `rig start`, its compiler unpinned."""
    names = ["START", "END", "ARGV", "CWD", "PARENT_CMD", "STDIN_PATH",
             "COUNT", "EXHAUSTED"]
    flags = ["-std=c11", "-Wall", "-Wextra", f"-DRT_KEEP={rawtrace.KEEP}",
             *(f"-DRT_{n}={json.dumps(getattr(rawtrace, n))}" for n in names)]
    if rig_mode:
        flags.append(f"-DRIG_TURN={json.dumps(str(TURN))}")
    if sanitize:
        flags += SANITIZE
    else:
        flags += ["-O2", *(["-static"] if rig_mode else [])]
    if strict:
        flags.append("-Werror")
    return flags


def shim_binary(rig_mode: bool = True, sanitize: bool = False,
                strict: bool = False, source: bytes | None = None) -> bytes:
    """The shim for the engine, built in the builder image — cached by
    source, flags and builder: an edit rebuilds it."""
    source = SHIM_SOURCE.read_bytes() if source is None else source
    flags = shim_flags(rig_mode, sanitize, strict)
    builder = inspect("image", BUILDER)
    if not builder:
        raise RigError(f"image {BUILDER} missing; run: rig build")
    key = hashlib.sha256(json.dumps(
        [hashlib.sha256(source).hexdigest(), flags, builder["Id"]]).encode())
    cached = SHIM_CACHE / f"shim-{key.hexdigest()}"
    if cached.is_file():
        return cached.read_bytes()
    p = subprocess.run(["docker", "run", "-i", "--rm", "--network", "none",
                        BUILDER, "sh", "-c", COMPILE, "sh", *flags],
                       input=source, capture_output=True)
    if p.returncode:
        raise RigError("shim.c: "
                       + p.stderr.decode(errors="replace").strip())
    SHIM_CACHE.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=SHIM_CACHE, prefix=".shim-")
    with open(fd, "wb") as f:
        f.write(p.stdout)
    os.replace(tmp, cached)
    return p.stdout


def host_shim(out: Path, strict: bool = False) -> None:
    """The shim for this host, env mode, by its cc ($CC) — put in place
    whole: macOS kills a signed binary rewritten in place."""
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=f".{out.name}.")
    os.close(fd)
    try:
        cc = shlex.split(os.environ.get("CC") or "cc")
        p = subprocess.run([*cc, *shim_flags(rig_mode=False, strict=strict),
                            "-o", tmp, SHIM_SOURCE], capture_output=True,
                           text=True)
        if p.returncode:
            raise RigError(f"shim.c: {p.stderr.strip()}")
        sys.stderr.write(p.stderr)  # warnings
        os.chmod(tmp, 0o755)
        os.replace(tmp, out)
    finally:
        Path(tmp).unlink(missing_ok=True)


# --- sessions ---

def load(sdir):
    if not sdir.exists():
        raise RigError(f"no session at {sdir.path}")
    return Session.load(sdir)


def live(sdir):
    """The session, its container running."""
    session = load(sdir)
    info = inspect("container", session.container)
    if not (info and info["State"]["Running"]):
        raise RigError(f"container {session.container} is not running")
    return session


def nonempty(path):
    return path.is_file() and path.stat().st_size > 0


def find_adapter(runner):
    """runners/NAME's adapter, or a path to one."""
    if "/" in runner:
        adapter = Path(runner)
    else:
        adapter = RUNNERS / runner / "adapter.py"
    if not adapter.is_file():
        raise RigError(f"unknown runner: {runner}")
    return adapter


def tools_of(tool_specs: list[str], mcp_specs: list[str]) -> dict[str, Tool]:
    """The tools from --tool / --mcp NAME=PATH, by name; a bare --tool NAME:
    the image's own command, its path resolved at start."""
    tools: dict[str, Tool] = {}
    by_kind: list[tuple[ToolKind, list[str]]] = [("tool", tool_specs),
                                                 ("mcp", mcp_specs)]
    for kind, specs in by_kind:
        for spec in specs:
            name, sep, source = spec.partition("=")
            if kind == "tool" and not sep and TOOL_NAME.fullmatch(name):
                tool = Tool.of_image(kind)
            elif not sep or not TOOL_NAME.fullmatch(name):
                usage = "NAME=PATH or NAME" if kind == "tool" else "NAME=PATH"
                raise RigError(f"--{kind} wants {usage}: {spec}")
            else:
                path = Path(source).expanduser().resolve()
                if not (path.is_file() and os.access(path, os.X_OK)):
                    raise RigError(f"not an executable file: {path}")
                with path.open("rb") as f:
                    sha256 = hashlib.file_digest(f, "sha256").hexdigest()
                tool = Tool(kind=kind, source=str(path), sha256=sha256)
            if name in tools:
                raise RigError(f"tool name used twice: {name}")
            tools[name] = tool
    return tools


def files_of(specs: list[str]) -> dict[str, str]:
    """--file REL=PATH: host files or dirs for the work dir, by their path in
    it; REL `.`: the work dir itself."""
    files: dict[str, str] = {}
    for spec in specs:
        rel, sep, source = spec.partition("=")
        dest = PurePosixPath(rel)
        if not (sep and rel and source) or dest.is_absolute() \
                or ".." in dest.parts:
            raise RigError(f"--file wants REL=PATH, REL inside the work dir: "
                           f"{spec}")
        path = Path(source).expanduser().resolve()
        if not path.exists():
            raise RigError(f"--file: no such file or dir: {path}")
        if str(dest) in files:
            raise RigError(f"--file path used twice: {rel}")
        files[str(dest)] = str(path)
    return files


def not_a_name(flag: str, want: str) -> RigError:
    """A refusal of an argument that is no variable name — not echoed: it
    may be a secret's value, passed in its name's place."""
    return RigError(f"{flag} wants {want}; got no variable name (not shown: "
                    "it may be a value)")


def env_of(specs: list[str]) -> dict[str, str]:
    """--env NAME=VALUE's, by name."""
    env: dict[str, str] = {}
    for spec in specs:
        name, sep, value = spec.partition("=")
        if not (sep or ENV_NAME.fullmatch(name)):
            raise not_a_name("--env", "NAME=VALUE")
        if not ENV_NAME.fullmatch(name):
            raise RigError(f"--env wants NAME=VALUE: {spec}")
        if not sep:
            raise RigError(f"--env wants NAME=VALUE: {spec} — a secret: "
                           f"--env-secret {name}; a plain value from your "
                           f'env: --env {name}="${name}"')
        env[name] = value
    return env


def env_secrets_of(specs: list[str]) -> list[str]:
    """--env-secret NAME's, each once."""
    for spec in specs:
        name, sep, _ = spec.partition("=")  # the value: not echoed
        if not ENV_NAME.fullmatch(name):
            raise not_a_name("--env-secret", "NAME")
        if sep:
            raise RigError(f"--env-secret wants NAME, its value set at each "
                           f"turn ({name}=... rig turn ...): {name}=…")
    return list(dict.fromkeys(specs))


def allow_host(text: str) -> str:
    """--allow-host's rule, checked; kept as given."""
    try:
        egress.rule(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None
    return text


def labels_of(specs: list[str]) -> dict[str, str]:
    labels: dict[str, str] = {}
    for spec in specs:
        key, sep, value = spec.partition("=")
        if not (sep and key) or key in labels:
            raise RigError(f"--label wants KEY=VALUE, each KEY once: {spec}")
        labels[key] = value
    return labels


def on_path(container: str, name: str) -> str | None:
    """Where the container's PATH finds an executable `name` — a builtin of
    that name aside."""
    found = docker("exec", container, *PY, "-c",
                   "import shutil, sys; print(shutil.which(sys.argv[1]) or '')",
                   name, check=False)
    return found or None


def digest_in(container: str, path: str) -> str:
    return docker("exec", container, *PY, "-c",
                  "import hashlib, sys; print(hashlib.file_digest("
                  "open(sys.argv[1], 'rb'), 'sha256').hexdigest())", path)


def package_in(container: str, path: str) -> str | None:
    found = docker("exec", container, "sh", "-c",
                   'p=$(dpkg-query -S "$(readlink -f "$1")" 2>/dev/null'
                   " | sed -n '1s/:.*//p') && [ -n \"$p\" ]"
                   " && dpkg-query -W -f '${Package} ${Version}' \"$p\"",
                   "sh", path, check=False)
    return found or None


def resolve_image_tools(container: str, tools: dict[str, Tool]) -> None:
    """Each image tool's path, where the AUT's PATH finds it, its digest and
    package. One found where the shim goes is moved aside: the shim takes its
    place."""
    for name, tool in tools.items():
        if not tool.in_image:
            continue
        found = on_path(container, name)
        if not found:
            raise RigError(f"--tool {name}: no such command in the image")
        tool.package = package_in(container, found)
        if PurePosixPath(found).parent == BIN:
            moved = TOOLS / name
            docker("exec", "-u", "root", container, "mv", found, moved)
            found = str(moved)
        tool.found_at(found)
        tool.sha256 = digest_in(container, found)


def runs(container: str, name: str) -> set[str]:
    """What the AUT's shell runs for `name`, started plain or as a login
    shell (agent CLIs start either): `command -v`'s answers — a path, a
    builtin's bare name, or "" for nothing."""
    answers = set()
    for login in ([], ["-l"]):
        out = docker("exec", container, "sh", "-c", 'exec "$SHELL" "$@"',
                     "sh", *login, "-c", 'command -v -- "$0"', name,
                     check=False)
        answers.add((out or "").rsplit("\n", 1)[-1])  # a profile may print
    return answers


def shadowed(container: str, tools: dict[str, Tool]) -> list[str]:
    """CLI tools the AUT's shell runs other than by the shim — a builtin of
    that name, an earlier PATH entry — each with what it runs instead."""
    lost = []
    for name, tool in tools.items():
        if tool.kind != "tool":
            continue
        other = runs(container, name) - {str(BIN / name)}
        if other:
            instead = (a if a.startswith("/") else f"builtin {a}" if a
                       else "nothing" for a in sorted(other))
            lost.append(f"{name} ({', '.join(instead)})")
    return lost


def check_binary(source, arch):
    """Tools are Linux ELF executables for the engine's architecture, or #!
    scripts: the shim execs them itself — no shell's fallback runs a script
    without a #! line."""
    with source.open("rb") as f:
        head = f.read(20)
    if head[:4] in MACHO:
        raise RigError(f"{source} is a macOS binary; the container runs "
                       "Linux")
    if head[:2] == b"#!":
        return
    if head[:4] != b"\x7fELF" or len(head) < 20:
        raise RigError(f"{source}: neither an ELF executable nor a #! script")
    order = "little" if head[5] == 1 else "big"
    machine = int.from_bytes(head[18:20], order)
    if ELF_MACHINE.get(arch, machine) != machine:
        raise RigError(f"{source}: built for another architecture than the "
                       f"engine's ({arch})")


def session_image(variant):
    """The image a session runs: its tag, id, variant spec, and the digests
    of the Installs built in."""
    info = image(variant)
    labels = info["Config"].get("Labels") or {}
    installed = set(json.loads(labels.get(RUNNERS_LABEL) or "{}").values())
    if not variant:
        return BASE, info["Id"], None, installed
    if labels.get(BASE_LABEL) not in {image()["Id"], *kept_bases()}:
        raise RigError(f"variant {variant}: its base is no longer kept; "
                       f"rebuild: rig build {labels.get(BUILD_LABEL)}")
    spec = labels.get(SPEC_LABEL)
    return (tag_of(variant), info["Id"], json.loads(spec) if spec else None,
            installed)


def container_name(sdir):
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", sdir.path.name)
    return f"{CONTAINER_PREFIX}{name}-{random.randrange(1 << 15)}"


def turn_config(tools: dict[str, Tool],
                out: TurnDir[PurePosixPath] | None = None,
                cap: int = 0, hidden: Iterable[str] = ()) -> bytes:
    """The shim's config (TURN; shim.c's header): each active CLI's real
    binary; a turn's trace dir and budget, the names kept from its CLIs."""
    lines = [f"real {name} {tool.real_path(name)}"
             for name, tool in tools.items()
             if tool.kind == "tool" and tool.active]
    if out is not None:
        lines += [f"trace_dir {out.raw_trace}", f"max_invocations {cap}"]
    lines += [f"unset {name}" for name in hidden]
    return "".join(line + "\n" for line in lines).encode()


def compile_lib(container):
    """The lib's compiled cache, by root: the AUT can't write it, so each
    start of mcp-proxy, the adapter, would compile it."""
    docker("exec", "-u", "root", container, *PY, "-m", "compileall", "-q",
           LIB)


def lib_files() -> Files:
    def mode(f):
        return 0o755 if os.access(f, os.X_OK) else 0o644

    lib = [f for f in (RIG / "lib").iterdir() if f.is_file()]
    return {LIB / f.name: (f.read_bytes(), mode(f)) for f in lib}


def session_files(adapter: Path, system_prompt: Path | None,
                  tools: dict[str, Tool], shim: bytes | None) -> Files:
    """What a session copies in, root-owned: the AUT can run, not modify.
    `shim`: its CLI tools' PATH entry, if any."""
    files = lib_files()
    files[LIB / "adapter.py"] = (adapter.read_bytes(), 0o755)
    if system_prompt:
        files[SYSTEM_PROMPT] = (system_prompt.read_bytes(), 0o644)
    files[TURN] = (turn_config(tools), 0o644)
    for name, tool in tools.items():
        if not tool.in_image:
            files[tool.real_path(name)] = (Path(tool.source).read_bytes(),
                                           0o755)
        # The AUT finds a CLI where installed tools live: the shim, a copy
        # under its name — an image tool's shadows it on PATH. MCP servers
        # stay off PATH: agent CLIs launch them through mcp-proxy.
        if tool.kind == "tool" and shim is not None:
            files[BIN / name] = (shim, 0o755)
    return files


# --- turns ---

def chosen(declared: list[Credential]) -> list[str]:
    """The runner's credential names for this turn: per entry, the name, or
    of a list of alternatives the first set (none set: the first, which
    `credentials` then reports)."""
    def pick(entry: Credential) -> str:
        if isinstance(entry, str):
            return entry
        return next((n for n in entry if os.environ.get(n)), entry[0])

    return [pick(entry) for entry in declared]


def credentials(names: list[str], runner: str,
                declared: Iterable[Credential] = ()) -> list[bytes]:
    """The forwarded credentials' values, to redact; all must be set, none
    shorter than SECRET_MIN. A value that is a JSON document adds its longer
    strings: a file's tokens, which an AUT that reads the file prints
    apart."""
    alts = {e[0]: e for e in declared if not isinstance(e, str)}
    missing = [" or ".join(alts.get(n, [n])) for n in names
               if not os.environ.get(n)]
    if missing:
        raise RigError(f"not set (forwarded to the {runner} runner): "
                       f"{', '.join(missing)}")
    values = {name: os.environ[name].encode() for name in names}
    short = [name for name, v in values.items() if len(v) < SECRET_MIN]
    if short:
        raise RigError(f"too short to redact (under {SECRET_MIN} bytes): "
                       f"{', '.join(short)}")
    secrets = []
    for value in values.values():
        secrets.append(value)
        secrets += [s.encode() for s in json_strings(value.decode())
                    if len(s) >= 16]
    return secrets


def json_strings(text: str) -> list[str]:
    try:
        doc = json.loads(text)
    except ValueError:
        return []
    found: list[str] = []
    todo = [doc]
    while todo:
        x = todo.pop()
        if isinstance(x, str):
            found.append(x)
        elif isinstance(x, dict):
            todo += x.values()
        elif isinstance(x, list):
            todo += x
    return found


def mcp_map(session, out, cap, hidden):
    """The turn's MCP servers, each behind mcp-proxy, as {name: {command,
    args}}; adapters translate it. `hidden`: names kept from their env."""
    def proxied(name):
        return [*PY[1:], LIB / "mcp-proxy.py", "--name", name,
                "--trace", out.mcp_trace, "--cap", cap,
                *flags("--unset", hidden), "--", TOOLS / name]

    return {name: {"command": PY[0], "args": list(map(str, proxied(name)))}
            for name in session.active("mcp")}


def stage(session, out, args, hidden):
    """Copy the turn's inputs in: the shim's config, the MCP map, the
    prompt. `hidden`: credentials kept from the tools under test."""
    cap = args.max_invocations
    mcp = {} if args.no_tools else mcp_map(session, out, cap, hidden)
    put(session.container, {
        TURN: (turn_config(session.tools, out, cap, hidden), 0o644),
        MCP_MAP: (json.dumps(mcp).encode(), 0o644),
        PROMPT: (args.prompt_file.read_bytes(), 0o644),
    })


def run_adapter(session, out, names, args):
    """The adapter's exit code, and the stop signal that cut the turn short
    if one did: the adapter was then asked to stop, and given time to write
    what it has. Its output passes through. Credentials are forwarded by
    name: values stay off argv."""
    # sh records its PID, the adapter's by exec, for stop_adapter
    cmd = ["docker", "exec", *flags("-e", names), session.container,
           "sh", "-c", 'echo $$ > "$0" && exec "$@"', ADAPTER_PID,
           *PY, LIB / "adapter.py", "--model", session.model,
           "--prompt-file", PROMPT, "--out-dir", out.path,
           "--timeout", args.timeout, "--mcp", MCP_MAP]
    if session.turns:
        cmd.append("--continue")
    if args.no_tools:
        cmd.append("--no-tools")
    if session.system_prompt is not None:
        cmd += ["--system-prompt", SYSTEM_PROMPT]
    cmd += ["--", *args.extra]
    try:
        with interruptible():
            p = subprocess.run(list(map(str, cmd)), stdin=subprocess.DEVNULL)
        return p.returncode, None
    except Interrupted as e:
        stop_adapter(session)
        return 128 + e.sig, e.sig


def stop_adapter(session):
    docker("exec", session.container, "sh", "-c", STOP_ADAPTER, check=False)


def unrecorded(session, out):
    """Whether turn `out` ran before, nothing recorded: `rig turn` killed
    mid-turn past handling it (SIGKILL). Its dir: the adapter's, made as it
    starts (runner.receive)."""
    return docker("exec", session.container, "test", "-e", out.path,
                  check=False) is not None


def egress_out(session: Session, dst: TurnDir[Path]) -> bool:
    """The turn's egress records — the sidecar's log past what earlier turns
    took — into the turn dir. False: the session has no filter, or its
    sidecar is gone (`turn` then fails, the turn recorded)."""
    egress = session.egress
    if egress is None:
        return False
    log = docker("exec", egress.proxy, "cat", EGRESS_LOG, check=False)
    if log is None:
        return False
    lines = log.splitlines()
    new, egress.seen = lines[egress.seen:], len(lines)
    write_file(dst.egress, "".join(line + "\n" for line in new).encode())
    return True


def denied(records: Iterable[dict[str, Any]]) -> dict[str, int]:
    """turn.json's egress_denied, from egress records (TurnDir.egress)."""
    return dict(Counter(f"{r['host']}:{r['port']}" for r in records
                        if not r["allowed"]))


def copy_out(session: Session, out: TurnDir[PurePosixPath],
             dst: TurnDir[Path], prompt: Path) -> dict[str, Dropped]:
    """The turn's out dir, then the work dir, into the turn dir (fetch);
    the prompt beside them. What was left out, by its path in the turn
    dir."""
    dropped = fetch(session.container, out.path, dst.path)
    for path in dst.rig_paths():
        if os.path.lexists(path):
            dropped[path.name] = "rig_path"
            remove(path)
    work = fetch(session.container, WORK, dst.work)
    dropped |= {f"{dst.work.name}/{p}": why for p, why in work.items()}
    write_file(dst.prompt, prompt.read_bytes())
    return dropped


def fetch(container: str, src: PurePosixPath, dst: Path) -> dict[str, Dropped]:
    """Dir `src`, the AUT's to write, copied out of the container into `dst`
    (extract). As `SRC/.`: its members named `./…`, dst itself bounds them;
    a link at src, followed — within the container."""
    with tempfile.TemporaryFile() as archive:
        p = subprocess.run(["docker", "cp", f"{container}:{src}/.", "-"],
                           stdout=archive, stderr=subprocess.PIPE)
        if p.returncode:
            err = p.stderr.decode(errors="replace").strip()
            raise RigError(f"docker cp: {err or f'exit {p.returncode}'}")
        archive.seek(0)
        return extract(archive, dst)


# why the data filter left a member out; its other refusals: a path out
FILTERED: dict[type[tarfile.FilterError], Dropped] = {
    tarfile.SpecialFileError: "special", tarfile.AbsoluteLinkError: "link",
    tarfile.LinkOutsideDestinationError: "link"}


def extract(archive: IO[bytes], dst: Path) -> dict[str, Dropped]:
    """A tar archive's members, into `dst`, made here, as tarfile's data
    filter takes them: left out, a link leading out of dst or past
    resolving, a FIFO or device, a path out of dst; setuid and setgid bits
    cleared, the owner's exec bit kept. A hard link only to a file
    extracted before it. What was left out, by its path in dst."""
    dst.mkdir()
    dropped: dict[str, Dropped] = {}

    def data(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
        name = os.path.normpath(member.name)
        try:
            kept = tarfile.data_filter(member, path)
        except tarfile.FilterError as e:
            dropped[name] = FILTERED.get(type(e), "outside")
            return None
        except OSError:  # past resolving: a link loop on its way
            dropped[name] = "link" if member.issym() or member.islnk() \
                else "outside"
            return None
        # else tarfile would extract its target again, from the archive
        if kept.islnk() and not os.path.isfile(os.path.join(path,
                                                            kept.linkname)):
            dropped[name] = "link"
            return None
        return kept

    try:
        with tarfile.open(fileobj=archive) as tar:
            tar.extractall(dst, filter=data)
    except (OSError, tarfile.TarError) as e:
        raise RigError(f"copy-out into {dst}: {e}") from e
    return dropped


def entries(root: Path) -> dict[str, tuple[str | int, ...]]:
    found: dict[str, tuple[str | int, ...]] = {}
    for top, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(top, name)
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                entry = ("link", os.readlink(path))
            elif stat.S_ISDIR(mode):
                entry = ("dir",)
            elif stat.S_ISREG(mode):
                with path.open("rb") as f:
                    sha = hashlib.file_digest(f, "sha256").hexdigest()
                entry = ("file", stat.S_IMODE(mode), sha)
            else:
                raise RigError(f"neither file, dir nor link: {path}")
            found[path.relative_to(root).as_posix()] = entry
    return found


def tree_digest(root: Path) -> str:
    listing = json.dumps(sorted(entries(root).items()))
    return hashlib.sha256(listing.encode()).hexdigest()


def changes(before: Path, after: Path) -> dict[str, list[str]]:
    old, new = entries(before), entries(after)
    return {"added": sorted(new.keys() - old.keys()),
            "changed": sorted(p for p in old.keys() & new.keys()
                              if old[p] != new[p]),
            "removed": sorted(old.keys() - new.keys())}


def remove(path: Path) -> None:
    """A file, or a dir and all in it; a link itself, not its target."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def assemble(dst: TurnDir[Path]) -> int:
    """The turn's trace, from the shim's raw records copied out — removed
    then; how many invocations are unfinished."""
    records = tracelog.assemble(dst.raw_trace)
    write_trace(dst.trace, records)
    remove(dst.raw_trace)
    return sum("unfinished" in r for r in records)


def write_trace(trace: Path, records: Iterable[tracelog.Invocation]) -> None:
    """Records as a JSONL trace (write_file)."""
    write_file(trace, b"".join(map(tracelog.line, records)))


def redact(td, secrets):
    """Scrub credential values from the turn's names, then its files — an
    AUT can read its runner's (e.g. via `env`). Where they were found, by
    path as scrubbed."""
    found = set()
    for top, dirs, files in os.walk(td.path):  # top down: parents first
        for names in (dirs, files):
            for i, name in enumerate(names):
                clean = scrub_name(name, secrets)
                if clean != name:
                    to = vacant(Path(top) / clean)
                    os.rename(Path(top) / name, to)
                    names[i] = to.name  # walked under its new name
                    found.add(str(to.relative_to(td.path)))
    for f in td.path.rglob("*"):
        if not f.is_file() or f.is_symlink():
            continue
        data = f.read_bytes()
        clean = scrub(data, secrets)
        if clean != data:
            f.write_bytes(clean)
            found.add(str(f.relative_to(td.path)))
    return sorted(found)


def vacant(path: Path) -> Path:
    """`path`, or past an entry there, the first free `path-N`."""
    n, free = 0, path
    while os.path.lexists(free):
        n += 1
        free = path.with_name(f"{path.name}-{n}")
    return free


def scrub_name(name: str, secrets: Iterable[bytes]) -> str:
    """A path or name, scrub()bed as its bytes."""
    return os.fsdecode(scrub(os.fsencode(name), secrets))


def scrub(data: bytes, secrets: Iterable[bytes]) -> bytes:
    """data, each run of bytes within occurrences of secrets as one
    REDACTED: nothing of a secret is left, whether occurrences overlap or
    one secret holds another."""
    spans = []  # each occurrence's [start, end)
    for secret in set(filter(None, secrets)):
        at = data.find(secret)
        while at >= 0:
            spans.append((at, at + len(secret)))
            at = data.find(secret, at + 1)
    runs: list[list[int]] = []
    for start, end in sorted(spans):
        if runs and start <= runs[-1][1]:
            runs[-1][1] = max(runs[-1][1], end)
        else:
            runs.append([start, end])
    out, pos = bytearray(), 0
    for start, end in runs:
        out += data[pos:start] + REDACTED
        pos = end
    return bytes(out + data[pos:])


def probe_aware(td):
    """turn.json's probe_aware (TurnStats)."""
    count = 0
    for f in td.transcripts():
        for line in f.read_bytes().splitlines():
            count += any(mark in line for mark in PROBE_MARKS)
    return count


# --- commands ---

def build(args):
    engine()
    return build_variant(args) if args.variant else build_base(args)


def build_base(args):
    if args.man or args.apt or args.hide or args.remove or args.shell:
        raise RigError("--man, --apt, --hide, --remove, --shell need "
                       "--variant")
    installs = runner_installs()
    dockerfile = (RIG / "image/Dockerfile").read_text() \
        + runner_layers(installs)
    built = {name: digest(i) for name, i in installs.items()}
    fresh = ["--no-cache", "--pull"] if args.refresh else []
    current = inspect("image", BASE)
    if current:  # tagged already, unless built before kept tags
        docker("tag", BASE, kept_tag(current["Id"]))
    print(docker("build", "-q", *fresh, "-f", "-", "--label",
                 f"{RUNNERS_LABEL}={json.dumps(built, sort_keys=True)}",
                 "-t", BASE, RIG / "image", input=dockerfile.encode()))
    print(docker("build", "-q", *fresh, "--target", "builder", "-t",
                 BUILDER, RIG / "image"))
    docker("tag", BASE, kept_tag(image()["Id"]))
    prune()
    return 0


def runner_installs() -> dict[str, Install]:
    """The Installs of the runners in runners/, by name."""
    installs = {}
    for adapter in sorted(RUNNERS.glob("*/adapter.py")):
        try:
            install = load_runner(adapter).install
        except TypeError as e:  # no RUNNER, or one missing a field
            raise RigError(f"runner {adapter.parent.name}: {e}") from e
        if install:
            installs[adapter.parent.name] = install
    return installs


def runner_layers(installs: dict[str, Install]) -> str:
    """The base image's Dockerfile's tail: a layer per Install, by runner
    name — cached layers stay in order. Exec form: each line JSON, its
    text reaching sh or bash as is."""
    def run(argv: list[str]) -> str:
        return "RUN " + json.dumps(argv)

    lines = []
    for name in sorted(installs):
        i = installs[name]
        if i.apt:
            lines += ["USER root", run(["sh", "-c", APT_INSTALL, "apt",
                                        *i.apt]), "USER user"]
        lines.append(run(["/usr/bin/env", f"UPSTREAM={i.upstream}", "bash",
                          "-euo", "pipefail", "-c", i.script]))
    return "".join(line + "\n" for line in lines)


def build_variant(args):
    if args.variant == "latest" or not VARIANT.fullmatch(args.variant):
        raise RigError(f"bad variant name: {args.variant}")
    if args.refresh:
        raise RigError(
            "--refresh rebuilds the base; rebuild variants after it")
    shell = args.shell or "/bin/bash"
    spec = {"man": args.man, "apt": args.apt, "hide": args.hide,
            "shell": shell}
    if args.remove:  # absent from older specs: they stay comparable
        spec["remove"] = args.remove
    build_args = {"BASE": BASE, "MAN": int(args.man),
                  "APT": " ".join(args.apt), "HIDE": " ".join(args.hide),
                  "REMOVE": " ".join(args.remove), "AUT_SHELL": shell}
    labels = {SPEC_LABEL: json.dumps(spec),
              BUILD_LABEL: shlex.join(sys.argv[2:]),
              BASE_LABEL: image()["Id"]}
    print(docker("build", "-q", "-f", RIG / "image/variant.Dockerfile",
                 *flags("--build-arg", assignments(build_args)),
                 *flags("--label", assignments(labels)),
                 "-t", tag_of(args.variant), RIG / "image"))
    sweep()
    return 0


def skill_version():
    """SKILL.md's metadata.version (VERSIONING.md)."""
    text = (RIG.parent / "SKILL.md").read_text()
    front = re.match(r"---\n(.*?)^---$", text, re.S | re.M)
    m = front and re.search(r'^  version: "([^"]+)"$', front[1], re.M)
    return m[1] if m else None


def revision(repo: Path = RIG.parents[2]):
    """session.json's rig_revision (Session); --version's."""
    def git(*args):
        try:
            p = subprocess.run(["git", "-C", repo, *args], capture_output=True)
        except OSError:  # no git
            return None
        return p.stdout if p.returncode == 0 else None
    # an installed copy (plugin, npx skills) has no .git of its own, but may
    # sit inside another repo — the user's project, their dotfiles; installs
    # follow main: a later commit may still carry the version
    top = git("rev-parse", "--show-toplevel")
    if top is None or Path(top.decode().strip()).resolve() != repo.resolve():
        version = skill_version()
        return f"v{version} or later" if version else None
    rev = git("describe", "--always", "--dirty", "--tags", "--match", "v[0-9]*")
    if rev is None:
        return None
    rev = rev.decode().strip()
    if rev.endswith("-dirty"):
        diff = git("diff", "HEAD", "--binary") or b""
        rev += "+" + hashlib.sha256(diff).hexdigest()[:12]
    return rev


def start(args):
    sdir = args.session
    adapter = find_adapter(args.runner)
    if sdir.exists():
        raise RigError(f"session exists: {sdir.path}")
    tools = tools_of(args.tool, args.mcp)
    files = files_of(args.file)
    env, env_secrets = env_of(args.env), env_secrets_of(args.env_secret)
    labels = labels_of(args.label)
    system_prompt = args.system_prompt
    if system_prompt and not nonempty(system_prompt):
        raise RigError("--system-prompt wants a non-empty file: "
                       f"{system_prompt}")
    arch = engine()["Architecture"]
    tag, image_id, variant, installed = session_image(args.variant)
    for tool in tools.values():
        if not tool.in_image:
            check_binary(Path(tool.source), arch)
    shim = shim_binary() if any(t.kind == "tool" for t in tools.values()) \
        else None

    sdir.path.mkdir(parents=True, exist_ok=True)
    container = container_name(sdir)
    egress = None if args.open_network else Egress(
        network=f"{container}-net", proxy=f"{container}-egress")
    session = Session(
        container=container, runner=args.runner, model=args.model,
        image=tag, image_id=image_id, variant=variant, tools=tools,
        files=files, env=env, env_secrets=env_secrets, labels=labels,
        system_prompt=system_prompt.read_text() if system_prompt else None,
        egress=egress, rig_revision=revision(),
        shim_sha256=hashlib.sha256(shim).hexdigest() if shim else None)
    session.save(sdir)  # from here on, `rig stop` cleans up
    try:
        net = []
        if egress:  # internal: no route out but the sidecar
            docker("network", "create", "--internal", egress.network)
            net = ["--network", egress.network, "--network-alias",
                   AUT_HOST, *flags("-e", assignments(PROXY_ENV))]
        docker("run", "-d", "--init", *CONFINED, "--name",
               session.container, *net,
               *flags("-e", assignments(env)), tag, "sleep", "infinity")
        resolve_image_tools(session.container, tools)
        put(session.container,
            session_files(adapter, system_prompt, tools, shim))
        compile_lib(session.container)
        if files:
            seed(session.container, files)
        session.seed_dropped = fetch(session.container, WORK, sdir.seed)
        session.seed_sha256 = tree_digest(sdir.seed)
        lost = shadowed(session.container, tools)
        if lost:
            raise RigError("CLI tools the AUT's shell would run without "
                           "the shim: " + ", ".join(lost))
        info: Info = json.loads(docker("exec", session.container, *PY,
                                       LIB / "adapter.py", "--info",
                                       "--model", args.model))
        if info["install"] is not None and info["install"] not in installed:
            raise RigError(f"runner {args.runner}: its Install is not in the "
                           "image — new or changed since `rig build`, which "
                           "builds those in runners/; run: rig build")
        session.runner_version = info["version"]
        session.runner_env = info["env"]
        if egress:
            egress.allow = list(dict.fromkeys(
                [*info.get("hosts", []), *args.allow_host]))
            start_egress(egress)
    except BaseException:
        stop(args)
        raise
    session.save(sdir)
    net = (f"egress: {', '.join(egress.allow) or 'none'}" if egress
           else "network: open")
    names = [f"{n} (mcp)" if t.kind == "mcp" else n for n, t in tools.items()]
    print(f"session {sdir.path}: {args.runner} {info['version']}, "
          f"tools: {', '.join(names) or 'none'}; {net}")
    return 0


def start_egress(egress: Egress) -> None:
    """The egress sidecar: the filter, on the default network and the
    session's — the AUT reaches it by name."""
    docker("create", "--init", *CONFINED, "--name", egress.proxy, BASE, *PY,
           LIB / "egress.py", "--port", EGRESS_PORT, "--log", EGRESS_LOG,
           *flags("--allow", egress.allow))
    put(egress.proxy, {LIB / "egress.py": (
        (RIG / "lib/egress.py").read_bytes(), 0o755)})
    docker("network", "connect", "--alias", EGRESS_HOST, egress.network,
           egress.proxy)
    docker("start", egress.proxy)


def turn(args):
    sdir = args.session
    session = live(sdir)
    if not nonempty(args.prompt_file):
        raise RigError("turn needs --prompt-file (non-empty)")
    n = session.turns + 1
    out, dst = TurnDir.of(OUT, n), sdir.turn(n)
    if dst.path.exists():
        raise RigError(f"{dst.path} exists")
    if unrecorded(session, out):
        stop_adapter(session)
        raise RigError(f"turn {n} was cut short unrecorded (`rig turn` "
                       "killed mid-turn); its adapter is stopped. The "
                       "conversation's state is unknown: stop this session, "
                       "start a new one")
    runner_names = pinned_credentials(session)
    names = list(dict.fromkeys(runner_names + session.env_secrets))
    secrets = credentials(names, session.runner, session.runner_env)
    # kept from the tools under test: the runner's credentials, but those
    # --env-secret names too
    stage(session, out, args, [n for n in runner_names
                               if n not in session.env_secrets])

    t0 = time.monotonic()
    rc, interrupted = run_adapter(session, out, names, args)
    wall = time.monotonic() - t0

    dropped: dict[str, Dropped] = {
        scrub_name(k, secrets): why
        for k, why in copy_out(session, out, dst, args.prompt_file).items()}
    unfinished = assemble(dst)
    logged = egress_out(session, dst)
    redacted = redact(dst, secrets)
    blocked = denied(jsonl(dst.egress)) if logged else None
    trace = tracelog.invocations(dst.trace)
    calls = tracelog.tool_calls(tracelog.messages(dst.mcp_trace))
    before = sdir.turn(n - 1).work if n > 1 else sdir.seed
    stats = TurnStats(
        turn=n, exit=rc, timed_out=rc == TIMED_OUT, wall_s=round(wall, 1),
        tools=session.active(),
        invocations=len(tracelog.ran(trace)),
        by_tool=dict(Counter(r["argv"][0] for r in tracelog.ran(trace))),
        mcp_calls=len(tracelog.ran(calls)),
        refused=len(tracelog.refused(trace + calls)), unfinished=unfinished,
        probe_aware=probe_aware(dst), redacted=redacted, dropped=dropped,
        egress_denied=blocked, interrupted=interrupted,
        work=changes(before, dst.work) if before.is_dir() else None)
    stats.save(dst)
    session.turns = n
    session.save(sdir)
    print(report(stats, dst))
    if session.egress and not logged:
        raise RigError(f"egress sidecar {session.egress.proxy} is gone: "
                       "no egress log for this turn")
    return rc


def printable(text: str, keep: str = "") -> str:
    """text, each character not printable — but `keep`'s — escaped (\\x1b,
    \\u2028): an AUT's names can't drive a terminal."""
    return "".join(c if c.isprintable() or c in keep
                   else c.encode("unicode_escape").decode() for c in text)


def pinned_credentials(session: Session) -> list[str]:
    """The runner's credential names: its alternatives resolve on the first
    turn, then hold for the session."""
    picked = chosen(session.runner_env)
    if session.credentials is None:
        session.credentials = picked
    elif picked != session.credentials:
        raise RigError("credentials differ from the session's first turn: "
                       f"{', '.join(picked)} vs "
                       f"{', '.join(session.credentials)}")
    return session.credentials


def report(stats: TurnStats, dst: TurnDir[Path]) -> str:
    """`rig turn`'s line."""
    hosts = stats.egress_denied
    blocked = ", egress denied: " + ", ".join(
        f"{printable(h)} x{c}" for h, c in hosts.items()) if hosts else ""
    cut = (f", interrupted by {signal.Signals(stats.interrupted).name}"
           if stats.interrupted else "")
    dropped = (f", copy-out dropped: {len(stats.dropped)}" if stats.dropped
               else "")
    moved = [f"{len(paths)} {what}"
             for what, paths in (stats.work or {}).items() if paths]
    work = f", work dir: {', '.join(moved)}" if moved else ""
    return (f"turn {stats.turn}: exit {stats.exit}{cut}, {stats.wall_s:.0f}s, "
            f"{stats.invocations} CLI invocations ({stats.unfinished} "
            f"unfinished), {stats.mcp_calls} MCP calls, {stats.refused} "
            f"refused{blocked}{dropped}{work} -> {dst.path}")


def revoke(args):
    sdir = args.session
    session = live(sdir)
    tool = session.tools.get(args.tool)
    if not (tool and tool.active):
        raise RigError(f"no active tool {args.tool}")
    docker("exec", "-u", "root", session.container,
           "rm", "-f", BIN / args.tool, tool.real_path(args.tool))
    tool.active = False
    session.save(sdir)
    print(f"revoked {args.tool}")
    return 0


def stop(args):
    sdir = args.session
    session = load(sdir)
    diff = docker("diff", session.container, check=False)
    if diff is not None:  # else the container is gone already
        # lines: "<A|C|D> PATH" — a PATH with a newline splits its line
        changed = [line for line in diff.split("\n") if line and not any(
            PurePosixPath(line[2:]).is_relative_to(d) for d in (ROOT, WORK))]
        sdir.fs_diff.write_text("".join(printable(line) + "\n"
                                        for line in changed))
        docker("rm", "-f", session.container)
    if session.egress:  # each may be missing: a start that failed early
        docker("rm", "-f", session.egress.proxy, check=False)
        docker("network", "rm", session.egress.network, check=False)
    session.stopped = True
    session.save(sdir)
    return 0


def exec_(args):
    if not args.extra:
        raise RigError("exec wants -- CMD [ARGS...]")
    copied = {name: tool for name, tool in tools_of(args.tool, args.mcp).items()
              if not tool.in_image}  # image tools are there anyway
    seeded = files_of(args.file)
    arch = engine()["Architecture"]
    tag, _, _, _ = session_image(args.variant)
    for tool in copied.values():
        check_binary(Path(tool.source), arch)
    files = {**lib_files(), BIN / "mcp-call": (MCP_CALL.encode(), 0o755)}
    for name, tool in copied.items():
        path = BIN / name if tool.kind == "tool" else TOOLS / name
        files[path] = (Path(tool.source).read_bytes(), 0o755)
    container = f"{CONTAINER_PREFIX}exec-{random.randrange(1 << 15)}"
    docker("create", "-i", "--init", *CONFINED, "--network", "none",
           "--name", container, tag, *args.extra)
    try:
        put(container, files)
        if seeded:
            seed(container, seeded)
        return subprocess.run(["docker", "start", "-ai", container]).returncode
    finally:
        docker("rm", "-f", container, check=False)


def run(args):
    start(args)  # cleans up after itself on failure
    try:
        return turn(args)
    finally:
        stop(args)


def shim(args):
    host_shim(args.out.resolve(), args.strict)
    return 0


def gc(args):
    engine()
    out = docker("ps", "-aq", "--filter", f"name=^{CONTAINER_PREFIX}")
    ids = out.split()
    if ids:
        docker("rm", "-f", *ids)
    nets = docker("network", "ls", "-q", "--filter",
                  f"name=^{CONTAINER_PREFIX}").split()
    if nets:
        docker("network", "rm", *nets)
    print(f"removed {len(ids)} container(s), {len(nets)} network(s)")
    return 0


# --- command line ---

def session_dir(arg):
    return SessionDir(Path(arg).expanduser().resolve())


class Version(argparse.Action):
    def __init__(self, **kwargs):
        super().__init__(**kwargs, nargs=0, default=argparse.SUPPRESS)

    def __call__(self, parser, *_):  # lazy: git only when asked
        print(revision() or "unknown")
        parser.exit()


def parser():
    p = argparse.ArgumentParser(
        prog="rig",
        description=(__doc__ or "").split("\n\n")[1],  # its 2nd paragraph
        epilog="Runners: runners/*/; per-runner -- ARGS: their README.")
    p.add_argument("--version", action=Version,
                   help="the skill's revision, as session.json's "
                        "rig_revision")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def command(func, help, parents=()):
        name = func.__name__.rstrip("_")
        cmd = sub.add_parser(name, parents=parents, help=help,
                             description=help)
        cmd.set_defaults(func=func)
        return cmd

    def options():
        return argparse.ArgumentParser(add_help=False)

    session = options()
    session.add_argument("session", type=session_dir,
                         help="the session's host dir, created by start")

    tooling = options()
    add = tooling.add_argument
    add("--tool", action="append", default=[], metavar="NAME[=PATH]",
        help="a CLI on PATH — in a session, traced by the shim; bare NAME: "
             "the image's own command, traced in place")
    add("--mcp", action="append", default=[], metavar="NAME=PATH",
        help="a stdio MCP server — in a session, traced by mcp-proxy")
    add("--variant", metavar="NAME", help="an image built with build --variant")
    add("--file", action="append", default=[], metavar="REL=PATH",
        help="a host file or dir, copied to REL in the AUT's work dir, owned "
             "by the AUT, modes and mtimes as on the host (ctimes: the "
             "copy's), and in the outputs like its own files (each turn's "
             "work/, fs-diff.txt); REL `.`: the work dir itself; in order, a "
             "later one overlaying an earlier")

    starting = options()
    add = starting.add_argument
    add("--runner", required=True, help="runners/NAME, or a path to an adapter")
    add("--model", required=True, help="an id the runner accepts (its README)")
    add("--env", action="append", default=[], metavar="NAME=VALUE",
        help="a plain setting: in the container's env from the start, "
             "recorded in session.json with its value, never redacted")
    add("--env-secret", action="append", default=[], metavar="NAME",
        help="a secret, e.g. a tool's API key: taken from your env at each "
             "`rig turn`, into the agent CLI's and its tools' for the turn; "
             "only its name recorded, its value redacted from outputs — as "
             "the runner's own credentials, which reach tools only when "
             "named here too (the rig's README)")
    add("--label", action="append", default=[], metavar="KEY=VALUE",
        help="recorded in session.json, e.g. a matrix cell's factors; never "
             "reaches the container")
    add("--system-prompt", type=Path, metavar="FILE",
        help="replaces the runner's own system prompt, for the whole session")
    add("--allow-host", action="append", default=[], type=allow_host,
        metavar="HOST[:PORT]",
        help="reachable over HTTPS beyond the runner's API hosts; HOST: a "
             "name; `.example.com`: the domain and its subdomains; `*`: "
             "any public address, still logged — a private or local host "
             "must be named; an IP address, IPv6 as [ADDR]; PORT: default "
             f"{egress.HTTPS}")
    add("--open-network", action="store_true",
        help="no egress filter: the engine's network, unlogged")

    turning = options()
    add = turning.add_argument
    add("--prompt-file", type=Path, required=True, metavar="FILE")
    add("--max-invocations", type=int, default=0, metavar="N",
        help="calls per tool and turn, past it refused (default 0: no "
             "cap); what counts as a call: the rig's README")
    add("--timeout", type=int, default=300, metavar="SECS",
        help="default %(default)s")
    add("--no-tools", action="store_true",
        help="no tools at all this turn, where the runner supports it")

    building = command(build, "build the base image, or a variant: a thin "
                              "layer on it")
    add = building.add_argument
    add("--refresh", action="store_true", help="base: newest agent CLIs")
    add("--variant", metavar="NAME")
    add("--man", action="store_true",
        help="man-db plus every package's man pages")
    add("--apt", action="append", default=[], metavar="PKG",
        help="an extra package")
    add("--hide", action="append", default=[], metavar="GLOB",
        help="commands moved off PATH, by basename glob (the rig's README)")
    add("--remove", action="append", default=[], metavar="GLOB",
        help="commands deleted, by basename glob: unlike --hide, not "
             "findable by an AUT that searches the filesystem")
    add("--shell", metavar="PATH",
        help="the AUT's tool shell, its $SHELL (default /bin/bash)")

    command(start, "create a session", [session, tooling, starting])
    command(turn, "one AUT turn, continuing the session; -- ARGS reach the "
                  "runner's CLI, this turn only", [session, turning])
    command(run, "start, turn, stop",
            [session, tooling, starting, turning])
    revoking = command(revoke, "remove a tool before the next turn",
                       [session])
    revoking.add_argument("tool")
    command(stop, "record fs-diff.txt; remove the container", [session])
    command(exec_, "a command in a throwaway container with the image and "
                   "tools a session would get, untraced (MCP servers via "
                   "mcp-call); no agent, no network; stdio, as bytes, and "
                   "exit status passed through — e.g. to replay an AUT's "
                   "answer, or make a fixture; -- CMD",
            [tooling])
    command(gc, "remove all session and exec containers, and session "
                "networks — e.g. left by crashed callers")
    shimming = command(shim, "build the shim for this host, by its cc "
                             "($CC): env mode, e.g. for a subagent "
                             "(shim.c's header)")
    shimming.add_argument("out", type=Path, metavar="OUT")
    shimming.add_argument("--strict", action="store_true",
                          help="warnings fail")
    return p


def main():
    argv = sys.argv[1:]
    cut = argv.index("--") if "--" in argv else None
    p = parser()
    args = p.parse_args(argv[:cut])
    args.extra = argv[cut + 1:] if cut is not None else []
    if cut is not None and args.func not in (turn, run, exec_):
        p.error("-- ARGS: turn, run and exec only")
    try:
        return args.func(args)
    except RigError as e:  # one may carry an AUT's names
        sys.exit("rig: " + printable(str(e), keep="\n"))


if __name__ == "__main__":
    sys.exit(main())
