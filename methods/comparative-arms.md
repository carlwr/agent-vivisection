# Comparative arms

Compare tool loadouts — the target, alternatives (another tool, another interface, a variant), a knowledge-only baseline — on identical items, by completion, cost (tokens, dollars, wall time) and use_rate. Arms set the tool surface; the mode, what the AUT is asked.

## When to use

- the target exists alongside an established alternative (a dedicated docs CLI vs `man`; a project CLI vs upstream; a new tool vs the built-in)
- one capability behind several interfaces — a CLI vs an MCP server
- variants of one tool — builds, versions, a changed help text or schema: an A/B (`SKILL.md` §"Proposing tool changes")
- with a tool vs without; tools alone vs combined
- need to separate "tool helped" from "model already knew"
- want comparative numbers: completion rate, tokens, dollars, wall time

Items must be answerable through every arm: domain items (`SKILL.md` §"Design"), not question sets — those ask about one interface's surface.

## The arms

Same item, one loadout per arm (`rig start --tool` / `--mcp`):

- **arm-1 knowledge-only** — no tools; turns run `--no-tools` (Pure-prediction below)
- **arm-2 target** — only the target
- **arm-3 alternative** — only the alternative; several alternatives: an arm each

A loadout may combine tools — a CLI beside an MCP server — as one arm.

arm-1 is the baseline for Δ and bucket K (below); a study between tool arms only — a variant A/B — may drop it, losing both.

The alternative may be another interface to the same data — e.g. an MCP server against the target CLI: head-to-head on correctness and tokens. MCP tool schemas ride in every model call's context, which the token comparison captures.

An arm's absent tools are simply not installed. A command the image itself provides stays reachable — delete it with an image variant (`--remove`; `--hide` leaves it findable, `rig/README.md`), or install a **refuse stub** under its name via `--tool`: a script printing `ERROR: '<name>' is not available in this experimental arm.` to stderr, exiting 127. The shim traces the attempts; absolute paths to the image's copy still bypass it — post-hoc cheat detection.

Where the environment is itself a factor (a man page or an interpreter present or not), trace what the image provides in place — bare `--tool NAME` — so each arm's reach for it is counted rather than inferred from transcripts.

## Pure-prediction discipline (arm-1)

Arm-1 must have **no shell-execution tool**: an AUT with a generic `bash` tool executes the item to compute the answer rather than predicting from priors — "knowledge" collapses into "knowledge + execution", erasing the comparative signal.

- enforce: `rig turn --no-tools` where the runner supports it (runner docs); elsewhere forbid in the prompt
- detect: transcript tool calls containing substrings of the item's expression (`scripts/commands --grep`); flag such runs (e.g. `PASS_CHEAT`), not counted toward arm-1 success

For synthesis items (write a one-liner), testing by execution is part of the item, not cheating; pure prediction applies to prediction items ("what does this print?").

## The knowledge-ceiling problem

Strong-prior models solve most curated items from memory; an arm-1 pass rate of 90–100% leaves no correctness signal.

Calibrate in the pilot: 10–15 candidate items across difficulty, 1–2 reps each on arm-1, one workhorse model, low reasoning effort. Items where arm-1 always passes are ceiling-hit. If most are:

1. **harder items** — by shape, composition or a plausible wrong prior (`SKILL.md` §"Design"); obscure ones risk artificiality
2. **use weaker models** — smaller / older / non-coding-focused models have weaker priors
3. **pivot to cost** — even when knowledge passes, tool arms reveal per-arm tokens, dollars, wall time
4. **code-reading items** — "what exactly does this snippet print?", the interpreter removed from the image, lines graded against its real output; seen mid-range where synthesis items hit the ceiling

Option 3 is the practical default: run the full matrix, report bucket-K with a cost panel, use_rate as a separate signal.

## Cost comparison

Per-turn cost outcomes (`scripts/summarize`):

- tokens: `cache_miss` (`input_tokens + cache_write_tokens`) — cache hits are near-free across providers; total prompt tokens overstate real cost when the runner's per-call overhead is heavy and reused
- dollars: `priced_usd` (`--prices`) — one price basis across runners
- time: `wall_s`

Subtract the same-model knowledge baseline before comparing arms — shown for `cache_miss`, alike for the others:

