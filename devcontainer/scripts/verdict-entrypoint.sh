#!/usr/bin/env bash
# verdict-entrypoint.sh -- the container of agent-dispatch.sh beside-review.
#
# A model on another provider reviews one PR head and its answer is only
# RECORDED (Claude's verdict decides every merge). The container has:
#   - no GitHub token, no lease, no Claude credential, no .git folder
#   - the source at the PR head, read-only, at /snapshot
#   - the review input (diff, claim, criteria, checks), read-only, at /review-input
#   - one writable folder, /verdict-out, for the answer
#   - network only to the provider's hosts (below); for agy NO network at all
#   - for agy: dummy login files (no real token), the host's agy binary
#     read-only, a CA certificate of this run, and the socket of the host proxy
# Mounted at run time; not baked into cfg-agent:latest.
#
# EGRESS. The same idea as CFGMS_REVIEW_EGRESS=model-only in
# review-entrypoint.sh (the tokenless Dependabot reviewer), with the provider's
# hosts instead of api.anthropic.com. As root, before anything else:
#   - dnsmasq gets the mounted model-only base (options, no domain) and the
#     mounted provider fragment, which may hold only `server=/<host>/9.9.9.9`
#     lines. Any other name (github.com) does not resolve.
#   - the blanket tcp/443 ACCEPT is replaced by one ACCEPT per IPv4 address the
#     allowed hosts resolve to now. If an address changes during the run, the
#     call fails and the run is NO_VERDICT.
#   - outbound DNS to 9.9.9.9 is allowed only for dnsmasq's own uid.
#   - IPv6 output is dropped or IPv6 is off.
# review-entrypoint.sh holds the same checks for one host; it is not changed
# here because the Dependabot reviewer has its own suite. A change to one of
# the two must be looked at in the other.
#
# Then the process drops to `agent` (runuser, one way), starts the provider
# daemon, and runs verdict_agent.py. The provider key pair is a copy owned by
# the host user, which is `agent` in here (beside_review.py provider_mounts), so
# no group is needed to read it. The process refuses to run as any user but
# root (first step) or as `agent` after that step.
set -euo pipefail

FRAG_FILE_RE='^server=/[a-z0-9]([a-z0-9.-]*[a-z0-9])?/9\.9\.9\.9$'

verdict_hosts() {
    # prints the allowed hosts from the fragment; fails when it holds anything else
    local frag="$1" line n=0
    [[ -f "$frag" ]] || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ -z "${line//[[:space:]]/}" || "$line" =~ ^[[:space:]]*# ]] && continue
        if [[ ! "$line" =~ $FRAG_FILE_RE ]]; then
            return 1
        fi
        line="${line#server=/}"
        printf '%s\n' "${line%%/*}"
        n=$((n + 1))
    done < "$frag"
    [[ "$n" -ge 1 ]]
}

