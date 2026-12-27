#!/usr/bin/env bash
# Tests for the model-only egress of the tokenless Dependabot reviewer
# (CFGMS_REVIEW_EGRESS=model-only in review-entrypoint.sh): only
# api.anthropic.com resolves, tcp/443 reaches only its addresses, and claude
# runs in token mode with only the file tools.
#
#   1. review-entrypoint.sh's root branch, with `id`, `init-firewall.sh`,
#      `iptables`, `dig` and `runuser` stubbed on PATH: what init-firewall.sh
#      gets, the 443 rules that replace the blanket ACCEPT, the env handed to
#      the agent, and that each bad file or failed check refuses before the
#      drop to `agent`.
#   2. review-entrypoint.sh's agent branch (`id` says 1000, `setup-env.sh` and
#      `claude` stubbed): the claude flags and env in model-only mode, and
#      that it refuses without the long-lived token.
#   3. init-firewall.sh itself, with iptables/dnsmasq/pgrep/dig stubbed: the
#      two --conf-file arguments it passes dnsmasq in model-only mode, and
#      the one domain those files allow.
#   4. With real dnsmasq (installed in CI): GitHub, the Go proxy, npm,
#      sentry.io and claude.ai are REFUSED (no upstream needed for a REFUSED
#      answer); api.anthropic.com is not.
#
# Run: bash .claude/tooling/devcontainer/review-egress_test.sh
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../scripts/tests/lib-test-runtime.sh"

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENTRY="$DIR/scripts/review-entrypoint.sh"
MODEL_ONLY="$DIR/dnsmasq-allowlist-model-only.conf"
MODEL_FRAG_DIR="$DIR/dnsmasq-allowlist-model-only.d"
TMP="$(mktemp -d)"
DNSMASQ_PID=""
cleanup() {
  if [[ -n "$DNSMASQ_PID" ]] && kill -0 "$DNSMASQ_PID" 2>/dev/null; then kill "$DNSMASQ_PID"; fi
  rm -rf "$TMP"
}
trap cleanup EXIT
fail=0; ran=0
check() {  # check <description> <command string>
  ran=$((ran + 1))
  if eval "$2"; then printf '  ok    %s\n' "$1"; else
    printf '  FAIL  %s\n' "$1"; fail=$((fail + 1))
    if [[ "${DIAG_ON:-0}" == 1 ]]; then diag "$1"; fi
  fi
}

# --- 1. review-entrypoint.sh's root branch ----------------------------------
mkdir -p "$TMP/bin"
cat > "$TMP/bin/id" <<'STUB'
#!/usr/bin/env bash
[[ "${1:-}" == -u && "${2:-}" == agent ]] && { echo "${AGENT_UID:-1000}"; exit 0; }
[[ "${1:-}" == -u ]] && { echo "${FAKE_UID:-0}"; exit 0; }
echo agent
STUB
# ps -o uid= -C dnsmasq: PS_DNS_UID
cat > "$TMP/bin/ps" <<'STUB'
#!/usr/bin/env bash
printf '%b' "${PS_DNS_UID-  65534\n}"
STUB
# ip6tables -S OUTPUT: IP6_OUT, one write per line with a pause after the
# first (as the real tool writes), so a reader that stops at its first match
# makes this stand-in die of SIGPIPE every time instead of now and then
cat > "$TMP/bin/ip6tables" <<'STUB'
#!/usr/bin/env bash
first=1
while IFS= read -r line; do
  printf '%s\n' "$line"
  if (( first )); then first=0; /bin/sleep 0.2; fi
done < <(printf '%b' "${IP6_OUT--P OUTPUT DROP\n-A OUTPUT -o lo -j ACCEPT\n}")
STUB
cat > "$TMP/bin/init-firewall.sh" <<'STUB'
#!/usr/bin/env bash
echo "base=${CFGMS_TEST_DNSMASQ_BASE_CONF:-} frag=${CFGMS_TEST_DNSMASQ_FRAGMENT_DIR:-} harness=${CFGMS_SECURITY_REVIEW_HARNESS:-}" >> "$EGRESS_LOG"
echo "init-firewall token=${CLAUDE_CODE_OAUTH_TOKEN+in-env}" >> "$EGRESS_LOG"
exit "${FW_RC:-0}"
STUB
# dig: DIG_GITHUB / DIG_API are the A records it answers, one write per line
# with a pause after the first (see ip6tables)
cat > "$TMP/bin/dig" <<'STUB'
#!/usr/bin/env bash
case " $* " in
  *" github.com "*) ans="${DIG_GITHUB:-}" ;;
  *" api.anthropic.com "*) ans="${DIG_API:-}" ;;
  *) ans="" ;;
