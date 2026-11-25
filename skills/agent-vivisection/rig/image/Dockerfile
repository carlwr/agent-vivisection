# AUT image: agent CLIs plus the rig's runtime. Tools under test, the shim
# and runner adapters are copied in per session, never baked: an image serves
# any target, and edits need no rebuild.

ARG DEBIAN=debian:trixie-slim

# the shim's compiler: `rig start` builds the shim in it (rig.py shim_binary)
FROM $DEBIAN AS builder
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*

FROM $DEBIAN

# python3: the rig's MCP proxy, egress filter, adapters; procps: for agent
# CLIs. Nothing else for the AUT: what it finds is a variant's choice.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl procps python3 \
 && rm -rf /var/lib/apt/lists/*

# Rig internals sit off the AUT's PATH, and run on /opt/rig/bin's python3: a
# variant hiding python3 keeps them working.
RUN install -d /opt/rig/bin /opt/rig/lib /opt/rig/tools /opt/rig/state \
 && ln -s /usr/bin/python3 /opt/rig/bin/

# non-root: claude refuses bypass-permissions as root
RUN useradd --create-home --shell /bin/bash user \
 && install -d -o user -g user /opt/rig/out /home/user/work
ENV SHELL=/bin/bash
USER user
WORKDIR /home/user/work

# one layer per agent CLI: a version bump rebuilds its layer and later ones
ARG CLAUDE_VERSION=latest
RUN curl -fsSL https://claude.ai/install.sh | bash -s "$CLAUDE_VERSION"

# the package, not the bare binary: the shell tool needs its sibling helpers
ARG CODEX_VERSION=latest
RUN case $CODEX_VERSION in \
      latest) rel=latest/download ;; \
      *) rel=download/rust-v$CODEX_VERSION ;; \
    esac \
 && d=/home/user/.local/share/codex \
 && mkdir -p $d /home/user/.local/bin \
 && curl -fsSL https://github.com/openai/codex/releases/$rel/codex-package-$(uname -m)-unknown-linux-musl.tar.gz \
    | tar -xz -C $d --exclude=codex-resources/voice \
 && ln -s $d/bin/codex /home/user/.local/bin/codex

ARG OPENCODE_VERSION=latest
RUN curl -fsSL https://opencode.ai/install \
    | bash -s -- --no-modify-path $([ "$OPENCODE_VERSION" = latest ] || echo --version "$OPENCODE_VERSION")

ENV PATH=/home/user/.local/bin:/home/user/.opencode/bin:$PATH \
    DISABLE_AUTOUPDATER=1
