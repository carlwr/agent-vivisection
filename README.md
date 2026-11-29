# agent-vivisection

_An **[agent skill]** for studying how AI agents use CLIs and stdio [MCP servers]._

[![ci](https://img.shields.io/github/actions/workflow/status/carlwr/agent-vivisection/ci.yml?branch=main&logo=github&label=ci)](https://github.com/carlwr/agent-vivisection/actions/workflows/ci.yml)
[![license](https://img.shields.io/github/license/carlwr/agent-vivisection)](https://github.com/carlwr/agent-vivisection/blob/main/LICENSE)

[![ubuntu 24.04](https://img.shields.io/github/check-runs/carlwr/agent-vivisection/main?nameFilter=ubuntu-24.04&label=ubuntu%2024.04&logo=ubuntu)](https://github.com/carlwr/agent-vivisection/actions/workflows/ci.yml?query=branch%3Amain)
[![ubuntu 24.04 arm](https://img.shields.io/github/check-runs/carlwr/agent-vivisection/main?nameFilter=ubuntu-24.04-arm&label=ubuntu%2024.04%20arm&logo=ubuntu)](https://github.com/carlwr/agent-vivisection/actions/workflows/ci.yml?query=branch%3Amain)
[![ubuntu 26.04](https://img.shields.io/github/check-runs/carlwr/agent-vivisection/main?nameFilter=ubuntu-26.04&label=ubuntu%2026.04&logo=ubuntu)](https://github.com/carlwr/agent-vivisection/actions/workflows/ci.yml?query=branch%3Amain)
[![macOS 15](https://img.shields.io/github/check-runs/carlwr/agent-vivisection/main?nameFilter=macos-15&label=macOS%2015&logo=apple)](https://github.com/carlwr/agent-vivisection/actions/workflows/ci.yml?query=branch%3Amain)
[![macOS 26](https://img.shields.io/github/check-runs/carlwr/agent-vivisection/main?nameFilter=macos-26&label=macOS%2026&logo=apple)](https://github.com/carlwr/agent-vivisection/actions/workflows/ci.yml?query=branch%3Amain)

> [!NOTE]
> This README file is [written by me, Carl, a human developer](#ref_human-readme).

Your agent that uses the skill is called the _orchestrator_. It runs other agents (_"agents under test"_; **AUT**s) through [runners](#ref_runners) (e.g. [_Claude Code_][claude runner]) in containers and hands them a CLI or an _MCP server_. These will be instrumented so that all[^tracing] invocations by the AUTs are logged (_"tracing"_).

The _orchestrator_ runs a multitude of AUT sessions ("a _study_"), possibly while varying different factors. It collects statistics from the sessions and reports back.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/diagrams/overview-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/diagrams/overview.svg">
  <img alt="overview diagram" src="assets/diagrams/overview-dark.svg">
</picture>

_(Also see the [similar but more detailed variant](#ref_arch-diagram) further down.)_

## Example prompts

> Use agent-vivisection to evaluate the UX for agents on `my-cli`. Use realistic tasks. What typically trips agents up?

> In `~/src/my-tool/`, the HEAD commit has an adjusted `--help` output vs. at the v0.0.3 tag. Please A/B-test the two to see if agents are more successful with one or the other to a degree that is statistically significant. Spend at most 2 USD in API cost.

## Requirements

- an agent tool that can load this skill, e.g. [_Claude Code_]
- a [docker engine][docker-engine]
- [_Python 3.11+_][Python] on a current patch release[^python-patch-req] (stdlib only, nothing more to install)
- [`jq`], which the _orchestrator_ uses for analysis
- an API key or a subscription login that works with at least one of the _runners_
- (typically:) a CLI and/or _MCP server_ to test in the form of a Linux build, or sources that the _orchestrator_ can use to build one
  - the build must match the docker engine's architecture, e.g. `arm64` on _Apple Silicon_
  - an executable script with a shebang (`#! ...`) also works
- (optional:) a _C_ compiler on the host
  - only needed if the _[subagent runner]_ is used

<a name="ref_docker-engine"></a>

### Docker engine

Use e.g.:

- **macOS**: [_Docker Desktop_] or [`colima`] + the [`docker` CLI]
- **Linux**: [_Docker Engine_]

It might be necessary to give the engine more memory than per the default setting. The agent _runners_ may need more than 1GB of memory, and parallel sessions multiply that.

Example: install and use `colima` + `docker` on macOS:

```sh
brew install colima docker
colima start --disk 20 --memory 6 --cpus 4
# ... use the skill ...
colima stop
```

## Installation options

Related: [`VERSIONING.md`].

### As a _Claude Code_ plugin

```sh
claude plugin install agent-vivisection --marketplace carlwr/agent-vivisection

# to update it later:
claude plugin marketplace update agent-vivisection
claude plugin update agent-vivisection@agent-vivisection

# or, pinned to a release (no updates):
claude plugin marketplace add carlwr/agent-vivisection#v0.1.0
claude plugin install agent-vivisection@agent-vivisection
```

<a name="ref_install-by-cloning"></a>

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

# either, pinned to a release (no updates):
npx skills add    carlwr/agent-vivisection#v0.1.0
```

## Modes

**The user does not need to know anything about _modes_ or mention preferences about them to the _orchestrator_**: it has access to the built-in modes and can choose to use none, one or several of them based on what the user asks for in the prompt.

A _mode_ is roughly _a strategy for evaluating a tool, or comparing two tools/variants_.

The skill comes with a few [built-in modes][modes]. Some of them are:

- [**task**][task mode]
  - **Does:** The AUT is given domain tasks that requires using the tool. The _orchestrator_ creates the tasks.
  - **Good for:**
    - generating trace data on how AUTs use, and fail to use, a tool; for the _orchestrator_ to analyze and summarize
    - A/B-testing
- [**campaign**][campaign mode]
  - **Does:** Multiple turns with one task per turn.
  - **Good for:**
    - evaluating in-session learning
    - using or measuring discounted token costs for the system prompt + tool help
- [**exam**][exam mode]
  - **Does:**
    - the AUT is asked to explore and learn the tool freely, by e.g. invoking `--help` and experimenting
    - the _orchestrator_ removes the tool from the container mechanically - _"the rug-pull"_
    - _exam time_: the _orchestrator_ asks the AUT to provide an invocation command line for the tool given a description of what it should result in. (That makes the later grading simpler and more robust - the _orchestrator_ will run the answer from the AUT, in a throw-away container.)
  - **Good for:**
    - understanding how an AUT understand, and doesn't understand, a tool
    - note: this mode can capture many aspects of the UX of the tool, like the usefulness of `--help` text, of error messages, what subcommands/options AUTs are inclined to guess when they aren't sure, and more

_For the full set of modes, see the [`skills/agent-vivisection/modes/`][modes] dir of the repo._

### Adding a new mode

- create a file `skills/agent-vivisection/modes/NAME.md`
- first 3 lines: heading + blankline + description (the _orchestrator_ decides whether to read the whole file based on the first 3 lines)
- the rest of the file: describe the mode using natural language

That's all - the _orchestrator_ can find it once the file exists.

_See the [existing modes][modes] for inspiration / examples._

If you add a mode you should probably do so in a [clone of the skill repo](#ref_install-by-cloning) - with other installation methods, the new mode likely won't persist over a skill update.

<a name="ref_runners"></a>

## Runners

A _runner_ is an agentic tool that is run in a container[^non-container-runner].

The skill has the following built-in runners:

- [_Claude Code_][claude runner]
- [_Codex_][codex runner]
- [`opencode`][opencode runner]
- [`deepseek-api`][deepseek-api runner]
  - A small custom runner: a minimal agent loop with a `bash` tool that also handles MCP servers. It calls the _DeepSeek_ chat-completions API directly which allows avoiding system prompts and also allows the _orchestrator_ to access reasoning traces.
- the [_subagent runner_][subagent runner doc] <a name="ref_subagent-runner"></a>
  - A runner where the AUT is a subagent of the orchestrator. It is mainly intended for skill development and simple self-tests. It runs directly on the host[^non-container-runner].

A runner (except the special _[subagent runner]_) is defined by two files in a subdir of [`skills/agent-vivisection/rig/runners/`][runners], e.g.:

```sh
$ tree skills/agent-vivisection/rig/runners/claude/

# skills/agent-vivisection/rig/runners/claude/
# ├── adapter.py
# └── README.md
```

### Adding a new runner

- create `skills/agent-vivisection/rig/runners/NAME/`
- add a `README.md` and implement `adapter.py`
  - implementation/contract: see [`rig/README.md`][rig runners], and the [existing `adapter.py` files][runners] for examples
- (optional:) add test in a new dir [`test/fixtures/NAME/`][fixtures]
- run `cd skills/agent-vivisection/ && rig/rig.py build`

If you add a runner you should probably do so in a [clone of the skill repo](#ref_install-by-cloning) - with other installation methods, the new runner likely won't persist over a skill update.

## Model use, cost and credentials

Using models incurs API use costs, or draws from subscription limits.

If the user doesn't say otherwise, the _orchestrator_ will pick "cheap models" by default.

The user can tell the _orchestrator_ about a budget or approximate spend cap for the study. It is up to the _orchestrator_ to track and/or approximate spending during studies on a best-effort basis.

For API- or subscription use, the _orchestrator_ will need access to appropriate API/auth tokens (secrets). These can be exported into the _orchestrator_'s environment, or the path to a file to source can be given to the _orchestrator_, which then propagates these into the containers through the rig. The _orchestrator_ is instructed (not mechanically enforced) not to leak such tokens into its own context. See [`SKILL.md`] for details.

## Under the hood

<a name="ref_arch-diagram"></a>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/diagrams/architecture-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/diagrams/architecture.svg">
  <img alt="architecture diagram" src="assets/diagrams/architecture-dark.svg">
</picture>

The _orchestrator_ drives the custom [_container rig_][rig] that this repo includes. The rig can also be used directly by the user.

```sh
cd skills/agent-vivisection/

# show help:
rig/rig.py --help
rig/rig.py build --help

# build the container image with the agent CLIs inside:
rig/rig.py build

# run a command in a throw-away container:
rig/rig.py exec -- uname -srm
  # prints (example):
  #
  #     Linux 6.8.0-117-generic aarch64
  #

# run a session in a fresh container:
s=/tmp/vivi/s1  # the session's dir: created by rig, must not exist yet
ANTHROPIC_API_KEY=$key \
rig/rig.py run "$s"    \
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

## Security and trust

AUT sessions are run in containers[^non-container-runner] which provides a basic level of isolation. It might be sensible to believe that this offers some protection against mistakes, but should not be assumed to hold up against adversarial AUTs.

One of the main threat vectors to the host is likely prompt injections that originate from within the container, e.g. from the AUT or an in-container tool.

### Orchestrator

As with any skill, the agent running the skill - here called the _orchestrator_ - is trusted with the environment it runs in.

### AUTs

An AUT can (necessarily) see the auth- or API token it uses to access the remote model host.

A container's network access is, by default, limited to the model- and runner endpoints. The orchestrator can opt-in to allowing further explicit hosts, or any host.

Note that any model server-side tools, including any that make remote requests (web fetch, remote MCPs etc.), can still be used by the AUT.

### AUT -> orchestrator back-channel

Traces[^tracing] are stripped of values matching known _secrets_ that the rig has passed into the container (runner credentials and any `rig/rig.py start --env-secret NAME ...`).

The in-container working dir filetree is copied back to the host. Symlinks leading out of the target dir are dropped. _Any executable permissions are kept._

The _orchestrator_ may want to run code, commands or executables that originate from an AUT container, e.g. for scoring/grading purposes. The skill instructs the _orchestrator_ to then use a throw-away container for such execution. The `rig exec` subcommand is available for this purpose.

### Supply chain

Containers use the [`debian:trixie-slim`] base image (unpinned).

Additional Debian packages are fetched from the official Debian package repository.

The in-container _runner_ (e.g. _Claude Code_) is installed (unpinned) from a tarball or install script URL set in [`skills/agent-vivisection/rig/runners/NAME/`][runners].

<a name="ref_human-readme"></a>

## README by a human

Most or all of [`SKILL.md`] and the Python + C code is written by LLMs.

This README however is written entirely by me, Carl, a human developer: [agents were not allowed](./AGENTS.md) to edit the prose, suggest prose to add or correct grammatical errors. While editing this file, agentic auto-complete has been disabled.

Similarly, [agents were not allowed](./AGENTS.md) to edit [`SECURITY.md`](./SECURITY.md).

<!-- footnotes -->

---

[^tracing]: A _shim_/proxy for the CLI/MCP is used in the container to enable tracing. The underlying CLI/MCP is somewhat hidden, but the AUT might still find it and use it directly. From experience, the _orchestrator_ tends to discover that (and a built-in heuristic helps it to) and then won't use such runs when calculating statistics.

[^non-container-runner]: The _[subagent runner]_ is a special custom runner that runs, together with its AUT, directly on the host - _not_ in a container. Isolation aspects will be poor.

[^python-patch-req]: A Python that includes a fix to [GH-135034] is required. This is checked at runtime.

<!-- internal links -->

[docker-engine]: #ref_docker-engine
[subagent runner]: #ref_subagent-runner
[`SKILL.md`]: skills/agent-vivisection/SKILL.md
[`VERSIONING.md`]: VERSIONING.md
[claude runner]: skills/agent-vivisection/rig/runners/claude/README.md
[codex runner]: skills/agent-vivisection/rig/runners/codex/README.md
[opencode runner]: skills/agent-vivisection/rig/runners/opencode/README.md
[deepseek-api runner]: skills/agent-vivisection/rig/runners/deepseek-api/README.md
[subagent runner doc]: skills/agent-vivisection/subagent-runner.md
[rig]: skills/agent-vivisection/rig/README.md
[runners]: skills/agent-vivisection/rig/runners/
[modes]: skills/agent-vivisection/modes/
[task mode]: skills/agent-vivisection/modes/task.md
[campaign mode]: skills/agent-vivisection/modes/campaign.md
[exam mode]: skills/agent-vivisection/modes/exam.md
[rig runners]: skills/agent-vivisection/rig/README.md#runners
[fixtures]: test/fixtures/

<!-- external links -->

[agent skill]: https://agentskills.io
[MCP servers]: https://modelcontextprotocol.io
[_Claude Code_]: https://code.claude.com/docs/en/overview
[_Docker Desktop_]: https://www.docker.com/products/docker-desktop/
[`colima`]: https://github.com/abiosoft/colima
[_Docker Engine_]: https://docs.docker.com/engine/install/
[`docker` CLI]: https://docs.docker.com/reference/cli/docker/
[`debian:trixie-slim`]: https://hub.docker.com/_/debian
[Python]: https://www.python.org/downloads/
[GH-135034]: https://github.com/python/cpython/issues/135034
[`jq`]: https://jqlang.org/
[`vercel-labs/skills`]: https://github.com/vercel-labs/skills
[skills.sh]: https://skills.sh
