# Runner: codex

OpenAI Codex CLI (`codex exec`). Auth, the first set: `OPENAI_API_KEY` (API billing), logged in on the first turn; else `CODEX_AUTH_JSON`: a ChatGPT login's `auth.json`, its contents.

## Auth

- a ChatGPT login, by reference: `CODEX_AUTH_JSON="$(<DIR/auth.json)" rig turn ...`
- one for the rig, apart from your own — codex's docs advise against one `auth.json` on several machines at once:

  ```sh
  mkdir -p DIR && CODEX_HOME=DIR codex login -c cli_auth_credentials_store='"file"'
  ```

- codex refreshes a login older than about 8 days, rotating its tokens: in a container, unseen by the copy outside and by other sessions' copies
  - the adapter refuses a login refreshed over 7 days ago, or whose access token expires within the turn — log in again, pass the new file
- models: the ChatGPT plan's catalog — seen: the cheap tier available
- the plan's usage limits apply

## Models

Codex's own listing: the models it is tuned for — a subset of the API's; per auth mode. An API key's:

```sh
docker run --rm -e OPENAI_API_KEY aut-rig sh -c \
  'printenv OPENAI_API_KEY | codex login --with-api-key >/dev/null 2>&1; codex debug models' \
  | jq -r '.models[] | select(.visibility == "list") | "\(.slug)\t\(.description)"'
```

- the API's full listing, newest first — what the key can call:

  ```sh
  curl -sS https://api.openai.com/v1/models -H "Authorization: Bearer $OPENAI_API_KEY" \
    | jq -r '.data | sort_by(-.created)[] | "\(.created | todate[:10])\t\(.id)"'
  ```

- an API id outside codex's listing still runs, on fallback metadata — an `error` event warns, the turn completes; prompt and tools differ: another AUT config — prefer a listed id
- an id the account can't use: `turn.failed`, exit 1
- cheap-fleet pick: the listed id described as fast/affordable
- `usage.json` `.model`: the requested id — the stream carries none

Reasoning effort: pass-through `-c model_reasoning_effort=LEVEL`; the stream does not echo it.

## Tools

- its own set: a shell, plus wait, user-input and sub-agent tools
- web search: off — a built-in tool `rig revoke` cannot reach; pass-through `-c web_search="live"` restores it
- `--no-tools`: unsupported — after `rig revoke`, the AUT keeps its shell
- MCP servers: `-c mcp_servers.<name>.*` overrides from the rig's map; their tools reach the model as `mcp__<server>__<tool>` — the transcript records `server` and `tool` apart

## System prompt

- `rig start --system-prompt`: replaces the base instructions (`model_instructions_file`)
- still added: skills and sub-agent instructions, environment context, tool schemas — most of the per-call floor
- leaner: pass-through `-c` keys and `--disable FEATURE`; their names churn across versions — `codex debug prompt-input` renders what the model sees

## Caveats

- the default system prompt pushes toward writing files and patches
  - a session meant only to run tools and report: suppress it explicitly in the prompt — `Do not write any files. Do not propose code patches. Run shell commands only and report findings.` (soft framing alone fails)
  - an item that writes files: not that suffix (seen: a needed `mkdir` refused) — e.g. `Create or change files only as the task requires.`
- parallel tool calls: trace order interleaves
- stderr carries informational notices; ignore for structured signal
- `usage.json`: `model_calls` and `cost_usd` not reported; `stop` is the last turn event's type
- no spend cap: codex has no turn or cost limit
- usage: reported as the thread's running totals, made per turn by the adapter
- a turn interrupted before codex saved its thread: the next turn's resume fails, exit 1 — the session can't continue

## Network

- hosts: the API's, and ChatGPT's — a ChatGPT login's turns and refreshes
- ChatGPT's model list, with an API key too: refused, codex retries for seconds
- seen refused, harmless: the GitHub API; OpenAI content CDNs