- `Δ_target = arm-target cache_miss − arm-1 cache_miss`
- `Δ_alt    = arm-alt    cache_miss − arm-1 cache_miss`
- ratio = `Δ_alt / Δ_target` — the headline; several alternatives: one per alternative

Why subtract: every model call re-sends the runner's overhead — system prompt, tool schemas, injected context (`rig/README.md`) — and little of it varies per arm; unsubtracted, it dominates and the inter-arm difference looks small. A replaced system prompt and a leaner tool set shrink it: cheaper statistics runs, at a framing change all arms share.

Provider prompt caches outlive a session: a same-prompt run within the cache's TTL reads cheaper, so the baseline moves between replicates (seen: one arm's `cache_miss` 522 → 4). Interleave arms within a batch, or space replicates past the TTL.

Report:

- median Δ across runs per (model, arm) — the headline ratio
- per-item Δ when the ratio varies a lot — usually one or two items dominate

## Tool use_rate

Distinct from "did the tool help": did the AUT use it?

- **use_rate** (`SKILL.md` §"Vocabulary") — per arm
- **conditional cost** — `cache_miss` median across runs that did invoke

Stronger-prior models often skip an unfamiliar tool — `use_rate=45%` on the target arm vs `73%` on the alternative is a finding in itself (weaker discoverability / credibility). The headline ratio depends on use_rate; report both.

## Bucket taxonomy

Per (model, item), aggregating reps:

- **K** — knowledge passes → tool comparison has no signal
- **T** — target-only solves (knowledge fails, alternative fails)
- **A** — alternative-only solves
- **B** — both tool arms pass (knowledge fails) — the only bucket with an apples-to-apples cost signal
- **X** — all arms fail

More tool arms: these buckets per pair of them.

Under a knowledge ceiling most cells are K; bucket-B carries "tool helped equally on correctness; costs differ". Under high within-rep variance, per-rep buckets may differ from the aggregate — report both when it matters.

## Completion as the primary outcome

An eval of which loadout gets the item done ranks completion first, whatever a mode's own reading; one of which does it cheapest or fastest compares cost at equal completion (bucket B):

- grade by execution: the answer in a delimited block, run against per-item tests in a no-network container holding the domain's interpreter, never on the host (`SKILL.md` §"Orchestrator script hygiene"); compare outputs, not answer strings
- several tests per item: a hard-coded answer fails the second
- select items by the pooled knowledge-arm rate, before any tool arm runs them
  - its wrong answers: one recurring answer marks a misconception, scattered answers ignorance — report which; a tool may fix the two unequally
- an environment arm with no prompt hint (resource installed, never mentioned) separates "available" from "used": at a low use_rate it measures the knowledge arm
- a hit cap, a round cap, a missing final: failures of the arm, reported apart
- an arm without the interpreter: `--remove` it, not `--hide` — seen: a hidden copy run; attempts to fetch it (package mirrors, source hosts) are refused, counted in `egress_denied`
- paired comparisons on (AUT config, item, replicate): `scripts/tabulate --pair`

## Round-budget exhaustion as a failure mode

A reference with verbose output (man-page dumps, large JSON) can drain the AUT's round budget before it answers — a real failure mode of that arm, not a runner bug. Signs:

- `final.txt` empty or missing the expected answer marker
- `usage.json` `.stop` shows the round cap (runner-native value)
- the trace shows heavy tool use

A verbose reference is operationally harder to use within a budget than a precise one, even when both contain the answer.

## Matrix sequencing

Batches and calibration: `SKILL.md` §"Design". Arm-specific:

- pilot arm-1 first — its pass rate is the ceiling check
- keep items whose tool-arm rates, pooled, land mid-range — not those where the arms happened to differ
- ceiling-hit on every item: pivot to cost on the full matrix

## Grader hygiene

- parsing strict vs lenient (e.g. one layer of backticks or quotes stripped): AUTs wrap answers against instructions — fix the rule before grading, report both
- emit JSONL from `jq -n --arg k "$v" '{...}'` or a script — not shell-interpolated JSON strings, fragile across quoting layers; zsh `echo` interprets backslash escapes (`print -r --`)
- `usage.json` fields a runner doesn't report are `null`; default to 0 only where zero is true. Smoke each runner before scaling the matrix
- a run that fails before grading may leave an error record without runner / arm fields — aggregators filter (`select(.runner != null)`)
