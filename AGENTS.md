# AGENTS.md

## Rules

- Agents may not edit `SECURITY.md`; tell the user and suggest updates.
- Agents may not read from or list files under `.non-vcs/`, unless asked to explicitly by the user.

## Python

After editing Python: `dev/check`, then the self-tests — `DEVELOPMENT.md`, Checks.

## Skill docs

Before editing them: `DEVELOPMENT.md`, Skill docs.

## Git; commits

If making commits:

- subject line: **imperative**, every clause — `cap x; test y`, never `x cap; y tests` or `x pads`
- subject line max 55 chars; shorter is better
- **subject line only** — **commit bodies are FORBIDDEN**
- history rewrites:
  - never past the upstream (`origin/main`)
  - backup-tag `HEAD` first; drop the tag once the result is verified
  - tidy-only rewrites (reword, squash, reorder): new `HEAD` tree byte-equal to the tag's

_Any SUBAGENTS that may commit **must** be given the above instructions._
