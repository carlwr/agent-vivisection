# AUT image: the rig's runtime; then each runner's agent CLI, a layer
# `rig build` appends (rig.py runner_layers). Tools under test, the shim and
# runner adapters are copied in per session, never baked: an image serves any
# target, and edits need no rebuild.

ARG DEBIAN=debian:trixie-slim

# LABEL rig.image, first in each stage, so on every layer image: `rig build`
# sweeps those no tag holds (rig.py sweep); variants inherit it

# the shim's compiler: `rig start` builds the shim in it (rig.py shim_binary)
FROM $DEBIAN AS builder
LABEL rig.image=1
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*

FROM $DEBIAN
LABEL rig.image=1

# python3: the rig's MCP proxy, egress filter, adapters; procps: for agent
# CLIs; then small CLIs AUTs reach for, which Debian's base lacks — others,
# or fewer: a variant
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl procps python3 \
      bc bzip2 file jq less patch tree unzip xxd xz-utils zip zstd \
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
RUN mkdir -p /home/user/.local/bin
ENV PATH=/home/user/.local/bin:$PATH