verdict_firewall() {
    local base="${CFGMS_TEST_VERDICT_BASE_CONF:-/etc/cfgms-egress/verdict-base.conf}"
    local frag_dir="${CFGMS_TEST_VERDICT_FRAGMENT_DIR:-/etc/cfgms-egress/verdict.d}"
    local frag="${frag_dir}/${CFGMS_VERDICT_PROVIDER}.conf" hosts host ips ip all_ips=""
    if [[ ! -f "$base" ]] || grep -qE '^[[:space:]]*(server|address)=' "$base"; then
        echo "ERROR: verdict egress needs ${base} with no server= or address= line; refusing to start" >&2
        return 1
    fi
    if ! hosts=$(verdict_hosts "$frag"); then
        echo "ERROR: verdict egress needs ${frag} with only server=/<host>/9.9.9.9 lines; refusing to start" >&2
        return 1
    fi
    CFGMS_SECURITY_REVIEW_HARNESS="$CFGMS_VERDICT_PROVIDER" CFGMS_TEST_DNSMASQ_BASE_CONF="$base" \
        CFGMS_TEST_DNSMASQ_FRAGMENT_DIR="$frag_dir" init-firewall.sh || return 1
    local github_a v6_rules
    github_a=$(dig @127.0.0.1 +short +time=2 +tries=1 github.com A 2>/dev/null || true)
    if grep -qE '^[0-9]+\.' <<<"$github_a"; then
        echo "ERROR: verdict egress did not apply (github.com resolves); refusing to start" >&2
        return 1
    fi
    for host in $hosts; do
        ips=$(dig @127.0.0.1 +short +time=3 +tries=2 "$host" A 2>/dev/null \
            | grep -E '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' | sort -u || true)
        if [[ -z "$ips" ]]; then
            echo "ERROR: ${host} does not resolve; refusing to start" >&2
            return 1
        fi
        all_ips+="${ips}"$'\n'
    done
    iptables -D OUTPUT -p tcp --dport 443 -j ACCEPT || return 1
    for ip in $(sort -u <<<"$all_ips"); do
        iptables -A OUTPUT -p tcp --dport 443 -d "${ip}/32" -j ACCEPT || return 1
    done
    if iptables -C OUTPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null; then
        echo "ERROR: the blanket tcp/443 ACCEPT is still there; refusing to start" >&2
        return 1
    fi
    local dns_uid proto
    dns_uid=$(ps -o uid= -C dnsmasq 2>/dev/null | tr -d ' ' | sort -u)
    if [[ ! "$dns_uid" =~ ^[0-9]+$ ]] || [[ "$dns_uid" == "$(id -u agent 2>/dev/null)" ]]; then
        echo "ERROR: cannot tell dnsmasq's uid (got '${dns_uid}'); refusing to start" >&2
        return 1
    fi
    for proto in udp tcp; do
        iptables -I OUTPUT 1 -p "$proto" --dport 53 -d 9.9.9.9 -m owner ! --uid-owner "$dns_uid" -j DROP || return 1
        if ! iptables -C OUTPUT -p "$proto" --dport 53 -d 9.9.9.9 -m owner ! --uid-owner "$dns_uid" -j DROP 2>/dev/null; then
            echo "ERROR: the ${proto}/53 owner rule did not apply; refusing to start" >&2
            return 1
        fi
    done
    v6_rules=$(ip6tables -S OUTPUT 2>/dev/null || true)
    if ! grep -qx -- '-P OUTPUT DROP' <<<"$v6_rules" \
       && [[ "$(cat "${CFGMS_TEST_DISABLE_IPV6:-/proc/sys/net/ipv6/conf/all/disable_ipv6}" 2>/dev/null)" != 1 ]]; then
        echo "ERROR: IPv6 output is neither dropped nor disabled; refusing to start" >&2
        return 1
    fi
    echo "  verdict egress: tcp/443 only to the ${CFGMS_VERDICT_PROVIDER} hosts ($(echo $hosts)); DNS out only for uid ${dns_uid}"
}

# agy: the container has NO network and NO real token. A forwarder (root, before
# the drop) passes 127.0.0.1:443 to the unix socket of the host proxy
# (scripts/beside_proxy.py), which holds the login. This refuses to start when
# the container has any network interface besides lo.
verdict_no_network_forwarder() {
    local nets
    nets=$(ls /sys/class/net 2>/dev/null | tr '\n' ' ')
    if [[ "$nets" != "lo " ]]; then
        echo "ERROR: agy needs --network=none, found interfaces '${nets}'; refusing to start" >&2
        return 1
    fi
    [[ -S "${CFGMS_VERDICT_PROXY_SOCKET:-/proxy/p.sock}" ]] || { echo "ERROR: no proxy socket; refusing to start" >&2; return 1; }
    python3 /opt/verdict/verdict_forward.py >/tmp/verdict-forward.log 2>&1 &
    local i
    for i in $(seq 1 50); do
        (exec 3<>/dev/tcp/127.0.0.1/443) 2>/dev/null && { echo "  verdict egress: none; 127.0.0.1:443 -> host proxy socket"; return 0; }
        sleep 0.1
    done
    echo "ERROR: the forwarder did not start; refusing to start" >&2
    return 1
}

