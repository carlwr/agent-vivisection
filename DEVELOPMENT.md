# Development

Python, stdlib only at runtime; dev: `pyproject.toml`'s dev group. The trace shim: C (`skills/agent-vivisection/rig/shim.c`).

Every Python file ends in `.py`, executables too: `.editorconfig`, ruff and pyright select by extension.

## Layout

`./skills/agent-vivisection/` holds the skill — all an orchestrator reads or runs.

Paths below: from the repo root; commands run there.

## Tools

On PATH:

- uv — the rest of the Python tooling (ruff, pyright, Hypothesis) is the dev group's, locked in `uv.lock`; bump one: `uv lock --upgrade-package NAME`
- cc — for `dev/check`, the property tests (skipped without)
- docker — for `test/run.py`, the property tests' `docker`-marked ones

## Clone setup

Optional, once per clone (keep `.svg`s out of displayed `git` diffs):

```sh
git config diff.svg.binary true
```

## Run checks and tests

```sh
dev/check                      # ruff + pyright, all Python files; the shim's C
uv run test/adapters.py        # the runner adapters; no docker
uv run test/run.py             # the rig end to end; docker: the rig's image
uv run pytest                  # properties (Hypothesis), test/props/; docker: the rig's images
uv run pytest -m 'not docker'  # those without docker
```

CI (`.github/workflows/ci.yml`) runs these on every push; macOS without docker.

## Releasing

```sh
f=skills/agent-vivisection/SKILL.md
v=0.2.0                        # the new version, per VERSIONING.md
vim $f                         # set metadata.version frontmatter to $v
git commit -m v$v $f
git tag v$v
git push origin main v$v
```

After the push, monitor that the CI that was triggered passes — on the tag, it also checks the tag against `metadata.version`.

## Python code: guidelines, style

- checks and tests may never include anything that interacts with a provider's API
  - since: checks and tests should be reproducible, free, runnable offline
- types: use when they make an actual useful difference
- consider any edit/change a refactor opportunity
- aim for:
  - separation-of-concerns
  - clear responsibilities and responsibility boundaries
  - Don't Repeat Yourself (DRY) / Single Source of Truth (SSoT)
- avoid code comments (incl. docstrings), prefer instead to refactor so the code explains itself
- refactoring out logic to pure, easily testable functions is (sometimes) a win
- data: never dropped or coerced silently — count what's left out; an unexpected kind is an error

## C code

- libc only; C11 plus POSIX; Linux and macOS
- format: clang-format (`.clang-format`)
- otherwise as Python code, above

## Skill `.md` files (`./skills/agent-vivisection/**/*.md`)

...i.e. the docs an _orchestrator_ reads when using the skill.

guidelines:
- the reader is a competent orchestrator: say what to achieve, not each step — absolute rules only where warranted
- soften, don't sharpen — runners update every few days: none of their version pins, exact field paths, sizes or counts, verbatim errors; nothing leaning on a runner's or platform's accidental behaviour
  - keep: documented command recipes, gotchas, structural contrasts, load-bearing facts
  - the rig's own records are its contract: name those exactly
- a rule's why beside it: a later edit keeps what it understands
- command recipe or script:
  - an orchestrator adapts a recipe as it goes; a script it runs as given — scripts need more robustness, and tests
  - a script earns its upkeep once orchestrators would each reinvent the same analysis
  - no fixed answer: weigh each case
