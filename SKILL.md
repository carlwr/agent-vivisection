---
name: agent-vivisection
description: Find UX problems in a CLI by having agents-under-test use it; orchestrator observes via an out-of-band trace shim. Domain-agnostic; target binary and runner specified per session.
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
> - Target binary, domain, and purpose are per-session inputs.
> - Docs, examples, flags, and subcommands are AUT observations.
> - Skill text, rig docs, and shim code describe probe mechanics; do not name a default target or project.
> - `rig/` runs AUTs and knows sessions, turns, tools — never modes or domains; the skill composes modes from its primitives. It may move to its own repo.

## Roles

- **orchestrator** — invokes skill; picks target + runner(s) + mode; runs probes, eval, synthesis
- **AUT** (Agent-Under-Test) — separate agent via a runner; performs the selected mode

## Per-session inputs

- tools: the target, plus any alternatives — CLIs and/or stdio MCP servers; Linux executables (the rig's containers run Linux)
- environment: a rig image variant — man pages, extra packages, hidden commands, AUT shell (`rig/README.md`)
- runner(s): `rig/runners/*/`, or the in-process subagent (`subagent-runner.md`)
- model per runner (cheapest first)
- system prompt: the runner's own, or replaced for the session (`rig start --system-prompt`) — a framing input; hold it constant across compared runs
- mode/modes

## Canonical session shape

1. build/verify the target fresh, as a Linux build
2. image: `rig/rig build` — `rig start` says when it is missing; `--refresh` for newer agent CLIs
3. per AUT run, one rig session in its own dir under a session root (e.g. `$TMPDIR/vivi-<id>/`) — usage: `rig/README.md`
4. sanity probes; abort on fail
5. eval selected mode/modes
6. **post-eval: each turn meant to use the CLI — explore and task turns, not probes or a revoked turn — has `turn.json` `.invocations > 0` (CLI) or `.mcp_calls > 0` (MCP)** — else the AUT never reached it, or bypassed the shim (transcript shows which); no CLI-usage signal
7. summarise (`scripts/summarize`); report

## Modes

(_Meta_: ideally, specific/named modes should be mentioned only under this section; the rest of the skill refers to "the mode/modes" etc.)

- **usage** — answer CLI-usage questions ("which invocation lists X?"); free CLI access for verification
- **task** — domain task needing the CLI; signal is the journey (attempts, dead-ends, retries), not just completion
- **exam** — explore the CLI without knowing why → orchestrator rug-pulls access → AUT answers usage questions from context only; mental-model probe

AUT is **always** told the CLI's name and that it's on PATH. UX probe of a known CLI, not discovery.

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
- same set across AUTs in a session — cross-runner answers triangulate
- do **not** mention a "don't know" / abstain option — neither advertise it nor forbid it. AUTs under-evaluate their own knowledge under uncertainty and over-abstain when given the out, suppressing answers that would have been correct

### Orchestrator phasing

Question sets must precede the CLI knowledge that would taint them. Per selected mode:

- `task` / `exam`: write the set before any `--help` / source read. Brief the user; confirm "no CLI runs yet" — delegated orchestrators put the set in their report instead.
- `usage`: explore the CLI first, then write the set. Always write task/exam sets *before* this exploration.

### Signal per mode

_usage_:

- wrong/uncertain answers are the signal — mark where help text + exploration didn't surface a usable model
- no phase enforcement: AUT sees the questions up front; exploration is shaped by them
- probes what `--help` + focused exploration teach in one pass
- *not* a mental-model probe

_task_:

- signal is *what they tried* — failed attempts, retries, dead-ends
- a fumble-but-finished completion is more informative than a clean one
- completion itself is secondary
- *post-help* attempts are the strongest signal (`scripts/summarize`)

_exam_:

- two-phase probe of the mental model formed by exploration alone
- phases, one rig session:
  1. turn: AUT explores the CLI without knowing why (no questions revealed)
  2. `rig revoke` the CLI, then a turn with the usage questions; AUT answers from context only
- rug-pull strength: revoke removes the binary, or the MCP server; add `--no-tools` where the runner supports it (runner docs) — else the AUT keeps a shell. Subagent runner: soft (`subagent-runner.md`)

## Budget

Cap invocations per tool and turn: `rig turn --max-invocations <N>`. Past N, calls are refused — visibly to the AUT, traced as `refused`.

Pair with a cost cap when the runner supports one (runner docs), generous enough for the final-answer turn — too-tight caps truncate output before the AUT delivers answers.

Sizing:

- few targeted probes: 10–15, room for the AUT to recover from dead-ends
- large-scale cross-runner: 4–6, mostly a rate-limit / cost cap

**Budget as signal** — tight caps force prioritization: what the AUT explores first, what it guesses. Cross-AUT divergence under tight caps surfaces what the CLI makes (un)discoverable. Vary the cap across AUTs in a session to amplify.

## Anti-leak rules

- never quote/paraphrase `--help`, docs, examples into AUT context — collapses help-legibility signal
- AUT learns surface only via `--help`, error messages, trials etc.
- rig AUTs see the container only — limits: `rig/README.md` "What the AUT sees"
- subagent runners may not be isolatable; baseline leakage = documented variation
- AUTs may write artifact files instead of returning inline (varies by system prompt + task framing) — when reporting, capture both `final.txt` and `turn-N/work/`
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

`scripts/summarize SESSION...`: one JSONL record per turn — session, turn and usage data plus trace-derived signals, post-help invocations included (fields: its header). Aggregate across turns from there.

Recipes — starting points, to adapt:

```sh
# subcommand frequency: first non-flag arg after argv[0]
jq -r 'select(.refused | not) | (.argv[1:] | map(select(startswith("-") | not)) | first) // "(none)"' \
  < "$trace" | sort | uniq -c | sort -rn

# errors, stderr bounded
jq -c 'select(.exit != 0) | {argv, stderr: .stderr[:200]}' < "$trace"

# the AUT's shell lines: the tail — agent harnesses prepend long setup preludes
jq -r '.parent_cmd[-300:]' < "$trace"

# MCP tool calls, refused ones marked
jq -r 'select(.dir == "c2s" and .msg.method? == "tools/call")
       | .msg.params.name + (if .refused then " (refused)" else "" end)' \
  < "$mcp_trace" | sort | uniq -c | sort -rn

# across sessions, per runner and model: turns, median cache_miss — add an arm key to the grouping
scripts/summarize "$root"/*/ | jq -s 'group_by([.runner, .model]) | map({
  runner: .[0].runner, model: .[0].model, turns: length,
  cache_miss: (map(.usage.cache_miss // empty) | sort | .[length / 2 | floor])})'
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
- tokens per run and in total — `usage.json`, normalized across rig runners; subagent runners may not expose usage — plus any cost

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

Each session self-contained. Artifact = committed CLI change, not transcript. Re-probe after a change.

## Files

Each file says what it is (script header, schema description, README).

- `rig/`
- `scripts/summarize`
- `methods/comparative-arms.md`
- `subagent-runner.md`

## Security - rules

- during work, be careful not to leak bare secrets (as e.g. stored in env. variables) into your own context, or shell history entries etc.: the env. variable _names_ are not sensitive, but their _values_ are
- hand a credential to the rig by reference — `NAME=$SOURCE_VAR rig/rig turn ...`, or exported within one shell block — never as a literal
