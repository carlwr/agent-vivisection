# Development

Python, stdlib only: no dependencies, runtime or dev.

## Python versions

- host — `rig/rig`, `scripts/`, `rig/test/`: Python ≥3.11 (`pyproject.toml` `requires-python`)
  - those importing `rig/lib/` check it at start: the guard before their `sys.path.insert` — a new one copies it
- container — `rig/lib/`, the adapters: Debian trixie's python3 (3.13), from `rig/image/Dockerfile`'s base
  - `rig/lib/`'s modules run on both
- dev: `.python-version` pins the floor, 3.11 — `uv run` provides it, downloading it if missing

## Tools

On PATH:

- uv
- ruff, pyright — any recent version; rules and settings in `pyproject.toml`
- docker — for `rig/test/run` only (`rig/README.md`, Requirements)

## Checks

```sh
dev/check                  # ruff + pyright, all Python files
uv run rig/test/adapters   # no docker
uv run rig/test/run        # docker: the rig's image
```

- `dev/check` finds extension-less scripts by their `python3` shebang; plain `ruff check` or `pyright` see only `*.py`
- the self-tests: `rig/README.md`, Self-test