esac
first=1
while IFS= read -r line; do
  printf '%s\n' "$line"
  if (( first )); then first=0; /bin/sleep 0.2; fi
done < <(printf '%b' "$ans")
exit 0
STUB
# iptables: logs each call; -C (does the rule exist?) answers IPT_OWNER_CHECK_RC
# for an owner rule (default: there) and IPT_CHECK_RC otherwise (default: not)
cat > "$TMP/bin/iptables" <<'STUB'
#!/usr/bin/env bash
echo "iptables $*" >> "$EGRESS_LOG"
if [[ "${1:-}" == -C ]]; then
  [[ "$*" == *owner* ]] && exit "${IPT_OWNER_CHECK_RC:-0}"
  exit "${IPT_CHECK_RC:-1}"
fi
exit 0
STUB
cat > "$TMP/bin/runuser" <<'STUB'
#!/usr/bin/env bash
echo "runuser nonessential=${CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC:-} errors=${DISABLE_ERROR_REPORTING:-} telemetry=${DISABLE_TELEMETRY:-}" >> "$EGRESS_LOG"
echo "runuser token=${CLAUDE_CODE_OAUTH_TOKEN+in-env}" >> "$EGRESS_LOG"
exit 0
STUB
# install/chown: no root here, so make the folder and log the owner asked for
cat > "$TMP/bin/install" <<'STUB'
#!/usr/bin/env bash
echo "install $*" >> "$EGRESS_LOG"
mkdir -p "${@: -1}" && chmod 0700 "${@: -1}"
STUB
cat > "$TMP/bin/chown" <<'STUB'
#!/usr/bin/env bash
echo "chown $*" >> "$EGRESS_LOG"
STUB
chmod +x "$TMP/bin/"*
printf 'server=/api.anthropic.com/9.9.9.9\nserver=/sentry.io/9.9.9.9\n' > "$TMP/wide.conf"
mkdir -p "$TMP/frag-wide" "$TMP/frag-empty" "$TMP/frag-none"
cp "$TMP/wide.conf" "$TMP/frag-wide/claude.conf"
printf '# nothing\n' > "$TMP/frag-empty/claude.conf"
printf 'no-resolv\nserver=/github.com/9.9.9.9\n' > "$TMP/bad.conf"

# The entrypoint runs with an empty environment plus exactly the variables
# below (env -i), so nothing from the host or the CI runner reaches it or the
# stubs. A stub-control variable is passed only when the caller set it.
run_entry() {  # run_entry <CFGMS_REVIEW_EGRESS>; env overrides as VAR=value before the call; rc in $rc
  rm -rf "$TMP/egress.log" "$TMP/tokdir"
  rc=0
  local -a ctl=()
  local v
  for v in FW_RC IP6_OUT IPT_CHECK_RC IPT_OWNER_CHECK_RC PS_DNS_UID AGENT_UID FAKE_UID; do
    [[ -n "${!v+set}" ]] && ctl+=("$v=${!v}")
  done
  env -i PATH="$TMP/bin:$PATH" HOME="$TMP" LC_ALL=C EGRESS_LOG="$TMP/egress.log" CFGMS_REVIEW_EGRESS="$1" \
    CLAUDE_CODE_OAUTH_TOKEN="${ROOT_TOKEN:-tok-root-test}" CFGMS_TEST_REVIEW_TOKEN_DIR="$TMP/tokdir" \
    CFGMS_TEST_MODEL_ONLY_CONF="${BASE:-$MODEL_ONLY}" CFGMS_TEST_MODEL_ONLY_FRAGMENT_DIR="${FRAG:-$MODEL_FRAG_DIR}" \
    DIG_API="${DIG_API-160.79.104.10\n}" DIG_GITHUB="${DIG_GITHUB:-}" CFGMS_TEST_DISABLE_IPV6="${V6DIS:-$TMP/v6-0}" \
    "${ctl[@]}" bash "$ENTRY" > "$TMP/out" 2>&1 || rc=$?
}
# diag <label>: on a failing root-side check, keeps the entrypoint's output,
# the stub log and the token folder for the end of the suite. Each line
# starts with "FAIL  diag" because the suite runner prints every FAIL line of
# a failing suite in full (and only its last 20 lines otherwise).
diag() {
  {
    echo "  FAIL  diag --- $1 (rc=$rc)"
    sed 's/^/  FAIL  diag out: /' "$TMP/out" 2>/dev/null || true
    sed 's/^/  FAIL  diag log: /' "$TMP/egress.log" 2>/dev/null || true
    ls -la "$TMP/tokdir" 2>&1 | sed 's/^/  FAIL  diag tokdir: /' || true
  } >> "$TMP/diag"
}
DIAG_ON=1
log_has() { grep -qxF -- "$1" "$TMP/egress.log"; }
echo 0 > "$TMP/v6-0"; echo 1 > "$TMP/v6-1"
not_dropped() { [[ $rc != 0 ]] && ! grep -q '^runuser' "$TMP/egress.log" 2>/dev/null; }

