#!/usr/bin/env bash
# review-entrypoint.sh — runs the Acceptance Reviewer inside a headless
# cfg-agent container. Mounted into the container at runtime by
# agent-dispatch.sh review-pr; not baked into cfg-agent:latest, so changes
# here don't require an image rebuild.
#
# Reads the review prompt from /workspace/.acceptance-review-prompt.md
# (written by the host) and runs `claude -p` against it. Mirrors the
# credential-validation flow from .claude/tooling/devcontainer/entrypoint.sh so a stale
# OAuth token refreshes itself before the review starts.
#
# The Acceptance Reviewer agent definition (.claude/agents/acceptance-reviewer.md)
# does its own work — fetches PR diff, checks CI, posts the structured comment,
# enqueues for merge or applies pipeline:fix/blocked. This entrypoint just
# wires up the environment and hands off.

set -euo pipefail

# Root-then-drop (Issue #4343): agent-dispatch.sh review-pr launches this as
# the container's entrypoint with no `-u`, so it starts as root (see
# Dockerfile). `agent` carries no sudoers entry and no other escalation path,
# so the egress firewall must be set up here, as root, before this process
# re-execs itself as `agent` for everything else -- one-way, before reading
# any PR content. Must be the very first thing this script does.
#
# CFGMS_REVIEW_EGRESS=model-only (the tokenless reviewer of a Dependabot PR,
# which reads upstream text and so may be steered by it): the container
# reaches api.anthropic.com and nothing else.
#   - dnsmasq gets the mounted model-only base file (options, no domain) and
#     the mounted model-only fragment (api.anthropic.com only: no sentry.io,
#     no claude.ai). init-firewall.sh reads both paths from
#     CFGMS_TEST_DNSMASQ_BASE_CONF / CFGMS_TEST_DNSMASQ_FRAGMENT_DIR.
#   - Then, still root: a name outside the allowlist (github.com) must not
#     resolve, and the blanket tcp/443 ACCEPT is replaced by one ACCEPT per
#     IPv4 address api.anthropic.com resolves to now (iptables, no ipset in
#     the image). If those addresses change during the run, the review fails
#     and is counted as no verdict.
#   - Outbound DNS to 9.9.9.9 is allowed only for dnsmasq's own uid (read
#     from ps at run time; it runs as nobody in the image), so no other
#     process can tunnel data out through DNS.
#   - IPv6: ip6tables' OUTPUT policy must be DROP, or IPv6 disabled.
#   - claude's nonessential traffic, error reporting and telemetry are off.
# Everything here is in this mounted script, so it works on any image that
# has iptables, dig and dnsmasq (all baked). Any other value, or a file or
# check that is not as expected, refuses to start.
MODEL_API_HOST="api.anthropic.com"

