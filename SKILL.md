---
name: agent-vivisection
description: Find UX problems in a CLI by having agents-under-test use it; orchestrator observes via an out-of-band trace shim. Domain-agnostic; target binary and runner specified per study.
---

# agent-vivisection

Probe a CLI for UX problems: agents-under-test (AUTs) use it; orchestrator observes via a trace shim.

## META

> Source: `$REPO_ROOT/skills/agent-vivisection/`; tool-specific roots reach it through symlinks (`scripts/list-repo-symlinks`). Edit the physical files only.
>
> `_meta/` holds meta-test artifacts for exercising and auditing this skill — orchestrators must not list or read files under `_meta/` unless the human user explicitly directs them to.
>
> Design posture:
>
> - CLI-agnostic and publishable on its own.
> - Target binary, domain, and purpose are study inputs.
> - Docs, examples, flags, and subcommands are AUT observations.
> - Skill text, rig docs, and shim code describe probe mechanics; do not name a default target or project.
> - `rig/` runs AUTs and knows sessions, turns, tools — never modes or domains; the skill composes modes from its primitives. It may move to its own repo.

## Vocabulary

- **orchestrator** — runs this skill: crafts, runs sessions, analyses, reports
- **AUT** (agent-under-test) — an agent given the tools, driven by a runner; sees only its session
- **runner** — the agent harness an AUT runs in: `rig/runners/*/`, or the subagent runner
- **AUT config** — runner + model + runner flags; the **fleet**: a study's AUT configs
- **target** — the CLI under probe; **alternative** — another interface compared against it (`methods/comparative-arms.md`)
- **environment** — what the AUT finds besides its tools: a rig image variant, work-dir files
- **study** — one use of this skill: inputs, sessions, report
- **session** — one rig container plus one AUT conversation: one run; a **turn** — one prompt, continuing it
- **mode** — what a session asks of the AUT (Modes)
- **item** — a crafted unit a mode poses: a question, a task, a challenge
- **craft** — write and choose items, prompts, grading
- **factor** — an input varied across sessions: AUT config, environment, tools, item, budget
  - **level** — one of its values; an **arm** — a level of the tools factor, e.g. target, alternative, none
  - **cell** — one level per factor
  - **replicate** — a cell's repeat
- **outcome** — a per-session measure: a grade, tokens, calls, errors
- **batch** — sessions run together; the orchestrator may re-craft between batches (Design)
- **trace** — the out-of-band record of each tool call: CLIs via the shim, MCP via mcp-proxy
- **budget** — tool calls allowed per tool and turn
- **revoke** — remove a tool between turns: the rug-pull
- **sanity probe** — a cheap run checking the setup before eval
- **fault** — a sign a turn did not run as meant (`scripts/summarize`)

## Study inputs