run_entry model-only
check "model-only root: runs to the drop to agent" '[[ $rc == 0 ]]'
check "model-only root: the token is out of the environment before the firewall (dnsmasq)" \
  'log_has "init-firewall token="'
check "model-only root: the token is out of the environment at runuser" 'log_has "runuser token="'
check "model-only root: the token file holds the token" '[[ "$(cat "$TMP/tokdir/token")" == tok-root-test ]]'
check "model-only root: the token file is 0400" '[[ "$(stat -c %a "$TMP/tokdir/token")" == 400 ]]'
check "model-only root: the token folder is 0700" '[[ "$(stat -c %a "$TMP/tokdir")" == 700 ]]'
check "model-only root: the token folder is made 0700 and owned by agent" \
  'log_has "install -d -m 0700 -o agent -g agent $TMP/tokdir"'
check "model-only root: the token file is given to agent" 'log_has "chown agent:agent $TMP/tokdir/token"'
run_entry ""
check "no egress mode: the token stays in the environment as before, no token file" \
  'log_has "runuser token=in-env" && [[ ! -e "$TMP/tokdir" ]]'
check "no egress mode: the normal firewall, no 443 change" \
  '[[ $rc == 0 ]] && log_has "base= frag= harness=" && ! grep -q "^iptables" "$TMP/egress.log" && grep -q "^runuser" "$TMP/egress.log"'
DIG_API='160.79.104.10\n160.79.104.11\n' run_entry model-only
check "model-only: init-firewall.sh gets the model-only base, fragment folder and the claude harness" \
  '[[ $rc == 0 ]] && log_has "base=$MODEL_ONLY frag=$MODEL_FRAG_DIR harness=claude"'
check "model-only: the blanket tcp/443 ACCEPT is removed, 443 allowed only to api.anthropic.com's /32s" \
  'log_has "iptables -D OUTPUT -p tcp --dport 443 -j ACCEPT" && log_has "iptables -A OUTPUT -p tcp --dport 443 -d 160.79.104.10/32 -j ACCEPT" && log_has "iptables -A OUTPUT -p tcp --dport 443 -d 160.79.104.11/32 -j ACCEPT" && [[ "$(grep -c -- "--dport 443 -d" "$TMP/egress.log")" == 2 ]]'
check "model-only: the agent gets nonessential traffic, error reporting and telemetry off" \
  'log_has "runuser nonessential=1 errors=1 telemetry=1"'
