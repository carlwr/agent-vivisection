"""rig.py and session.py: credential redaction, session.json's round trip,
transcripts read leniently, archives the AUT shaped for the copy-out, work
dir copies compared, printable output, the base image's runner layers, the
base builds kept, orphaned images, the revision, SKILL.md's version."""
import io
import json
import os
import re
import stat
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

import rig
from common import plain, plain_json, text
from rig import REDACTED, scrub
from runner import Install
from session import Egress, Session, SessionDir, Tool, jsonl

# few distinct bytes: secrets overlap, nest and repeat
small = st.lists(st.sampled_from(b"ab\0"), max_size=24).map(bytes)


@settings(max_examples=500)
@given(small, st.lists(small.filter(bool).map(lambda b: b[:5]), max_size=4))
def test_redaction(data: bytes, secrets: list[bytes]):
    """Each byte within any occurrence of a secret is redacted, and only
    those: each run of them, one REDACTED."""
    hit = [any(data[j:j + len(s)] == s for s in secrets
               for j in range(max(i - len(s) + 1, 0), i + 1))
           for i in range(len(data))]
    want, i = bytearray(), 0
    while i < len(data):
        if hit[i]:
            want += REDACTED
            while i < len(data) and hit[i]:
                i += 1
        else:
            want.append(data[i])
            i += 1
    assert scrub(data, secrets) == want


sessions = st.builds(
    Session, variant=st.none() | st.dictionaries(plain, plain_json),
    tools=st.dictionaries(plain, st.builds(Tool, sha256=..., package=...,
                                           active=...), max_size=3),
    egress=st.none() | st.builds(Egress, allow=..., seen=...),
    files=..., env=..., env_secrets=..., labels=..., turns=...,
    runner_version=..., rig_revision=..., shim_sha256=..., seed_sha256=...,
    seed_dropped=..., runner_env=..., credentials=..., stopped=...)


@settings(max_examples=200)
@given(sessions)
def test_session_round_trip(session: Session):
    """What session.json saves, it loads back."""
    with tempfile.TemporaryDirectory() as d:
        sdir = SessionDir(Path(d))
        session.save(sdir)
        assert Session.load(sdir) == session


# a copied-out dir's archive (`docker cp SRC/.`), as the AUT can shape it:
# each path once, a dir before what is in it — files of any mode; links in,
# out, through others; a hard link to an entry before it; a FIFO, a device
TREE = ["a", "b", "d", "d/a", "d/b"]
LINK_TARGETS = ["/abs", ".", "..", "../..", "../outside/secret", "a", "d",
                "d/a", "d/b/..", "d/a/../..", "d/../../outside", "nowhere",
                "../dst/a"]
entries = st.one_of(
    st.tuples(st.just("file"),
              st.sampled_from([0o600, 0o644, 0o755, 0o4755, 0o2755, 0o6777])),
    st.tuples(st.just("dir"), st.none()),
    st.tuples(st.just("symlink"), st.sampled_from(LINK_TARGETS)),
    st.tuples(st.just("hardlink"), st.sampled_from(TREE)),
    st.tuples(st.sampled_from(["fifo", "device"]), st.none()))


def archived(tree: dict[str, tuple[str, Any]]
             ) -> tuple[bytes, list[tuple[str, str, Any]]]:
    """The tree as such an archive, and its entries as (path, kind, arg),
    in the archive's order: TREE's, an entry in a dir only if its parent
    is one, a hard link only to an entry before it."""
    buf, done = io.BytesIO(), []
    types = {"dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE,
             "hardlink": tarfile.LNKTYPE, "fifo": tarfile.FIFOTYPE,
             "device": tarfile.CHRTYPE}
    with tarfile.open(fileobj=buf, mode="w") as tar:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        tar.addfile(root)
        for path in (p for p in TREE if p in tree):
            kind, arg = tree[path]
            parent = str(PurePosixPath(path).parent)
            in_dir = parent == "." or tree.get(parent, ("",))[0] == "dir"
            if not in_dir or kind == "hardlink" \
                    and arg not in [p for p, _, _ in done]:
                continue
            info = tarfile.TarInfo("./" + path)
            if kind == "file":
                info.mode, info.size = arg, 1
            else:
                info.type = types[kind]
            if kind == "symlink":
                info.linkname = arg
            elif kind == "hardlink":
                info.linkname = "./" + arg
            tar.addfile(info, io.BytesIO(b"x") if kind == "file" else None)
            done.append((path, kind, arg))
    return buf.getvalue(), done


