# Runner: codex

OpenAI Codex CLI (`codex exec`), API-key auth: `OPENAI_API_KEY`, logged in on the first turn.

## Models

The catalog depends on the auth mode; an id outside it fails the turn with an error event. List what an API key offers:

```sh
docker run --rm -e OPENAI_API_KEY aut-rig sh -c \
  'printenv OPENAI_API_KEY | codex login --with-api-key >/dev/null 2>&1; codex debug models' \
  | jq -r '.models[] | select(.visibility == "list") | "\(.slug)\t\(.description)"'
```

Cheap-fleet pick: the id described as fast/affordable. `usage.json` `.model`: the requested id — the stream carries none.

## Tools

- its own set: a shell, plus wait, user-input and sub-agent tools
- web search: off — a built-in tool `rig revoke` cannot reach; pass-through `-c web_search="live"` restores it
- `--no-tools`: unsupported — an exam's question turn relies on `rig revoke`; the AUT keeps its shell
- MCP servers: `-c mcp_servers.<name>.*` overrides from the rig's map; their tools reach the model as `mcp__<server>__<tool>` — the transcript records `server` and `tool` apart

## System prompt

- `rig start --system-prompt`: replaces the base instructions (`model_instructions_file`)
- still added: skills and sub-agent instructions, environment context, tool schemas — most of the per-call floor
- leaner: pass-through `-c` keys and `--disable FEATURE`; their names churn across versions — `codex debug prompt-input` renders what the model sees

## Caveats

- the default system prompt pushes toward writing files and patches; pure-CLI probes need explicit suppression in the prompt — `Do not write any files. Do not propose code patches. Run shell commands only and report findings.` (soft framing alone fails)
- parallel tool calls: trace order interleaves
- stderr carries informational notices; ignore for structured signal
- `usage.json`: `model_calls` and `cost_usd` not reported; `stop` is the last turn event's type
- usage: reported as the thread's running totals — on a resumed turn the adapter subtracts the previous turn's (kept in the state dir)