model_only_firewall() {
    local base="${CFGMS_TEST_MODEL_ONLY_CONF:-/etc/cfgms-egress/model-only-base.conf}"
    local frag_dir="${CFGMS_TEST_MODEL_ONLY_FRAGMENT_DIR:-/etc/cfgms-egress/model-only.d}"
    local frag="${frag_dir}/claude.conf" allowed="server=/${MODEL_API_HOST}/9.9.9.9" ips ip
    if [[ ! -f "$base" ]] || grep -qE '^[[:space:]]*(server|address)=' "$base"; then
        echo "ERROR: model-only egress needs ${base} with no server= or address= line; refusing to start" >&2
        return 1
    fi
    if [[ ! -f "$frag" ]] || ! grep -qxF "$allowed" "$frag" \
       || grep -vE '^[[:space:]]*(#.*)?$' "$frag" | grep -vqxF "$allowed"; then
        echo "ERROR: model-only egress needs ${frag} with only '${allowed}'; refusing to start" >&2
        return 1
    fi
    CFGMS_SECURITY_REVIEW_HARNESS=claude CFGMS_TEST_DNSMASQ_BASE_CONF="$base" \
        CFGMS_TEST_DNSMASQ_FRAGMENT_DIR="$frag_dir" init-firewall.sh || return 1
    # Each check reads a command's whole output first and greps that: under
    # pipefail, `producer | grep -q` fails when grep exits on the first match
    # and the producer is killed by SIGPIPE writing the rest, which here would
    # pass a github.com that resolves and refuse a dropped IPv6 output.
    local github_a v6_rules
    github_a=$(dig @127.0.0.1 +short +time=2 +tries=1 github.com A 2>/dev/null || true)
    if grep -qE '^[0-9]+\.' <<<"$github_a"; then
        echo "ERROR: model-only egress did not apply (github.com resolves); refusing to start" >&2
        return 1
    fi
    ips=$(dig @127.0.0.1 +short +time=3 +tries=2 "$MODEL_API_HOST" A 2>/dev/null \
        | grep -E '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' | sort -u || true)
    if [[ -z "$ips" ]]; then
        echo "ERROR: ${MODEL_API_HOST} does not resolve; refusing to start" >&2
        return 1
    fi
    iptables -D OUTPUT -p tcp --dport 443 -j ACCEPT || return 1
    for ip in $ips; do
        iptables -A OUTPUT -p tcp --dport 443 -d "${ip}/32" -j ACCEPT || return 1
    done
    if iptables -C OUTPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null; then
        echo "ERROR: the blanket tcp/443 ACCEPT is still there; refusing to start" >&2
        return 1
    fi
    # DNS to the upstream only from dnsmasq itself (the agent resolves
    # through 127.0.0.1, which stays open).
    local dns_uid
    dns_uid=$(ps -o uid= -C dnsmasq 2>/dev/null | tr -d ' ' | sort -u)
    if [[ ! "$dns_uid" =~ ^[0-9]+$ ]] || [[ "$dns_uid" == "$(id -u agent 2>/dev/null)" ]]; then
        echo "ERROR: cannot tell dnsmasq's uid (got '${dns_uid}'); refusing to start" >&2
        return 1
    fi
    local proto
    for proto in udp tcp; do
        iptables -I OUTPUT 1 -p "$proto" --dport 53 -d 9.9.9.9 -m owner ! --uid-owner "$dns_uid" -j DROP || return 1
        if ! iptables -C OUTPUT -p "$proto" --dport 53 -d 9.9.9.9 -m owner ! --uid-owner "$dns_uid" -j DROP 2>/dev/null; then
            echo "ERROR: the ${proto}/53 owner rule did not apply; refusing to start" >&2
            return 1
        fi
    done
    # IPv6: nothing out, or no IPv6 at all
    v6_rules=$(ip6tables -S OUTPUT 2>/dev/null || true)
    if ! grep -qx -- '-P OUTPUT DROP' <<<"$v6_rules" \
       && [[ "$(cat "${CFGMS_TEST_DISABLE_IPV6:-/proc/sys/net/ipv6/conf/all/disable_ipv6}" 2>/dev/null)" != 1 ]]; then
        echo "ERROR: IPv6 output is neither dropped nor disabled; refusing to start" >&2
        return 1
    fi
    echo "  model-only egress: tcp/443 only to ${MODEL_API_HOST} ($(echo $ips)); DNS out only for uid ${dns_uid}"
}