BASE="$TMP/missing.conf" run_entry model-only
check "model-only with no base file: refused before any firewall" 'not_dropped && [[ ! -e "$TMP/egress.log" ]]'
BASE="$TMP/bad.conf" run_entry model-only
check "model-only base file with a server= line: refused" 'not_dropped && [[ ! -e "$TMP/egress.log" ]]'
FRAG="$TMP/frag-wide" run_entry model-only
check "model-only fragment that also allows sentry.io: refused" 'not_dropped && [[ ! -e "$TMP/egress.log" ]]'
FRAG="$TMP/frag-empty" run_entry model-only
check "model-only fragment without api.anthropic.com: refused" 'not_dropped && [[ ! -e "$TMP/egress.log" ]]'
FRAG="$TMP/frag-none" run_entry model-only
check "model-only with no fragment file: refused" 'not_dropped && [[ ! -e "$TMP/egress.log" ]]'
FW_RC=1 run_entry model-only
check "model-only: init-firewall.sh fails: refused" 'not_dropped'
DIG_GITHUB='140.82.112.3\n140.82.112.4\n' run_entry model-only
check "model-only: github.com still resolves (filter not applied): refused, 443 untouched" \
  'not_dropped && grep -q "github.com resolves" "$TMP/out" && ! grep -q "^iptables" "$TMP/egress.log"'
DIG_API='' run_entry model-only
check "model-only: api.anthropic.com does not resolve: refused" 'not_dropped && grep -q "does not resolve" "$TMP/out"'
IPT_CHECK_RC=0 run_entry model-only
check "model-only: the blanket ACCEPT is still there after removal: refused" 'not_dropped && grep -q "still there" "$TMP/out"'
run_entry model-only
check "model-only: DNS to 9.9.9.9 dropped for every uid but dnsmasq's (udp and tcp, first in the chain)" \
  'log_has "iptables -I OUTPUT 1 -p udp --dport 53 -d 9.9.9.9 -m owner ! --uid-owner 65534 -j DROP" && log_has "iptables -I OUTPUT 1 -p tcp --dport 53 -d 9.9.9.9 -m owner ! --uid-owner 65534 -j DROP"'
PS_DNS_UID='' run_entry model-only
check "model-only: dnsmasq's uid unknown: refused" 'not_dropped && grep -q "dnsmasq.s uid" "$TMP/out"'
PS_DNS_UID='65534\n0\n' run_entry model-only
check "model-only: more than one dnsmasq uid: refused" 'not_dropped'
PS_DNS_UID='1000\n' run_entry model-only
check "model-only: dnsmasq running as the agent's uid: refused" 'not_dropped'
IPT_OWNER_CHECK_RC=1 run_entry model-only
check "model-only: the owner rule did not apply: refused" 'not_dropped && grep -q "owner rule did not apply" "$TMP/out"'
IP6_OUT='-P OUTPUT ACCEPT\n' run_entry model-only
check "model-only: IPv6 output neither dropped nor disabled: refused" 'not_dropped && grep -q "IPv6" "$TMP/out"'
IP6_OUT='' V6DIS="$TMP/v6-1" run_entry model-only
check "model-only: IPv6 disabled by sysctl (no ip6tables): runs" '[[ $rc == 0 ]] && grep -q "^runuser" "$TMP/egress.log"'
run_entry everything
check "an unknown egress mode: refused" 'not_dropped && [[ ! -e "$TMP/egress.log" ]] && grep -q "unknown CFGMS_REVIEW_EGRESS" "$TMP/out"'

DIAG_ON=0

