# Meta: on improving and working on this skill itself


## Assumptions

- common tools are available (e.g.: `jq`, Python 3)

- the orchestrator is a competent model/agent
  - -> can course-correct on problems
  - -> phrasing in the skill should
    - nudge toward allowing the orchestrator to use judgement
    - not be overly prescriptive in absolute terms, unless really warranted
  - -> the skill can lean towards _what to achieve_ (robust) rather than _exactly what to do/how to achieve it_ (would be less robust)


## Maintenance-conservative stance

- maintenance burden of this skill must be kept low

- actively protect SKILL.md against incurring maintenance burden e.g. by relying on accidental behaviors of runners or of the environment/platform

Note: runners (like `claude`, `codex` etc.) generally receive version updates every few days.


## Robustness

Many moving parts and high ecosystem churn -> "works on this machine" is a weak
signal on its own.

Guidelines:

- avoid, or at least consider the trade-off, of introducing scripts or recipes with portability issues
  - examples
    - using lsof (differs between GNU and BSD versions; differs between versions)
    - relying on explicit file descriptor paths (differs between platforms)


- the skill should document the running of the sanity probe in a way that makes it likely to float issues before the real AUT tests

- some defensiveness in script style is warranted (early errors can be valuable in this context)

- after rig changes: the self-tests (`rig/README.md`); then live runner checks on cheap models


## Documented recipes vs. committed scripts

noted asymmetry:

- _scripts_ require higher robustness than _documented recipes_
  - since: it is more natural and expected for an orchestrator to course-correct and adjust on recipes than on committed scripts

noted tension between these two aspects:

- "do not check-in a lot of post-processing shellscripts - that's code to
  maintain, easily become stale, should preferrably have tests that check them"
- "avoid each orchestrator having to re-invent the same analysis scripts and
  jq expressions to analyze performed runs"

This tension requires good judgement and deliberate tradeoffs — there are no always-true-and-correct answers.


## Why Python, not TypeScript

- the rig is OS plumbing — `flock`, `select` on stdin, tar, subcommand CLIs — all in Python's stdlib; Node lacks most, needing deps or workarounds
- no dependencies: files are copied into containers and run as is; no Node to pin on host or image
- Node's non-blocking stdio is a hazard for a shim that must pass I/O through untouched
- types don't decide it: checking needs a toolchain either way; dataclass records carry most of the benefit


## Running the skill/acting as the orchestrator

all meta-testing of the skill should:

- use maximally cheap agents (e.g. Haiku; the fast/affordable OpenAI tier)

- use AUT tasks that are expected not to invite to long chains of reasoning and invocations of the binary (still, the tasks must be tailored so that models cannot easily answer from memory, but will be likely to invoke the binary)

- **always set a very conservative invocation budget** (`rig turn --max-invocations 3–5`) and pair with a spend cap when the runner has one (claude: `-- --max-budget-usd`; deepseek: `-- --max-rounds`; codex, opencode: none — a short `--timeout`) — this is infrastructure testing, not the real probe; total session cost belongs in cents


## Local/machine-specific notes

(This section is added as an exception.)

rig runners vs. auth: API keys; subscription logins where a runner takes one (its README)

- `claude`: Anthropic API key, or a subscription token
- `codex`: OpenAI API key, or a ChatGPT login
- `opencode`: the model provider's key, e.g. Deepseek's; free-tier `opencode/*` models need none, for mechanics smoke tests
- `deepseek`: prepaid API key


## Misc.

- `claude-subagent`: mostly useful as a first shake-down - the rig runners are what exercise the skill fully

- for changes/improvements of the skill, documenting why-s/rationales is generally preferred -> protects against future edits/refactoring losing the improvements


---

## TBD notes (ignore unless instructed by user)

- test and verify that agents can invoke batch mode properly (the only mode
that exercises stdin of the cli)

- cost/rate limit queries
