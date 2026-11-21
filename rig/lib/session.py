"""The session dir: session.json, a dir per turn, and the records in them.

Shared by the rig, which writes the session dir; runner adapters, whose out
dir becomes a turn dir; and readers such as summarize."""
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePath

TURN_PREFIX = "turn-"


def read_json(path: Path, default=None):
    """The file's JSON; `default` if the file is missing."""
    return json.loads(path.read_text()) if path.exists() else default


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")


class TurnDir:
    """A turn's files: written to the container's out dir, then copied out
    into the session dir."""

    def __init__(self, path: PurePath):
        self.path = path
        self.prompt = path / "prompt.txt"
        self.final = path / "final.txt"  # the AUT's final message
        self.usage = path / "usage.json"  # normalized across runners
        self.stats = path / "turn.json"  # TurnStats
        self.transcript = path / "transcript.jsonl"  # runner-native events
        self.stderr = path / "stderr.txt"  # the agent CLI's
        self.trace = path / "trace.jsonl"  # one record per CLI invocation
        self.mcp_trace = path / "mcp-trace.jsonl"  # one per MCP message
        self.work = path / "work"  # the AUT's work dir, after the turn

    @classmethod
    def of(cls, parent: PurePath, n: int) -> "TurnDir":
        return cls(parent / f"{TURN_PREFIX}{n}")

    def transcripts(self) -> list[Path]:
        """Runner-native event streams, whatever their format."""
        return sorted(Path(self.path).glob("transcript.*"))


class SessionDir:
    def __init__(self, path: Path):
        self.path = path
        self.record = path / "session.json"  # Session
        # paths the session changed in the container, the rig's own excluded
        self.fs_diff = path / "fs-diff.txt"

    def exists(self) -> bool:
        return self.record.is_file()

    def turn(self, n: int) -> TurnDir:
        return TurnDir.of(self.path, n)

    def turns(self) -> list[TurnDir]:
        """Its turn dirs, in turn order."""
        def number(d):
            return int(d.name.removeprefix(TURN_PREFIX))

        dirs = sorted(self.path.glob(f"{TURN_PREFIX}*"), key=number)
        return [TurnDir(d) for d in dirs]


@dataclass(kw_only=True)
class Tool:
    kind: str  # "tool": a CLI, on PATH; "mcp": a stdio MCP server
    source: str  # the host path it was copied from
    active: bool = True  # False once revoked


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
    env: list[str]  # credential names forwarded beyond the runner's own
    system_prompt: str | None  # replaces the runner's own
    turns: int = 0
    runner_version: str | None = None
    runner_env: list[str] = field(default_factory=list)  # its credentials
    stopped: bool = False

    @classmethod
    def load(cls, sdir: SessionDir) -> "Session":
        d = read_json(sdir.record)
        tools = {name: Tool(**t) for name, t in d.pop("tools").items()}
        return cls(**d, tools=tools)

    def save(self, sdir: SessionDir) -> None:
        write_json(sdir.record, asdict(self))

    def active(self, kind: str | None = None) -> list[str]:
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
    invocations: int  # CLI invocations run
    mcp_calls: int  # MCP tool calls run
    refused: int  # calls refused past the budget, CLI and MCP
    probe_aware: int  # transcript lines naming rig internals
    redacted: list[str]  # files a credential value was scrubbed from

    def save(self, td: TurnDir) -> None:
        write_json(td.stats, asdict(self))