# --- 2. review-entrypoint.sh's agent branch ----------------------------------
mkdir -p "$TMP/agent-bin" "$TMP/home"
printf '#!/usr/bin/env bash\necho "setup-env token=${CLAUDE_CODE_OAUTH_TOKEN+in-env}" >> "$PY_LOG"\n' > "$TMP/agent-bin/setup-env.sh"
cat > "$TMP/agent-bin/claude" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$@" > "$CLAUDE_ARGS"
echo "pwd=$PWD" >> "$CLAUDE_ARGS"
echo "claude" >> "$PY_LOG"
echo "token=${CLAUDE_CODE_OAUTH_TOKEN:-}" >> "$CLAUDE_ARGS"
echo "nonessential=${CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC:-} errors=${DISABLE_ERROR_REPORTING:-} telemetry=${DISABLE_TELEMETRY:-}" >> "$CLAUDE_ARGS"
exit 0
STUB
# python3: logs its arguments and whether the token is set, then runs python
cat > "$TMP/agent-bin/python3" <<'STUB'
#!/usr/bin/env bash
echo "python3 $1 token=${CLAUDE_CODE_OAUTH_TOKEN:+set}" >> "$PY_LOG"
exec /usr/bin/python3 "$@"
STUB
# cat (reads the prompt before the session): logs whether the token is set
cat > "$TMP/agent-bin/cat" <<'STUB'
#!/usr/bin/env bash
echo "cat token=${CLAUDE_CODE_OAUTH_TOKEN:+set}" >> "$PY_LOG"
exec /bin/cat "$@"
STUB
chmod +x "$TMP/agent-bin/"*
mkdir -p "$TMP/promptdir"
printf 'Review pr:4242\n' > "$TMP/promptdir/.acceptance-review-prompt.md"
run_agent() {  # run_agent <CFGMS_REVIEW_EGRESS> <token> [env]; rc in $rc
  # model-only gets the token as the root part's file (unless "env": then in
  # the environment, which it must refuse); other modes in the environment
  rm -rf "$TMP/claude.args" "$TMP/py.log" "$TMP/agtok"
  mkdir -p "$TMP/agtok"
  local tokargs=("CLAUDE_CODE_OAUTH_TOKEN=$2")
  if [[ "$1" == model-only && "${3:-}" != env ]]; then
    tokargs=(-u CLAUDE_CODE_OAUTH_TOKEN)
    [[ -n "$2" ]] && printf '%s' "$2" > "$TMP/agtok/token"
  fi
  rc=0
  env -u CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC -u DISABLE_ERROR_REPORTING -u DISABLE_TELEMETRY \
    "${tokargs[@]}" CFGMS_TEST_REVIEW_TOKEN_DIR="$TMP/agtok" \
    PATH="$TMP/agent-bin:$TMP/bin:$PATH" FAKE_UID=1000 HOME="$TMP/home" CLAUDE_ARGS="$TMP/claude.args" \
    PY_LOG="$TMP/py.log" CFGMS_TEST_REVIEW_INPUT_DIR=/ri CFGMS_TEST_REVIEW_VERDICT_DIR=/rv \
    CFGMS_REVIEW_EGRESS="$1" CFGMS_TEST_REVIEW_PROMPT_FILE="$TMP/promptdir/.acceptance-review-prompt.md" \
    CFGMS_MODEL_ROUTING_FILE="${ROUTING:-$TMP/none.yaml}" bash "$ENTRY" > "$TMP/agent.out" 2>&1 || rc=$?
}
run_agent model-only tok
check "agent, model-only: claude gets only Read, Grep, Glob, Write" \
  '[[ $rc == 0 ]] && grep -qx -- "--tools" "$TMP/claude.args" && grep -qx "Read,Grep,Glob,Write" "$TMP/claude.args"'
check "agent, model-only: Bash, web tools and sub agents are denied, no MCP server" \
  'grep -qx -- "--disallowedTools" "$TMP/claude.args" && grep -qx "Bash,WebFetch,WebSearch,NotebookEdit,Task,Agent" "$TMP/claude.args" && grep -qx -- "--strict-mcp-config" "$TMP/claude.args"'
check "agent, model-only: nonessential traffic, error reporting and telemetry off" \
  'grep -qx "nonessential=1 errors=1 telemetry=1" "$TMP/claude.args"'
check "agent, model-only: --restricted with acceptEdits and no prompts, never --dangerously-skip-permissions" \
  'grep -qx -- "--restricted" "$TMP/claude.args" && grep -qx -- "--permission-mode" "$TMP/claude.args" && grep -qx acceptEdits "$TMP/claude.args" && grep -qx -- "--permission-prompts" "$TMP/claude.args" && grep -qx none "$TMP/claude.args" && ! grep -q -- "--dangerously-skip-permissions" "$TMP/claude.args"'
check "agent, model-only: the file tools reach only the prompt folder, the input and the verdict folder" \
  'grep -A2 -x -- "--add-dir" "$TMP/claude.args" | tr "\n" " " | grep -qx -- "--add-dir /ri /rv " && grep -qx "pwd=$TMP/promptdir" "$TMP/claude.args"'
check "agent: every python after the session runs with -I and without the token" \
  'sed -n "/^claude$/,\$p" "$TMP/py.log" | grep -q "^python3" && ! sed -n "/^claude$/,\$p" "$TMP/py.log" | grep "^python3" | grep -qv "^python3 -I token=$"'
