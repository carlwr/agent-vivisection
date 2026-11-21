# rig

Runs agents-under-test (AUTs) in throwaway containers. A session is one container plus one agent conversation; tools under test — CLIs, stdio MCP servers — are copied in and every invocation is traced.

Knows sessions, turns, tools, runners. Knows nothing of what a session is for.

## Requirements

- a docker engine reachable via `docker` — any engine; on macOS e.g. colima (a Linux VM running Docker; the `docker` CLI talks to it)
- Python 3.11+ on the host — the image brings its own; macOS's bundled python3 may be older
- tools under test: Linux executables for the engine's architecture — `rig start` rejects others

## Usage

Commands and options: `rig --help`, `rig COMMAND --help`.

```sh
rig build                        # once; --refresh: newest agent CLIs

# one-shot
ANTHROPIC_API_KEY=$key rig run "$s" --runner claude --model haiku \
  --tool mycli=/path/to/linux/mycli --prompt-file p.txt --max-invocations 10

# multi-turn; a tool revoked between turns
rig start  "$s" --runner claude --model haiku --tool mycli=/path/to/linux/mycli
rig turn   "$s" --prompt-file p1.txt --max-invocations 10
rig revoke "$s" mycli
rig turn   "$s" --prompt-file p2.txt --no-tools
rig stop   "$s"

# an MCP server instead of (or beside) a CLI
rig start  "$s" --runner claude --model haiku --mcp myserver=/path/to/linux/myserver
```

- each turn continues the session's conversation
- a call past `--max-invocations` fails visibly to the AUT, traced with `refused: true`
- `--system-prompt`: what each runner still adds — its README
- `-- ARGS` after turn options reach the runner's CLI, for that turn only (per-runner docs)
- credentials are read per turn: prefix each call, or export within one shell block
- `rig gc` removes containers left by crashed callers

## Session dir

- layout and records — `session.json`, `turn-N/`, `turn.json`: `lib/session.py`
- trace records: `lib/trace.schema.json`, `lib/mcp-trace.schema.json`

`probe_aware`: transcript lines naming rig internals — the AUT looked behind its tools (read a wrapper, the shim, rig files). A heuristic: `ls /opt` alone goes unflagged.

## What the AUT sees

- the image, its prompt, its tools on PATH — nothing from the host: no bind mounts; files are copied in and out
- a fresh `HOME` per session: no config, memory or history crosses sessions
- the network — open: agent CLIs need their APIs
- the trace mechanics, if it looks: a tool's PATH entry is a wrapper naming the shim and the real binary; running that binary directly bypasses the trace (check transcripts)
- MCP servers through its agent CLI only — launched via `lib/mcp-proxy`, binaries off PATH
- its runner's credentials — the agent CLI runs as the AUT's user
  - the rig redacts their values from copied-out files; `turn.json` lists hits

## Runners

`runners/<name>/adapter`, run inside the container.

- the contract — arguments in, files out, exit codes — and its shared implementation: `lib/runner.py`
- per-runner auth, models and caveats: `runners/<name>/README.md`
- adding a runner: that dir, the CLI install in `image/Dockerfile`, fixtures for `test/adapters`

## usage.json

- fields: `Usage` in `lib/runner.py`; `null`: not reported by that runner
- uncached-input cost proxy: `input_tokens + cache_write_tokens`

Runner overhead, re-sent by every model call — the floor of a run's input:

- system prompt, tool schemas, injected context
- size: per runner and version
- measure: a one-shot knowledge question's input sum (`input_tokens + cache_read_tokens + cache_write_tokens`), default vs `--system-prompt` vs `--no-tools`

## Variants

What the AUT finds besides its tools — a thin layer on the base image, which carries only the agent CLIs and the rig's runtime:

```sh
rig build --variant man --man                               # man-db + man pages for every package
rig build --variant zsh --apt zsh --shell /usr/bin/zsh      # the AUT's tool shell ($SHELL)
rig build --variant nopy --hide 'python3*'                  # basename globs, moved off PATH
rig start "$s" --variant zsh ...
```

- `session.json` `.variant` records the spec
- hidden commands sit in a rig dir: an AUT that searches the filesystem still finds them
- the rig's python3 survives `--hide`
- `rig build --refresh` leaves variants stale; `rig start` refuses them, naming the rebuild command

## Image

- `image/Dockerfile`; agent CLI versions are build args, default latest
- `session.json` records the image id and CLI version — pin those when comparing runs

## Self-test

Run after changing the rig — seconds, no model or credentials:

- `test/run`: the rig end to end in real containers — a scripted runner; every trace record checked against its schema
- `test/adapters`: no docker — runner adapters against recorded turns (`test/fixtures/`) and a scripted API
