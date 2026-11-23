# Mode: exam

The AUT explores a tool without knowing why; the orchestrator revokes it; the AUT answers a question set from context only: a probe of the mental model exploration alone forms.

## Items

A question set (`SKILL.md` §"Design").

## Turns

One rig session:

1. the AUT explores the tool — no questions revealed
2. `rig revoke` the tool, then a turn with the questions; the AUT answers from context only

Rug-pull strength:

- revoke removes the binary, or the MCP server
- add `--no-tools` where the runner supports it (runner docs) — else the AUT keeps a shell
- subagent runner: soft (`subagent-runner.md`)

## Grading

- ask for each answer as an exact invocation — CLI: a command line; MCP: tool name plus JSON arguments
- run it against the real tool, offline (`rig exec`) — pass: it runs, and its output holds what the question asked for
- MCP tool names come back as the client showed them: strip its prefix (runner docs)