# One-way drop to `agent`. CFGMS_VERDICT_DROPPED=1 tells the second run of this
# script that the firewall step above has been done as root; a run as any other
# user without it refuses to start (no firewall, no model call).
exec_as_agent() {
    exec runuser -u agent -- env CFGMS_VERDICT_DROPPED=1 "$@"
}

if [[ "${CFGMS_VERDICT_ENTRYPOINT_SOURCE_ONLY:-}" == "1" ]]; then
    return 0
fi

case "${CFGMS_VERDICT_PROVIDER:-}" in
    ollama|agy) ;;
    *) echo "ERROR: unknown CFGMS_VERDICT_PROVIDER '${CFGMS_VERDICT_PROVIDER:-}'; refusing to start" >&2; exit 1 ;;
esac

if [[ "$(id -u)" -eq 0 ]]; then
    # the container must hold no GitHub or Claude credential at all
    if [[ -n "${GH_TOKEN:-}${GITHUB_TOKEN:-}${CLAUDE_CODE_OAUTH_TOKEN:-}${ANTHROPIC_API_KEY:-}" ]]; then
        echo "ERROR: a GitHub or Claude credential is in the environment; refusing to start" >&2
        exit 1
    fi
    if [[ "$CFGMS_VERDICT_PROVIDER" == "agy" ]]; then
        verdict_no_network_forwarder || exit 1
    else
        verdict_firewall || exit 1
    fi
    exec_as_agent "$0" "$@"
elif [[ "${CFGMS_VERDICT_DROPPED:-}" != 1 ]]; then
    echo "ERROR: not started as root, so the egress firewall was not set up; refusing to start" >&2
    exit 1
fi

# Ollama is a daemon in this container. agy and Codex are commands the loop
# starts itself (verdict_cli.py); each needs its binary and its login copy,
# which the host mounted (agy: the binary and a private HOME with a copy of the
# login; Codex: a private CODEX_HOME with a copy of auth.json).
if [[ "$CFGMS_VERDICT_PROVIDER" == "ollama" ]]; then
    mkdir -p /tmp/ollama-models
    export OLLAMA_MODELS=/tmp/ollama-models
    ollama serve >/tmp/ollama-serve.log 2>&1 &
    OLLAMA_PID=$!
    cleanup() { kill "$OLLAMA_PID" 2>/dev/null || true; }
    trap cleanup EXIT

    ready=0
    for _ in $(seq 1 "${CFGMS_TEST_OLLAMA_READY_MAX_ATTEMPTS:-30}"); do
        if ollama list >/dev/null 2>&1; then ready=1; break; fi
        kill -0 "$OLLAMA_PID" 2>/dev/null || break
        sleep "${CFGMS_TEST_OLLAMA_READY_SLEEP_SECONDS:-1}"
    done
    if [[ "$ready" -ne 1 ]]; then
        printf 'daemon_not_ready' > "${CFGMS_VERDICT_OUT:-/verdict-out}/error.txt" 2>/dev/null || true
        echo "ERROR: ollama daemon did not become ready" >&2
        exit 1
    fi

elif [[ "$CFGMS_VERDICT_PROVIDER" == "agy" ]]; then
    if [[ ! -x "${CFGMS_VERDICT_AGY_BIN:-/usr/local/bin/agy}" ]]; then
        printf 'cli_missing' > "${CFGMS_VERDICT_OUT:-/verdict-out}/error.txt" 2>/dev/null || true
        echo "ERROR: the agy binary is not mounted; refusing to start" >&2
        exit 1
    fi
fi

set +e
python3 /opt/verdict/verdict_agent.py
rc=$?
set -e
exit "$rc"
