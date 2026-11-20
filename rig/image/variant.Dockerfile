# Variant of the base AUT image: what the AUT finds besides its tools. A thin
# layer, so variants share the base's agent-CLI layers.

ARG BASE=aut-rig:latest
FROM $BASE
USER root

# MAN=1: man-db plus the man pages the slim base strips — every installed
# package is reinstalled with them
ARG MAN=0
ARG APT=
RUN set -eu; \
    [ "$MAN" = 1 ] && rm /etc/dpkg/dpkg.cfg.d/docker; \
    pkgs="$APT"; [ "$MAN" = 1 ] && pkgs="$pkgs man-db"; \
    if [ -n "$pkgs" ]; then \
      export DEBIAN_FRONTEND=noninteractive; \
      apt-get update; \
      apt-get install -y --no-install-recommends $pkgs; \
      if [ "$MAN" = 1 ]; then \
        apt-get install -y --reinstall $(dpkg-query -W -f '${binary:Package} '); \
        mandb -q; \
      fi; \
      rm -rf /var/lib/apt/lists/*; \
    fi

# HIDE: basename globs moved off PATH into /opt/rig/hidden. Rig symlinks
# follow, so the rig keeps its python3 when the AUT loses it.
ARG HIDE=
RUN set -eu; \
    install -d /opt/rig/hidden; \
    for pat in $HIDE; do \
      for f in /usr/local/sbin/$pat /usr/local/bin/$pat /usr/sbin/$pat /usr/bin/$pat; do \
        [ -e "$f" ] || continue; \
        mv "$f" /opt/rig/hidden/; \
        sed -i "\\|/${f##*/}\$|d" /etc/shells; \
      done; \
    done; \
    for l in /opt/rig/bin/*; do \
      t=$(readlink "$l") || continue; \
      [ -e "$t" ] || ln -sf "/opt/rig/hidden/${t##*/}" "$l"; \
    done

# AUT_SHELL: the AUT's tool shell (agent CLIs and adapters read $SHELL)
ARG AUT_SHELL=/bin/bash
RUN usermod -s "$AUT_SHELL" user
ENV SHELL=$AUT_SHELL

USER user
