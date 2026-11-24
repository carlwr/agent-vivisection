# Runner: claude

Claude Code CLI (`claude -p`). Auth, the first set: `ANTHROPIC_API_KEY` (API billing), else `CLAUDE_CODE_OAUTH_TOKEN` (a Claude subscription).

## Auth

- API key: `--bare`
- subscription token:
  - made by `claude setup-token` where a browser is; valid a year
  - it prints the token: run it in your own terminal, not through an agent
  - bare mode never reads it: these turns run without `--bare`, the full default prompt (seen: ~4× the per-call input), auto-memory off
  - a different AUT config — never mixed with key turns in one comparison
  - the subscription's usage limits apply
  - `cost_usd`: still reported, at API prices — not what the subscription charges

## Models

`haiku` (alias, cheap-fleet entry) or a full id. `usage.json` `.model`: the resolved id.

## Tools

`Bash`, `Read`; `--no-tools`: none at all.

MCP servers: `--mcp-config` from the rig's map; their tools appear as `mcp__<server>__<tool>`.

## Shell functions

`Bash` runs commands in a shell that defines functions under common command names, ahead of PATH — seen: `find`, `grep` always, `rg` when none is on PATH, each routed to a search tool built into the claude binary (bfs, ugrep, ripgrep):

- a `--tool` of such a name — a copied-in CLI, an image command traced in place, a refuse stub — is shadowed: its calls skip the wrapper, untraced, unbudgeted
- an arm meant to lack such a command still has it
- check: `type -a <CLI_NAME>` in the probe (`SKILL.md`, Sanity-check probes) — `which` misses functions
- a study of such a command: another runner

## Pass-through (`-- ...`)

- `--max-budget-usd N` — cost cap
  - checked per model call: overshoot possible
  - the AUT is told its remaining budget: a framing input, keep it constant across compared runs
  - too tight truncates the final answer (observed at $0.03, haiku, five-invocation exploration)
- `--append-system-prompt <text>` — record the text used
- `--effort LEVEL` — reasoning effort

## System prompt

- `--bare` (key turns) already sends a near-empty default; `rig start --system-prompt` (as `--system-prompt-file`) changes framing, hardly cost
- the per-call floor is the tool schemas; `--no-tools` drops them

## Transcript

`stream-json`. Its `system`/`init` event lists what the AUT got: tools, MCP servers, skills, plugins, model, auth source — the mechanical leakage check. Built-in plugins load even under `--bare`.

## Tokens

Cache reads grow with model calls: each re-reads the prefix — tool schemas, conversation so far. Report them separately when comparing runs of different length.

- cost: reported as the session's running total — on a resumed turn the adapter subtracts the previous turn's (kept in the state dir)
- token counts: per turn, as reported
- `model_calls`: the result event's `num_turns` — the CLI's own count of its agent-loop turns

## Rate limits

- concurrency is capped per key, by its tier — seen: HTTP 429 at a few concurrent turns
- such a turn exits 1, `final.txt` holding the API error, with no rig fault — check both before counting a turn
- batch at a low `-j` (seen fine: 2)

## Network

- hosts: the API's
- seen refused, harmless: a telemetry host
