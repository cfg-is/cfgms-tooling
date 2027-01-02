# CFGMS Agent Dispatch Container
# Provides isolated environment for headless Claude Code agent sessions.
# Pre-caches Go modules and Trivy DB to minimize per-agent startup time.
#
# Build: docker build -t cfg-agent:latest -f .claude/tooling/devcontainer/Dockerfile .
#   (resolves Claude Code's current `stable` npm release; the documented
#   agent-setup.md / agent-dispatch.sh build paths additionally pass
#   --build-arg CLAUDE_CODE_VERSION_OVERRIDE=<resolved version> and
#   --label cfgms.claude_code_version=<resolved version>, and likewise
#   CODEX_CLI_VERSION_OVERRIDE / cfgms.codex_version, so a bare build
#   above still installs current Claude Code and Codex but skips the labels)
# Rebuild weekly to refresh Trivy DB: docker build --no-cache -t cfg-agent:latest -f .claude/tooling/devcontainer/Dockerfile .

# Stage 0 (builder): compile cfg binary in an isolated stage so the source tree
# and .git history are never baked into the final image's layers.
# CLI_BINARY=cfg  Entry point: ./cmd/cfg
FROM ghcr.io/cfg-is/ci-mirror/golang:1.27.5-trixie@sha256:523e75d7317f946a01ec5c2be132f9b54a7440a23c82cc1c05410652921e8001 AS cfg-builder
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN set -eu; \
    VERSION=$(git describe --tags --always 2>/dev/null || echo "dev"); \
    COMMIT=$(git rev-parse HEAD 2>/dev/null || echo "unknown"); \
    BUILDDATE=$(date -u +%Y-%m-%dT%H:%M:%SZ); \
    GOVERS=$(go version | awk '{print $3}'); \
    go build \
       -ldflags "-X github.com/cfgis/cfgms/pkg/version.Version=${VERSION} -X github.com/cfgis/cfgms/pkg/version.GitCommit=${COMMIT} -X github.com/cfgis/cfgms/pkg/version.BuildDate=${BUILDDATE} -X github.com/cfgis/cfgms/pkg/version.GoVersion=${GOVERS}" \
       -o /usr/local/bin/cfg \
       ./cmd/cfg

# Stage 1 (runtime): main agent container with full tooling
FROM ghcr.io/cfg-is/ci-mirror/golang:1.27.5-trixie@sha256:523e75d7317f946a01ec5c2be132f9b54a7440a23c82cc1c05410652921e8001

# Declare TARGETARCH so BuildKit auto-populates it from the build platform.
# Must be declared inside the consuming stage; an undeclared ${TARGETARCH}
# expands to empty and silently breaks all architecture mappings below.
ARG TARGETARCH