@settings(max_examples=500, deadline=None)
@given(st.dictionaries(st.sampled_from(TREE), entries))
def test_copy_out_extract(tree: dict[str, tuple[str, Any]]):
    """A copied-out archive, extracted as the rig does: each entry in the
    dir or dropped, never both — a FIFO, a device, an absolute link always
    dropped; nothing outside the dir touched or made; in it only dirs,
    files without setuid or setgid bits, and links resolving inside it."""
    data, done = archived(tree)
    with tempfile.TemporaryDirectory() as d:
        root = Path(d).resolve()
        outside, dst = root / "outside", root / "dst"
        outside.mkdir()
        (outside / "secret").write_text("secret")
        dropped = rig.extract(io.BytesIO(data), dst)
        assert sorted(os.listdir(root)) == ["dst", "outside"]
        assert os.listdir(outside) == ["secret"]
        assert (outside / "secret").read_text() == "secret"
        for parent, dirs, files in os.walk(dst):
            for name in dirs + files:
                path = Path(parent, name)
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode):
                    real = os.path.realpath(path)
                    assert os.path.commonpath([real, dst]) == str(dst), path
                else:
                    assert stat.S_ISREG(mode) or stat.S_ISDIR(mode), path
                    assert not mode & (stat.S_ISUID | stat.S_ISGID), path
        for path, kind, arg in done:
            assert (path in dropped) != os.path.lexists(dst / path), path
            if kind in ("fifo", "device") \
                    or kind == "symlink" and arg.startswith("/"):
                assert path in dropped, path
        assert set(dropped) <= {path for path, _, _ in done}


# a work dir's copy, as the copy-out leaves one: dirs, files of the modes it
# keeps, links; an entry in a dir only
copied = st.one_of(
    st.tuples(st.just("file"), st.sampled_from([0o600, 0o644, 0o755]),
              st.sampled_from([b"", b"x", b"y"])),
    st.just(("dir",)),
    st.tuples(st.just("link"), st.sampled_from(["a", "d", "/abs"])))
copies = st.dictionaries(st.sampled_from(TREE), copied).map(
    lambda tree: {p: e for p, e in tree.items()
                  if (parent := str(PurePosixPath(p).parent)) == "."
                  or tree.get(parent) == ("dir",)})


def made(tree: dict[str, tuple[Any, ...]], root: Path, dir_mode: int,
         t: float) -> Path:
    root.mkdir()
    for path in (p for p in TREE if p in tree):
        kind, *arg = tree[path]
        if kind == "dir":
            (root / path).mkdir()
        elif kind == "link":
            (root / path).symlink_to(arg[0])
        else:
            (root / path).write_bytes(arg[1])
            (root / path).chmod(arg[0])
    for path in reversed([root / p for p in TREE if p in tree]):
        if tree[path.relative_to(root).as_posix()] == ("dir",):
            path.chmod(dir_mode)
        os.utime(path, (t, t), follow_symlinks=False)
    return root


@settings(max_examples=300, deadline=None)
@given(copies, copies)
def test_work_changes(a: dict[str, Any], b: dict[str, Any]):
    """Two copies compared: paths added, removed, changed — a kind, a
    file's bytes or mode, a link's target — never by dir modes or times;
    digests equal just when nothing changed."""
    with tempfile.TemporaryDirectory() as d:
        before = made(a, Path(d, "before"), 0o755, 0)
        after = made(b, Path(d, "after"), 0o700, 1)
        again = made(a, Path(d, "again"), 0o700, 2)
        assert rig.changes(before, after) == {
            "added": sorted(b.keys() - a.keys()),
            "changed": sorted(p for p in a.keys() & b.keys() if a[p] != b[p]),
            "removed": sorted(a.keys() - b.keys())}
        assert (rig.tree_digest(before) == rig.tree_digest(after)) == (a == b)
        assert rig.tree_digest(before) == rig.tree_digest(again)


def test_work_entries_special():
    """A FIFO in a copy: an error, never left out."""
    with tempfile.TemporaryDirectory() as d:
        os.mkfifo(Path(d, "fifo"))
        try:
            rig.entries(Path(d))
        except rig.RigError:
            return
        raise AssertionError("a FIFO passed")


# strings as a lax runner writes them: raw control characters, separators
# str.splitlines() would split at, U+FFFD standing in for bytes not UTF-8
odd = st.text(st.characters(exclude_categories=("Cs",))
              | st.sampled_from("\r\x00\x1b\x0b\x0c\x1c\x85 �"),
              max_size=8)
loose_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False)
    | odd,
    lambda kids: st.lists(kids, max_size=3)
    | st.dictionaries(odd, kids, max_size=3),
    max_leaves=8)


def loose(v: Any) -> str:
    """v as JSON, its strings' characters raw but for \\, " and \n."""
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') \
            .replace("\n", "\\n") + '"'
    if isinstance(v, list):
        return "[" + ", ".join(map(loose, v)) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{loose(k)}: {loose(x)}"
                               for k, x in v.items()) + "}"
    return json.dumps(v)


@settings(max_examples=300)
@given(st.lists(loose_json, max_size=5))
def test_transcript_lines(values: list[Any]):
    """A runner's JSONL, as session.jsonl reads it: each line's value, raw
    control characters and all; bytes not UTF-8, as U+FFFD."""
    data = "".join(loose(v) + "\n" for v in values).encode()
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "transcript.jsonl"
        f.write_bytes(data.replace("�".encode(), b"\xff"))
        assert list(jsonl(f)) == values


