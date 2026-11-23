# Mode: campaign

The AUT does domain tasks in sequence, one per turn of one session: an in-session learning probe.

## Items

- domain items (`SKILL.md` §"Design"), K per session
- they share the interface, not answers: what carries over is how to use the tools
- K modest: a runner compacting its context drops what was learned
- order: rotate across replicates, each item at each position equally often — else position confounds item

## Turns

- one `rig turn` per item: budget and final answer per item
- labels are per session: join each turn's item and position from the plan

## Signal

- outcomes by position — grade, calls, failed calls, `--help` reads per turn
- a session's score: items passed of K, or summed grades — not all-or-nothing
- control: a no-tools arm's curve — position effects there are not interface learning
- each turn re-sends the transcript: report cost per position
- per-session fixed cost — an MCP's tool schemas, cache-written on turn 1 — spreads over K; cached re-reads ride every call and the transcript grows, so per-item cost flattens rather than keeps falling
- K items in one turn instead: cheaper, but the AUT thins its effort per item — seen: accuracy collapsing at low reasoning effort
- the session is the unit: its turns share context, so outcomes correlate — replicate sessions; one replicate's arm difference can reverse in the next
