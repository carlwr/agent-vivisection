# Runner: deepseek-api

Deepseek chat-completions API, direct; agent loop in the adapter. API-key auth: `DEEPSEEK_API_KEY`.

Use when:

- token accuracy matters (e.g. token-efficiency between conditions): the API's own cache hit/miss split
- reasoning traces matter: `reasoning_content` on every model call
- a cheap workhorse is wanted: well below Haiku per token; generous rate limits
- no baked-in framing is wanted (Caveats)

## Models

```sh
curl -sS https://api.deepseek.com/models -H "Authorization: Bearer $DEEPSEEK_API_KEY" \
  | jq -r '.data[] | [.id, .name, (.effort.supported_levels // [] | join(",")), .effort.default_level] | @tsv'
```

- ids are aliases, older ones kept server-side; `usage.json` `.model`: the API's echo — seen: the alias as sent; the version behind it: the listing's `name` — record that
- no free tier: prepaid — `GET https://api.deepseek.com/user/balance` `.is_available`
- prices by time of day: off-peak half the peak rate — the hours: the pricing page; models.dev lists off-peak (seen): `priced_usd` a basis, the bill up to twice it
- flash tier: the cheap workhorse; pro: deeper reasoning, costlier

## Tools

One `bash` tool; `--no-tools`: none.

MCP servers: the adapter is the MCP client; each server tool becomes a function `<server>__<tool>`, schema from `tools/list`.

## Pass-through (`-- ...`)

The adapter's knobs; defaults in the adapter:

- `--reasoning-effort` — sent as is; omitted: the listing's `default_level` (seen: `high`)
  - the levels: the listing's `supported_levels`; the API takes more names (an unknown one's refusal, in `stderr.txt`, lists them) — `none`: reasoning off (seen); another unlisted one's effect unseen: compare at listed levels
  - `none` / `low` suffice for tool-exploration turns; the top levels can stall for minutes
  - flash at `low` can still reason long on hard items (seen: ~35k tokens, 3 min); `none` bounds cost and wall time
- `--max-rounds` — model-call cap; hitting it: `usage.json` `.stop == "round_cap"` — else `answer`, `wrap_up` (below), `deadline` (the turn's timeout), `api_error` or `interrupted` (a stop signal: the conversation kept as before the turn)
  - flash at `none` often keeps calling tools until the cap, with no answer (seen: over half the turns of multi-step tasks); a system prompt urging it to stop did not help
- `--wrap-up` — at the cap, one more call with tools off, asking for the answer: `.stop == "wrap_up"`; that call counts in `model_calls`
- `--timeout-per-call` — raise for pro at high effort

## Caveats

- no system prompt unless `rig start --system-prompt`: behaviour differs from agent CLIs with baked-in framing — compare within this runner, not absolute invocation counts across runner families
- no streaming: one synchronous request per model call
