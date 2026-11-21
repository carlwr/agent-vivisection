# Runner: claude

Claude Code CLI (`claude -p --bare`), API-key auth: `ANTHROPIC_API_KEY`.

## Models

`haiku` (alias, cheap-fleet entry) or a full id. `usage.json` `.model`: the resolved id.

## Tools

`Bash`, `Read`; `--no-tools`: none at all.

MCP servers: `--mcp-config` from the rig's map; their tools appear as `mcp__<server>__<tool>`.

## Pass-through (`-- ...`)

- `--max-budget-usd N` — cost cap
  - checked per model call: overshoot possible
  - the AUT is told its remaining budget: a framing input, keep it constant across compared runs
  - too tight truncates the final answer (observed at $0.03, haiku, five-invocation exploration)
- `--append-system-prompt <text>` — record the text used
- `--effort LEVEL` — reasoning effort

## System prompt

- `--bare` already sends a near-empty default; `rig start --system-prompt` (as `--system-prompt-file`) changes framing, hardly cost
- the per-call floor is the tool schemas; `--no-tools` drops them

## Transcript

`stream-json`. Its `system`/`init` event lists what the AUT got: tools, MCP servers, skills, plugins, model, auth source — the mechanical leakage check. Built-in plugins load even under `--bare`.

## Tokens

Cache reads grow with model calls: each re-reads the prefix — tool schemas, conversation so far. Report them separately when comparing runs of different length.

- cost: reported as the session's running total — on a resumed turn the adapter subtracts the previous turn's (kept in the state dir)
- token counts: per turn, as reported

## Rate limits

- concurrency is capped per key, by its tier — seen: HTTP 429 at a few concurrent turns
- such a turn exits 1, `final.txt` holding the API error, with no rig fault — check both before counting a turn
- batch at a low `-j` (seen fine: 2)
