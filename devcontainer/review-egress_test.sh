#!/usr/bin/env bash
# Tests for the model-only egress of the tokenless Dependabot reviewer:
# review-entrypoint.sh (CFGMS_REVIEW_EGRESS=model-only) runs init-firewall.sh
# with dnsmasq-allowlist-model-only.conf as its base, so only the harness
# fragment's model API domains resolve.
#
#   1. review-entrypoint.sh's root branch, with `id`, `init-firewall.sh` and
#      `runuser` stubbed on PATH: which base file init-firewall.sh gets, and
#      that a bad value or a bad file refuses before any firewall runs.
#   2. init-firewall.sh itself, with iptables/dnsmasq/pgrep/dig stubbed: the
#      two --conf-file arguments it passes dnsmasq in model-only mode, and
#      the domains those two files allow (only the claude fragment's).
#   3. With real dnsmasq (installed in CI): GitHub, the Go proxy and npm
#      are REFUSED (no upstream needed for a REFUSED answer); a model API
#      name is not.
#
# Run: bash .claude/tooling/devcontainer/review-egress_test.sh
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENTRY="$DIR/scripts/review-entrypoint.sh"
MODEL_ONLY="$DIR/dnsmasq-allowlist-model-only.conf"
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
  if eval "$2"; then printf '  ok    %s\n' "$1"; else printf '  FAIL  %s\n' "$1"; fail=$((fail + 1)); fi
}

# --- 1. review-entrypoint.sh's root branch ----------------------------------
mkdir -p "$TMP/bin"
printf '#!/usr/bin/env bash\n[[ "${1:-}" == -u ]] && { echo 0; exit 0; }\necho root\n' > "$TMP/bin/id"
printf '#!/usr/bin/env bash\necho "base=${CFGMS_TEST_DNSMASQ_BASE_CONF:-}" > "$EGRESS_LOG"\n' > "$TMP/bin/init-firewall.sh"
printf '#!/usr/bin/env bash\necho runuser >> "$EGRESS_LOG"\nexit 0\n' > "$TMP/bin/runuser"
chmod +x "$TMP/bin/"*
run_entry() {  # run_entry <CFGMS_REVIEW_EGRESS> [model-only conf]; rc in $rc
  rm -f "$TMP/egress.log"
  rc=0
  env PATH="$TMP/bin:$PATH" EGRESS_LOG="$TMP/egress.log" CFGMS_REVIEW_EGRESS="$1" \
    CFGMS_TEST_MODEL_ONLY_CONF="${2:-$MODEL_ONLY}" bash "$ENTRY" > "$TMP/out" 2>&1 || rc=$?
}
run_entry ""
check "no egress mode: the normal base file" '[[ $rc == 0 ]] && grep -qx "base=" "$TMP/egress.log" && grep -qx runuser "$TMP/egress.log"'
run_entry model-only
check "model-only: init-firewall.sh gets the model-only base file" '[[ $rc == 0 ]] && grep -qx "base=$MODEL_ONLY" "$TMP/egress.log" && grep -qx runuser "$TMP/egress.log"'
run_entry model-only "$TMP/missing.conf"
check "model-only with no file: refused, no firewall, no drop" '[[ $rc != 0 ]] && [[ ! -e "$TMP/egress.log" ]]'
printf 'no-resolv\nserver=/github.com/9.9.9.9\n' > "$TMP/bad.conf"
run_entry model-only "$TMP/bad.conf"
check "model-only file with a server= line: refused" '[[ $rc != 0 ]] && [[ ! -e "$TMP/egress.log" ]]'
run_entry everything
check "an unknown egress mode: refused" '[[ $rc != 0 ]] && [[ ! -e "$TMP/egress.log" ]] && grep -q "unknown CFGMS_REVIEW_EGRESS" "$TMP/out"'

# --- 2. init-firewall.sh in model-only mode ----------------------------------
mkdir -p "$TMP/fw"
for t in iptables ip6tables; do printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/fw/$t"; done
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$@" > "$DNSMASQ_ARGS"\n' > "$TMP/fw/dnsmasq"
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/fw/pgrep"
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/fw/dig"
chmod +x "$TMP/fw/"*
env PATH="$TMP/fw:$PATH" DNSMASQ_ARGS="$TMP/dnsmasq.args" CFGMS_TEST_RESOLV_CONF_PATH="$TMP/resolv.conf" \
  CFGMS_TEST_DNSMASQ_BASE_CONF="$MODEL_ONLY" CFGMS_TEST_DNSMASQ_FRAGMENT_DIR="$DIR/dnsmasq-allowlist.d" \
  bash "$DIR/init-firewall.sh" > "$TMP/fw.out" 2>&1
check "init-firewall.sh: dnsmasq gets the model-only base and the claude fragment, nothing else" \
  '[[ "$(grep -c -- "--conf-file=" "$TMP/dnsmasq.args")" == 2 ]] && grep -qx -- "--conf-file=$MODEL_ONLY" "$TMP/dnsmasq.args" && grep -qx -- "--conf-file=$DIR/dnsmasq-allowlist.d/claude.conf" "$TMP/dnsmasq.args"'
domains=$(grep -hoE '^server=/[^/]+/' "$MODEL_ONLY" "$DIR/dnsmasq-allowlist.d/claude.conf" | sort -u | tr '\n' ' ')
check "the allowed domains are only the model API's (anthropic.com claude.ai claude.com sentry.io)" \
  '[[ "$domains" == "server=/anthropic.com/ server=/claude.ai/ server=/claude.com/ server=/sentry.io/ " ]]'
check "the model-only file keeps no-resolv (an unlisted domain is REFUSED, not forwarded)" 'grep -qx no-resolv "$MODEL_ONLY"'

# --- 3. real dnsmasq: other domains are REFUSED ------------------------------
# rcode of one A query to 127.0.0.1:15354 (dig when present, else a raw
# query from python3): 5 is REFUSED.
rcode() {
  python3 - "$1" <<'PYQ'
import socket, struct, sys
q = struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
q += b"".join(bytes([len(p)]) + p.encode() for p in sys.argv[1].split(".")) + b"\0" + struct.pack(">HH", 1, 1)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
s.sendto(q, ("127.0.0.1", 15354))
print(s.recv(512)[3] & 0x0F)
PYQ
}
DNSMASQ_BIN="$(command -v dnsmasq 2>/dev/null || true)"
[[ -z "$DNSMASQ_BIN" && -x /usr/sbin/dnsmasq ]] && DNSMASQ_BIN=/usr/sbin/dnsmasq
if [[ -n "$DNSMASQ_BIN" ]]; then
  "$DNSMASQ_BIN" --keep-in-foreground --conf-file="$MODEL_ONLY" --conf-file="$DIR/dnsmasq-allowlist.d/claude.conf" \
    --listen-address=127.0.0.1 --port=15354 --bind-interfaces --pid-file= --user= > "$TMP/dnsmasq.log" 2>&1 &
  DNSMASQ_PID=$!
  sleep 1
  for d in github.com api.github.com proxy.golang.org registry.npmjs.org; do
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

echo "ran ${ran} checks; failures: ${fail}"
exit "$fail"
