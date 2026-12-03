# Runner: opencode

opencode CLI (`opencode run`). Credentials: the key of the model's provider, by its `provider/` prefix — the adapter's table, forwarded as other runners' keys are; a provider not in it: `rig start --env-secret NAME`, plus `--allow-host` (Network).

- the name the provider's SDK reads, which may not be the provider's own — `google/*`: `GOOGLE_GENERATIVE_AI_API_KEY`, not `GEMINI_API_KEY`; by reference: `GOOGLE_GENERATIVE_AI_API_KEY=$GEMINI_API_KEY rig turn ...`
- `opencode models` takes either: it lists, it does not call
- a key unset: `rig turn` refuses; one not forwarded — a provider not in the table, no `--env-secret`: exit 1, faults `no_model_calls`, `no_final`; the transcript names it (`ProviderAuthError`)

## Models

`provider/id`. List per provider — its key set, else "Provider not found":

```sh
docker run --rm -e DEEPSEEK_API_KEY aut-rig opencode models deepseek
```

- the catalog's ids (models.dev), not the key's — seen: one the provider's API refuses; a trivial turn settles it
- `--verbose`: each id's release date and list prices
- `--refresh`: else the snapshot opencode shipped with — newer ids missing (seen); runs fetch the catalog themselves
- ids may differ from the provider's canonical naming and shift across versions
- free `opencode/*` models need no key: mechanics smoke tests only — silent rate caps, catalog churn

## Tools

- its own set, incl. task/todo-style tools
- pass-through `--tools LIST` (the adapter's): comma-separated built-in names as in transcript `tool_use` events, e.g. `bash`; keeps only those, plus the MCP servers' tools; unknown names pass silently
- `--no-tools`: none
- MCP servers: a config file outside the work dir, via `OPENCODE_CONFIG`; their tools appear as `<server>_<tool>`

## Pass-through (`-- ...`)

Flags besides the adapter's `--tools` reach `opencode run`, e.g. `--variant LEVEL`: the provider's reasoning effort — one of the model's `variants` (`opencode models PROVIDER --verbose`), else the adapter refuses.

## System prompt

- `rig start --system-prompt`: the run agent's prompt, replacing the provider prompt; opencode still adds its environment section
- tool schemas outweigh the system prompt: `--tools` is the larger saving

## Network

- hosts: the model catalog, plus the provider's API — the adapter's table, by the model's `provider/` prefix; another provider: `rig start --allow-host`
- seen refused, harmless: the npm registry

## Caveats

- unknown flags parse silently: a renamed pass-through flag keeps "working" without effect — check `opencode run --help`
- a bad model id: one error event, exit 0, no agent turns — check `final.txt` / `usage.json`
- no spend cap; agent `steps` is soft, so unused: past it a prompt asks for an answer, tools stay on (seen: deepseek flash at `steps` 2 called it an injection, made 7 model calls)
- `final.txt`: the last text event; `usage.json` sums step events, its `model_calls` counts them
