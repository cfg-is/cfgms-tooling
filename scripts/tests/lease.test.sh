#!/usr/bin/env bash
# Hermetic tests for the distributed-lease primitive in .claude/tooling/scripts/pipeline-helper.sh
# (multi-host orchestrator coordination). A fake `gh` on PATH simulates the GitHub
# git-refs REST API with an on-disk ref/commit store, so the real lease logic
# (atomic create, contention, TTL reclaim, release, status) is exercised without
# touching the network.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HELPER="${SCRIPT_DIR}/../pipeline-helper.sh"
[[ -f "$HELPER" ]] || { printf 'FAIL: pipeline-helper.sh not found at %s\n' "$HELPER" >&2; exit 1; }

fail=0; ran=0
check_contains() {
  local desc="$1" hay="$2" needle="$3"; ran=$((ran + 1))
  if [[ "$hay" == *"$needle"* ]]; then printf '  ok    %s\n' "$desc"
  else printf '  FAIL  %s\n        want substr: %q\n        actual:      %q\n' "$desc" "$needle" "$hay"; fail=$((fail + 1)); fi
}
check_rc() {
  local desc="$1" actual="$2" expected="$3"; ran=$((ran + 1))
  if [[ "$actual" == "$expected" ]]; then printf '  ok    %s (rc=%s)\n' "$desc" "$actual"
  else printf '  FAIL  %s\n        want rc: %s  actual rc: %s\n' "$desc" "$expected" "$actual"; fail=$((fail + 1)); fi
}

# --- Fake gh: a minimal git-refs/commits API backed by $GH_STATE ----------------
GH_STATE="$(mktemp -d)"
FAKE_BIN="$(mktemp -d)"
mkdir -p "$GH_STATE/refs" "$GH_STATE/commits"
cat > "$FAKE_BIN/gh" <<'GH_EOF'
#!/usr/bin/env bash
set -euo pipefail
[[ "${1:-}" == "api" ]] || { echo "fake gh: only 'api' supported: $*" >&2; exit 1; }
shift
method="GET"; path=""; jq=""; declare -A F=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -X) method="$2"; shift 2 ;;
    -f|-F) k="${2%%=*}"; v="${2#*=}"; F["$k"]="$v"; shift 2 ;;
    --jq) jq="$2"; shift 2 ;;
    --method) method="$2"; shift 2 ;;
    *) [[ -z "$path" ]] && path="$1"; shift ;;
  esac
done
S="$GH_STATE"
keyfile() { echo "$S/refs/$(printf '%s' "$1" | tr '/' '_')"; }