@settings(max_examples=500)
@given(text)
def test_printable(s: str):
    """printable(): printable text — s itself iff s is."""
    out = rig.printable(s)
    assert out.isprintable() and (out == s) == s.isprintable()


installs = st.builds(Install, upstream=st.text(), script=st.text(),
                     apt=st.lists(st.text(), max_size=2).map(tuple))


@settings(max_examples=300)
@given(st.dictionaries(st.text(max_size=8), installs, max_size=3))
def test_runner_layers(by_name: dict[str, Install]):
    """runner_layers(): per Install, by runner name, a Dockerfile line per
    instruction, printable ASCII — each RUN's JSON its argv exactly; apt as
    root, then back to the AUT's user."""
    lines = rig.runner_layers(by_name).splitlines()
    expected: list[Any] = []
    for name in sorted(by_name):
        i = by_name[name]
        if i.apt:
            expected += ["USER root",
                         ["sh", "-c", rig.APT_INSTALL, "apt", *i.apt],
                         "USER user"]
        expected.append(["/usr/bin/env", f"UPSTREAM={i.upstream}", "bash",
                         "-euo", "pipefail", "-c", i.script])
    got = [json.loads(x[4:]) if x.startswith("RUN ") else x for x in lines]
    assert got == expected
    assert all(x.isascii() and x.isprintable() for x in lines)


@settings(max_examples=300)
@given(st.dictionaries(st.sampled_from("abcdef"), st.integers(0, 9),
                       max_size=6),
       st.sampled_from("abcdef"),
       st.dictionaries(st.sampled_from(["v1", "v2", "v3", "v4"]),
                       st.none() | st.sampled_from("abcdefg")),
       st.integers(1, 4))
def test_kept_generations(built: dict[str, int], current: str,
                          variants: dict[str, str | None], keep: int):
    """rig build's pruning: the current base kept, then the newest others,
    `keep` in all; the rest dropped, and each variant not on a kept base."""
    bases = {k: f"2026-12-0{v}T00:00:00Z" for k, v in built.items()}
    old, stale = rig.unkept(bases, current, variants, keep)
    every = set(bases) | {current}
    kept = every - set(old)
    assert current in kept and len(old) == len(set(old)) <= len(every)
    assert len(kept) == min(keep, len(every))
    assert all(bases[k] >= bases[o] for k in kept - {current} for o in old)
    assert stale == sorted(t for t, b in variants.items() if b not in kept)


@settings(max_examples=300)
@given(st.lists(st.tuples(st.integers(0, 10), st.booleans(), st.booleans()),
                max_size=10))
def test_orphans(spec: list[tuple[int, bool, bool]]):
    """rig build's sweep: exactly the rig's images no tag needs — untagged,
    no tagged image's ancestor; each removed before its parent."""
    def parent_of(n: int, p: int) -> str:
        return "" if p == 0 or n == 0 else "ext" if p == 10 \
            else f"i{(p - 1) % n}"

    images = [{"Id": f"i{n}", "Parent": parent_of(n, p),
               "RepoTags": ["t:x"] if tagged else [],
               "Config": {"Labels": {rig.IMAGE_LABEL: "1"} if ours
                          else None}}
              for n, (p, tagged, ours) in enumerate(spec)]
    parent = {i["Id"]: i["Parent"] for i in images}

    def chain(x: str) -> list[str]:
        return [x, *chain(parent[x])] if x in parent else []

    needed = {a for i in images if i["RepoTags"] for a in chain(i["Id"])}
    want = {i["Id"] for i in images
            if i["Id"] not in needed and i["Config"]["Labels"]}
    got = rig.orphans(images)
    assert len(got) == len(want) and set(got) == want, (got, want)
    at = {x: k for k, x in enumerate(got)}
    assert all(at[x] < at[parent[x]] for x in got if parent[x] in at)


def test_revision():
    """revision(): git's only in the repo's own checkout, its v* tags named
    — a copy inside another repo (an installed skill in the user's
    project), or without git: SKILL.md's version."""
    def git(*args):
        subprocess.run(["git", "-C", repo, "-c", "user.name=t",
                        "-c", "user.email=t@t", *args], check=True)
    with tempfile.TemporaryDirectory() as d:
        repo, plain = Path(d) / "repo", Path(d) / "plain"
        copy = repo / ".agents" / "skills"
        copy.mkdir(parents=True)
        plain.mkdir()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "t")
        git("tag", "backup")
        assert not str(rig.revision(repo)).startswith("backup")
        git("tag", "v0.0.1")
        assert rig.revision(repo) == "v0.0.1"
        installed = f"v{rig.skill_version()} or later"
        assert rig.revision(copy) == rig.revision(plain) == installed


def test_skill_version():
    """SKILL.md's version: SemVer-shaped (VERSIONING.md); a tag push names
    it."""
    version = rig.skill_version()
    assert version and re.fullmatch(r"(0|[1-9]\d*)(\.(0|[1-9]\d*)){2}",
                                    version)
    if os.environ.get("GITHUB_REF_TYPE") == "tag":
        assert os.environ["GITHUB_REF_NAME"] == f"v{version}"