if [[ "$(id -u)" -eq 0 ]]; then
    case "${CFGMS_REVIEW_EGRESS:-}" in
        "") init-firewall.sh ;;
        model-only)
            # The token leaves the environment first, before dnsmasq or any
            # other process starts, and reaches the agent side only as a
            # 0400 file in a 0700 folder of agent's that the agent side
            # reads into a shell variable and deletes. Only the claude
            # process gets it in its environment, so once claude exits no
            # process holds it in /proc/<pid>/environ.
            review_token="${CLAUDE_CODE_OAUTH_TOKEN:-}"
            unset CLAUDE_CODE_OAUTH_TOKEN
            model_only_firewall || exit 1
            if [[ -n "$review_token" ]]; then
                token_dir="${CFGMS_TEST_REVIEW_TOKEN_DIR:-/run/cfgms-review}"
                install -d -m 0700 -o agent -g agent "$token_dir" || exit 1
                (umask 077 && printf '%s' "$review_token" > "${token_dir}/token") || exit 1
                chown agent:agent "${token_dir}/token" && chmod 0400 "${token_dir}/token" || exit 1
            fi
            unset review_token
            export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 DISABLE_ERROR_REPORTING=1 DISABLE_TELEMETRY=1 ;;
        *)
            echo "ERROR: unknown CFGMS_REVIEW_EGRESS '${CFGMS_REVIEW_EGRESS}'; refusing to start" >&2
            exit 1 ;;
    esac
    exec runuser -u agent -- "$0" "$@"
fi

# Helper library for prompt context assembly, incl. ac_resolve_agent_model
# (Issue #3030). Layout differs between the source tree (this script lives
# under .claude/tooling/devcontainer/scripts/, agent-context.sh under .claude/tooling/devcontainer/) and the
# container (both flattened as siblings under /usr/local/bin/ — see Dockerfile
# COPY + the runtime -v mount in agent-dispatch.sh) — try the flattened path
# first since that's the hot path in production.
_AC_DIR="$(dirname "${BASH_SOURCE[0]}")"
if [[ -f "${_AC_DIR}/agent-context.sh" ]]; then
    source "${_AC_DIR}/agent-context.sh"
else
    source "${_AC_DIR}/../agent-context.sh"
fi

PROMPT_FILE="${CFGMS_TEST_REVIEW_PROMPT_FILE:-/workspace/.acceptance-review-prompt.md}"

# Harness scripts (Issue cfg-is/cfgms#5914). agent-dispatch.sh review-pr mounts
# the host checkout's scripts and pipeline.yaml read-only under
# /opt/cfgms-trusted. The PR clone's .claude/tooling submodule is deliberately
# never initialised (its commit would come from the PR's gitlink), so every
# script this entrypoint runs comes from the trusted copy, with no fallback to
# the workspace.
TRUSTED_SCRIPTS="/opt/cfgms-trusted/.claude/tooling/scripts"

# Distributed-lease release (multi-host cron coordination). agent-dispatch.sh
# review-pr acquired pr-<N> and passed it as CFGMS_LEASE_KEY; release it on exit
# so whichever cron host comes back first can pick up the next phase (fix on
# FAIL, or merge on PASS). TTL reclaim is the backstop if this container dies.
release_cfgms_lease() {
  [ -n "${CFGMS_LEASE_KEY:-}" ] || return 0
  [ -f "${TRUSTED_SCRIPTS}/pipeline-helper.sh" ] || return 0
  bash "${TRUSTED_SCRIPTS}/pipeline-helper.sh" lease-release "$CFGMS_LEASE_KEY" >/dev/null 2>&1 || true
}
trap release_cfgms_lease EXIT

# --- Phase 0: Environment setup ---

# Shared setup: firewall, credential symlinks, git config (idempotent).
setup-env.sh

