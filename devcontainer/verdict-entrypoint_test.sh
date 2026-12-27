#!/usr/bin/env bash
# Tests devcontainer/scripts/verdict-entrypoint.sh: the parts that need no root
# and no firewall. The fragment of allowed hosts is read strictly (only
# server=/<host>/9.9.9.9 lines), the real ollama fragment passes it, an unknown
# provider or a credential in the environment refuses to start, and the
# firewall refuses a base file that has a server= line.
set -uo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../scripts/tests/lib-test-runtime.sh"

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENTRY="${DIR}/scripts/verdict-entrypoint.sh"
FRAG="${DIR}/dnsmasq-allowlist.d/ollama.conf"
BASE="${DIR}/dnsmasq-allowlist-model-only.conf"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
fail=0; ran=0
ok()  { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad() { ran=$((ran + 1)); fail=$((fail + 1)); printf '  FAIL  %s\n' "$1"; }

# shellcheck source=/dev/null
CFGMS_VERDICT_ENTRYPOINT_SOURCE_ONLY=1 source "$ENTRY"
set +e  # the entrypoint sets -e; this test checks exit codes itself

hosts=$(verdict_hosts "$FRAG") && [[ "$(echo $hosts)" == "ollama.com registry.ollama.ai" ]] \
  && ok "the real ollama fragment lists exactly its two hosts" || bad "the real ollama fragment lists exactly its two hosts"

printf 'server=/ollama.com/9.9.9.9\nserver=/evil.example/1.2.3.4\n' > "${TMP}/a.conf"
verdict_hosts "${TMP}/a.conf" >/dev/null && bad "an upstream other than 9.9.9.9 is refused" || ok "an upstream other than 9.9.9.9 is refused"

printf 'server=/ollama.com/9.9.9.9\naddress=/github.com/1.2.3.4\n' > "${TMP}/b.conf"
verdict_hosts "${TMP}/b.conf" >/dev/null && bad "an address= line is refused" || ok "an address= line is refused"

printf '# only a comment\n\n' > "${TMP}/c.conf"
verdict_hosts "${TMP}/c.conf" >/dev/null && bad "a fragment with no host is refused" || ok "a fragment with no host is refused"

verdict_hosts "${TMP}/missing.conf" >/dev/null && bad "a missing fragment is refused" || ok "a missing fragment is refused"

printf 'server=/-bad.com/9.9.9.9\n' > "${TMP}/d.conf"
verdict_hosts "${TMP}/d.conf" >/dev/null && bad "a malformed host is refused" || ok "a malformed host is refused"

# agy and Codex have their own fragment with only their own hosts, and no other provider's host
VFRAG="${DIR}/dnsmasq-allowlist-verdict.d"
hosts=$(verdict_hosts "${VFRAG}/agy.conf") && [[ "$(echo $hosts)" == "daily-cloudcode-pa.googleapis.com" ]] \
  && ok "the agy fragment lists exactly its one model host" || bad "the agy fragment lists exactly its one model host"
hosts=$(verdict_hosts "${VFRAG}/codex.conf") && [[ "$(echo $hosts)" == "chatgpt.com" ]] \
  && ok "the codex fragment lists exactly its one model host" || bad "the codex fragment lists exactly its one model host"
grep -qE 'oauth2|accounts\.google|auth\.openai' <(grep -v '^#' "${VFRAG}/agy.conf" "${VFRAG}/codex.conf") \
  && bad "no sign-in host is listed (a refresh must not be possible)" || ok "no sign-in host is listed (a refresh must not be possible)"
for prov in agy codex; do
  out=$(CFGMS_VERDICT_PROVIDER=$prov bash "$ENTRY" 2>&1); rc=$?
  [[ "$out" != *"unknown CFGMS_VERDICT_PROVIDER"* ]] && ok "provider ${prov} is a known provider" || bad "provider ${prov} is a known provider"
done

# the firewall step refuses a base file with a server= line, before it touches anything
mkdir -p "${TMP}/frag"
cp "$FRAG" "${TMP}/frag/ollama.conf"
printf 'no-resolv\nserver=/x.com/9.9.9.9\n' > "${TMP}/base-bad.conf"
out=$(CFGMS_VERDICT_PROVIDER=ollama CFGMS_TEST_VERDICT_BASE_CONF="${TMP}/base-bad.conf" CFGMS_TEST_VERDICT_FRAGMENT_DIR="${TMP}/frag" \
      verdict_firewall 2>&1) && bad "a base file with server= is refused" \
  || { [[ "$out" == *"refusing to start"* ]] && ok "a base file with server= is refused" || bad "a base file with server= is refused ($out)"; }

# the shipped base has no server= or address= line
grep -qE '^[[:space:]]*(server|address)=' "$BASE" && bad "the shipped base file has no server= line" || ok "the shipped base file has no server= line"

# unknown provider and a credential in the environment refuse to start
out=$(CFGMS_VERDICT_PROVIDER=nope bash "$ENTRY" 2>&1); rc=$?
[[ "$rc" -ne 0 && "$out" == *"unknown CFGMS_VERDICT_PROVIDER"* ]] && ok "an unknown provider refuses to start" || bad "an unknown provider refuses to start"
if [[ "$(id -u)" -ne 0 ]]; then
  # not root and not the second run after the drop: no firewall was set up, so it must not start
  out=$(CFGMS_VERDICT_PROVIDER=ollama bash "$ENTRY" 2>&1); rc=$?
  [[ "$rc" -ne 0 && "$out" == *"not started as root"* ]] && ok "a start as another user refuses (no firewall)" || bad "a start as another user refuses (no firewall) ($out)"
fi
if [[ "$(id -u)" -eq 0 ]]; then
  out=$(CFGMS_VERDICT_PROVIDER=ollama GH_TOKEN=x bash "$ENTRY" 2>&1); rc=$?
  [[ "$rc" -ne 0 && "$out" == *"credential is in the environment"* ]] && ok "a GitHub token in the environment refuses to start" || bad "a GitHub token in the environment refuses to start"
else
  printf '  skip  credential-in-environment check needs root (the container starts as root)\n'
fi

printf '%d checks, %d failed\n' "$ran" "$fail"
[[ "$fail" -eq 0 ]]