check "agent, model-only: only claude gets the token (from the file, which is then gone); setup-env never sees it" \
  'grep -qx "token=tok" "$TMP/claude.args" && [[ ! -e "$TMP/agtok/token" ]] && grep -qx "setup-env token=" "$TMP/py.log"'
check "agent, model-only: no helper process (cat before the session, python after) gets the token" \
  'grep -qx "cat token=" "$TMP/py.log" && ! grep -q "token=set" "$TMP/py.log"'
run_agent model-only tok env
check "agent, model-only with the token in its environment: refused, claude not run" \
  '[[ $rc != 0 && ! -e "$TMP/claude.args" ]] && grep -q "must not hold the token in its environment" "$TMP/agent.out"'
run_agent model-only ""
check "agent, model-only without the long-lived token: refused, claude not run" \
  '[[ $rc != 0 && ! -e "$TMP/claude.args" ]] && grep -q "long-lived token" "$TMP/agent.out"'
run_agent "" tok
check "agent, no egress mode: claude keeps its default tools and permissions" \
  '[[ $rc == 0 ]] && ! grep -qx -- "--tools" "$TMP/claude.args" && ! grep -qx -- "--strict-mcp-config" "$TMP/claude.args" && grep -qx -- "--dangerously-skip-permissions" "$TMP/claude.args" && ! grep -qx -- "--restricted" "$TMP/claude.args"'
check "agent, no egress mode: the token is unset after the session too" \
  '! sed -n "/^claude$/,\$p" "$TMP/py.log" | grep "^python3" | grep -q "token=set"'

# the logged effort is the one that claude gets (in both modes)
passed_effort() { grep -A1 -x -- "--effort" "$TMP/claude.args" | sed -n 2p; }
logged_effort() { sed -n 's/^Starting Acceptance Reviewer (.* effort=\([^)]*\)).*/\1/p' "$TMP/agent.out"; }
for mode in model-only ""; do
  for level in low high max; do
    printf 'defaults:\n  model: sonnet\n  effort: medium\nsegments:\n  acceptance-review: { model: sonnet, effort: %s }\n' "$level" > "$TMP/routing.yaml"
    ROUTING="$TMP/routing.yaml" run_agent "$mode" tok
    check "agent, mode '${mode:-none}': effort $level is logged and passed to claude" \
      '[[ $rc == 0 && "$(logged_effort)" == "$level" && "$(passed_effort)" == "$level" ]]'
  done
done
printf 'defaults:\n  effort: high\nsegments:\n  acceptance-review: { model: sonnet }\n' > "$TMP/routing.yaml"
ROUTING="$TMP/routing.yaml" run_agent "" tok
check "agent: the default effort of the file is passed when the segment names none" \
  '[[ $rc == 0 && "$(logged_effort)" == high && "$(passed_effort)" == high ]]'
printf 'segments:\n  acceptance-review: { model: sonnet, effort: huge }\n' > "$TMP/routing.yaml"
ROUTING="$TMP/routing.yaml" run_agent "" tok
check "agent: an unknown effort is not passed, and the log says default" \
  '[[ $rc == 0 && "$(logged_effort)" == default ]] && ! grep -qx -- "--effort" "$TMP/claude.args" && grep -q "ignoring unknown effort" "$TMP/agent.out"'

# --- 3. init-firewall.sh in model-only mode ----------------------------------
mkdir -p "$TMP/fw"
for t in iptables ip6tables; do printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/fw/$t"; done
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$@" > "$DNSMASQ_ARGS"\n' > "$TMP/fw/dnsmasq"
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/fw/pgrep"
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/fw/dig"
chmod +x "$TMP/fw/"*
env PATH="$TMP/fw:$PATH" DNSMASQ_ARGS="$TMP/dnsmasq.args" CFGMS_TEST_RESOLV_CONF_PATH="$TMP/resolv.conf" \
  CFGMS_SECURITY_REVIEW_HARNESS=claude CFGMS_TEST_DNSMASQ_BASE_CONF="$MODEL_ONLY" \
  CFGMS_TEST_DNSMASQ_FRAGMENT_DIR="$MODEL_FRAG_DIR" bash "$DIR/init-firewall.sh" > "$TMP/fw.out" 2>&1
