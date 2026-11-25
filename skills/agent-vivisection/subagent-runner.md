# Runner: claude-subagent

Orchestrator's Agent tool. Cheap, fast, in-process; useful for skill iteration but **leaky** (Isolation, below). Runs on the host, not in the rig: the target is the host build, and the AUT's commands run on the host too — trusted targets only.

## When to use

- skill development; smoke tests
- baseline runs interpreted with leakage awareness
- **not for evaluation** — leaky (Isolation); use rig runners for any eval the user cares about
- CLI arms only: the Agent tool takes no MCP config — the subagent has the parent's servers

## Setup

Shim on the host, by hand:

- scratch dir: symlink `rig/lib/shim.py` under the target's name
- its interpreter: the first `python3` on the subagent's PATH — it needs the rig's Python (the rig's README); macOS's bundled one is older: check `python3 -V` in a Bash call
- per invocation: a fresh trace dir; optionally a budget — env vars: the shim's header
- after the run: `scripts/assemble.py <trace dir> > trace.jsonl` — the shim records raw; this makes the records

## Invocation

Agent tool, `subagent_type: general-purpose` (or per orchestrator judgement). Pass the turn's prompt via Agent `prompt`. A background subagent's final message arrives as a completion notification — wait for it; don't poll its transcript.

Each Bash tool call is a fresh subshell of the harness: env set in one call reaches neither later calls nor a subagent, and the Agent tool takes no env. Route it via the prompt:

```
The CLI you must use is at `<absolute path to shim symlink>`. Either:

- invoke it via that absolute path, OR
- prepend its directory to PATH in each Bash call.

Each Bash call that invokes the tool must also export the shim's env vars
(every call: subagent Bash calls run in fresh subshells; env never carries):

  export VIVI_REAL_BIN=<absolute path to real binary>
  export VIVI_TRACE_DIR=<absolute path to trace dir>

(Required for the shim to function. Don't reason about them.)
```

The path leaks; CLI behaviour does not — the anti-leak rules still hold.

Env not routed: the AUT resolves `<cli-name>` against the harness PATH (often a different same-named binary), the trace stays empty, the report still looks plausible. An empty trace after the run catches it; diagnose with `command -v <cli-name>` as the AUT would run it.

## Turns, revoke

- first turn: the Agent call; wait for completion
- each later turn: `SendMessage` (to: its agent id or name) — context intact; the answer arrives as a new completion notification
- revoke, between turns: remove the shim symlink

Revoke is **soft** — the subagent keeps Bash, and the real-binary path is in its context:

- prompt the next turn to answer without tools
- check its tool-use count (completion notification) or transcript: a post-revoke call of the real binary bypasses the shim and never reaches the trace
- harder variant: point `VIVI_REAL_BIN` at a scratch copy of the binary; delete the copy at revoke (self-contained binaries only)

## Isolation

None worth claiming: the subagent always inherits the orchestrator's context — memory, tools, MCP, working tree; project files, maintainer docs, skill files, `AGENTS.md` included. Treat as **leak baseline**; the leakage probe registering project files is expected here, not a failure.

## Model, system prompt

- model: Agent tool's `model` param; cheap-fleet entry: `haiku`
- system prompt: not controllable — the parent harness's stock prompt plus agent-type overrides

## Output, tokens

- the Agent's single final message: primary signal; the trace: secondary, usually richer
- the completion notification may carry a token total, tool-use count and duration — no input/output/cache split; cumulative across `SendMessage` resumes, so difference per phase. Absent: report "tokens: n/a (subagent)"

## Caveats

- subagent may decline prompts it interprets as adversarial; phrasing matters
- subagent may volunteer information that biases later evaluation; orchestrator filters
- do not instruct the subagent to "read this skill" — defeats the probe
