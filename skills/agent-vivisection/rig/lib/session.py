"""The session dir: session.json, a dir per turn, and the records in them.

Shared by the rig, which writes the session dir; runner adapters, whose out
dir becomes a turn dir; and readers such as summarize."""
import json
import os
import signal
import tempfile
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, Generic, Literal, TypeVar

TURN_PREFIX = "turn-"
# in the container
ROOT = PurePosixPath("/opt/rig")  # the rig's files, off the AUT's PATH
TOOLS = ROOT / "tools"  # the real binaries of the tools copied in
P = TypeVar("P", bound=PurePath)  # a host Path, or a container path
# a runner's credential: a name, or alternatives — the first set is used
Credential = str | list[str]
ToolKind = Literal["tool", "mcp"]  # a CLI, on PATH; a stdio MCP server
Fault = Literal["killed", "interrupted", "failed", "no_usage",
                "no_model_calls", "no_final"]  # TurnDir.faults
# why the copy-out left an entry out of the turn dir (TurnStats.dropped):
# a link leading out of its dir or past resolving, or a hard link to what
# is not a file there; a FIFO or device; a path out of the dir; anything at
# one of the rig's own paths (TurnDir.rig_paths)
Dropped = Literal["link", "special", "outside", "rig_path"]
KILLED = 128 + signal.SIGKILL  # a turn's exit: its adapter SIGKILLed
TIMED_OUT = 124  # a turn's exit past its --timeout, as timeout(1)'s


def read_json(path: Path, default=None) -> Any:
    """The file's JSON; `default` if no file is there — a dir or FIFO an
    AUT made under its name neither."""
    return json.loads(path.read_text()) if path.is_file() else default


def write_json(path: Path, value) -> None:
    write_file(path, (json.dumps(value, indent=2) + "\n").encode())


def write_file(path: Path, data: bytes) -> None:
    """Put a file in place whole: what was at its path — a link too —
    replaced, not followed."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with open(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def jsonl(path: Path) -> Iterator[Any]:
    """A JSONL file's values, none if it is missing; as leniently as runners
    write it: lines end at \\n only, raw control characters (\\r too) in
    strings tolerated, bytes not UTF-8 replaced, other bad lines skipped."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return
    for line in data.decode("utf-8", "replace").split("\n"):
        try:
            yield json.loads(line, strict=False)
        except ValueError:
            pass


class TurnDir(Generic[P]):
    """A turn's files: written to the container's out dir, then copied out
    into the session dir."""

    def __init__(self, path: P):
        self.path = path
        self.prompt = path / "prompt.txt"
        self.final = path / "final.txt"  # the AUT's final message
        self.usage = path / "usage.json"  # runner.Usage
        self.stats = path / "turn.json"  # TurnStats
        self.transcript = path / "transcript.jsonl"  # runner-native events
        self.stderr = path / "stderr.txt"  # the agent CLI's, or adapter errors
        self.trace = path / "trace.jsonl"  # one record per CLI invocation
        # the shim's raw records (rawtrace), assembled into trace on the host
        self.raw_trace = path / "raw-trace"
        self.mcp_trace = path / "mcp-trace.jsonl"  # one per MCP message
        # one per request to the egress filter: {t, method, host, port,
        # allowed}; absent on an open network
        self.egress = path / "egress.jsonl"
        self.work = path / "work"  # the AUT's work dir, after the turn

    @classmethod
    def of(cls, parent: P, n: int) -> "TurnDir[P]":
        return cls(parent / f"{TURN_PREFIX}{n}")

    @property
    def n(self) -> int:
        """The turn's number, from the dir's name."""
        return int(self.path.name.removeprefix(TURN_PREFIX))

    def rig_paths(self) -> list[P]:
        """Its paths the rig fills on the host, past the copy-out — never
        the adapter's: what the AUT left at one is dropped."""
        return [self.prompt, self.stats, self.trace, self.egress, self.work]

    def transcripts(self) -> list[Path]:
        """Runner-native event streams, whatever their format: files, not
        links or dirs the AUT made under such a name."""
        return sorted(p for p in Path(self.path).glob("transcript.*")
                      if p.is_file() and not p.is_symlink())

    def faults(self) -> list[Fault]:
        """Signs the turn did not run as meant — check before counting it:
        killed (exit 137: SIGKILL, e.g. the engine's OOM killer);
        interrupted (a stop signal cut `rig turn` short); failed (another
        nonzero exit but --timeout's: e.g. an API error — stderr.txt or the
        transcript says which); no_model_calls (credentials, quota, an
        unreachable API); no_usage (the adapter wrote no usage.json);
        no_final (no final message)."""
        stats = read_json(Path(self.stats), {})
        usage = read_json(Path(self.usage))
        final = Path(self.final)
        found: list[Fault] = []
        code = stats.get("exit")
        if code == KILLED:
            found.append("killed")
        if stats.get("interrupted"):
            found.append("interrupted")
        elif code not in (None, 0, KILLED, TIMED_OUT):
            found.append("failed")
        if usage is None:
            found.append("no_usage")
        elif usage.get("model_calls") == 0:
            found.append("no_model_calls")
        if not (final.is_file() and final.read_bytes().strip()):
            found.append("no_final")
        return found


