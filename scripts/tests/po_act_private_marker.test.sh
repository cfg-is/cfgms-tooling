#!/usr/bin/env bash
# Hermetic tests for the private-security-draft guard in po-act.sh: the verbs
# that post free text to a public issue or PR (`log`, `rerun <pr> <comment>`,
# `block`, `unblock`) refuse text that holds the marker, before any write, and
# refuse when the check cannot run. `block` refuses before it changes the
# board status. A clean text still goes out.
#
# No network: a gh stand-in and a project-queue.sh stand-in log every call.
# Run: bash scripts/tests/po_act_private_marker.test.sh
set -uo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
export CFGMS_NO_TSS_REEXEC=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC="${PDG_SRC:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
POACT="${SRC}/po-act.sh"
[[ -f "$POACT" ]] || { printf 'FAIL: not found: %s\n' "$POACT" >&2; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
ran=0; fail=0
ok()  { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad() { ran=$((ran + 1)); fail=$((fail + 1)); printf '  FAIL  %s\n        %s\n' "$1" "${2:-}"; }
check() { if [[ "$2" -eq 0 ]]; then ok "$1"; else bad "$1" "${3:-}"; fi; }

LOG="$TMP/calls.log"
BIN="$TMP/bin"; mkdir -p "$BIN"
cat > "$BIN/gh" <<'EOF'
#!/usr/bin/env bash
# Logs the call (never the text) and answers what the verbs need.
printf 'gh %s\n' "$*" >> "$FAKE_LOG"
case "$1 ${2:-}" in
  "auth token") echo mock-token ;;
  "pr view") printf '/runs/4242\n' ;;
  "api repos/cfg-is/cfgms/issues/"*)
    # is the number a pull request: FAKE_READ_FAIL=issue fails the read
    [[ "${FAKE_READ_FAIL:-}" == issue ]] && exit 1
    [[ "${2##*/}" == "${FAKE_PR_NUM:-}" ]] && echo true || echo false ;;
  "api repos/cfg-is/cfgms/pulls/"*)
    [[ "${FAKE_READ_FAIL:-}" == pull ]] && exit 1
    printf '%s\n' "${FAKE_PR_BRANCH:-}" ;;
  *) cat >/dev/null 2>&1 || true ;;
esac
exit 0
EOF
chmod +x "$BIN/gh"
cat > "$TMP/pq.sh" <<'EOF'
#!/usr/bin/env bash
printf 'project-queue %s\n' "$*" >> "$FAKE_LOG"
case "$1" in
  add-issue) echo '{"item_id":"PVTI_fake0001"}' ;;
  *) echo OK ;;
esac
EOF
chmod +x "$TMP/pq.sh"
export FAKE_LOG="$LOG"

run() {
  : > "$LOG"
  PATH="$BIN:$PATH" CFGMS_TEST_PROJECT_QUEUE="$TMP/pq.sh" \
    CFGMS_TEST_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh" \
    CFGMS_AGENT_CAPACITY_GATE=off PO_CACHE_DIR="$TMP/po-cache" \
    bash "$POACT" "$@" 2>&1
}
MARK='<!-- private-security-draft -->'
SECRET='SECRETTEXT'

echo ""
echo "po_act_private_marker.test.sh"
echo "-----------------------------"

refuse() { # <desc> args...
  local desc="$1"; shift
  local rc=0 out
  out=$(run "$@") || rc=$?
  if [[ $rc -ne 0 && "$out" == *"private-security-draft marker"* && "$out" != *"$SECRET"* ]] \
     && ! grep -q 'gh issue comment\|gh pr comment\|gh run rerun\|update-field\|add-issue' "$LOG"; then
    ok "$desc"
  else bad "$desc" "rc=$rc out=$out calls=$(tr '\n' ' ' < "$LOG")"; fi
}
refuse "log: a marked text is refused, nothing posted" log 5 "note $MARK $SECRET"
refuse "log: other case and spacing" log 5 "x <!--   PRIVATE-Security-Draft  --> $SECRET"
refuse "log: text split over lines" log 5 $'x <!--\nprivate-security-draft\n--> '"$SECRET"
refuse "rerun: a marked comment is refused before any re-run" rerun 77 "$MARK $SECRET"
refuse "block: a marked reason is refused before the status changes" block 5 "$MARK $SECRET"
refuse "unblock: a marked reason is refused before the status changes" unblock 5 "$MARK $SECRET"
refuse "unblock --as-fix: refused" unblock 5 "$MARK $SECRET" --as-fix
rc=0; out=$(printf '%s %s' "$MARK" "$SECRET" | run log 5 -) || rc=$?
[[ $rc -ne 0 && "$out" == *"private-security-draft marker"* ]] && ! grep -q 'gh issue comment' "$LOG"
check "log: a marked text read from stdin is refused" $? "rc=$rc out=$out"
rc=0; out=$(run log 5 "write private-security-draft without the comment signs") || rc=$?
[[ $rc -eq 0 ]] && grep -q 'gh issue comment' "$LOG"
check "log: naming the marker without the comment signs is allowed" $? "rc=$rc out=$out"
out=$(run log 5 "x $MARK") || true
[[ "$out" == *"write private-security-draft without the comment signs"* ]]
check "the refusal says how to name the marker" $? "$out"