# Model-only reviewer: the long-lived token only (no credentials file, whose
# refresh would need other hosts), and claude gets only the file tools it
# needs to read /review-input and write its verdict: no Bash, no web tools,
# no sub agents, no MCP server. It runs in --restricted mode, never with
# --dangerously-skip-permissions: file tools are confined to the prompt's
# folder plus /review-input and /review-verdict, user/project settings files
# are ignored, and anything that would need a prompt is denied. So it cannot
# plant a .pth file, a ~/.claude hook or a skill for a later step to run.
CLAUDE_TOOL_ARGS=()
CLAUDE_PERM_ARGS=(--dangerously-skip-permissions)
REVIEW_INPUT_DIR="${CFGMS_TEST_REVIEW_INPUT_DIR:-/review-input}"
REVIEW_VERDICT_DIR="${CFGMS_TEST_REVIEW_VERDICT_DIR:-/review-verdict}"
if [[ "${CFGMS_REVIEW_EGRESS:-}" == model-only ]]; then
    # The token is never in this process's environment (the root part took
    # it out): it is read from the root part's file into a shell variable
    # that is not exported, the file is deleted, and only the claude command
    # below gets it.
    if [[ -n "${CLAUDE_CODE_OAUTH_TOKEN+x}" ]]; then
        echo "ERROR: the model-only reviewer must not hold the token in its environment; refusing to start" >&2
        exit 1
    fi
    review_token_file="${CFGMS_TEST_REVIEW_TOKEN_DIR:-/run/cfgms-review}/token"
    CLAUDE_CODE_OAUTH_TOKEN=""
    if [[ -f "$review_token_file" ]]; then
        CLAUDE_CODE_OAUTH_TOKEN="$(<"$review_token_file")"
        rm -f "$review_token_file"
    fi
    if [[ -z "$CLAUDE_CODE_OAUTH_TOKEN" ]]; then
        echo "ERROR: the model-only reviewer runs only with the long-lived token (CLAUDE_CODE_OAUTH_TOKEN); refusing to start" >&2
        exit 1
    fi
    export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 DISABLE_ERROR_REPORTING=1 DISABLE_TELEMETRY=1
    CLAUDE_TOOL_ARGS=(--tools Read,Grep,Glob,Write
        --disallowedTools Bash,WebFetch,WebSearch,NotebookEdit,Task,Agent
        --strict-mcp-config
        --add-dir "$REVIEW_INPUT_DIR" "$REVIEW_VERDICT_DIR")
    CLAUDE_PERM_ARGS=(--restricted --permission-mode acceptEdits --permission-prompts none)
fi

# Verify credentials are available (hard fail for headless dispatch).
if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
    : # Long-lived token mode (Issue #4854): no credentials file is mounted
elif [ ! -f ~/.claude/.credentials.json ]; then
    echo "ERROR: No Claude credentials found at /persist/.credentials.json"
    echo "Run: /agent-setup creds on host to configure"
    exit 1
fi

# --- Phase 0b: Validate OAuth token (refresh if expiring) ---
if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
    # Long-lived token (Issue #4854): never refreshed, so no expiry check.
    echo "Auth: long-lived token"
else
TOKEN_REMAINING=$(python3 -I -c "
import json, time
d = json.load(open('$HOME/.claude/.credentials.json'))
exp_ms = d.get('claudeAiOauth', {}).get('expiresAt', 0)
print(int((exp_ms / 1000) - time.time()))" 2>/dev/null || echo "0")

if [ "$TOKEN_REMAINING" -lt 300 ] 2>/dev/null; then
    echo "OAuth token expired or expiring in <5min (${TOKEN_REMAINING}s remaining), refreshing..."
    # Run from outside /workspace: by this point /workspace is already a
    # checkout of the PR branch under review, and this call has nothing to do
    # with reviewing its content -- it exists purely to refresh the OAuth
    # token. Starting `claude` there anyway would let it pick up that branch's
    # own CLAUDE.md/hooks for no reason connected to the review itself (Issue
    # #4343); running from a neutral directory keeps this incidental call from
    # being an execution surface for whatever the checked-out branch contains.
    if (cd /tmp && claude -p 'ping' --dangerously-skip-permissions --model haiku >/dev/null 2>&1); then
        echo "OAuth token refreshed (persisted via symlink)"
    else
        echo "ERROR: OAuth token refresh failed — credentials may be expired"
        exit 1
    fi
else
    echo "OAuth token valid (${TOKEN_REMAINING}s remaining)"
fi
fi

# --- Phase 1: Run the review ---

if [ ! -f "$PROMPT_FILE" ]; then
    echo "ERROR: review prompt not found at ${PROMPT_FILE}"
    echo "agent-dispatch.sh review-pr should have written it before launch."
    exit 1
fi

PR_NUM=$(grep -oP 'pr:\K[0-9]+' "$PROMPT_FILE" | head -1 || echo "")
STORY_NUM=$(grep -oP 'story:\K[0-9]+' "$PROMPT_FILE" | head -1 || echo "")
ITEM_ID=$(grep -oP -- '--project-item \K\S+' "$PROMPT_FILE" | head -1 || echo "")
PROJECT_QUEUE="${TRUSTED_SCRIPTS}/project-queue.sh"
# Model/effort resolved from .claude/model-routing.yaml (Issue #3030) —
# see ac_resolve_agent_model in agent-context.sh.
mapfile -t RESOLVED_MODEL < <(ac_resolve_agent_model "acceptance-review")
AGENT_MODEL="${RESOLVED_MODEL[0]}"
AGENT_EFFORT="${RESOLVED_MODEL[1]}"
# What the log and the result manifest name is what claude gets: a level that
# is not one of the CLI's own is not passed, and reads "default" from here on.
EFFORT_ARGS=()
case "$AGENT_EFFORT" in
    low | medium | high | xhigh | max) EFFORT_ARGS=(--effort "$AGENT_EFFORT") ;;
    *)
        echo "WARN: ignoring unknown effort level '${AGENT_EFFORT}'" >&2
        AGENT_EFFORT="default"
        ;;