class SessionDir:
    def __init__(self, path: Path):
        self.path = path
        self.record = path / "session.json"  # Session
        self.seed = path / "seed"  # the work dir as seeded, copied out
        # paths the session changed in the container, outside the rig's files
        # and the work dir; characters not printable escaped (rig.py
        # printable)
        self.fs_diff = path / "fs-diff.txt"

    def exists(self) -> bool:
        return self.record.is_file()

    def turn(self, n: int) -> TurnDir[Path]:
        return TurnDir.of(self.path, n)

    def turns(self) -> list[TurnDir[Path]]:
        """Its turn dirs, in turn order."""
        dirs = [TurnDir(d) for d in self.path.glob(f"{TURN_PREFIX}*")]
        return sorted(dirs, key=lambda td: td.n)


IMAGE = "image:"  # a Tool source: the image's own command, at the path after


@dataclass(kw_only=True)
class Tool:
    kind: ToolKind
    # the host path it was copied from; or IMAGE + its path in the container:
    # the image's own command, traced in place
    source: str
    # at start: which build ran; None for a session predating the field
    sha256: str | None = None
    package: str | None = None  # an image tool's: "NAME VERSION"
    active: bool = True  # False once revoked

    @classmethod
    def of_image(cls, kind: ToolKind) -> "Tool":
        """The image's own command; its path, once found: found_at."""
        return cls(kind=kind, source=IMAGE)

    def found_at(self, path: str) -> None:
        self.source = IMAGE + path

    @property
    def in_image(self) -> bool:
        """The image's own command, not copied in."""
        return self.source.startswith(IMAGE)

    @property
    def image_path(self) -> str | None:
        """The image's own command's path; None for a copied-in tool, or
        before found_at."""
        return (self.source.removeprefix(IMAGE) or None) if self.in_image \
            else None

    def real_path(self, name: str) -> PurePosixPath:
        """The real binary's path in the container: an image tool's own,
        else its copy's."""
        path = self.image_path
        return PurePosixPath(path) if path else TOOLS / name


@dataclass(kw_only=True)
class Egress:
    """A session's egress filter: the rig's README, Network."""

    network: str  # the session's, internal
    proxy: str  # the sidecar container, running lib/egress.py
    allow: list[str] = field(default_factory=list)  # rules, as --allow-host's
    seen: int = 0  # lines of the sidecar's log taken by earlier turns


@dataclass(kw_only=True)
class Session:
    """session.json."""

    container: str
    runner: str
    model: str
    image: str
    image_id: str
    variant: dict | None  # the image variant's spec; None: the base
    tools: dict[str, Tool]
    # --file's: path in the work dir -> the host file or dir copied there
    files: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)  # --env's
    env_secrets: list[str] = field(default_factory=list)  # --env-secret's
    labels: dict[str, str] = field(default_factory=dict)  # --label's
    system_prompt: str | None  # --system-prompt's text
    turns: int = 0
    runner_version: str | None = None  # the agent CLI's, from --info
    # the skill repo's checkout: its `git describe`, a dirty tree's diff hash
    # appended; an installed copy: SKILL.md's version, "or later"; None:
    # neither
    rig_revision: str | None = None
    # the shim's sha256, its CLI tools' PATH entry; None: no CLI tool, or a
    # session that predates the field
    shim_sha256: str | None = None
    # SessionDir.seed's digest, what its copy-out left out; None: a session
    # that predates the field
    seed_sha256: str | None = None
    seed_dropped: dict[str, Dropped] = field(default_factory=dict)
    # its credentials, as declared (--info's)
    runner_env: list[Credential] = field(default_factory=list)
    # the names forwarded, alternatives resolved on the first turn
    credentials: list[str] | None = None
    egress: Egress | None = None  # None: an open network
    stopped: bool = False

    @classmethod
    def load(cls, sdir: SessionDir) -> "Session":
        d = read_json(sdir.record)
        tools = {name: Tool(**t) for name, t in d.pop("tools").items()}
        egress = d.pop("egress", None)
        return cls(**d, tools=tools,
                   egress=Egress(**egress) if egress is not None else None)

    def save(self, sdir: SessionDir) -> None:
        write_json(sdir.record, asdict(self))

    def active(self, kind: ToolKind | None = None) -> list[str]:
        """Names of the tools not revoked, of `kind` if given."""
        return [name for name, t in self.tools.items()
                if t.active and kind in (None, t.kind)]


@dataclass(kw_only=True)
class TurnStats:
    """turn.json."""

    turn: int
    exit: int
    timed_out: bool
    wall_s: float
    tools: list[str]  # active this turn
    invocations: int  # CLI invocations run, all tools
    by_tool: dict[str, int]  # CLI invocations run, per tool
    mcp_calls: int  # MCP tool calls run
    refused: int  # calls refused past the budget, CLI and MCP
    # CLI invocations among those run whose end the shim never recorded:
    # killed outright, or running past the turn (trace: `unfinished`)
    unfinished: int
    # transcript lines naming rig internals: the AUT looked behind its tools
    # (read the shim, rig files); a heuristic — `ls /opt` alone
    # goes unflagged
    probe_aware: int
    # paths a credential value was scrubbed from, its contents or name; as
    # scrubbed
    redacted: list[str]
    # what the copy-out left out of the turn dir, by path in it: why
    dropped: dict[str, Dropped]
    # requests the egress filter refused, {host:port: count}; None: an open
    # network
    egress_denied: dict[str, int] | None = None
    # the stop signal (runner.STOP_SIGNALS) that cut `rig turn` short:
    # the adapter was asked to stop, and wrote what it had; None: none did
    interrupted: int | None = None
    # the work dir's paths changed since the turn before (turn 1: the seed),
    # as copied out: {added, changed, removed}; changed: a file's bytes or
    # mode, a link's target, a kind; None: a session that predates the seed
    work: dict[str, list[str]] | None = None

    def save(self, td: TurnDir[Path]) -> None:
        write_json(td.stats, asdict(self))