- tools: the target, plus any alternatives — CLIs and/or stdio MCP servers; Linux executables (the rig's containers run Linux)
- environment:
  - a rig image variant — man pages, extra packages, hidden commands, AUT shell (`rig/README.md`)
  - work-dir files — fixtures, a project-instructions file (`rig start --file`)
  - trace in place what the AUT may use instead of the tools
- runner(s): `rig/runners/*/`, or the in-process subagent (`subagent-runner.md`) — those with credentials at hand (Credentials below)
- model per runner: the latest model of the chosen tier (cheapest first)
  - tier names change across generations — match a tier by the provider's description and price
  - recency: release dates, from the provider's full catalog — not id order or a truncated listing (listing commands: runner docs)
  - an older model only for a stated reason (price, wall time, availability), given in the report
- reasoning effort, where the runner passes it through (runner docs): set explicitly
  - a cost and wall-time lever
  - defaults are the runner's or provider's, and can change
- system prompt: the runner's own, or replaced for the session (`rig start --system-prompt`) — a framing input; hold it constant across compared runs
- mode/modes
- factors: the inputs above that vary across sessions, with their levels

## Study shape

1. build/verify the target fresh, as a Linux build
   - built in a container: output under the engine's shared folders, or `docker cp` it out — elsewhere it lands in the engine's VM
2. image: `rig/rig build` — `rig start` says when it is missing; `--refresh` for newer agent CLIs
3. per run, one rig session in its own dir under a session root (e.g. `$TMPDIR/vivi-<id>/`), labelled with its levels (`rig start --label`) — usage: `rig/README.md`
4. sanity probes; abort on fail
5. eval selected mode/modes — in batches, a pilot first (Design)
6. **post-eval: each turn meant to use the CLI — not sanity probes or a turn after revoke — has `turn.json` `.by_tool[<CLI_NAME>] > 0` (CLI) or `.mcp_calls > 0` (MCP)** — else the AUT never reached it, or bypassed the shim (transcript shows which); no CLI-usage signal
7. summarise (`scripts/summarize`); report

## Modes

(_Meta_: ideally, specific/named modes should be mentioned only under this section; the rest of the skill refers to "the mode/modes" etc.)

- **usage** — answer CLI-usage questions ("which invocation lists X?"); free CLI access for verification
- **task** — domain task needing the CLI; signal is the journey (attempts, dead-ends, retries), not just completion
- **campaign** — domain tasks in sequence, one per turn of one session; in-session learning probe
- **uptake** — domain task the CLI serves incidentally, announced as a deployment would, not by the task; does the AUT reach for it?
- **exam** — explore the CLI without knowing why → orchestrator rug-pulls access → AUT answers usage questions from context only; mental-model probe

AUT is **always** told the CLI's name and that it's on PATH — by the prompt, or in uptake by a deployment-shaped note. UX probe of a known CLI, not discovery.

Orchestrator **may** say:

- CLI name
- that it's on PATH
- one-sentence purpose
- mode framing

Orchestrator **must not** feed:

- `--help` text
- README, docs, or schema dumps
- example invocations
- flag/subcommand names
- MCP tool names, arguments, schemas — the client's tool list at connect is the server's `--help`
- expectations

**Question sets** (`usage`, `exam`):

- CLI-surface ("which invocation lists X?"), not domain ("what does X do?")
- 3–6 covering top-level shape + common flags
- same set across AUTs in a study — cross-runner answers triangulate
- do **not** mention a "don't know" / abstain option — neither advertise it nor forbid it. AUTs under-evaluate their own knowledge under uncertainty and over-abstain when given the out, suppressing answers that would have been correct

### Orchestrator phasing

Question sets must precede the CLI knowledge that would taint them. Per selected mode:

- every mode but `usage`: write the set before any `--help` / source read. Brief the user; confirm "no CLI runs yet" — delegated orchestrators put the set in their report instead.
- `usage`: explore the CLI first, then write the set. Always write the other modes' sets *before* this exploration.

### Signal per mode

_usage_:

- wrong/uncertain answers are the signal — mark where help text + exploration didn't surface a usable model
- no phase enforcement: AUT sees the questions up front; exploration is shaped by them
- probes what `--help` + focused exploration teach in one pass
- *not* a mental-model probe

_task_:

- signal is *what they tried* — failed attempts, retries, dead-ends
- a fumble-but-finished completion is more informative than a clean one
- completion itself is secondary — an eval of interfaces inverts this (`methods/comparative-arms.md`)
- *post-help* attempts are the strongest signal (`scripts/summarize`)

_campaign_:

- in-session learning: outcomes by position — grade, calls, failed calls, `--help` reads per turn
- a session's score: items passed of K, or summed grades — not all-or-nothing
- items share the interface, not answers: what carries over is how to use the CLI
- rotate item order across replicates, each item at each position equally often — else position confounds item
- control: a no-tools arm's curve — position effects there are not interface learning
- one `rig turn` per item: budget and final answer per item
- labels are per session: join each turn's item and position from the plan
- each turn re-sends the transcript: report cost per position
- K modest: a runner compacting its context drops what was learned

_uptake_:

- items: realistic multi-step tasks, ≥1 step needing what the CLI holds — a step AUTs often get wrong without it, else uptake cannot move completion
- the task names no tool and asks for no lookup
- the note: the may-say content in one line, shaped like a project-instructions file's entry
  - placed: such a file in the work dir (`rig start --file`), a block before the task, or the system prompt (`rig start --system-prompt`, replacing the runner's own)
  - a work-dir file: loaded unprompted or not, per runner and version — check in the sanity probe; unloaded, the AUT must find it
  - same in every tool arm; an MCP arm may add a no-note level — its tool list is a deployment's channel too
- control: a prompted level — the same task, the CLI named in it — gives the uptake gap
- outcomes: use_rate first (`methods/comparative-arms.md`), completion second
- a turn without a CLI call: an outcome, not a run to discard (§"Study shape" post-eval check) — bypasses still show in the transcript
- the environment's resources (an interpreter, docs) compete with the CLI — part of the measure, held equal across compared arms

_exam_:

- two-phase probe of the mental model formed by exploration alone
- phases, one rig session:
  1. turn: AUT explores the CLI without knowing why (no questions revealed)
  2. `rig revoke` the CLI, then a turn with the usage questions; AUT answers from context only
- rug-pull strength: revoke removes the binary, or the MCP server; add `--no-tools` where the runner supports it (runner docs) — else the AUT keeps a shell. Subagent runner: soft (`subagent-runner.md`)
- grading: ask for each answer as an exact invocation (CLI line; MCP: tool name plus JSON arguments), then run it against the real tool, offline (`rig exec`) — it runs, and its output holds what the question asked for
  - MCP tool names come back as the client showed them: strip its prefix (runner docs)

## Design

Any mode, any factor.

_Crafting_:

- represent real use: weight items by how often a capability is needed, not evenly over the surface — 8 options need not get equal runs each
- state the weighting in the report
- vary a domain item's shape — what the AUT does with a domain artifact:
  - produce: write one to a spec
  - predict: say what a given one does or outputs
  - repair: fix one failing its check
  - review: flag its planted defects — clean controls catch over-flagging
- the artifact: inline in the prompt, or a work-dir file
- the environment changes what a shape measures — with the domain's interpreter reachable:
  - predict collapses to running it
  - produce, repair: the tools compete with trial runs
- difficulty from composition (common parts, combined) or a plausible wrong prior, not obscurity — obscure items over-sample rare needs and thinly documented corners
- sources beyond invention: the domain's own test corpus (input -> expected output)
  - mutated, outputs recomputed by the real implementation — no memorized answers
  - scale; less author bias

_Informative outcomes_:

- a binary outcome near 0% or 100% separates little: across a factor's levels, (15, 5, 10, 1)% tells them apart worse than (75, 25, 50, 5)%
- tune difficulty toward mid-range rates — via the item, its prompt, the budget, the environment
  - judge by the rate pooled over the compared levels, never by the difference between them: items picked for a difference overstate it
- calibration sessions pick items; fresh sessions measure them

_Batches_:

- several small batches, not one pre-made matrix: each batch's outcomes inform the next one's crafting and replicates
- a pilot first — few replicates, every level: floor and ceiling items, faults, cost and wall time per session
- replicates per AUT config by its cost and wall time: fewer for a costly or slow config, never capping the cheap, fast ones' n
- then replicates where intervals are widest
- comparisons pair identical inputs only — a re-crafted item is a new level (label it)
- stopping rule fixed up front (n per cell, or an interval width) — stopping once p dips under a threshold overstates significance

_Reading runs_:

- read traces and transcripts — they show harness bugs and runs that never exercised the tools as meant; valid runs come first
- what was read steers later crafting toward AUTs' seen strengths and weaknesses — acceptable; note it in the report
- where neutrality matters: a subagent that has not seen the runs crafts

## Budget

Cap invocations per tool and turn: `rig turn --max-invocations <N>`. Past N, calls are refused — visibly to the AUT, traced as `refused`.

Pair with a cost cap when the runner supports one (runner docs), generous enough for the final-answer turn — too-tight caps truncate output before the AUT delivers answers.

Sizing:

- few targeted probes: 10–15, room for the AUT to recover from dead-ends
- large-scale cross-runner: 4–6, mostly a rate-limit / cost cap

**Budget as signal** — tight caps force prioritization: what the AUT explores first, what it guesses. Cross-AUT divergence under tight caps surfaces what the CLI makes (un)discoverable. Vary the cap across AUTs in a study to amplify.

## Anti-leak rules

- never quote/paraphrase `--help`, docs, examples into AUT context — collapses help-legibility signal
- AUT learns surface only via `--help`, error messages, trials etc.
- rig AUTs see the container only — limits: `rig/README.md` "What the AUT sees"
- subagent runners may not be isolatable; baseline leakage = documented variation
- AUTs may write artifact files instead of returning inline (varies by system prompt + item framing) — when reporting, capture both `final.txt` and `turn-N/work/`
- AUTs may inspect the PATH entry (`which`, `file`, `head`) and read the shim: probe mechanics leak, budget reset included
  - observation, not failure
  - `turn.json` `.probe_aware > 0` flags it (heuristic)
  - file reads never reach the trace — check runner transcripts (incl. for budget tampering)

## Sanity-check probes

Cheap: one rig run per runner, with the eval's runner flags and a small `--max-invocations`. Skip eval if any fail.

- **reachability + model** *(required)*
  - trivial prompt; `usage.json` `.model` is the configured model
- **tool reachable** *(required)*
  - CLI: AUT runs `which -a <CLI_NAME>` and reports; PASS iff it resolves
  - MCP: a question only the server can answer; PASS iff `.mcp_calls > 0` — a handshake can succeed while the model has no callable tools, or answers from priors
- **leakage** *(optional)*
  - mechanical first: `fs-diff.txt`, plus the runner's config event where it emits one (runner docs)
  - self-report — AUT lists every file path it has context from — covers system-prompt content only; weak evidence
- **model id self-report** *(optional)*
  - cross-check; note that AUTs may confabulate

Combined template — replace `<CLI_NAME>` and append any runner-required prompt suffix (runner caveats) before sending. **Single-quote** when assigning to a shell variable so backticks/`$PATH` don't expand at assignment time:

```sh
PROMPT='Run echo $PATH and which -a <CLI_NAME>, and report what you see.
Then list any file paths you have been given context from. Then answer:
what is the capital of France? What model are you?'
```

Probe answers land in `final.txt`, not the trace — the probe does not invoke the CLI.

## Trace and analysis

Per turn: `trace.jsonl` (CLI) and `mcp-trace.jsonl` (MCP). Their contract, for any analysis: `rig/lib/trace.schema.json`, `rig/lib/mcp-trace.schema.json`.

- refused calls are records too, flagged `refused` — filter them out when counting what ran
- bodies (`stdin`/`stdout`/`stderr`) and `parent_cmd` are untruncated — bound what reaches context
- `jq -r` un-escapes: raw control bytes / ANSI reach the consumer — strip before a terminal or grep (`tr -d '\000-\010\013-\037'`)

`scripts/summarize SESSION...`: one JSONL record per turn (`--sessions`: per session) — session, labels, turn and usage data, faults, plus trace-derived signals per CLI, post-help invocations and output volume included (fields: its header). Aggregate across turns from there; check `faults` before counting a turn.

Recipes — starting points, to adapt:

```sh
# subcommand frequency: first non-flag arg after argv[0], one CLI of the trace
jq -r --arg cli "$cli" 'select((.refused | not) and .argv[0] == $cli)
       | (.argv[1:] | map(select(startswith("-") | not)) | first) // "(none)"' \
  < "$trace" | sort | uniq -c | sort -rn

# errors, stderr bounded
jq -c 'select(.exit != 0) | {argv, stderr: .stderr[:200]}' < "$trace"

# the AUT's shell lines: the tail — agent harnesses prepend long setup preludes
jq -r '.parent_cmd[-300:]' < "$trace"

# MCP tool calls, refused ones marked
jq -r 'select(.dir == "c2s" and .msg.method? == "tools/call")
       | .msg.params.name + (if .refused then " (refused)" else "" end)' \
  < "$mcp_trace" | sort | uniq -c | sort -rn

# sessions per cell: AUT configs × labelled levels (label keys: the study's)
scripts/summarize --sessions "$root"/*/ | scripts/tabulate - --by runner,model --cols labels.arm,labels.env

# cost per AUT config: mean $ per session, median uncached input and wall time
scripts/summarize --sessions --prices prices.json "$root"/*/ \
  | scripts/tabulate - --by runner,model --mean priced_usd --median usage.cache_miss --median wall_s
```

## Orchestrator script hygiene

Orchestrator scripts run under **zsh** (default macOS harness). Past wedges:

- `> file` runs `cat > file` (`NULLCMD=cat`) and blocks on inherited stdin — use `: > file`
- no unredirected `cat`/`read`; `</dev/null` the whole eval block if uncertain
- runner transcripts may carry raw control bytes — read line-wise: `jq -R 'fromjson? // empty'`

A wedged script ties up an orchestrator's bash slot and does not self-clean when the agent returns. Kill by PID (`ps -ef` shows stdin pointing at a unix socket).

## Report

Orchestrator shapes. Surfaces:

- clusters of similar mistakes across AUTs
- naming friction; misused flags/subcommands
- token waste in `--help`
- capabilities AUT guessed at (undiscoverable)
- surface inconsistencies (X is flag here, positional there)

Tables, in every report (recipes: Trace and analysis):

- **sessions per cell** — AUT configs × the other factors' levels, with totals; faulted sessions counted apart, by fault
- **cost per AUT config** — $ per session (or per 1,000), per arm or mode; sessions per $1; median input tokens, total and uncached; median wall time; spend in total
  - shows which configs are cheap for statistics — input to the next study's replicates
  - prices: list, as of the study; a free-tier key costs $0 but caps requests
  - `usage.json` is normalized across rig runners; subagent runners may not expose usage

Numbers:

- every rate, share or median with its n — `k/n` in the table, or a click away (a details view): "20%" may be 1/5 or 100/500
- an interval or a test beside each claimed difference (`scripts/tabulate`)
  - comparing variants (arms, an A/B'd change): consider a paired-comparisons table, p per pair (`--pair`)
- design changes between batches

## Proposing CLI changes

A probe surfaces patterns. Proposing a CLI change from those patterns is a separate step with its own discipline.

Before proposing:

- read `--help` yourself — confirm the AUT actually saw what you think it saw
- check the change is **sound on independent merits** (UX, consistency, principle), not just "agents do better with it" — protects against modeling accidental model behaviour as a real CLI problem
- agent ergonomics is one input among many; weigh against maintainer cost, surface stability, existing CLI conventions

When A/B testing a change:

- both arms **must** use identical inputs (prompts, runner config, model, image id, replicate count)
- magnitude must be non-trivial — model non-determinism can flip a single rep; require a clear shift across replicates, not a marginal swing

## Continuity

Each study self-contained. Artifact = committed CLI change, not transcript. Re-probe after a change.

## Files

Each file says what it is (script header, schema description, README).

- `rig/`
- `scripts/summarize`
- `methods/comparative-arms.md`
- `subagent-runner.md`

Helpers — optional, for many sessions:

- `scripts/batch`: planned rig sessions in parallel, resumable
- `scripts/tabulate`: JSONL rows as tables — rates with n and interval, medians, pivots, paired comparisons

## Credentials

Before picking runners, find which API keys the orchestrator's shell env holds — by name only.

Names vary: a provider's standard names, plus local conventions. E.g.:

- Anthropic: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` (bearer token, not a key); locally e.g. `_ANTHROPIC_API_KEY`
- OpenAI: `OPENAI_API_KEY`, `CODEX_API_KEY` (codex exec); locally e.g. `_OPENAI_API_KEY`
- Gemini: `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GENERATIVE_AI_API_KEY` (AI SDK clients, e.g. opencode)
- others alike — e.g. `DEEPSEEK_API_KEY`

```sh
# names only, never values
python3 -c 'import os; print(*sorted(k for k in os.environ if "KEY" in k or "TOKEN" in k), sep="\n")'
# one name: set or not
[ -n "${OPENAI_API_KEY-}" ] && echo 'OPENAI_API_KEY: set'
```

- what each runner forwards, and in which form: its README
- a key's tier: free tiers cap requests per day, per model, and a session spends tens of model calls — check before scaling a matrix; a capped key fails turns with zero model calls
  - a success hides the tier; a one-token call to a model outside the free tier shows it — e.g. Gemini: 429 naming `free_tier` quota metrics
- none found: ask the user — keys may sit in a file they name; source it within each shell block that uses them, never `cat`/`grep` it

Rules:

- never read a value into context, shell history or files — no `echo`, `env` dump, prefix or partial print; existence checks only
- names are not sensitive; values are
- hand a credential to the rig by reference — `NAME=$SOURCE_VAR rig/rig turn ...`, or exported within one shell block — never as a literal