esac

echo "Starting Acceptance Reviewer (pr=${PR_NUM} story=${STORY_NUM} item=${ITEM_ID} model=${AGENT_MODEL} effort=${AGENT_EFFORT})..."

EXIT_CODE=0
PROMPT_CONTENT=$(cat "$PROMPT_FILE")
# Background Bash is killed when a headless turn ends (Issue #4178).
PROMPT_CONTENT+=$'\n\n'"${AC_HEADLESS_NO_BG_WAIT_RULE}"
if [[ "${CFGMS_REVIEW_EGRESS:-}" == model-only ]]; then
    # the working folder is the prompt's (/workspace: the prompt alone)
    cd "$(dirname "$PROMPT_FILE")"
fi
if [[ "${CFGMS_REVIEW_EGRESS:-}" == model-only ]]; then
    # the one process that gets the token in its environment
    CLAUDE_CODE_OAUTH_TOKEN="$CLAUDE_CODE_OAUTH_TOKEN" \
        claude "${CLAUDE_PERM_ARGS[@]}" "${CLAUDE_TOOL_ARGS[@]}" --model "$AGENT_MODEL" "${EFFORT_ARGS[@]}" -p "$PROMPT_CONTENT" || EXIT_CODE=$?
else
    claude "${CLAUDE_PERM_ARGS[@]}" "${CLAUDE_TOOL_ARGS[@]}" --model "$AGENT_MODEL" "${EFFORT_ARGS[@]}" -p "$PROMPT_CONTENT" || EXIT_CODE=$?
fi
# The session is over: nothing after this needs the token, and every later
# python runs isolated (-I: no user site, no PYTHON* env, no script folder on
# the path), so nothing the session wrote under $HOME runs with it. In
# model-only mode no process environment holds the token any more; in the
# other modes this shell's own environment still does (only its children
# lose it).
unset CLAUDE_CODE_OAUTH_TOKEN

# --- Phase 2: Failsafe project status reset ---
# The agent is instructed to update project status before exiting.
# If it didn't (crash, OOM, validation gap), the PO's cleanup-stale-reviews
# step handles detection via container-existence check. No label to strip —
# pipeline:reviewing label was decommissioned (Story #1482).
if [ -n "${ITEM_ID:-}" ] && [ -f "$PROJECT_QUEUE" ]; then
    # Ensure status is not left as "Reviewing" if review container exits without updating
    current_status=$(bash "$PROJECT_QUEUE" get-item "$ITEM_ID" 2>/dev/null | python3 -I -c "import json,sys; d=json.load(sys.stdin); print(d.get('status',''))" 2>/dev/null || true)
    if [ "${current_status:-}" = "Reviewing" ]; then
        echo "WARN: project status still Reviewing after review exit — resetting to In Progress (failsafe)"
        bash "$PROJECT_QUEUE" update-field "$ITEM_ID" status "In Progress" >/dev/null 2>&1 || true
    fi