echo "== clean text still goes out =="
rc=0; out=$(run log 5 "a clean note") || rc=$?
[[ $rc -eq 0 && "$out" == "LOGGED:5" ]] && grep -q 'gh issue comment 5' "$LOG"
check "log: clean text is posted" $? "rc=$rc out=$out"
rc=0; out=$(run block 5 "a clean reason") || rc=$?
[[ $rc -eq 0 && "$out" == *"BLOCKED:5"* ]] && grep -q 'update-field PVTI_fake0001 status Blocked' "$LOG" && grep -q 'gh issue comment 5' "$LOG"
check "block: clean reason sets Blocked and posts" $? "rc=$rc out=$out calls=$(tr '\n' ' ' < "$LOG")"
rc=0; out=$(run unblock 5 "a clean reason") || rc=$?
[[ $rc -eq 0 && "$out" == *"UNBLOCKED:5"* ]] && grep -q 'update-field PVTI_fake0001 status Ready' "$LOG"
check "unblock: clean reason sets Ready and posts" $? "rc=$rc out=$out"
rc=0; out=$(run rerun 77 "a clean comment") || rc=$?
[[ $rc -eq 0 && "$out" == *"COMMENT_POSTED:77"* ]] && grep -q 'gh run rerun' "$LOG"
check "rerun: clean comment re-runs and posts" $? "rc=$rc out=$out"
rc=0; out=$(run block PVTI_draft0001 "$MARK private reason") || rc=$?
[[ $rc -eq 0 ]] && grep -q 'update-field PVTI_draft0001 status Blocked' "$LOG" && ! grep -q 'gh issue comment' "$LOG"
check "block of a draft item: no text is posted, so the status change is not refused" $? "rc=$rc out=$out calls=$(tr '\n' ' ' < "$LOG")"

echo "== a pull request of a private run takes no free text from log, block or unblock =="
keyed_refuse() { # <desc> <code-prefix> args...
  local desc="$1" prefix="$2"; shift 2
  local rc=0 out
  out=$(run "$@") || rc=$?
  if [[ $rc -eq 3 && "$out" == *"${prefix}"*":${KEYED_WHY:-keyed_slice_branch}"* ]] \
     && ! grep -q 'gh issue comment\|update-field\|add-issue' "$LOG"; then
    ok "$desc"
  else bad "$desc" "rc=$rc out=$out calls=$(tr '\n' ' ' < "$LOG")"; fi
}
export FAKE_PR_NUM=5
for kb in feature/slice-k7m2q5xa-2 feature/slice-K7m2q5xa-2 FEATURE/SLICE-k7m2q5xa-2 feature/slice-foo; do
  export FAKE_PR_BRANCH="$kb"
  keyed_refuse "log on a pull request of '$kb': refused, nothing posted" LOG_REFUSED log 5 "a clean note"
  keyed_refuse "block on a pull request of '$kb': refused before the status changes" BLOCK_REFUSED block 5 "a clean reason"
  keyed_refuse "unblock on a pull request of '$kb': refused before the status changes" UNBLOCK_REFUSED unblock 5 "a clean reason"
done
export FAKE_PR_BRANCH="feature/story-5-agent"
rc=0; out=$(run log 5 "a clean note") || rc=$?
[[ $rc -eq 0 && "$out" == "LOGGED:5" ]]
check "log on a story pull request: posted as before" $? "rc=$rc out=$out"
export FAKE_PR_BRANCH="feature/epic-77-slice-2"
rc=0; out=$(run block 5 "a clean reason") || rc=$?
[[ $rc -eq 0 && "$out" == *"BLOCKED:5"* ]]
check "block on a public slice pull request: as before" $? "rc=$rc out=$out"
rc=0; out=$(run log 6 "a clean note") || rc=$?
[[ $rc -eq 0 && "$out" == "LOGGED:6" ]] && ! grep -q 'pulls/' "$LOG"
check "log on an issue: posted as before, no pull request read" $? "rc=$rc out=$out"
export FAKE_PR_BRANCH="feature/slice-k7m2q5xa-2"
KEYED_WHY=target_unreadable
for rf in issue pull; do
  export FAKE_READ_FAIL="$rf"
  keyed_refuse "log, the $rf read fails: refused (fail closed)" LOG_REFUSED log 5 "a clean note"
  keyed_refuse "block, the $rf read fails: refused (fail closed)" BLOCK_REFUSED block 5 "a clean reason"
  keyed_refuse "unblock, the $rf read fails: refused (fail closed)" UNBLOCK_REFUSED unblock 5 "a clean reason"
done
unset FAKE_READ_FAIL
export FAKE_PR_BRANCH=""
keyed_refuse "log, the branch is empty: refused (fail closed)" LOG_REFUSED log 5 "a clean note"
unset KEYED_WHY FAKE_PR_BRANCH FAKE_PR_NUM

echo "== the check cannot run: fail closed =="
NOCHK="$TMP/nochk"; mkdir -p "$NOCHK"; cp -r "$SRC" "$NOCHK/scripts"; rm -f "$NOCHK/scripts/lib/private-marker.py"
rc=0; : > "$LOG"; out=$(PATH="$BIN:$PATH" CFGMS_TEST_PROJECT_QUEUE="$TMP/pq.sh" CFGMS_TEST_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh" \
  PO_CACHE_DIR="$TMP/po-cache" bash "$NOCHK/scripts/po-act.sh" log 5 "clean" 2>&1) || rc=$?
[[ $rc -ne 0 && "$out" == *"could not be checked"* ]] && ! grep -q 'gh issue comment' "$LOG"
check "log: checker missing: refused" $? "rc=$rc out=$out"
rc=0; : > "$LOG"; out=$(PATH="$BIN:$PATH" CFGMS_TEST_PROJECT_QUEUE="$TMP/pq.sh" CFGMS_TEST_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh" \
  PO_CACHE_DIR="$TMP/po-cache" bash "$NOCHK/scripts/po-act.sh" block 5 "clean" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && ! grep -q 'update-field' "$LOG"
check "block: checker missing: refused before the status changes" $? "rc=$rc out=$out"

echo "-----------------------------"
printf 'ran %d, failed %d\n' "$ran" "$fail"
[[ "$fail" -eq 0 ]] || exit 1