check "init-firewall.sh: dnsmasq gets the model-only base and the model-only fragment, nothing else" \
  '[[ "$(grep -c -- "--conf-file=" "$TMP/dnsmasq.args")" == 2 ]] && grep -qx -- "--conf-file=$MODEL_ONLY" "$TMP/dnsmasq.args" && grep -qx -- "--conf-file=$MODEL_FRAG_DIR/claude.conf" "$TMP/dnsmasq.args"'
domains=$(grep -hoE '^server=/[^/]+/' "$MODEL_ONLY" "$MODEL_FRAG_DIR/claude.conf" | sort -u | tr '\n' ' ')
check "the allowed domain is only api.anthropic.com" '[[ "$domains" == "server=/api.anthropic.com/ " ]]'
check "the model-only file keeps no-resolv (an unlisted domain is REFUSED, not forwarded)" 'grep -qx no-resolv "$MODEL_ONLY"'

# --- 4. real dnsmasq: other domains are REFUSED ------------------------------
# rcode of one A query to 127.0.0.1:$DNS_PORT (a raw query from python3): 5 is REFUSED.
rcode() {
  python3 - "$1" "$DNS_PORT" <<'PYQ'
import socket, struct, sys
q = struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
q += b"".join(bytes([len(p)]) + p.encode() for p in sys.argv[1].split(".")) + b"\0" + struct.pack(">HH", 1, 1)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
s.sendto(q, ("127.0.0.1", int(sys.argv[2])))
print(s.recv(512)[3] & 0x0F)
PYQ
}
DNSMASQ_BIN="$(command -v dnsmasq 2>/dev/null || true)"
[[ -z "$DNSMASQ_BIN" && -x /usr/sbin/dnsmasq ]] && DNSMASQ_BIN=/usr/sbin/dnsmasq
if [[ -n "$DNSMASQ_BIN" ]]; then
  # A port no other process holds (other devcontainer suites run dnsmasq in
  # parallel on fixed ports): the kernel picks a free one for a UDP socket,
  # and dnsmasq binds it with --bind-interfaces, so a collision makes our
  # dnsmasq exit instead of letting another process answer for it.
  DNS_PORT=$(python3 -c 'import socket; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
  "$DNSMASQ_BIN" --keep-in-foreground --conf-file="$MODEL_ONLY" --conf-file="$MODEL_FRAG_DIR/claude.conf" \
    --listen-address=127.0.0.1 --port="$DNS_PORT" --bind-interfaces --pid-file= --user= > "$TMP/dnsmasq.log" 2>&1 &
  DNSMASQ_PID=$!
  # ready when it answers, while it is still our process that is running
  for _ in $(seq 1 50); do
    kill -0 "$DNSMASQ_PID" 2>/dev/null || break
    [[ -n "$(rcode github.com 2>/dev/null)" ]] && break
    /bin/sleep 0.1
  done
  check "real dnsmasq (model-only): our dnsmasq is running on port $DNS_PORT and answers" \
    'kill -0 "$DNSMASQ_PID" 2>/dev/null && [[ -n "$(rcode github.com 2>/dev/null)" ]]'
  kill -0 "$DNSMASQ_PID" 2>/dev/null || sed 's/^/  FAIL  diag dnsmasq: /' "$TMP/dnsmasq.log" >> "$TMP/diag"
  for d in github.com api.github.com proxy.golang.org registry.npmjs.org sentry.io o1.ingest.sentry.io claude.ai \
           anthropic.com console.anthropic.com statsig.anthropic.com; do
    check "real dnsmasq (model-only): $d is REFUSED" "[[ \"\$(rcode '$d' 2>/dev/null)\" == 5 ]]"
  done
  check "real dnsmasq (model-only): api.anthropic.com is not REFUSED (forwarded upstream)" \
    "[[ \"\$(rcode api.anthropic.com 2>/dev/null)\" != 5 ]]"
elif [[ -n "${CI:-}" ]]; then
  echo "  FAIL  dnsmasq is installed in CI; the real-dnsmasq part cannot be skipped there"
  fail=$((fail + 1))
else
  echo "  skip  real dnsmasq part (dnsmasq not installed)"
fi

if [[ -s "$TMP/diag" ]]; then cat "$TMP/diag"; fi
echo "ran ${ran} checks; failures: ${fail}"
exit "$fail"
