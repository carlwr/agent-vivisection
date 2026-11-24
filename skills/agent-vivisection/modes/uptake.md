# Mode: uptake

The AUT does a domain task a tool serves incidentally; a deployment-shaped note announces the tool, the task does not: does the AUT reach for it?

## Items

- realistic multi-step tasks, ≥1 step needing what the tool holds — a step AUTs often get wrong without it, else uptake cannot move completion
- the task names no tool and asks for no lookup

## The note

The channel that names the tool (`SKILL.md` §"Anti-leak rules"):

- the may-say content in one line, shaped like a project-instructions file's entry
- placed:
  - such a file in the work dir (`rig start --file`)
  - a block before the task
  - the system prompt (`rig start --system-prompt`, replacing the runner's own)
- a work-dir file: loaded unprompted or not, per runner and version — check in the sanity probe; unloaded, the AUT must find it
- same in every tool arm; an MCP arm may add a no-note level — its tool list is a deployment's channel too

## Signal

- outcomes: use_rate first (`SKILL.md` §"Vocabulary"), completion second
- control: a prompted level — the same task, the tool named in it — gives the uptake gap
- a turn without a tool call: an outcome, not a run to discard (`SKILL.md` §"Study shape" post-eval check) — bypasses still show in the transcript
- the environment's resources (an interpreter, docs) compete with the tool — part of the measure, held equal across compared arms
