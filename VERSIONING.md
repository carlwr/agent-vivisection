# Versioning

[EffVer]: a bump says how much effort adopting the version is intended to take. Its segments are called _major_, _minor_ and _patch_ here; versions parse as SemVer.

While below 1.0.0, versions are `0.x.y`: bump `x` where this file says major, `y` otherwise.

The version: `metadata.version` in [`SKILL.md`]; a release: its tag, `v` + the version.

The documented installation methods follow `main`: every commit reaches users — unless installed pinned to a release.

## Covered

The skill as its user meets it:

- prompt in, study run, report out
- installing and updating by the README's documented methods — breaking that: major
- modes and runners — dropping one: major
- the README's _Security and trust_ section — a non-trivial change: minor; removing a guarantee: major

## Not covered

Changed in any commit, without a bump:

- the rig's CLI, the runner adapter contract, the scripts
- traces, session dirs, and every other file the skill writes
- results — no version makes them reproducible, or comparable across studies

A file from an older version: read it with that version — a clone, checked out at the revision its report or `session.json` (`rig_revision`) names.

[EffVer]: https://jacobtomlinson.dev/effver/
[`SKILL.md`]: skills/agent-vivisection/SKILL.md