case "$path" in
  *"/git/commits"|*"/git/commits/"*)
    if [[ "$method" == "POST" ]]; then
      # create-commit: store message under a content-addressed-ish sha
      msg="${F[message]:-}"
      sha="$(printf '%s|%s' "$msg" "$RANDOM$RANDOM" | sha1sum | cut -c1-40)"
      printf '%s' "$msg" > "$S/commits/$sha"
      [[ "$jq" == ".sha" ]] && { echo "$sha"; exit 0; }
      echo "{\"sha\":\"$sha\"}"; exit 0
    fi
    # GET a commit by sha
    sha="${path##*/git/commits/}"
    # GH_FAKE_COMMIT_FAIL makes only the commit read fail (the ref read works).
    [[ -z "${GH_FAKE_COMMIT_FAIL:-}" ]] || { echo '<html>502</html>'; echo 'gh: HTTP 502' >&2; exit 1; }
    [[ -f "$S/commits/$sha" ]] || { echo '{"message":"Not Found","status":"404"}'; exit 1; }
    msg="$(cat "$S/commits/$sha")"
    [[ "$jq" == ".message" ]] && { printf '%s\n' "$msg"; exit 0; }
    echo "{\"message\":\"$msg\"}"; exit 0
    ;;
  *"/git/refs"|*"/git/refs/"*)
    ref="${F[ref]:-}"
    # POST creates; path form .../git/refs/<ref> is PATCH/DELETE
    if [[ "$method" == "POST" ]]; then
      kf="$(keyfile "$ref")"
      if [[ -f "$kf" ]]; then echo "Reference already exists" >&2; exit 1; fi
      echo "${F[sha]:-}" > "$kf"; echo "{\"ref\":\"$ref\"}"; exit 0
    fi
    subref="${path##*/git/refs/}"
    kf="$(keyfile "refs/$subref")"
    if [[ "$method" == "PATCH" ]]; then
      [[ -f "$kf" ]] || { echo '{"status":"404"}'; exit 1; }
      echo "${F[sha]:-}" > "$kf"; echo "{\"ref\":\"refs/$subref\"}"; exit 0
    fi
    if [[ "$method" == "DELETE" ]]; then
      [[ -f "$kf" ]] || { echo '{"status":"404"}'; exit 1; }
      rm -f "$kf"; exit 0
    fi
    ;;
  *"/git/ref/"*)
    # GH_FAKE_REF_FAIL makes the ref read fail the way real gh api does: the
    # error body on stdout, "gh: <message> (HTTP <code>)" on stderr, exit 1.
    case "${GH_FAKE_REF_FAIL:-}" in
      502) echo '<html><body>502 Bad Gateway</body></html>'; echo 'gh: HTTP 502' >&2; exit 1 ;;
      403rl) echo '{"message":"API rate limit exceeded for user ID 1.","documentation_url":"https://docs.github.com/rest/overview/rate-limits-for-the-rest-api","status":"403"}'
             echo 'gh: API rate limit exceeded for user ID 1. (HTTP 403)' >&2; exit 1 ;;
      429) echo '{"message":"You have exceeded a secondary rate limit.","status":"429"}'
           echo 'gh: You have exceeded a secondary rate limit. (HTTP 429)' >&2; exit 1 ;;
      transport) printf 'error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com\n' >&2; exit 1 ;;
    esac
    subref="${path##*/git/ref/}"
    kf="$(keyfile "refs/$subref")"
    if [[ ! -f "$kf" ]]; then
      echo '{"message":"Not Found","documentation_url":"https://docs.github.com/rest/git/refs#get-a-reference","status":"404"}'
      echo 'gh: Not Found (HTTP 404)' >&2
      exit 1
    fi
    sha="$(cat "$kf")"
    [[ "$jq" == ".object.sha" ]] && { echo "$sha"; exit 0; }
    echo "{\"object\":{\"sha\":\"$sha\"}}"; exit 0
    ;;
  *"/git/matching-refs/"*)
    echo -n '['; first=1
    for kf in "$S"/refs/*; do
      [[ -e "$kf" ]] || continue
      ref="$(basename "$kf" | tr '_' '/')"; sha="$(cat "$kf")"
      [[ $first -eq 1 ]] || echo -n ','; first=0
      echo -n "{\"ref\":\"$ref\",\"object\":{\"sha\":\"$sha\"}}"
    done
    echo ']'; exit 0
    ;;
esac
echo "fake gh: unhandled $method $path" >&2; exit 1
GH_EOF
chmod +x "$FAKE_BIN/gh"
export GH_STATE
trap 'rm -rf "$GH_STATE" "$FAKE_BIN"' EXIT
# lease-gc asks the container runtime whether a lease's holder still runs.
# Until section 10 installs its own, a fake podman that runs nothing answers.
printf '#!/bin/sh\nexit 0\n' > "$FAKE_BIN/podman"
chmod +x "$FAKE_BIN/podman"

run() { PATH="$FAKE_BIN:$PATH" CFGMS_HOST_ID="test-host" bash "$HELPER" "$@"; }

echo ""
echo "lease.test.sh — distributed lease primitive (hermetic gh stub)"
echo "--------------------------------------------------------------"

# 1. Fresh acquire
out="$(run lease-acquire demo-key 3600)"; rc=$?
check_contains "fresh acquire → ACQUIRED" "$out" "ACQUIRED:demo-key:test-host"
check_rc "fresh acquire rc 0" "$rc" "0"

# 2. Status of held key
out="$(run lease-status demo-key)"
check_contains "status of held key → HELD" "$out" "HELD:demo-key:test-host"
check_contains "held key not expired" "$out" "expired=false"

# 3. Contended acquire (already held, live)
rc=0; out="$(run lease-acquire demo-key 3600)" || rc=$?
check_contains "second acquire → HELD" "$out" "HELD:demo-key:test-host"
check_rc "contended acquire rc 1" "$rc" "1"

# 4. list shows the one lease
out="$(run lease-list)"
check_contains "lease-list shows demo-key" "$out" "demo-key"

# 5. Release, then status is FREE
out="$(run lease-release demo-key)"
check_contains "release → RELEASED" "$out" "RELEASED:demo-key"
out="$(run lease-status demo-key)"
check_contains "status after release → FREE" "$out" "FREE:demo-key"

# 6. Release is idempotent (already free)
out="$(run lease-release demo-key)"
check_contains "release of free key → FREE" "$out" "FREE:demo-key"

# 7. Re-acquire after release works
out="$(run lease-acquire demo-key 3600)"; rc=$?
check_contains "re-acquire after release → ACQUIRED" "$out" "ACQUIRED:demo-key"
check_rc "re-acquire rc 0" "$rc" "0"
run lease-release demo-key >/dev/null

# 8. TTL reclaim: acquire with ttl=0 → immediately expired → next acquire RECLAIMS
run lease-acquire stale-key -5 >/dev/null
out="$(run lease-status stale-key)"
check_contains "expired lease reports expired" "$out" "expired=true"
out="$(run lease-acquire stale-key 3600)"; rc=$?
check_contains "expired lease → RECLAIMED" "$out" "RECLAIMED:stale-key"
check_rc "reclaim rc 0" "$rc" "0"
run lease-release stale-key >/dev/null

# 8b. lease-renew: holder extends; another host cannot; a free key is not renewed
run lease-acquire renew-key 60 >/dev/null
out="$(run lease-renew renew-key 7200)"; rc=$?
check_rc "lease-renew by holder" "$rc" 0
check_contains "lease-renew reports RENEWED" "$out" "RENEWED:renew-key:test-host:exp="
exp_now=$(run lease-status renew-key | grep -oE 'exp=[0-9]+' | cut -d= -f2)
check_rc "renewed exp is ~2h out" "$(( exp_now > $(date +%s) + 7000 ))" 1
rc=0; out="$(PATH="$FAKE_BIN:$PATH" CFGMS_HOST_ID="other-host" bash "$HELPER" lease-renew renew-key 7200)" || rc=$?
check_rc "lease-renew by another host is refused" "$rc" 1
check_contains "lease-renew names the holder" "$out" "NOT_HOLDER:renew-key:test-host"
run lease-release renew-key >/dev/null
rc=0; out="$(run lease-renew renew-key 7200)" || rc=$?
check_rc "lease-renew of a free key is refused" "$rc" 1
check_contains "lease-renew of a free key" "$out" "NOT_HOLDER:renew-key:none"

# 9. lease-gc collects an expired lease
run lease-acquire gc-key -5 >/dev/null
out="$(run lease-gc)"
check_contains "lease-gc releases expired key" "$out" "GC_RELEASED:gc-key"
out="$(run lease-status gc-key)"
check_contains "gc'd key is FREE" "$out" "FREE:gc-key"

# --- 9b. lease-status: FREE only on a confirmed 404 (Issue #154) --------------
check_not_contains() {
  local desc="$1" hay="$2" needle="$3"; ran=$((ran + 1))
  if [[ "$hay" != *"$needle"* ]]; then printf '  ok    %s\n' "$desc"
  else printf '  FAIL  %s\n        must not contain: %q\n        actual:           %q\n' "$desc" "$needle" "$hay"; fail=$((fail + 1)); fi
}
# A key that was never taken: real-gh 404 (body on stdout, "(HTTP 404)" on stderr).
rc=0; out="$(run lease-status never-key)" || rc=$?
check_contains "404 on the ref → FREE" "$out" "FREE:never-key"
check_rc "404 on the ref rc 0" "$rc" "0"
# Every other failure of the ref read is "not known", never FREE.
for fl in 502:http_502 403rl:rate_limited 429:rate_limited transport:transport; do
  mode="${fl%%:*}"; reason="${fl#*:}"
  rc=0; out="$(GH_FAKE_REF_FAIL="$mode" run lease-status never-key)" || rc=$?
  check_contains "ref read ${mode} → LEASE_STATUS_ERROR" "$out" "LEASE_STATUS_ERROR:never-key:${reason}"
  check_not_contains "ref read ${mode} → not FREE" "$out" "FREE"
  check_rc "ref read ${mode} rc 2" "$rc" "2"
done
# HELD output and exit 0 are unchanged, live and expired.
run lease-acquire live-key 3600 >/dev/null
rc=0; out="$(run lease-status live-key)" || rc=$?
check_contains "live lease → HELD expired=false" "$out" "HELD:live-key:test-host:exp="
check_contains "live lease expired=false" "$out" ":expired=false"
check_rc "live lease status rc 0" "$rc" "0"
# The ref was read but the lease commit was not: held by someone, not "free" and not silent.
rc=0; out="$(GH_FAKE_COMMIT_FAIL=1 run lease-status live-key)" || rc=$?
check_contains "commit read fails → LEASE_STATUS_ERROR" "$out" "LEASE_STATUS_ERROR:live-key:commit_unreadable"
check_not_contains "commit read fails → not FREE" "$out" "FREE"
check_rc "commit read fails rc 2" "$rc" "2"
run lease-release live-key >/dev/null
run lease-acquire old-key -5 >/dev/null
rc=0; out="$(run lease-status old-key)" || rc=$?
check_contains "expired lease → HELD expired=true" "$out" "HELD:old-key:test-host:exp="
check_contains "expired lease expired=true" "$out" ":expired=true"
check_rc "expired lease status rc 0" "$rc" "0"
run lease-release old-key >/dev/null

# --- 10. lease-gc liveness guard -----------------------------------------------
# An expired `pr-<N>` lease whose holder container is STILL RUNNING must not be
# collected: deleting it leaves live work with no interlock, so a second host can
# claim a PR that is actively being worked. Observed repeatedly on 2026-07-19 —
# fix containers ran 2h35m against a 1h PR TTL. A fake `podman` on PATH drives
# both branches; DOCKER_FAKE_RUNNING lists the pr numbers reported as live.
cat > "$FAKE_BIN/podman" <<'DOCKER_EOF'
#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  info) exit 0 ;;
  ps)
    want=""
    for a in "$@"; do case "$a" in label=pr=*) want="${a#label=pr=}" ;; esac; done
    for n in ${DOCKER_FAKE_RUNNING:-}; do
      [ "$n" = "$want" ] && { echo "deadbeefcafe"; exit 0; }
    done
    exit 0 ;;
  *) exit 0 ;;
esac
DOCKER_EOF
chmod +x "$FAKE_BIN/podman"

# 10a. holder container alive → skipped, lease survives
run lease-acquire pr-9001 -5 >/dev/null
out="$(DOCKER_FAKE_RUNNING="9001" run lease-gc)"
check_contains "expired pr lease with live container is SKIPPED" "$out" "GC_SKIPPED:pr-9001"
out="$(run lease-status pr-9001)"
check_contains "skipped lease still HELD" "$out" "HELD:pr-9001"

# 10b. same lease, container now gone → collected
out="$(DOCKER_FAKE_RUNNING="" run lease-gc)"
check_contains "expired pr lease with no container is RELEASED" "$out" "GC_RELEASED:pr-9001"
out="$(run lease-status pr-9001)"
check_contains "released pr lease is FREE" "$out" "FREE:pr-9001"

# 10c. guard is scoped to pr-* keys only — a story lease cannot be mapped to a
# container label, so it must still be collected on TTL alone.
run lease-acquire story-abc123 -5 >/dev/null
out="$(DOCKER_FAKE_RUNNING="9001" run lease-gc)"
check_contains "story lease still collected on TTL" "$out" "GC_RELEASED:story-abc123"

# 10d. a non-expired pr lease is untouched regardless of container state
run lease-acquire pr-9002 3600 >/dev/null
out="$(DOCKER_FAKE_RUNNING="9002" run lease-gc)"
check_contains "unexpired pr lease neither skipped nor released" "$out" "LEASE_GC_DONE:0"
out="$(run lease-status pr-9002)"
check_contains "unexpired pr lease still HELD" "$out" "HELD:pr-9002"
run lease-release pr-9002 >/dev/null

# 11. a lease is a public ref: no item ID and no number of the private range
# in its key (lib/private-range.sh). Refused before any gh call.
before="$(ls "$GH_STATE/commits" | wc -l)"
for k in story-PVTI_lADOabc draft-pvti_x1 w-913856925 epic-913856925 pr-913856925-x \
         epic-999999998 "story-PVTI_ab/c"; do
  rc=0; out="$(run lease-acquire "$k" 60)" || rc=$?
  check_rc "lease-acquire ${k} refused" "$rc" "3"
  check_contains "lease-acquire ${k} says why" "$out" "ACQUIRE_REFUSED:"
done
check_contains "refused keys made no lease commit" "$(ls "$GH_STATE/commits" | wc -l)" "$before"
# not in the range, or not a standalone 9-digit run: still a key
for k in epic-899999999 epic-999999999 w-k7m2q7xa story-xjzrwv6aqfn5gg2jo epic-9138569250 sha-1234567890abc; do
  rc=0; out="$(run lease-acquire "$k" 60)" || rc=$?
  check_rc "lease-acquire ${k} taken" "$rc" "0"
  run lease-release "$k" >/dev/null
done
# a lease of the old form, made before the rule, still ends normally
sha="$(printf 'old' | sha1sum | cut -c1-40)"
printf 'cfgms-lease key=story-PVTI_old holder=test-host acquired=1 exp=9999999999' > "$GH_STATE/commits/$sha"
echo "$sha" > "$GH_STATE/refs/refs_cfgms-lease_story-PVTI_old"
check_contains "old-form lease: status still read" "$(run lease-status story-PVTI_old)" "HELD:story-PVTI_old:test-host"
rc=0; out="$(run lease-renew story-PVTI_old 600)" || rc=$?
check_rc "old-form lease: its holder renews it" "$rc" "0"
check_contains "old-form lease: RENEWED" "$out" "RENEWED:story-PVTI_old"
check_contains "old-form lease: release still works" "$(run lease-release story-PVTI_old)" "RELEASED:story-PVTI_old"
check_contains "old-form lease: free after release" "$(run lease-status story-PVTI_old)" "FREE:story-PVTI_old"

echo ""
if [[ "$fail" -eq 0 ]]; then
  printf 'lease.test.sh: PASS (%d checks)\n' "$ran"; exit 0
else
  printf 'lease.test.sh: FAIL (%d/%d failed)\n' "$fail" "$ran"; exit 1
fi
