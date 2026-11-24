# Development

Python, stdlib only: no dependencies, runtime or dev.

## Layout

`./skills/agent-vivisection/` holds the skill — all an orchestrator reads or runs.

Paths below: from the repo root; commands run there.

## Why Python, stdlib only

- files are copied into containers and run as is: nothing to install or pin, on the host or in the image
- the rig is OS plumbing — `flock`, `select` on stdin, tar, subcommand CLIs — all in Python's stdlib; Node lacks most, needing deps or workarounds
- Node's non-blocking stdio: a hazard for a shim that must pass I/O through untouched
- types don't decide it: checking needs a toolchain either way; dataclass records carry most of the benefit

## Python versions

- host — `skills/agent-vivisection/rig/rig`, `skills/agent-vivisection/scripts/`, `test/`: Python ≥3.11 (`pyproject.toml` `requires-python`)
  - those importing `skills/agent-vivisection/rig/lib/` check it at start: the guard before their `sys.path.insert` — a new one copies it
- container — `skills/agent-vivisection/rig/lib/`, the adapters: Debian trixie's python3 (3.13), from `skills/agent-vivisection/rig/image/Dockerfile`'s base
  - `skills/agent-vivisection/rig/lib/`'s modules run on both
- dev: `.python-version` pins the floor, 3.11 — `uv run` provides it, downloading it if missing

## Tools

On PATH:

- uv
- ruff, pyright — any recent version; rules and settings in `pyproject.toml`
- docker — for `test/run` only (`skills/agent-vivisection/rig/README.md`, Requirements)

## Checks

```sh
dev/check                  # ruff + pyright, all Python files
uv run test/adapters       # the runner adapters; no docker
uv run test/run            # the rig end to end; docker: the rig's image
```

- not plain `ruff check` or `pyright`: they miss the extension-less scripts (`dev/check`'s header)
- the self-tests: after changing the rig — no model or credentials; what each covers and needs: its header
- a new runner: its dir under `skills/agent-vivisection/rig/runners/`, its CLI's install in `skills/agent-vivisection/rig/image/Dockerfile`, fixtures for `test/adapters` (its header)
- live — after rig changes (self-tests first), or to exercise the skill; spends API credit: agents ask first
  - cheapest models; short items that still need the tool — not answerable from memory
  - `--max-invocations` 3–5, plus the runner's spend cap where it has one (its README), else a short `--timeout`; cents in all
  - `skills/agent-vivisection/subagent-runner.md`: a first shake-down only — the rig runners exercise the skill
  - the target's faults are study signal, not skill bugs: leave the target as is

## Skill docs

What an orchestrator reads — in `skills/agent-vivisection/`: `SKILL.md`, `modes/`, `methods/`, `subagent-runner.md`, the READMEs:

- a skills dir may reach them through a symlink: edit the physical files only
- the reader is a competent orchestrator: say what to achieve, not each step — absolute rules only where warranted
- soften, don't sharpen — runners update every few days: none of their version pins, exact field paths, sizes or counts, verbatim errors; nothing leaning on a runner's or platform's accidental behaviour
  - keep: recipes, gotchas, structural contrasts, load-bearing facts
  - the rig's own records are its contract: name those exactly
- a rule's why beside it: a later edit keeps what it understands
- recipe or script:
  - an orchestrator adapts a recipe as it goes; a script it runs as given — scripts need more robustness, and tests
  - a script earns its upkeep once orchestrators would each reinvent the same analysis
  - no fixed answer: weigh each case
- standalone, the code alike: no project the skill has served, no default target, no past study's target or its domain
  - audit: `rg -i` the repo for their identifiers — package names, git remotes; derive them each time, never list them here
