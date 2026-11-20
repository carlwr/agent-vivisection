# Runner: deepseek

Deepseek chat-completions API, direct; agent loop in the adapter. API-key auth: `DEEPSEEK_API_KEY`.

Use when:

- token accuracy matters (e.g. token-efficiency between conditions)
- reasoning traces matter
- a cheap workhorse is wanted: well below Haiku per token; generous rate limits

## Models

```sh
curl -sS https://api.deepseek.com/models -H "Authorization: Bearer $DEEPSEEK_API_KEY" | jq -r '.data[].id'
```

- older ids survive as server-side aliases; `usage.json` `.model` records the resolved id — pin that
- flash tier: the cheap workhorse; pro: deeper reasoning, costlier
- default reasoning differs per id and has shifted across releases — pass `--reasoning-effort` explicitly (`none` disables)

## Tools

One `bash` tool; `--no-tools`: none — pure-prediction arms (`methods/comparative-arms.md` in the skill).

MCP servers: the adapter is the MCP client; each server tool becomes a function `<server>__<tool>`, schema from `tools/list`.

## Pass-through (`-- ...`)

The adapter's knobs; defaults in the adapter:

- `--reasoning-effort` — `none` / `low` / `medium` suffice for CLI probes; the top levels can stall for minutes
- `--max-rounds` — model-call cap; hitting it: `usage.json` `.stop == "round_cap"`
- `--timeout-per-call` — raise for pro at high effort

## Caveats

- no system prompt unless `rig start --system-prompt`: behaviour differs from agent CLIs with baked-in framing — compare within this runner, not absolute invocation counts across runner families
- no streaming: one synchronous request per model call
