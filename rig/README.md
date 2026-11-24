# rig

Runs agents-under-test (AUTs) in throwaway containers. A session is one container plus one agent conversation; tools under test — CLIs, stdio MCP servers — are copied in and every invocation is traced.

Knows sessions, turns, tools, runners. Knows nothing of what a session is for.

## Requirements

- a docker engine reachable via `docker` — any engine; on macOS e.g. colima (a Linux VM running Docker; the `docker` CLI talks to it)
- Python 3.11+ on the host — the image brings its own; macOS's bundled python3 may be older
- tools under test: Linux executables for the engine's architecture — `rig start` rejects others
- engine memory for parallel sessions: an agent CLI can grow past 1 GB (opencode) — past the engine's memory its OOM killer SIGKILLs agents: turn exit 137, the engine's kernel log names the process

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

# a command the image provides, traced in place; a plain setting; labels
rig start  "$s" --runner claude --model haiku --variant man --tool man --env LANG=C.UTF-8 \
  --label arm=cli --label rep=2

# work-dir files: a fixture dir as the work dir, a file overlaid on it
rig start  "$s" --runner claude --model haiku --file .=fixture/ --file AGENTS.md=note.md

# no agent: a command where the AUT would run, offline — e.g. replaying an answer
rig exec --tool mycli=/path/to/linux/mycli -- mycli list --all
rig exec --mcp myserver=/path/to/linux/myserver -- mcp-call myserver lookup '{"id": "x"}'
```

- each turn continues the session's conversation
- `--max-invocations N`: per tool and turn, each tool its own N; a call past it fails visibly to the AUT, traced with `refused: true`, not counted
  - a CLI: every process started through its PATH entry — the shim counts each start, whoever starts it: one AUT command looping over files (`xargs -n1`, `find -exec … \;`, a shell loop) can spend all N
  - an MCP server: its `tools/call` requests, all its tools together — other methods pass uncounted
  - a call by the real binary's path: neither counted nor traced
- `--system-prompt`: what each runner still adds — its README
- `-- ARGS` after turn options reach the runner's CLI, for that turn only (per-runner docs)
- `--env NAME`: a credential — read per turn (prefix each call, or export within one shell block), its value redacted from copied-out files
- the runner's own credentials: its README
  - alternatives (an API key or a subscription login): the first set at the first turn, for the whole session — `session.json` `.credentials`
- `--env NAME=VALUE`: a plain setting — in the container's env, recorded in `session.json`, never redacted
- `--label KEY=VALUE`: the caller's, e.g. a matrix cell's factors — in `session.json`, never in the container
- `--file REL=PATH`: seeds the AUT's work dir, AUT-owned — in each turn's `work/` copy and in `fs-diff.txt`, like the AUT's own files
- `rig exec`: a throwaway container — no network, no trace, stdin and exit status passed through
  - `mcp-call`: its MCP client (`lib/mcp-call`)
- `rig gc` removes containers and networks left by crashed callers

## Session dir

- layout and records — `session.json`, `turn-N/`, `turn.json`: `lib/session.py`
- trace records: `lib/trace.schema.json`, `lib/mcp-trace.schema.json`
- `session.json` `.tools`: each tool's source; a copied-in one's sha256 — which build ran

`probe_aware`: transcript lines naming rig internals — the AUT looked behind its tools (read a wrapper, the shim, rig files). A heuristic: `ls /opt` alone goes unflagged.

## What the AUT sees

- the image, its prompt, its tools on PATH, its work dir's seeds — nothing else from the host: no bind mounts; files are copied in and out
- a fresh `HOME` per session: no config, memory or history crosses sessions
- the network — HTTPS to its runner's API hosts only: Network, below
- the trace mechanics, if it looks: a tool's PATH entry is a wrapper naming the shim and the real binary; running that binary directly bypasses the trace (check transcripts)
  - an image command traced in place keeps its own path: called by it, the wrapper is bypassed
  - shell functions or aliases its agent CLI defines come before PATH: one under a tool's name bypasses the wrapper (seen: claude — its README)
- MCP servers through its agent CLI only — launched via `lib/mcp-proxy`, binaries off PATH
- its runner's credentials — the agent CLI runs as the AUT's user
  - the rig redacts their values from copied-out files; `turn.json` lists hits

## Network

- the AUT's container: on an internal network, no route out
- its proxy env: a sidecar running `lib/egress`, itself on the default network
- allowed: HTTPS to the runner's API hosts (its adapter's `--info`) and `rig start --allow-host`'s; `*`: any, still logged
- refused: other hosts (403), plain HTTP, names outside the session network (no DNS)
- per turn: `egress.jsonl` — every request; `turn.json` `egress_denied` — refusals, by `host:port`
- a refusal: the AUT reaching out (a download, a docs fetch), or its agent CLI's background traffic — seen hosts: runner READMEs
- not closed: the allowed API hosts — an AUT holding its runner's credential can call the model API itself
- `--open-network`: the engine's network, unlogged — e.g. a target whose traffic ignores proxy env
- a network per session: the engine's address pools cap how many exist at once — `rig gc` frees leaked ones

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
rig build --variant nojq --man --apt jq --remove jq         # basename globs, deleted; man pages stay
rig start "$s" --variant zsh ...
```

- `session.json` `.variant` records the spec
- hidden commands sit in a rig dir: an AUT that searches the filesystem still finds them (seen: an AUT running a hidden interpreter from there)
- removed: deleted, dangling symlinks too; the build fails if a binary of that name remains elsewhere
- the rig's python3 survives `--hide`
- `rig build --refresh` leaves variants stale; `rig start` refuses them, naming the rebuild command

## Image

- `image/Dockerfile`; agent CLI versions are build args, default latest
- `session.json` records the image id, CLI version and `rig_revision` (the checkout's `git describe`) — pin those when comparing runs

## Self-test

Run after changing the rig — seconds, no model or credentials:

- `test/run`: the rig end to end in real containers — a scripted runner; every trace record checked against its schema
- `test/adapters`: no docker — runner adapters against recorded turns (`test/fixtures/`) and a scripted API
