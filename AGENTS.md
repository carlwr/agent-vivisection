# AGENTS.md

## Rules

- Agents may not edit `SECURITY.md`; tell the user and suggest updates.
- Agents may not read from or list files under `.non-vcs/`, unless asked to explicitly by the user.

### repo-root README.md: all prose is human-only

summary: ./README.md is and shall remain the voice of the human maintainer.

Agents MAY NOT:
- edit the prose/phrasing of prose
- inform the user of grammatical errors or non-idiomatic use of English
- suggest exact prose/phrasing to add

Agents MAY:
- inform the user about factual errors or omissions
- correct obvious mis-spellings
- suggest information to add (express as non-prose; e.g. convey the information as a bullet list or with incomplete sentences)
- correct or change identifier-like mentions, technical names, and quoted code/commands
- add, correct or change markdown- and html formatting, links, internal references, images, badges etc.

## DRY: one home per fact

A fact lives in one place: copies drift.

- home: the narrowest place all its readers reach, e.g.:
  - a flag: its help
  - code's why: a comment beside it
  - a mechanism: its component's docs
  - a study consequence: the skill docs
- elsewhere: drop it; point only where needed, vaguely ("the runner's README") — references go stale too
- pointers follow dependencies: skill to rig, never back
- the top-level README: the user's — no home for what the orchestrator needs; rarely pointed to
- code alike: one definition; derive text where code can
- a new or changed fact: search for copies first; collapse them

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