# Run every RUN step in this stage under bash with pipefail, so a failure on the
# LEFT side of a pipe (a curl download feeding `| gpg` / `| sha256sum`)
# aborts the build instead of being masked by the default /bin/sh (dash has no
# pipefail) — which would silently proceed with an empty/partial download (e.g.
# a 404 on an unpublished Node major would otherwise let apt install Debian's
# stock Node 18).
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# System dependencies. No `sudo`: the egress firewall (iptables/dnsmasq) is
# initialized as root by the container's own entrypoints before they drop to
# the unprivileged `agent` user below, so no in-container escalation path is
# needed by anyone, ever (Issue #4343) — see the `agent` user block for the
# threat this closes.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    git \
    jq \
    make \
    iptables \
    ca-certificates \
    gnupg \
    ripgrep \
    dnsutils \
    dnsmasq \
    zstd \
    # OpenSSL headers: go-tpm-tools simulator links -lcrypto (cgo TPM tests, #4976)
    libssl-dev \
    && rm -rf /var/lib/apt/lists/*

# Node.js — major version tracks web/.nvmrc, the same file frontend-ci.yml reads
# via node-version-file, so the container, CI, and the web toolchain never drift.
# (Debian Bookworm ships Node 18, too old for both the web build and Claude Code,
# which needs >=22 — a web/.nvmrc bump past Claude Code's supported range would
# need checking here since this Node also runs Claude Code.)
COPY web/.nvmrc /tmp/nvmrc
RUN NODE_MAJOR="$(cut -d. -f1 < /tmp/nvmrc)" \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key -o /tmp/nodesource.key \
    && gpg --show-keys --with-colons /tmp/nodesource.key \
      | awk -F: '$1=="fpr"{print $10}' | grep -qx '6F71F525282841EEDAF851B42F59B5F99B1BE0B4' \
    && gpg --dearmor -o /usr/share/keyrings/nodesource.gpg < /tmp/nodesource.key \
    && rm -f /tmp/nodesource.key \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/nodesource.gpg] https://deb.nodesource.com/node_${NODE_MAJOR}.x nodistro main" \
      > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -f /tmp/nvmrc \
    && rm -rf /var/lib/apt/lists/*

# GitHub CLI
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      | gpg --dearmor -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Go-based security and quality tools
# Versions MUST match .github/workflows/dependency-pin-check.yml
# gosec and staticcheck are built by scripts/install-go-analyzers.sh, the same
# script security-scan.yml uses: it builds the pinned releases against a
# golang.org/x/tools that can read this Go's export data. A plain `go install`
# of the pinned releases cannot read Go 1.27 export data ("export data version
# 5 is greater than maximum supported version 4") and fails on every package.
# The script fetches through its sibling scripts/go-fetch-retry.sh (cfgms #6216),
# resolved next to itself, so both are copied into the same directory.
COPY scripts/install-go-analyzers.sh /tmp/install-go-analyzers.sh
COPY scripts/go-fetch-retry.sh /tmp/go-fetch-retry.sh
RUN bash /tmp/install-go-analyzers.sh \
    && rm /tmp/install-go-analyzers.sh /tmp/go-fetch-retry.sh \
    && go install github.com/zricethezav/gitleaks/v8@v8.30.1 \
    && go install github.com/google/go-licenses/v2@v2.0.1

# golangci-lint — built from source at the pinned tag with THIS image's Go, not
# downloaded as an upstream release archive.
#
# golangci-lint refuses to start when the Go version it was itself built with is
# older than the version go.mod targets: "the Go language version (goX.Y) used to
# build golangci-lint is lower than the targeted Go version". It reads that target
# from the `toolchain` directive, so every toolchain bump in go.mod breaks a
# prebuilt binary until upstream ships a release rebuilt on the new Go. Issue #3627
# hit exactly that: its bump moved the directive to a Go minor newer than the one
# the prior pinned release archive was built with (go1.26.2), and `make lint`
# failed to load its config with exit 3.
# Building here makes the linter's build Go track the base image's Go, which is the
# same pin the `toolchain` directive carries — the two can no longer drift.
# .github/workflows/golangci-lint.yml installs it the same way (go install under
# GOTOOLCHAIN=${GO_VERSION}), so local and CI runs use one build of one version.
#
# Supply chain: `go install <module>@<tag>` resolves through the Go module proxy and
# is verified against the Go checksum database — the same path the four tools above
# already use. Like the checksum-verified archive it replaces, and unlike the piped
# install.sh that preceded that, nothing unpinned is executed at image-build time;
# it additionally drops the per-architecture SHA-256 values this block had to
# hand-maintain. The version pin below stays the single source of truth and must match
# .github/workflows/dependency-pin-check.yml, .github/workflows/golangci-lint.yml,
# windows-setup.ps1 and the Makefile's GOLANGCI_LINT_VERSION (the `lint` target
# rebuilds the linter itself when the one on PATH predates a toolchain bump).
RUN go install github.com/golangci/golangci-lint/v2/cmd/golangci-lint@v2.16.0 \
    && golangci-lint --version

# Trivy — v0.69.4-v0.69.6 are compromised (CVE-2026-33634); v0.76.1 is the
# post-incident clean release. We download the project's release archive and
# verify its SHA-256 against a pinned value before extraction, rather than
# piping the trivy main branch's install.sh through `sh` (whose contents are
# fetched at install time and can be tampered with). See
# docs/runbooks/trivy-rollback.md for rollback procedure.
# Per-architecture checksums from trivy_<ver>_checksums.txt release asset at
# https://github.com/aquasecurity/trivy/releases/download/<ver>/trivy_<ver>_checksums.txt
RUN set -eu; \
    TRIVY_VERSION='v0.76.1'; \
    case "$TARGETARCH" in \
      amd64) TRIVY_ARCH='Linux-64bit'; TRIVY_SHA256='c7cbe3137fb8a48a17574bede3dd6beb16742d1e9772929940fc90082c39d9c0' ;; \
      arm64) TRIVY_ARCH='Linux-ARM64'; TRIVY_SHA256='e174dff2a6dba5e3ae41f8d0537a6324405bd08132497340304c6b20e0f16a1f' ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    ARCHIVE="trivy_${TRIVY_VERSION#v}_${TRIVY_ARCH}.tar.gz"; \
    curl -sSfL --retry 5 --retry-all-errors --retry-delay 5 -o "/tmp/${ARCHIVE}" \
      "https://github.com/aquasecurity/trivy/releases/download/${TRIVY_VERSION}/${ARCHIVE}"; \
    printf '%s  /tmp/%s\n' "${TRIVY_SHA256}" "${ARCHIVE}" | sha256sum -c -; \
    tar -xzf "/tmp/${ARCHIVE}" -C /tmp trivy; \
    install -m 0755 /tmp/trivy /usr/local/bin/trivy; \
    rm -f "/tmp/${ARCHIVE}" /tmp/trivy

# Nancy (Go dependency scanner)
RUN set -eu; \
    GOPATH=$(go env GOPATH); \
    case "$TARGETARCH" in \
      amd64) NANCY_ARCH='linux-amd64' ;; \
      arm64) NANCY_ARCH='linux-arm64' ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -sSfL --retry 5 --retry-all-errors --retry-delay 5 "https://github.com/sonatype-nexus-community/nancy/releases/download/v2.1.1/nancy-v2.1.1-${NANCY_ARCH}" \
       -o "$GOPATH/bin/nancy" \
    && chmod +x "$GOPATH/bin/nancy"

# truffleHog -- the generic secret scanner of the FSM harness's secret scan
# (scripts/fsm/secrets_scan.py, scripts/fsm/DESIGN.md §6.4). The supervisor
# runs it from this image (secrets_scan.image_scanner_hook: `docker run --rm
# --network none --entrypoint trufflehog`, the scan dir mounted read-only), so
# it must be on PATH. Required: a download or checksum failure fails the
# build, and nothing unverified is ever extracted or installed. Pinned release archive, v3.99.7 (published
# 2026-10-24); per-architecture SHA-256 values copied from the release's
# trufflehog_3.99.7_checksums.txt asset at
# https://github.com/trufflesecurity/trufflehog/releases/download/v3.99.7/trufflehog_3.99.7_checksums.txt
RUN set -eu; \
    TRUFFLEHOG_VERSION='v3.99.7'; \
    case "$TARGETARCH" in \
      amd64) TRUFFLEHOG_SHA256='bdbea0508e439b144f49de14e775908de5f902f3d14ea7ae8354bae72b0b72ef' ;; \
      arm64) TRUFFLEHOG_SHA256='3060f7c9f18c70afdc432984cacabdd1e9103729b5d5fee7fb6755a90d1c59d4' ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    ARCHIVE="trufflehog_${TRUFFLEHOG_VERSION#v}_linux_${TARGETARCH}.tar.gz"; \
    curl -sSfL --retry 5 --retry-all-errors --retry-delay 5 -o "/tmp/${ARCHIVE}" \
      "https://github.com/trufflesecurity/trufflehog/releases/download/${TRUFFLEHOG_VERSION}/${ARCHIVE}"; \
    printf '%s  /tmp/%s\n' "${TRUFFLEHOG_SHA256}" "${ARCHIVE}" | sha256sum -c -; \
    tar -xzf "/tmp/${ARCHIVE}" -C /tmp trufflehog; \
    install -m 0755 /tmp/trufflehog /usr/local/bin/trufflehog; \
    rm -f "/tmp/${ARCHIVE}" /tmp/trufflehog; \
    trufflehog --version

# Claude Code — exempt from this repo's pin-and-cooldown rule (every other
# tool below still follows it; see dependency-pin-check.yml). Founder
# decision 2026-10-01 (Issue #4473): Claude Code ships several releases a
# week, so the standard 3-day cooldown (refresh-pins' cooldown-policy.md)
# almost always lags what's actually shipping -- on 2026-10-01, 2.1.285 was
# held until 2026-10-02 while 2.1.286 had already shipped. Each lag cost a
# bump story and a review for no supply-chain benefit. The image installs
# npm's `stable` dist-tag at build time instead: `stable`, not `latest` --
# `latest` is npm's most-recently-published tag and can sit ahead of general
# availability, while `stable` is the vetted-rollout tag the CLI's own
# auto-updater follows. CLAUDE_CODE_VERSION_OVERRIDE pins one exact release
# when that's needed (holding back a bad release, reproducing a past build);
# empty (the default) always resolves `stable` fresh at build time. The name
# deliberately does not match discover-pins.py's old `CLAUDE_CODE_VERSION`
# pin pattern -- this tool is no longer pin-tracked, by design.
#
# The resolved version is stamped as the `cfgms.claude_code_version` image
# label by the `docker build --build-arg CLAUDE_CODE_VERSION_OVERRIDE=...
# --label cfgms.claude_code_version=...` invocation in
# .claude/commands/agent-setup.md and .claude/tooling/scripts/agent-dispatch.sh (the
# same place that already stamps `cfgms.build_inputs_hash`), so any run can
# still be traced to an exact Claude Code version even though none is pinned
# in this file. `agent-dispatch.sh health-check` prints it.
ARG CLAUDE_CODE_VERSION_OVERRIDE=
RUN set -eu; \
    if [ -n "${CLAUDE_CODE_VERSION_OVERRIDE}" ]; then \
      npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION_OVERRIDE}"; \
    else \
      npm install -g "@anthropic-ai/claude-code@stable"; \
    fi

# Codex CLI — exempt from this file's pin-and-cooldown policy, like Claude
# Code above (founder decision 2026-10-13, Issue #4969). Codex is the
# security review harness's subscription lane and the account-side model list
# changes often, so a stale CLI can lag what the account serves; a
# hand-maintained pin and its bump stories cost more than they protect. The
# image installs npm's `latest` dist-tag at build time -- `latest`, not
# `stable`, because Codex publishes no `stable` tag (alphas are published
# under `alpha`, so `latest` is the release channel).
# CODEX_CLI_VERSION_OVERRIDE pins one exact release when that's needed
# (holding back a bad release, reproducing a past build); empty (the default)
# resolves `latest` fresh at build time. The resolved version is stamped as
# the `cfgms.codex_version` image label by the build invocations in
# .claude/commands/agent-setup.md and .claude/tooling/scripts/agent-dispatch.sh, and
# `agent-dispatch.sh health-check` prints the installed codex version.
# This is the second subscription agent harness the security review harness
# dispatches (Issue #3935, epic #3927) — `codex_lane.py` invokes this binary
# as a subprocess, authenticated by the operator's own `~/.codex/auth.json`
# session (`agent-dispatch.sh launch-investigator --harness codex`), never an
# OS-keychain API key.
ARG CODEX_CLI_VERSION_OVERRIDE=
RUN set -eu; \
    if [ -n "${CODEX_CLI_VERSION_OVERRIDE}" ]; then \
      npm install -g "@openai/codex@${CODEX_CLI_VERSION_OVERRIDE}"; \
    else \
      npm install -g "@openai/codex@latest"; \
    fi

# OpenCode CLI — pinned, never @latest (same supply-chain rule as every
# other pinned tool here; see dependency-pin-check.yml. Claude Code and Codex
# above are the exemptions -- see their own comment blocks). This is the third
# subscription agent harness the security review harness dispatches (Issue
# #3936, epic #3927) — `opencode_lane.py` invokes this binary as a
# subprocess, authenticated by the operator's own
# `~/.local/share/opencode/auth.json` OpenCode Zen account session
# (`agent-dispatch.sh launch-investigator --harness opencode`), never an
# OS-keychain API key. The npm package is `opencode-ai`, confirmed against
# the package actually installed for this story (its own package.json
# declares `"bin": {"opencode": "./bin/opencode.exe"}`).
ARG OPENCODE_CLI_VERSION=1.18.29
RUN npm install -g "opencode-ai@${OPENCODE_CLI_VERSION}"

# Ollama CLI — pinned, never @latest (same supply-chain rule as OpenCode
# above; Claude Code and Codex above are the exemptions -- see their own
# comment blocks). This pin is intentionally NOT tracked by
# dependency-pin-check.yml -- that workflow's freshness checks are
# hand-written per tool and adding one is out of scope for the story that
# introduced this pin (Issue #3976). This is the fourth subscription agent
# harness the security review harness dispatches (Issue #3976, epic
# #3975) — `ollama_lane.py` invokes this binary as a subprocess,
# authenticated by the operator's own `~/.ollama/id_ed25519` `ollama
# signin` session keypair (`agent-dispatch.sh launch-investigator --harness
# ollama`), never an API key.
#
# Unlike the three npm-installed harnesses above, there is no client-only
# release asset: the Linux release tarballs (`ollama-linux-<arch>.tar.zst`)
# bundle the CLI/daemon binary (`bin/ollama`, ~38MB) together with a GPU
# runner directory (CUDA/ggml inference libraries, ~4.5GB) in one archive.
# This story is Cloud-only (see the issue's "Out of Scope: Local
# (non-`:cloud`) Ollama models") and needs only the CLI/daemon binary, so
# this step downloads the full archive, verifies its SHA-256 against a
# pinned value (the checksum source is `sha256sum.txt`, the direct analogue
# of Trivy's `trivy_<ver>_checksums.txt` above), and extracts ONLY
# `bin/ollama` — the GPU runner directory is never extracted, never
# copied, never referenced. Everything happens in one RUN so the ~1.4GB
# archive never becomes its own image layer; the final image gains only the
# ~38MB client binary.
#
# Per-architecture checksums from the `sha256sum.txt` release asset at
# https://github.com/ollama/ollama/releases/download/v<ver>/sha256sum.txt
#
# The ~1.4GB download resumes after a connection reset: `-C -` continues
# the partial file, curl retries within one call, and the loop starts a new
# call (which resumes from the file's size) up to 5 times. The SHA-256 check
# still runs on the finished file, so a bad resume fails the build.
ARG OLLAMA_CLI_VERSION=0.33.3
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) OLLAMA_ARCH='amd64'; OLLAMA_SHA256='c13cea8f3389db4145f8a6cb88d1747242a48639d7c13e3bda7c1ebdc6eebb2f' ;; \
      arm64) OLLAMA_ARCH='arm64'; OLLAMA_SHA256='4425a112af999ae6572c1ce211fbabeaca7bab23ed5860972acdfc0cc2358420' ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    ARCHIVE="ollama-linux-${OLLAMA_ARCH}.tar.zst"; \
    attempt=1; \
    until curl -sSfL --retry 5 --retry-all-errors --retry-delay 5 -C - -o "/tmp/${ARCHIVE}" \
      "https://github.com/ollama/ollama/releases/download/v${OLLAMA_CLI_VERSION}/${ARCHIVE}"; do \
      if [ "$attempt" -ge 5 ]; then echo "ollama download failed after ${attempt} attempts" >&2; exit 1; fi; \
      attempt=$((attempt + 1)); \
      sleep 10; \
    done; \
    printf '%s  /tmp/%s\n' "${OLLAMA_SHA256}" "${ARCHIVE}" | sha256sum -c -; \
    zstd -dc "/tmp/${ARCHIVE}" | tar -xf - -C /tmp bin/ollama; \
    install -m 0755 /tmp/bin/ollama /usr/local/bin/ollama; \
    rm -rf "/tmp/${ARCHIVE}" /tmp/bin

# Non-root agent user with NO privilege escalation path of any kind -- no
# sudoers entry, no setuid/setcap grant on iptables/dnsmasq (Issue #4343). A
# prompt-injected agent process cannot touch its own egress restriction
# because there is nothing in its reach that would let it: every entrypoint
# (entrypoint.sh, setup-env.sh, investigator-entrypoint.sh) runs the firewall
# setup as root BEFORE dropping to this user via `runuser`, and that drop is
# one-way for the life of the container. The three harness credential
# directories below (.claude/.ollama/.codex) are pre-created agent-owned so a
# later `docker run -v <host-file>:<this-dir>/<file>:ro` (agent-dispatch.sh)
# lands in an already-writable directory: Docker creates a missing bind-mount
# parent as root:root 755, and each harness needs to write other state
# (session/history files, not the mounted credential itself) alongside the
# mount. Confirmed against codex 0.153.4, which fails every step closed with
# "Permission denied (os error 13)" before any network call when ~/.codex is
# root-owned (Issue #4004).
RUN useradd -m -s /bin/bash agent \
    && mkdir -p /persist && chown agent:agent /persist \
    && mkdir -p /home/agent/.cache/go-build /home/agent/go/pkg/mod \
    && chown -R agent:agent /home/agent/.cache /home/agent/go \
    && mkdir -p /home/agent/.claude && chown agent:agent /home/agent/.claude \
    && mkdir -p /home/agent/.ollama && chown agent:agent /home/agent/.ollama \
    && mkdir -p /home/agent/.codex && chown agent:agent /home/agent/.codex

# Pre-download Trivy vulnerability DB (avoids runtime download behind firewall)
RUN trivy fs --download-db-only --cache-dir /home/agent/.cache/trivy 2>/dev/null || true
RUN chown -R agent:agent /home/agent/.cache

# Pre-cache Go modules from the project — download as root, then copy to agent
# user's GOPATH so modules are available without the named volume on first run.
#
# `cp -rT` (not plain `cp -r`): the destination is created empty above, so a
# bare `cp -r SRC DEST` copies SRC *into* DEST and the whole cache lands one
# level too deep at /home/agent/go/pkg/mod/mod/ — invisible to the runtime
# GOMODCACHE set below, so every dispatched agent silently re-downloaded all
# modules from the network. -T treats DEST as the target itself.
#
# The GOPROXY=off re-download is the regression gate: it resolves the module
# graph as the runtime user, at the runtime GOMODCACHE, with the network
# refused. A misplaced or unreadable cache fails the build here instead of
# degrading every dispatch.
WORKDIR /tmp/modcache
COPY go.mod go.sum ./
RUN go mod download \
    && cp -rT "$(go env GOPATH)/pkg/mod" /home/agent/go/pkg/mod \
    && chown -R agent:agent /home/agent/go/pkg/mod \
    && test ! -d /home/agent/go/pkg/mod/mod \
    && su agent -c 'cd /tmp/modcache \
         && GOMODCACHE=/home/agent/go/pkg/mod GOFLAGS=-modcacherw GOPROXY=off \
            go mod download' \
    && rm go.mod go.sum
WORKDIR /

# Pre-warm the npm cache so per-agent `npm ci` in web/ resolves tarballs from the
# warm cache instead of a cold registry pull each dispatch — same rationale as the
# Go module / Trivy DB pre-caches above. We keep the CACHE (~/.npm), not
# node_modules: /workspace is bind-mounted at runtime and the checked-out lockfile
# may differ, so `npm ci` must re-resolve — but it pulls unchanged tarballs from
# the integrity-hash-keyed cache offline and only fetches genuinely-new deps from
# the registry (npmjs.org is allowlisted in dnsmasq-allowlist.conf).
COPY web/package.json web/package-lock.json /tmp/webcache/
RUN chown -R agent:agent /tmp/webcache \
    && su agent -c 'cd /tmp/webcache && npm ci --no-audit --no-fund' \
    && rm -rf /tmp/webcache

# CLI_BINARY=cfg — install cfg CLI built in the builder stage above.
# The builder stage is discarded; only the binary is copied to this layer.
COPY --from=cfg-builder /usr/local/bin/cfg /usr/local/bin/cfg

# Copy container scripts and DNS allowlist. The allowlist is split into a
# base file (everything that is not a model provider) plus per-harness
# fragments under dnsmasq-allowlist.d/ -- init-firewall.sh loads the base
# plus exactly one fragment, selected by the launcher-supplied harness
# (Issue #3932, epic #3927's per-harness egress isolation). This closes the
# one real cross-harness bleed in the single-investigator-image model: every
# container previously resolved every provider's domain regardless of which
# one it authenticated to.
COPY .claude/tooling/devcontainer/init-firewall.sh /usr/local/bin/init-firewall.sh
COPY .claude/tooling/devcontainer/scripts/setup-env.sh /usr/local/bin/setup-env.sh
COPY .claude/tooling/devcontainer/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY .claude/tooling/devcontainer/agent-context.sh /usr/local/bin/agent-context.sh
COPY .claude/tooling/devcontainer/dnsmasq-allowlist-base.conf /etc/dnsmasq-allowlist-base.conf
COPY .claude/tooling/devcontainer/dnsmasq-allowlist.d/ /etc/dnsmasq-allowlist.d/
RUN chmod +x /usr/local/bin/init-firewall.sh /usr/local/bin/setup-env.sh /usr/local/bin/entrypoint.sh

# FSM harness (scripts/fsm/DESIGN.md §7, §8): the agent-session and validator
# entrypoints and the prompt templates are baked into the image, never read
# from a workspace or a candidate tree. scripts/fsm/agent_session.py and
# scripts/fsm/validator.py launch containers with `--entrypoint` set to these
# paths; the image's default ENTRYPOINT below is unchanged.
COPY .claude/tooling/devcontainer/fsm-agent-entrypoint.sh /usr/local/bin/fsm-agent-entrypoint.sh
COPY .claude/tooling/devcontainer/fsm-validate-entrypoint.sh /usr/local/bin/fsm-validate-entrypoint.sh
COPY .claude/tooling/devcontainer/fsm-validate-make-shell.sh /usr/local/bin/fsm-validate-make-shell.sh
COPY .claude/tooling/devcontainer/fsm-validate-timing.mk /usr/local/share/cfgms-agent/fsm/fsm-validate-timing.mk
COPY .claude/tooling/devcontainer/fsm/prompts/ /usr/local/share/cfgms-agent/fsm/prompts/
RUN chmod 0755 /usr/local/bin/fsm-agent-entrypoint.sh /usr/local/bin/fsm-validate-entrypoint.sh \
    /usr/local/bin/fsm-validate-make-shell.sh \
    && chmod -R a+rX,go-w /usr/local/share/cfgms-agent/fsm

# FSM `epic` mode: the owner container's entrypoint (it waits), the script
# that runs one owner turn, the command the owner hands a slice over with, and
# the command that runs the cheap checks of the validator before it (slice-check).
# scripts/fsm/owner_session.py names these paths.
COPY .claude/tooling/devcontainer/fsm-owner-entrypoint.sh /usr/local/bin/fsm-owner-entrypoint.sh
COPY .claude/tooling/devcontainer/fsm-owner-turn.sh /usr/local/bin/fsm-owner-turn.sh
COPY .claude/tooling/devcontainer/fsm/slice-submit /usr/local/bin/slice-submit
COPY .claude/tooling/devcontainer/fsm/slice-check /usr/local/bin/slice-check
COPY .claude/tooling/devcontainer/fsm/owner-wait /usr/local/bin/owner-wait
RUN chmod 0755 /usr/local/bin/fsm-owner-entrypoint.sh /usr/local/bin/fsm-owner-turn.sh \
    /usr/local/bin/slice-submit /usr/local/bin/slice-check /usr/local/bin/owner-wait

# Token reporter (Issue #3028/#3041) — baked into the harness so accounting is a
# property of the image, never of the branch under dispatch/review. A PR branch
# that predates this reporter (or edits/deletes it) must not disable its own
# telemetry. The review dispatch path additionally bind-mounts .claude/tooling/metrics
# fresh from the host at runtime (see agent-dispatch.sh review-pr), the same
# no-rebuild-required pattern already used for review-entrypoint.sh. Dev, fix
# and resolve sessions run under the FSM supervisor, which runs this reporter
# on the host over a copy of each session dir; the baked copy serves the
# containers that report from inside.
COPY .claude/tooling/metrics/token_report.py .claude/tooling/metrics/pricing.json /usr/local/share/cfgms-metrics/

# Per-segment model routing (Issue #3030) — same rule as the reporter above:
# baked into the harness so the model an agent runs on is a property of the
# image, never of the branch under dispatch/review. Reading this from
# /workspace would let a PR branch select the model of the acceptance reviewer
# deciding whether that branch merges (self-weakening of a merge gate), and dev
# and fix agents consume untrusted issue/PR text. The dispatch paths additionally
# bind-mount the harness checkout's copy over this path at runtime
# (agent-dispatch.sh) so routing edits need no image rebuild.
COPY .claude/model-routing.yaml /usr/local/share/cfgms-agent/model-routing.yaml

# Agent environment — 4GB RAM is sufficient for go test/build + Claude API calls
ENV CFGMS_AGENT_MODE=true
ENV TRIVY_CACHE_DIR=/home/agent/.cache/trivy
ENV GOMODCACHE=/home/agent/go/pkg/mod
ENV GOFLAGS=-modcacherw

# === uv (Python package installer) ===
# Used at BUILD time by the security-review scanner toolchain below to build
# the hash-pinned semgrep virtualenv. Nothing uses uv at RUNTIME, so no
# pypi/astral egress is added to the container firewall.
#
# uv/uvx — pinned release binary + SHA-256 (same supply-chain pattern as trivy).
# Per-architecture checksums from <artifact>.tar.gz.sha256 release asset at
# https://github.com/astral-sh/uv/releases/download/<ver>/<artifact>.tar.gz.sha256
# The tarball extracts to a directory named after the artifact triple, so the
# install paths use the resolved triple variable.
RUN set -eu; \
    UV_VERSION='0.11.24'; \
    case "$TARGETARCH" in \
      amd64) UV_TRIPLE='x86_64-unknown-linux-gnu';  UV_SHA256='5ce1ad074a78f96c5c8122088bb85a12eb282195bc1453151a48762e4fc31fed' ;; \
      arm64) UV_TRIPLE='aarch64-unknown-linux-gnu'; UV_SHA256='e22c66d36a0098b17cff80a8647e0b8c58202af899d4e9eb820fc7ad126435a1' ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    ARTIFACT="uv-${UV_TRIPLE}.tar.gz"; \
    curl -sSfL --retry 5 --retry-all-errors --retry-delay 5 -o /tmp/uv.tgz \
      "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/${ARTIFACT}"; \
    printf '%s  /tmp/uv.tgz\n' "${UV_SHA256}" | sha256sum -c -; \
    tar -xzf /tmp/uv.tgz -C /tmp; \
    install -m 0755 "/tmp/uv-${UV_TRIPLE}/uv"  /usr/local/bin/uv; \
    install -m 0755 "/tmp/uv-${UV_TRIPLE}/uvx" /usr/local/bin/uvx; \
    rm -rf /tmp/uv.tgz "/tmp/uv-${UV_TRIPLE}"

# Defense-in-depth: keep any stray uv invocation offline behind the firewall.
ENV UV_OFFLINE=1

# === Security-review scanner toolchain (Issue #3982, epic #3975) ===
# Image-OWNED tools, configs and rules the finder lanes run over an UNTRUSTED
# snapshot mounted read-only at /workspace, next to a live subscription
# credential. Nothing under /workspace is ever loaded as code: eslint runs
# with `--no-config-lookup --config /opt/cfgms-scanner/eslint.config.js`
# against these node_modules (never the audited project's), semgrep reads
# only the rule files installed here, and every argv is a constant from
# .claude/tooling/security-review/lanes/scan_profiles.py. rg, gosec and
# staticcheck are already installed above and are NOT reinstalled.
#
# All three pins below are intentionally NOT tracked by
# dependency-pin-check.yml (same status as the Ollama CLI pin above): its
# freshness checks are hand-written per tool and adding them is outside
# this story. Refresh: bump the versions in .claude/tooling/devcontainer/scanner/, regenerate
# the lockfile / hashed requirements as their headers describe, rebuild.
#
# ESLint + plugins: exact versions from .claude/tooling/devcontainer/scanner/package.json,
# integrity-pinned by its package-lock.json (`npm ci` refuses a mismatch);
# `--ignore-scripts` so no dependency lifecycle script runs at build.
COPY .claude/tooling/devcontainer/scanner/package.json .claude/tooling/devcontainer/scanner/package-lock.json /opt/cfgms-scanner/
WORKDIR /opt/cfgms-scanner
RUN npm ci --ignore-scripts --no-audit --no-fund \
    && test -f /opt/cfgms-scanner/node_modules/eslint/bin/eslint.js
WORKDIR /
COPY .claude/tooling/devcontainer/scanner/eslint.config.js /opt/cfgms-scanner/eslint.config.js

# semgrep: hash-pinned wheel closure (.claude/tooling/devcontainer/scanner/semgrep-requirements.txt,
# `--require-hashes` rejects any artifact whose sha256 is not listed) into a
# private virtualenv on the system Python. Network is needed only here, at
# build time; the runner sets SEMGREP_SEND_METRICS=off and every profile
# passes --metrics=off --disable-version-check, so nothing phones home later.
ARG SEMGREP_VERSION=1.179.0
COPY .claude/tooling/devcontainer/scanner/semgrep-requirements.txt /opt/cfgms-scanner/semgrep-requirements.txt
RUN grep -q "^semgrep==${SEMGREP_VERSION} " /opt/cfgms-scanner/semgrep-requirements.txt \
    && UV_OFFLINE=0 uv venv --python /usr/bin/python3 /opt/cfgms-scanner/venv \
    && UV_OFFLINE=0 uv pip install --python /opt/cfgms-scanner/venv/bin/python \
         --require-hashes --no-cache -r /opt/cfgms-scanner/semgrep-requirements.txt \
    && /opt/cfgms-scanner/venv/bin/semgrep --version

# semgrep rules: the curated upstream Go + TS/React security rules are fetched
# at the commit pinned in semgrep/upstream/SOURCE and verified file-by-file
# against the sha256 recorded there (fetch-semgrep-rules.sh fails the build on
# any mismatch); the CFGMS project rules are copied from the repository.
COPY .claude/tooling/devcontainer/scanner/semgrep/upstream/SOURCE /tmp/semgrep-upstream-SOURCE
COPY .claude/tooling/devcontainer/scanner/fetch-semgrep-rules.sh /usr/local/bin/fetch-semgrep-rules.sh
RUN chmod 0755 /usr/local/bin/fetch-semgrep-rules.sh \
    && /usr/local/bin/fetch-semgrep-rules.sh /tmp/semgrep-upstream-SOURCE /opt/cfgms-scanner/semgrep/upstream \
    && rm -f /tmp/semgrep-upstream-SOURCE
COPY .claude/tooling/devcontainer/scanner/semgrep/cfgms/ /opt/cfgms-scanner/semgrep/cfgms/
# Validate every rule file parses at build time, offline, so a broken rule
# fails the build rather than silently producing an empty scan later.
RUN SEMGREP_SEND_METRICS=off /opt/cfgms-scanner/venv/bin/semgrep --validate --metrics=off --disable-version-check \
      --config /opt/cfgms-scanner/semgrep/upstream/go \
      --config /opt/cfgms-scanner/semgrep/upstream/typescript \
      --config /opt/cfgms-scanner/semgrep/cfgms/go \
      --config /opt/cfgms-scanner/semgrep/cfgms/typescript
# Read-only for the agent user; the runner never writes here.
RUN chmod -R a+rX /opt/cfgms-scanner

# Not a long-running service; health checks are not applicable for on-demand
# agent containers. HEALTHCHECK NONE suppresses the Trivy DS-0026 advisory.
HEALTHCHECK NONE

# Stay root at container start (Issue #4343): entrypoint.sh's first action is
# always to run the egress firewall setup as root and then drop to `agent` via
# `runuser` for everything else -- one-way, for the life of the container.
# `agent` has no sudoers entry and no path back to root, so this is the ONLY
# place root code ever runs, and it runs before any dispatch-supplied content
# (issue/PR body, prompt) has been read.
#
# Trivy DS-0002 ("last USER command in Dockerfile should not be root") is
# suppressed deliberately, in-file, the same way HEALTHCHECK NONE above
# suppresses DS-0026. The check's premise is that the container's workload runs
# as root; here it does not. Every entrypoint in this image
# (entrypoint.sh, scripts/review-entrypoint.sh, scripts/investigator-entrypoint.sh,
# scripts/setup-env.sh) re-execs itself under `runuser -u agent` as its first
# action, so root exists only for the few hundred milliseconds it takes to
# install the egress firewall -- the one thing that MUST happen outside the
# agent's reach. The alternative the check would push us to (final `USER agent`
# plus a sudoers/setcap grant over iptables) is the exact configuration this
# story removed: it hands the agent the ability to tear down its own egress
# restriction. Non-root is enforced here by the entrypoints, and a caller that
# overrides the entrypoint and reaches setup-env.sh as `agent` fails closed
# rather than running unfirewalled (see scripts/setup-env.sh).
#trivy:ignore:DS-0002
USER root
WORKDIR /workspace
ENTRYPOINT ["entrypoint.sh"]
