# agent-vivisection

_An **[agent skill]** for studying how AI agents use CLIs and stdio [MCP servers]._

> [!NOTE]
> This README file is [written by a human](#ref_human-readme).

Your agent that uses the skill is called the _orchestrator_. It runs other agents (_"agents under test"_; **AUT**s) through _runners_ in containers and hands them a CLI or an _MCP server_. These will be instrumented so that all[^tracing] invocations by the AUTs are logged (_"tracing"_).

A _runner_ is an agentic tool that is run in a container. The skill supports [_Claude Code_][claude runner], [_Codex_][codex runner] and [`opencode`][opencode runner]. A custom runner referred to as `deepseek`[^deepseek] is also available.

The _orchestrator_ runs a multitude of AUT sessions ("a _study_"), possibly while varying different factors. It collects statistics from the sessions and reports back.

## Examples

```sh
claude 'Use agent-vivisection to evaluate the UX for agents on `my-cli`. Use realistic tasks. What typically trips agents up?'

claude 'In ~/src/my-tool/, the HEAD commit has an adjusted --help output vs. at the v0.0.3 tag. Please A/B-test the two to see if agents are more successful with one or the other to a degree that is statistically significant. Spend at most 2 USD in API cost.'
```

## Requirements

- an agent tool that can load this skill, e.g. [_Claude Code_]
- a [docker engine][docker-engine]
- [_Python 3.11+_] (stdlib only, nothing more to install)
- [`jq`], which the _orchestrator_ uses for analysis
- an API key or a subscription login that works with at least one of the _runners_
- (typically:) a CLI and/or _MCP server_ to test in the form of a linux build, or sources that the _orchestrator_ can use to build one
  - the build must match the docker engine's architecture, e.g. `arm64` on _Apple Silicon_
- (optional:) a _C_ compiler on the host
  - only needed if the _subagent runner[^subagent-runner]_ is used

<a name="ref_docker-engine"></a>

### Docker engine

Use e.g.:

- [_Docker Desktop_] or [`colima`] on **macOS**
- [_Docker Engine_] on **linux**

It might be necessary to give the engine more memory than per the default setting. The agent _runners_ may need more than 1GB of memory, and parallel sessions multiply that.

Example: install and use `colima` on macOS:

```sh
brew install colima docker  # colima: the VM and engine; docker: the CLI
colima start --disk 20 --memory 6 --cpus 4
# ... use the skill ...
colima stop
```

## Installation options

### As a _Claude Code_ plugin

```sh
claude plugin install agent-vivisection --marketplace carlwr/agent-vivisection

# to update it later:
claude plugin marketplace update agent-vivisection
claude plugin update agent-vivisection@agent-vivisection
```

### By cloning the repo

Replace the `to=` value with the path to the `skills/` directory of whatever agentic tool you use.

```sh
repo=https://github.com/carlwr/agent-vivisection
dir=~/src/agent-vivisection/  # the clone: anywhere
to=~/.claude/skills/
git clone $repo $dir
mkdir -p $to
ln -s $dir/skills/agent-vivisection/ $to
```

### With the [`vercel-labs/skills`] 3rd party npm package ([skills.sh])

Benefit: Can make the skill available to a multitude of different agentic tools.

Drawbacks: Routes through a 3rd party package. `DISABLE_TELEMETRY=1` can be set, but there is no guarantee/enforcement that data is not collected.

Install commands, and what each installs to (needs Node.js/`npx`):

```sh
npx skills add    carlwr/agent-vivisection  # current project
npx skills add -g carlwr/agent-vivisection  # user-globally
```

## Model use, cost and credentials

Using models incurs API use costs, or draws from subscription limits.

If the user doesn't say otherwise, the _orchestrator_ will pick "cheap models" by default.

The user can tell the _orchestrator_ about a budget or approximate spend cap for the study. It is up to the _orchestrator_ to track and/or approximate spending during studies on a best-effort basis.

For API- or subscription use, the _orchestrator_ will need access to appropriate API/auth tokens (secrets). These can be exported into the _orchestrator_'s environment, or the path to a file to source can be given to the _orchestrator_, which then propagates these into the containers through the rig. The _orchestrator_ is instructed (not mechanically enforced) not to leak such tokens into its own context. See [`SKILL.md`] for details.

## Under the hood

The _orchestrator_ drives the custom [_container rig_][rig] that this repo includes. The rig can also be used directly by the user.

```sh
cd skills/agent-vivisection

# show help:
rig/rig.py --help
rig/rig.py build --help

# build the container image with the agent CLIs inside:
rig/rig.py build

# run a session in a fresh container:
s=/tmp/vivi/s1  # the session's dir: created by rig, must not exist yet
ANTHROPIC_API_KEY=$key \
rig/rig.py run "$s" \
  --runner          claude            \
  --model           haiku             \
  --tool            mycli=linux/mycli \
  --prompt-file     task.txt          \
  --max-invocations 10
```

All AUT uses of `mycli` will be traced[^tracing]. Example of an excerpt:

```json
{ "ts":         1795474416.13,
  "argv":       ["mycli", "list", "--all"],
  "cwd":        "/home/user/work",
  "pid":        32,
  "ppid":       30,
  "parent_cmd": "/bin/bash -c mycli list --all | head -20",
  "stdin_kind": "pipe",
  "stdout":     "alpha\nbeta\n",
  "stderr":     "",
  "exit":       0
}
```

An AUT can see the auth- or API token it uses to access models. When files are copied out from a container, token values are stripped.

A container's network access is by default limited to the _runner_'s API hosts.

Any output from AUTs that is to be executed, e.g. for checks/grading, is done in a throw-away container.

<a name="ref_human-readme"></a>

## README by a human

Most or all of [`SKILL.md`] and the Python + C code is written by LLMs.

This README however is written entirely be me, Carl, a human developer: [agents were not allowed](./AGENTS.md) to edit the prose, suggest prose to add or correct grammatical errors. While editing this file, agentic auto-complete has been disabled.

Similarly, [agents were not allowed](./AGENTS.md) to edit [`SECURITY.md`](./SECURITY.md).

<!-- footnotes -->

---

[^tracing]: A _shim_/proxy for the CLI/MCP is used in the container to enable tracing. The underlying CLI/MCP is somewhat hidden, but the AUT might still find it and use it directly. From experience, the _orchestrator_ tends to discover that (and a built-in heuristic helps it to) and then won't use such runs when calculating statistics.

[^deepseek]: A [small custom runner][deepseek runner] built into the rig: a minimal agent loop with a `bash` tool that also handles MCP servers. It calls the _DeepSeek_ chat-completions API directly which allows avoiding system prompts and also gives access to reasoning traces.

[^subagent-runner]: A runner where the AUT is a subagent of the orchestrator. This means the AUT runs on the host, not in a container. Isolation aspects will be poor. This runner is mainly intended for skill development and simple self-tests.

<!-- internal links -->

[docker-engine]: #ref_docker-engine
[`SKILL.md`]: skills/agent-vivisection/SKILL.md
[claude runner]: skills/agent-vivisection/rig/runners/claude/README.md
[codex runner]: skills/agent-vivisection/rig/runners/codex/README.md
[opencode runner]: skills/agent-vivisection/rig/runners/opencode/README.md
[deepseek runner]: skills/agent-vivisection/rig/runners/deepseek/README.md
[rig]: skills/agent-vivisection/rig/README.md

<!-- external links -->

[agent skill]: https://agentskills.io
[MCP servers]: https://modelcontextprotocol.io
[_Claude Code_]: https://code.claude.com/docs/en/overview
[_Docker Desktop_]: https://www.docker.com/products/docker-desktop/
[`colima`]: https://github.com/abiosoft/colima
[_Docker Engine_]: https://docs.docker.com/engine/install/
[_Python 3.11+_]: https://www.python.org/downloads/
[`jq`]: https://jqlang.org/
[`vercel-labs/skills`]: https://github.com/vercel-labs/skills
[skills.sh]: https://www.skills.sh/