fi

# --- Phase 3: Result summary ---

cat > /tmp/agent-result.json <<RESULT_EOF
{
  "mode": "review",
  "pr_num": ${PR_NUM:-null},
  "story_num": ${STORY_NUM:-null},
  "exit_code": ${EXIT_CODE},
  "model": "${AGENT_MODEL}",
  "effort": "${AGENT_EFFORT}",
  "timestamp": "$(date -Iseconds)"
}
RESULT_EOF

# --- Token accounting (Issue #3028, harness-sourced per #3041) ---
# Reviewers were previously unmeasured: the container is --rm, so its transcript
# and spend vanished on exit. Best-effort throughout; no telemetry failure may
# change the reviewer's exit code.
#
# The reporter resolves from the harness, never from /workspace (the PR branch
# under review) — a branch that predates, edits, or deletes the reporter must
# not be able to disable its own accounting. agent-dispatch.sh review-pr
# bind-mounts .claude/tooling/metrics from the host at runtime, the same no-rebuild
# pattern already used for this script and setup-env.sh; entrypoint.sh's own
# copy is baked into the image (see Dockerfile) as a fallback path. A failure
# to record usage must be loud (stdout WARN + an explicit usage_error marker
# in the manifest), never a silently-absent "usage" key.
CLAUDE_PROJECTS_DIR="${HOME}/.claude/projects"
TOKEN_REPORT="/usr/local/share/cfgms-metrics/token_report.py"

usage_status="ok"
if [ ! -f "$TOKEN_REPORT" ]; then
    usage_status="reporter_missing"
    echo "WARN: token reporter not found at ${TOKEN_REPORT} — result manifest carries no usage"
elif [ ! -d "$CLAUDE_PROJECTS_DIR" ]; then
    usage_status="no_projects_dir"
    echo "WARN: no persisted session directory at ${CLAUDE_PROJECTS_DIR} — result manifest carries no usage"
elif ! python3 -I "$TOKEN_REPORT" --projects-dir "$CLAUDE_PROJECTS_DIR" \
        --format totals --quiet > /tmp/agent-usage.json 2>/dev/null; then
    usage_status="reporter_failed"
    echo "WARN: token report failed — result manifest carries no usage"
fi

if [ "$usage_status" = "ok" ]; then
    if ! python3 -I - <<'USAGE_MERGE'
import json

with open("/tmp/agent-result.json") as handle:
    result = json.load(handle)
with open("/tmp/agent-usage.json") as handle:
    result["usage"] = json.load(handle)
with open("/tmp/agent-result.json", "w") as handle:
    json.dump(result, handle, indent=2)
USAGE_MERGE
    then
        usage_status="merge_failed"
        echo "WARN: could not merge token usage into result"
    fi
fi

if [ "$usage_status" != "ok" ]; then
    python3 -I - "$usage_status" <<'USAGE_MARK' || echo "WARN: could not write usage_error marker into result"
import json, sys

with open("/tmp/agent-result.json") as handle:
    result = json.load(handle)
result["usage"] = None
result["usage_error"] = sys.argv[1]
with open("/tmp/agent-result.json", "w") as handle:
    json.dump(result, handle, indent=2)
USAGE_MARK
fi

cp /tmp/agent-result.json "${CLAUDE_PROJECTS_DIR}/agent-result.json" 2>/dev/null || true

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "Acceptance Reviewer completed (pr=${PR_NUM})"
else
    echo "Acceptance Reviewer exited ${EXIT_CODE} (pr=${PR_NUM})"
fi

exit "$EXIT_CODE"
