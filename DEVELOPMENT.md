# Development

Python, stdlib only at runtime; dev: `pyproject.toml`'s dev group.

Every Python file ends in `.py`, executables too: `.editorconfig`, ruff and pyright select by extension.

## Layout

`./skills/agent-vivisection/` holds the skill — all an orchestrator reads or runs.

Paths below: from the repo root; commands run there.

## Tools

On PATH:

- uv
- ruff, pyright — any recent version
- docker — for `test/run.py`, `test/props.py`

## Checks

```sh
dev/check                  # ruff + pyright, all Python files
uv run test/adapters.py    # the runner adapters; no docker
uv run test/run.py         # the rig end to end; docker: the rig's image
uv run test/props.py       # properties (Hypothesis); docker: the rig's image
```

- the self-tests: after changing the rig; what each covers and needs: its header
  - never a provider's API — no model, no credentials: deterministic, quick, free
- a new runner: its dir under `skills/agent-vivisection/rig/runners/`, its CLI's install in `skills/agent-vivisection/rig/image/Dockerfile`, fixtures for `test/adapters.py` (its header)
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
