# rig

Runs agents-under-test (AUTs) in throwaway containers. A session is one container plus one agent conversation, each turn continuing it; tools under test — CLIs, stdio MCP servers — are copied in and every invocation is traced.

Knows sessions, turns, tools, runners. Knows nothing of what a session is for.

## Requirements

- a docker engine reachable via `docker` — any engine; on macOS e.g. colima (a Linux VM running Docker; the `docker` CLI talks to it)
- Python on the host that `lib/floor.py` accepts — which, and why: there; the image brings its own; macOS's bundled python3 is older
- tools under test: Linux executables for the engine's architecture, or `#!` scripts — `rig start` rejects others
- engine memory for parallel sessions: an agent CLI can grow past 1 GB (opencode) — past the engine's memory its OOM killer SIGKILLs agents: turn exit 137, the engine's kernel log names the process

## Usage

Commands and options: `rig --help`, `rig COMMAND --help`.

```sh
rig build                        # once: the image, the shim's compiler; --refresh: newest agent CLIs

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

- `--max-invocations N`: per tool and turn, each tool its own N; a call past it fails visibly to the AUT, traced with `refused: true`, not counted
  - a CLI: every process started through its PATH entry — the shim counts each start, whoever starts it: one AUT command looping over files (`xargs -n1`, `find -exec … \;`, a shell loop) can spend all N
  - an MCP server: its `tools/call` requests, all its tools together — other methods pass uncounted
  - a call by the real binary's path: neither counted nor traced
- `--system-prompt`: what each runner still adds — its README
- credentials — the runner's own (its README), and `--env-secret`'s:
  - read from the caller's env at each `rig turn`, not at start
  - values redacted from copied-out files, their contents and names — `turn.json` `.redacted` lists them, by name as redacted; not from `fs-diff.txt`: `rig stop` holds no values
  - a value too short to redact without garbling them: `rig turn` refuses
  - a runner's alternatives (an API key or a subscription login): the first set at the first turn, for the whole session — `session.json` `.credentials`
- a `rig turn` interrupted — SIGTERM, SIGINT, SIGHUP, e.g. a caller's timeout: the adapter asked to stop, the turn recorded with what ran (`turn.json` `.interrupted`; fault `interrupted`)
  - the conversation after it: as the runner left it — a next turn may fail (runner READMEs)
  - killed outright (SIGKILL): the AUT may run on, nothing recorded — the session's next `rig turn` stops it and refuses; start a new session
- `rig exec`'s MCP client: `lib/mcp-call.py`

## Session dir

- layout and records — `session.json`, `turn-N/`, `turn.json`: `lib/session.py`
- trace records: `lib/trace.schema.json`, `lib/mcp-trace.schema.json`

Copy-out — at start, the work dir as seeded, into `seed/`; per turn, the adapter's out dir and the work dir, both the AUT's to write, into `turn-N/` — as data (`extract` in `rig.py`):

- dropped, each in `turn.json` `.dropped` (`seed/`'s: `session.json` `.seed_dropped`) with why: links leading out of their dir — absolute, `..` — or past resolving; FIFOs, devices; whatever sits at a path the rig writes itself (`TurnDir.rig_paths`)
- kept: links within the dir; files as written, the owner's exec bit too — an AUT-built executable lands executable
- cleared: setuid, setgid, group and other write bits
- a link at the out dir or work dir itself: followed, within the container
- each turn's work dir against the one before — turn 1's: `seed/`: `turn.json` `.work`

## What the AUT sees

- the image, its prompt, its tools on PATH, its work dir's seeds — nothing else from the host: no bind mounts; files are copied in and out, so session dirs work wherever the engine's shared folders end
- a fresh `HOME` per session: no config, memory or history crosses sessions
- a non-root user, in a container without capabilities — root's in it neither — where setuid gains nothing, its processes capped: `CONFINED` in `rig.py`; the egress sidecar and `rig exec`'s alike
- the network — HTTPS to its runner's API hosts only: Network, below
- the trace mechanics, if it looks: a tool's PATH entry is the shim, `/usr/local/bin/<name>`; its config, under `/opt/rig`, names the real binary; running that binary directly bypasses the trace (check transcripts); its looking flagged: `turn.json` `.probe_aware`
  - an image command traced in place keeps its own path: called by it, the shim is bypassed
  - shell functions or aliases its agent CLI defines come before PATH: one under a tool's name bypasses the shim — `type -a` shows it, `which` misses it (seen: claude — its README)
  - a builtin of a tool's name, or a PATH entry before the shim's: `rig start` refuses the tool
- a CLI run through the shim as without it, but for what `shim.c`'s header lists
- MCP servers through its agent CLI only — launched via `lib/mcp-proxy.py`, binaries off PATH
- its runner's credentials — the agent CLI runs as the AUT's user (redaction: Usage, above)
  - its tools — CLIs, MCP servers — start without them, but for those `--env-secret` names too: a speed bump, not a wall — the same user reads the agent's `/proc/PID/environ` and credential files (codex: `auth.json`)

## Network

- the AUT's container: on an internal network, no route out
- its proxy env: a sidecar running `lib/egress.py`, itself on the default network
- allowed: HTTPS to the runner's API hosts (its adapter's `--info`) and `rig start --allow-host`'s — on port 443, another where a rule names it
- refused: other hosts and ports (403), plain HTTP, names outside the session network (no DNS)
- `--allow-host '*'`: resolved by the sidecar, public addresses only, the address checked the one dialled — the LAN, the engine's host (`host.docker.internal`), cloud metadata: only by a rule naming them
- per turn: `egress.jsonl` — every request; `turn.json` `egress_denied` — refusals, by `host:port`
- a refusal: the AUT reaching out (a download, a docs fetch), or its agent CLI's background traffic — seen hosts: runner READMEs
- not closed: the allowed API hosts — an AUT holding its runner's credential can call the model API itself
- `--open-network`: e.g. for a target whose traffic ignores proxy env
- a network per session: the engine's address pools cap how many exist at once — `rig gc` frees leaked ones

## Runners

A runner is a dir, `runners/<name>/`:

- `adapter.py`, run inside the container — it defines `RUNNER`, a `Runner`: its agent CLI's `Install` among its fields
- `README.md`: its auth, models, pass-through `-- ARGS` and caveats

A new or changed runner: `rig build` installs its CLI (Image, below). The contract — `Runner`, arguments in, files out, exit codes — and its shared implementation: `lib/runner.py`. `rig start --runner PATH`: an adapter outside `runners/`, alike — but `rig build` installs only the CLIs of those in `runners/`.

## usage.json

- fields: `Usage` in `lib/runner.py`
- uncached-input cost proxy: `input_tokens + cache_write_tokens`

Runner overhead, re-sent by every model call — the floor of a run's input:

- system prompt, tool schemas, injected context
- size: per runner and version
- measure: a one-shot knowledge question's input sum (`input_tokens + cache_read_tokens + cache_write_tokens`), default vs `--system-prompt` vs `--no-tools`

## Variants

What the AUT finds besides its tools — a thin layer on the base image, which carries the agent CLIs, the rig's runtime and a few common CLIs (`image/Dockerfile`); options: `rig build --help`:

```sh
rig build --variant man --man
rig build --variant zsh --apt zsh --shell /usr/bin/zsh
rig build --variant nopy --hide 'python3*'
rig build --variant nojq --man --remove jq
rig start "$s" --variant zsh ...
```

- `session.json` `.variant` records the spec
- hidden commands sit in a rig dir: an AUT that searches the filesystem still finds them (seen: an AUT running a hidden interpreter from there)
- removed: deleted, dangling symlinks too, man pages kept; the build fails if a binary of that name remains elsewhere
- the rig's python3 survives `--hide`
- `rig build` keeps the newest base builds (`GENERATIONS`, `rig.py`) and the variants on them, removing older ones and the rig's untagged images; a variant runs on the base it was built on — a study's own variant keeps its agent CLIs across another's rebuild

## Image

- `image/Dockerfile`, then a layer per runner in `runners/`: its CLI, by its `Install` — the upstream's latest at `rig build`
- `rig start` refuses a runner whose `Install` the image lacks: new or changed since the build
- the shim: `shim.c`, built at `rig start` by the Dockerfile's builder stage — its own image, made by `rig build` — and cached by source, flags and builder in `~/.cache/agent-vivisection` (`$XDG_CACHE_HOME`)
- `session.json` `.image_id`, `.runner_version`, `.rig_revision`, `.shim_sha256`, `.seed_sha256`: pin those when comparing runs
