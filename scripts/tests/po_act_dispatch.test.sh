#!/usr/bin/env bash
# Behavioural test for po-act.sh dispatch's single launch path (FSM harness,
# DESIGN.md §11): the image staleness gate, the Dependencies gate, the
# unfinished-run gate, and the mapping of the supervisor's outcome onto
# po-act's tokens and exit codes.
#
# The image gate refuses a launch on a cfg-agent:latest whose
# `cfgms.build_inputs_hash` label is not this checkout's devcontainer tree
# (Issue #4484 put a gate on this path; the FSM path refuses instead of
# rebuilding, so nothing on the launch path ever retags the image).
#
# Hermetic: lib-fsm-launch.sh provides a fixture checkout, a docker stub that
# fails `run`/`build`/`tag`, a scripted stand-in for supervisor.py and a fake
# project-queue.sh; gh is a PATH stand-in; leases go to
# mock-pipeline-helper.sh.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
# po-act.sh must not run the real `sg tss` from a suite (po_act_tss_reexec.test.sh)
export CFGMS_NO_TSS_REEXEC=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT_REAL="$(cd "${SCRIPT_DIR}/../../../.." && pwd)"
POACT="${REPO_ROOT_REAL}/.claude/tooling/scripts/po-act.sh"
MOCK_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh"
# shellcheck source=lib-fsm-launch.sh
source "${SCRIPT_DIR}/lib-fsm-launch.sh"

for f in "$POACT" "$MOCK_PIPELINE_HELPER"; do
  [[ -f "$f" ]] || { printf 'FAIL: expected file not found: %s\n' "$f" >&2; exit 1; }
done

fail=0; ran=0
ok()   { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad()  { ran=$((ran + 1)); fail=$((fail + 1)); printf '  FAIL  %s\n        %s\n' "$1" "${2:-}"; }
check_eq() {
  local desc="$1" actual="$2" expected="$3"
  if [[ "$actual" == "$expected" ]]; then ok "$desc"
  else bad "$desc" "want: ${expected}  actual: ${actual}"; fi
}
check_contains() {
  local desc="$1" hay="$2" needle="$3"
  if [[ "$hay" == *"$needle"* ]]; then ok "$desc"
  else bad "$desc" "want substring: ${needle}  actual: ${hay}"; fi
}
check_not_contains() {
  local desc="$1" hay="$2" needle="$3"
  if [[ "$hay" != *"$needle"* ]]; then ok "$desc"
  else bad "$desc" "must NOT contain: ${needle}"; fi
}

echo ""
echo "po_act_dispatch.test.sh"
echo "------------------------"

printf '\n== bash -n parses ==\n'
if bash -n "$POACT" 2>/dev/null; then ok "po-act.sh parses"; else bad "po-act.sh parses" "bash -n failed"; fi

SANDBOX="$(mktemp -d)"
trap 'rm -rf "$SANDBOX"' EXIT
fsm_launch_fakes "$SANDBOX"
# The git and state directories of the notes: never the ones under the real
# home. Not there at first: "notes-setup not done".
export CFGMS_MEMORY_GIT_DIR="${SANDBOX}/notes-git" CFGMS_MEMORY_STATE_DIR="${SANDBOX}/notes-state"
CHECKOUT_HASH="$FAKE_IMAGE_LABEL"

# gh stand-in on PATH (the Dependencies gate calls it from Python, where an
# exported shell function is not visible).
cat > "${SANDBOX}/bin/gh" <<'GH_EOF'
#!/usr/bin/env bash
[[ -n "${FAKE_GH_LOG:-}" ]] && printf '%s\n' "$*" >> "$FAKE_GH_LOG"
case "$1 ${2:-}" in
  "auth token") echo "mock-gh-token" ;;
  "issue view") echo "[]" ;;
  "api graphql") exit 0 ;;                       # duplicate-PR guard: no closing PR
  "pr list") exit 0 ;;                           # duplicate-PR guard: no title match
  "pr view")                                     # T16: the head of a PR
    [[ "${FAKE_PR_HEAD:-}" == fail ]] && exit 1
    case "$*" in
      *headRefOid,headRefName*)                  # po-act _pr_head_gate: one read
        printf '%s\t%s\n' 1111111111111111111111111111111111111111 "${FAKE_PR_HEAD_BRANCH:-}" ;;
      *) printf '%s\n' "${FAKE_PR_HEAD_BRANCH:-}" ;;
    esac ;;
  "api user") echo '{"login":"orc-bot"}' ;;      # epic_audit.py: audit-close's identity
  "api repos/cfg-is/cfgms/issues/"*)
    case "$2" in
      */77) echo "open" ;;
      */78) echo "closed" ;;
      */555) echo '{"number":555,"state":"open"}' ;;           # epic_audit.py fix-check
      */555/comments*page=1) if [[ -n "${FAKE_AUDIT_COMMENTS:-}" ]]; then cat "$FAKE_AUDIT_COMMENTS"; else echo '[]'; fi ;;
      */555/comments*) echo '[]' ;;
      *) echo '{"message":"Not Found"}'; exit 1 ;;
    esac ;;
  *) echo "MOCK_GH_UNEXPECTED:$*" >&2; exit 1 ;;
esac
GH_EOF
chmod +x "${SANDBOX}/bin/gh"

run_dispatch() {
  rm -rf "${SANDBOX}/runs"; mkdir -p "${SANDBOX}/runs"
  printf 'Ready\n' > "${SANDBOX}/board-status"
  : > "${SANDBOX}/docker.log"; : > "${SANDBOX}/supervisor.log"
  PATH="${SANDBOX}/bin:${PATH}" \
  CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" \
  CFGMS_AGENT_CAPACITY_GATE=off \
  CFGMS_PO_HOST_CAPS=linux \
  PO_CACHE_DIR="${SANDBOX}/po-cache" \
  bash "$POACT" dispatch "$1" 2>&1
}

printf '\n== T1: stale image -> refused, never rebuilt, nothing launched ==\n'
t1_rc=0
t1_out=$(FAKE_IMAGE_LABEL="some-old-hash" run_dispatch 4242) || t1_rc=$?
check_eq "T1: dispatch exits 3 (refusal)" "$t1_rc" "3"
check_contains "T1: reports IMAGE_STALE" "$t1_out" "IMAGE_STALE:some-old-hash:${CHECKOUT_HASH}"
check_contains "T1: refusal names the condition" "$t1_out" "DISPATCH_REFUSED:4242:image_stale"
check_not_contains "T1: no lease taken" "$t1_out" "CLAIMED"
check_eq "T1: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
check_eq "T1: no docker run / build / tag" \
  "$(grep -cE '^(run|build|tag|image tag) ' "${SANDBOX}/docker.log" || true)" "0"

printf '\n== T2: image without the label -> refused ==\n'
t2_rc=0
t2_out=$(FAKE_IMAGE_LABEL="" run_dispatch 4242) || t2_rc=$?
check_eq "T2: dispatch exits 3" "$t2_rc" "3"
check_contains "T2: missing label reads as none" "$t2_out" "IMAGE_STALE:none:${CHECKOUT_HASH}"

printf '\n== T3: matching image -> one launch path, the supervisor ==\n'
t3_rc=0
t3_out=$(run_dispatch 4242) || t3_rc=$?
check_eq "T3: dispatch exits 0" "$t3_rc" "0"
check_not_contains "T3: no IMAGE_STALE" "$t3_out" "IMAGE_STALE"
check_contains "T3: the run launched its agent" "$t3_out" "FSM_LAUNCHED:4242:cfg-agent-4242"
check_contains "T3: DISPATCHED" "$t3_out" "DISPATCHED:4242"
sup="$(cat "${SANDBOX}/supervisor.log")"
check_contains "T3: supervisor run issue mode with the item and handed-off lease" "$sup" \
  "run issue 4242 --lease-key $(python3 "${SCRIPT_DIR}/../fsm/workkey.py" item-lease story PVTI_fakeitem) --lease-handoff --detach --item-id PVTI_fakeitem"
check_eq "T3: no docker run from po-act itself" "$(grep -c '^run ' "${SANDBOX}/docker.log" || true)" "0"
check_eq "T3: story claimed In Progress" "$(cat "${SANDBOX}/board-status")" "In Progress"

printf '\n== T4: open dependency -> refused before lease ==\n'
t4_rc=0
t4_out=$(FAKE_PQ_BODY=$'## Dependencies\n- #77\n- #78\n' run_dispatch 4242) || t4_rc=$?
check_eq "T4: exits 3" "$t4_rc" "3"
check_contains "T4: names the open dependency" "$t4_out" "DISPATCH_REFUSED:4242:dependency_open #77(open)"
check_not_contains "T4: the closed dependency is not reported" "$t4_out" "#78"
check_eq "T4: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
check_eq "T4: story stays Ready" "$(cat "${SANDBOX}/board-status")" "Ready"

printf '\n== T5: supervisor refusal -> exit 3, claim rolled back ==\n'
t5_rc=0
t5_out=$(FAKE_SUP_MODE="refused:item_mismatch" run_dispatch 4242) || t5_rc=$?
check_eq "T5: exits 3" "$t5_rc" "3"
check_contains "T5: refusal relayed" "$t5_out" "DISPATCH_REFUSED:4242:item_mismatch"
check_contains "T5: claim rolled back" "$t5_out" "ROLLED_BACK:PVTI_fakeitem -> Ready"

printf '\n== T6: supervisor deferral -> exit 0 with DISPATCH_DEFERRED ==\n'
t6_rc=0
t6_out=$(FAKE_SUP_MODE="deferred:lease_held" run_dispatch 4242) || t6_rc=$?
check_eq "T6: exits 0" "$t6_rc" "0"
check_contains "T6: deferral relayed" "$t6_out" "DISPATCH_DEFERRED:4242:lease_held"
check_not_contains "T6: not reported as dispatched" "$t6_out" "DISPATCHED:4242"

printf '\n== T7: FAILED before launch -> exit 1, claim rolled back ==\n'
t7_rc=0
t7_out=$(FAKE_SUP_MODE="failed" run_dispatch 4242) || t7_rc=$?
check_eq "T7: exits 1" "$t7_rc" "1"
check_contains "T7: LAUNCH_FAILED names the run" "$t7_out" "LAUNCH_FAILED:4242:fsm_failed:"
check_eq "T7: story back to Ready" "$(cat "${SANDBOX}/board-status")" "Ready"

run_epic() {
  rm -rf "${SANDBOX}/runs"; mkdir -p "${SANDBOX}/runs"
  : > "${SANDBOX}/docker.log"; : > "${SANDBOX}/supervisor.log"
  PATH="${SANDBOX}/bin:${PATH}" \
  CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" \
  CFGMS_AGENT_CAPACITY_GATE=off \
  CFGMS_PO_HOST_CAPS=linux \
  PO_CACHE_DIR="${SANDBOX}/po-cache" \
  bash "$POACT" dispatch --epic "$@" 2>&1
}
mkdir -p "${SANDBOX}/canon" "${SANDBOX}/memory"

printf '\n== T8: dispatch --epic -> the supervisor in epic mode, the owner container ==\n'
t8_rc=0
t8_out=$(CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 4242) || t8_rc=$?
check_eq "T8: exits 0" "$t8_rc" "0"
check_contains "T8: the run launched the owner container" "$t8_out" "FSM_LAUNCHED:epic-4242:cfg-owner-4242"
check_contains "T8: DISPATCHED_EPIC" "$t8_out" "DISPATCHED_EPIC:4242"
check_eq "T8: supervisor argv" "$(cat "${SANDBOX}/supervisor.log")" \
  "run epic 4242 --lease-key epic-4242 --lease-handoff --detach --item-id PVTI_fakeitem --canon-dir ${SANDBOX}/canon --memory-dir ${SANDBOX}/memory"
check_eq "T8: no docker run from po-act itself" "$(grep -c '^run ' "${SANDBOX}/docker.log" || true)" "0"

printf '\n== T8b: dispatch --epic for a plain issue (no epic label) ==\n'
# A feature or bug fix filed as a plain issue with a project item: po-act
# reads no label (the gh stand-in has none to give); the run adds `epic` at
# its gates (fsm/epic.py, test-fsm-epic.py). /orc start <N> is this call.
: > "${SANDBOX}/gh.log"
t8b_rc=0
t8b_out=$(FAKE_GH_LOG="${SANDBOX}/gh.log" CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" \
  run_epic 4242) || t8b_rc=$?
check_eq "T8b: exits 0" "$t8b_rc" "0"
check_contains "T8b: DISPATCHED_EPIC" "$t8b_out" "DISPATCHED_EPIC:4242"
check_not_contains "T8b: no unexpected GitHub call" "$t8b_out" "MOCK_GH_UNEXPECTED"
check_not_contains "T8b: no label is read or written by po-act" "$(cat "${SANDBOX}/gh.log")" "labels"

printf '\n== T9: dispatch --epic gates ==\n'
t9_rc=0
t9_out=$(run_epic 4242) || t9_rc=$?
check_eq "T9a: no canon or memory directory -> exits 3" "$t9_rc" "3"
check_contains "T9a: refusal names the condition" "$t9_out" "DISPATCH_REFUSED:epic-4242:no_canon_or_memory_dir"
check_eq "T9a: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
t9_rc=0
t9_out=$(CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 555) || t9_rc=$?
check_eq "T9b: an epic with no project item -> exits 3" "$t9_rc" "3"
check_contains "T9b: refusal names the condition" "$t9_out" "DISPATCH_REFUSED:epic-555:no_epic_item"
t9_rc=0
t9_out=$(CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 555 --item-id PVTI_other) || t9_rc=$?
check_eq "T9c: --item-id names the item" "$t9_rc" "0"
check_contains "T9c: item passed on" "$(cat "${SANDBOX}/supervisor.log")" "run epic 555 --lease-key epic-555 --lease-handoff --detach --item-id PVTI_other"
t9_rc=0
t9_out=$(FAKE_IMAGE_LABEL="old" CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 4242) || t9_rc=$?
check_eq "T9d: stale image -> exits 3" "$t9_rc" "3"
check_contains "T9d: refusal names the condition" "$t9_out" "DISPATCH_REFUSED:epic-4242:image_stale"
t9_rc=0
t9_out=$(CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic abc) || t9_rc=$?
check_eq "T9e: a non-numeric epic -> exits 2" "$t9_rc" "2"

printf '\n== T9r: --retry: retry with a reason (canon 2026-12-05-retry-with-a-reason-not-by-count) ==\n'
# run_epic_keep: run_epic without clearing the runs dir (the planted history stays).
run_epic_keep() {
  : > "${SANDBOX}/docker.log"; : > "${SANDBOX}/supervisor.log"
  PATH="${SANDBOX}/bin:${PATH}" \
  CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" \
  CFGMS_AGENT_CAPACITY_GATE=off \
  CFGMS_PO_HOST_CAPS=linux \
  PO_CACHE_DIR="${SANDBOX}/po-cache" \
  CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" \
  bash "$POACT" dispatch --epic "$@" 2>&1
}
# plant_run <run_id> <epic> <age_secs> <end: failed|report> [retry kind] [change] [prior]
# A finished epic run dir as the supervisor leaves it.
plant_run() {
  python3 - "${SANDBOX}/runs" "$@" <<'PY'
import os, sys, time
sys.path.insert(0, os.environ["FAKE_SUP_FSM_DIR"])
import state
base, rid, epic, age, end = sys.argv[1:6]
kind = sys.argv[6] if len(sys.argv) > 6 else ""
change = sys.argv[7] if len(sys.argv) > 7 else ""
prior = sys.argv[8] if len(sys.argv) > 8 else ""
params = {"mode": "epic", "epic": int(epic), "target": f"epic-{epic}", "key": f"epic-{epic}",
          "item_id": "PVTI_other"}
if kind:
    params["retry"] = {"kind": kind, "diagnosis": "a planted diagnosis of a failed run",
                       "change": change, "note_sha256": "", "prior_run_id": prior}
r = state.RunDir(rid, base=base)
r.create(params)
r.append("transition", frm="PREPARE", event="gates_ok", to="OWNER", kind="", reason="")
if end == "failed":
    r.append("note", error="RuntimeError: the owner container stopped", state="OWNER")
    r.append("transition", frm="OWNER", event="failed", to="FAILED", kind="", reason="owner_error")
    r.append("terminal_done", state="FAILED")
else:
    r.append("transition", frm="OWNER", event="done", to="REPORT", kind="", reason="")
    r.append("terminal_done", state="REPORT")
with open(r.p("logs", "supervisor.log"), "w") as fh:
    for i in range(int(os.environ.get("PLANT_LOG_LINES", "5"))):
        fh.write(f"supervisor log line {i} " + os.environ.get("PLANT_LOG_PAD", "") + "\n")
old = time.time() - float(age)
for f in ("run.json", "state.jsonl"):
    os.utime(r.p(f), (old, old))
PY
}
fresh_runs() { rm -rf "${SANDBOX}/runs"; mkdir -p "${SANDBOX}/runs"; }
DIAG="the owner hit a registry timeout with no code signal in the log"
CHANGE="the retry note tells the owner to vendor the module first"

fresh_runs
plant_run epic-555-a 555 100 failed
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry flake --diagnosis "$DIAG") || t9_rc=$?
check_eq "T9r: a flake retry after a FAILED run exits 0" "$t9_rc" "0"
check_eq "T9r: the supervisor gets the retry record" "$(cat "${SANDBOX}/supervisor.log")" \
  "run epic 555 --lease-key epic-555 --lease-handoff --detach --item-id PVTI_other --canon-dir ${SANDBOX}/canon --memory-dir ${SANDBOX}/memory --retry-kind flake --retry-diagnosis=${DIAG} --retry-prior-run epic-555-a"

fresh_runs
plant_run epic-555-a 555 200 failed
plant_run epic-555-b 555 100 failed flake "" epic-555-a
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry flake --diagnosis "$DIAG") || t9_rc=$?
check_eq "T9r: a second flake retry exits 3" "$t9_rc" "3"
check_contains "T9r: refused flake_retry_used" "$t9_out" "DISPATCH_REFUSED:epic-555:flake_retry_used"
check_eq "T9r: flake used: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""

note="${SANDBOX}/retry-note.md"
printf '# Retry note\n\nVendor the module before the build.\n' > "$note"
note_sha=$(sha256sum "$note" | cut -d' ' -f1)
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" --change "$CHANGE" \
  --note-file "$note") || t9_rc=$?
check_eq "T9r: a diagnosed retry after the flake retry exits 0" "$t9_rc" "0"
check_eq "T9r: diagnosed: argv has the change, the prior run and the note" "$(cat "${SANDBOX}/supervisor.log")" \
  "run epic 555 --lease-key epic-555 --lease-handoff --detach --item-id PVTI_other --canon-dir ${SANDBOX}/canon --memory-dir ${SANDBOX}/memory --retry-kind diagnosed --retry-diagnosis=${DIAG} --retry-prior-run epic-555-b --retry-change=${CHANGE} --retry-note-file ${note} --retry-note-sha ${note_sha}"

for bad in "--diagnosis|short|--change|${CHANGE}|diagnosis_too_short" \
           "--diagnosis|${DIAG}|--change|tiny|change_too_short" \
           "--diagnosis||--change|${CHANGE}|diagnosis_missing" \
           "--diagnosis|${DIAG}|--change||change_missing"; do
  IFS='|' read -r f1 v1 f2 v2 want <<< "$bad"
  t9_rc=0
  t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed "$f1" "$v1" "$f2" "$v2") || t9_rc=$?
  check_eq "T9r: ${want} -> exits 3" "$t9_rc" "3"
  check_contains "T9r: ${want} named" "$t9_out" "DISPATCH_REFUSED:epic-555:${want}"
done
check_eq "T9r: refused texts: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""

fresh_runs
plant_run epic-555-a 555 300 failed
plant_run epic-555-b 555 200 failed diagnosed "The retry note tells the owner to vendor the module first." epic-555-a
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" --change "$CHANGE") || t9_rc=$?
check_eq "T9r: a repeated change (case and punctuation aside) exits 3" "$t9_rc" "3"
check_contains "T9r: refused change_repeated" "$t9_out" "DISPATCH_REFUSED:epic-555:change_repeated"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" \
  --change "the spec now names the module path that the owner got wrong") || t9_rc=$?
check_eq "T9r: a new change after a failed diagnosed retry exits 0 (no count)" "$t9_rc" "0"
check_contains "T9r: the prior run is the newest failed run" "$(cat "${SANDBOX}/supervisor.log")" \
  "--retry-prior-run epic-555-b"

# the file forms: read once, one line, bounded
fresh_runs; plant_run epic-555-a 555 200 failed; plant_run epic-555-b 555 100 failed flake "" epic-555-a
mkdir -p "${SANDBOX}/scratch"
printf 'the owner hit a registry timeout\nwith no code signal in the log\n' > "${SANDBOX}/scratch/diag.md"
printf 'the spec now names the proto path\nthat the owner got wrong\n' > "${SANDBOX}/scratch/change.md"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis-file "${SANDBOX}/scratch/diag.md" \
  --change-file "${SANDBOX}/scratch/change.md") || t9_rc=$?
check_eq "T9r: --diagnosis-file and --change-file exit 0" "$t9_rc" "0"
check_contains "T9r: the file texts reach the supervisor as one line each" "$(cat "${SANDBOX}/supervisor.log")" \
  "--retry-diagnosis=the owner hit a registry timeout with no code signal in the log --retry-prior-run epic-555-b --retry-change=the spec now names the proto path that the owner got wrong"
head -c 17000 /dev/zero | tr '\0' 'a' > "${SANDBOX}/scratch/big.md"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis-file "${SANDBOX}/scratch/big.md" \
  --change "$CHANGE") || t9_rc=$?
check_eq "T9r: a diagnosis file over 16 KiB exits 3" "$t9_rc" "3"
check_contains "T9r: diagnosis_file_too_large" "$t9_out" "DISPATCH_REFUSED:epic-555:diagnosis_file_too_large"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" \
  --change "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa") || t9_rc=$?
check_contains "T9r: a change of one word is refused" "$t9_out" "DISPATCH_REFUSED:epic-555:change_too_few_words"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" \
  --diagnosis-file "${SANDBOX}/scratch/diag.md" --change "$CHANGE") || t9_rc=$?
check_eq "T9r: a text and its file exit 2" "$t9_rc" "2"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry flake --diagnosis "$DIAG" --person-start) || t9_rc=$?
check_eq "T9r: --retry and --person-start exit 2" "$t9_rc" "2"

# per host: another host's lease on the epic is newer than this host's FAILED run
fresh_runs; plant_run epic-555-a 555 200 failed; plant_run epic-555-b 555 100 failed flake "" epic-555-a
t9_rc=0
t9_out=$(MOCK_LEASE_STATUS="HELD:epic-555:host-b:exp=1:expired=true" CFGMS_HOST_ID=host-a \
  run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" \
  --change "the owner now builds the proto package first") || t9_rc=$?
check_eq "T9r: another host's epic lease -> exits 3" "$t9_rc" "3"
check_contains "T9r: other_host_newer" "$t9_out" "DISPATCH_REFUSED:epic-555:other_host_newer"
check_eq "T9r: other host: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
# a lease-status read that failed (neither FREE nor HELD) cannot rule out another
# host's lease, so the retry is refused (Issue #154)
t9_rc=0
t9_out=$(MOCK_LEASE_STATUS="LEASE_STATUS_ERROR:epic-555:http_502" CFGMS_HOST_ID=host-a \
  run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" \
  --change "the owner now builds the proto package first") || t9_rc=$?
check_eq "T9r: a lease-status error -> exits 3" "$t9_rc" "3"
check_contains "T9r: epic_lease_unknown" "$t9_out" "DISPATCH_REFUSED:epic-555:epic_lease_unknown"
check_eq "T9r: lease unknown: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
t9_rc=0
t9_out=$(MOCK_LEASE_STATUS="HELD:epic-555:host-a:exp=1:expired=true" CFGMS_HOST_ID=host-a \
  run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" \
  --change "the owner now builds the proto package first") || t9_rc=$?
check_eq "T9r: this host's own stale lease is no other host" "$t9_rc" "0"

# B1: a bare dispatch after a FAILED run is no plain retry
fresh_runs; plant_run epic-555-a 555 200 failed; plant_run epic-555-b 555 100 failed flake "" epic-555-a
for st in Blocked "In Progress"; do
  printf '%s\n' "$st" > "${SANDBOX}/board-status"
  t9_rc=0
  t9_out=$(run_epic_keep 555 --item-id PVTI_other) || t9_rc=$?
  check_eq "T9r: a bare dispatch after FAILED with the item at ${st} exits 3" "$t9_rc" "3"
  check_contains "T9r: retry_flag_required (${st})" "$t9_out" "DISPATCH_REFUSED:epic-555:retry_flag_required"
  check_eq "T9r: bare dispatch (${st}): the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
done
printf 'Ready\n' > "${SANDBOX}/board-status"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other) || t9_rc=$?
check_eq "T9r: a bare dispatch after FAILED with the item at Ready exits 0" "$t9_rc" "0"
check_contains "T9r: the Ready start is recorded as a person's start" "$(cat "${SANDBOX}/supervisor.log")" \
  "--person-start ready"
fresh_runs; plant_run epic-555-a 555 200 failed; plant_run epic-555-b 555 100 failed flake "" epic-555-a
printf 'Blocked\n' > "${SANDBOX}/board-status"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --person-start) || t9_rc=$?
check_eq "T9r: --person-start after FAILED exits 0" "$t9_rc" "0"
check_contains "T9r: --person-start is recorded" "$(cat "${SANDBOX}/supervisor.log")" "--person-start flag"
check_not_contains "T9r: a person's start has no retry record" "$(cat "${SANDBOX}/supervisor.log")" "--retry-kind"
# The window ends only at a person's start: a bare run after a flake retry
# that did not end FAILED (lease_lost) keeps it open.
fresh_runs; plant_run epic-555-a 555 300 failed; plant_run epic-555-b 555 200 report flake "" epic-555-a
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other) || t9_rc=$?
check_eq "T9r: a bare dispatch after a retry that did not end FAILED exits 3" "$t9_rc" "3"
check_contains "T9r: open window: retry_flag_required" "$t9_out" \
  "DISPATCH_REFUSED:epic-555:retry_flag_required (the epic's retry history on this host is open (OPEN:epic-555-b)"
check_eq "T9r: open window: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
# A run index that cannot be read fails closed: no bare start.
fresh_runs; plant_run epic-555-a 555 300 report
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other) || t9_rc=$?
check_eq "T9r: a clean history: a bare dispatch at Blocked exits 0" "$t9_rc" "0"
check_not_contains "T9r: a clean history: no person's start recorded" "$(cat "${SANDBOX}/supervisor.log")" \
  "--person-start"
: > "${SANDBOX}/runs-file"
t9_rc=0
t9_out=$(CFGMS_FSM_RUNS_DIR="${SANDBOX}/runs-file" run_epic_keep 555 --item-id PVTI_other) || t9_rc=$?
check_eq "T9r: an unreadable run index: a bare dispatch at Blocked exits 3" "$t9_rc" "3"
check_contains "T9r: an unreadable run index fails closed" "$t9_out" \
  "DISPATCH_REFUSED:epic-555:retry_flag_required (the epic's retry history on this host is open (UNKNOWN)"
check_eq "T9r: unreadable run index: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
rm -f "${SANDBOX}/runs-file"
printf 'Ready\n' > "${SANDBOX}/board-status"

# --audit-fix (canon 2026-12-20-pipeline-speed-plan item 2): after an epic
# audit whose gaps are all in scope, orc starts the fix run with no person's
# start, also while the retry window is open; once per person's start.
# Out-of-scope gaps keep the gate. The marker counts only from the login that
# audit-close posts as (gh api user: orc-bot here) and binds the base sha.
# The fix run is recorded before it starts (ledger + the audited run's dir).
AB=0123456789abcdef0123456789abcdef01234567
audit_comments="${SANDBOX}/audit-comments.json"
audit_marker() {  # audit_marker <scope> [login] [run]
  printf '[{"author_association":"OWNER","user":{"login":"%s"},"body":"<!-- cfgms-owner-epic-audit run=%s verdict=INCOMPLETE scope=%s base=%s -->\\ngap"}]\n' \
    "${2:-orc-bot}" "${3:-epic-555-b}" "$1" "$AB" > "$audit_comments"
}
# audit_history [last]: a FAILED run, a retry that ended REPORT, and with
# `last` the fix run after it, ended REPORT too
audit_history() {
  fresh_runs; plant_run epic-555-a 555 300 failed; plant_run epic-555-b 555 200 report flake "" epic-555-a
  if [[ -n "${1:-}" ]]; then plant_run "$1" 555 100 report; fi
}
audit_fix() {  # audit_fix <run> [base] [more dispatch arguments]
  t9_rc=0
  t9_out=$(FAKE_AUDIT_COMMENTS="$audit_comments" run_epic_keep 555 --item-id PVTI_other --audit-fix "$1" --audit-base "${2:-$AB}" "${@:3}") || t9_rc=$?
}
rm -rf "${SANDBOX}/po-cache/audit-fix"
audit_history; audit_marker in
printf 'Blocked\n' > "${SANDBOX}/board-status"
audit_fix epic-555-b
check_eq "T9a: --audit-fix on an in-scope audit exits 0 with the window open" "$t9_rc" "0"
check_contains "T9a: the owner run starts" "$(cat "${SANDBOX}/supervisor.log")" "run epic 555 --lease-key epic-555"
check_not_contains "T9a: no person's start is recorded" "$(cat "${SANDBOX}/supervisor.log")" "--person-start"
check_not_contains "T9a: no retry record" "$(cat "${SANDBOX}/supervisor.log")" "--retry-kind"
check_contains "T9a: the fix run is in the ledger" "$(cat "${SANDBOX}/po-cache/audit-fix/epic-555.jsonl")" '"kind": "fix"'
check_contains "T9a: the fix run is in the audited run's dir" "$(cat "${SANDBOX}/runs/epic-555-b/audit-fix.json")" '"run": "epic-555-b"'
# the fix run ended and was audited in scope again: a second automatic fix
# run without a person's start is refused, by the ledger alone ...
audit_history epic-555-c; audit_marker in orc-bot epic-555-c
audit_fix epic-555-c
check_eq "T9a: a second --audit-fix exits 3" "$t9_rc" "3"
check_contains "T9a: refused audit_fix_needs_diagnosis" "$t9_out" "DISPATCH_REFUSED:epic-555:audit_fix_needs_diagnosis"
check_eq "T9a: second fix: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
# ... and by the run record alone, with the ledger gone
audit_history epic-555-c; audit_marker in orc-bot epic-555-c
printf '{"run": "epic-555-b", "epic": 555, "at": %s}\n' "$(date +%s)" > "${SANDBOX}/runs/epic-555-b/audit-fix.json"
rm -rf "${SANDBOX}/po-cache/audit-fix"
audit_fix epic-555-c
check_contains "T9a: the run record counts without the ledger" "$t9_out" "DISPATCH_REFUSED:epic-555:audit_fix_needs_diagnosis"
# a further fix run with a new diagnosis and a new change goes (the old record has no text: it blocks nothing)
printf 'The first fix run did not add the web filter that criterion two names.\n' > "${SANDBOX}/diag1.txt"
printf 'The slice plan now adds the filter in web/ and its CLI flag.\n' > "${SANDBOX}/change1.txt"
audit_fix epic-555-c "$AB" --diagnosis-file "${SANDBOX}/diag1.txt" --change-file "${SANDBOX}/change1.txt"
check_eq "T9a: a further fix run with a diagnosis and a change exits 0" "$t9_rc" "0"
check_contains "T9a: the texts are in the ledger" "$(cat "${SANDBOX}/po-cache/audit-fix/epic-555.jsonl")" '"change": "The slice plan now adds the filter in web/ and its CLI flag."'
check_contains "T9a: the texts are in the run record" "$(cat "${SANDBOX}/runs/epic-555-c/audit-fix.json")" '"diagnosis": "The first fix run did not add'
# a third one that repeats the change is refused
audit_history epic-555-c; audit_marker in orc-bot epic-555-c
printf 'The first run left the filter out, a different reading of the same gap.\n' > "${SANDBOX}/diag2.txt"
audit_history epic-555-d; audit_marker in orc-bot epic-555-d
audit_fix epic-555-d "$AB" --diagnosis-file "${SANDBOX}/diag2.txt" --change-file "${SANDBOX}/change1.txt"
check_contains "T9a: the same change is refused" "$t9_out" "DISPATCH_REFUSED:epic-555:audit_fix_repeated_change"
check_eq "T9a: the repeated change: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
# the founder's start resets it
audit_history
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --person-start) || t9_rc=$?
check_eq "T9a: the person's start exits 0" "$t9_rc" "0"
check_contains "T9a: the person's start is in the ledger" "$(cat "${SANDBOX}/po-cache/audit-fix/epic-555.jsonl")" '"kind": "person"'
sleep 1
audit_history epic-555-c; audit_marker in orc-bot epic-555-c
audit_fix epic-555-c
check_eq "T9a: after a person's start one --audit-fix goes again" "$t9_rc" "0"
# fail closed: the record cannot be written -> no start
audit_history; audit_marker in
rm -rf "${SANDBOX}/po-cache/audit-fix"
chmod a-w "${SANDBOX}/runs/epic-555-b"
audit_fix epic-555-b
chmod u+w "${SANDBOX}/runs/epic-555-b"
check_eq "T9a: an unwritable record exits 3" "$t9_rc" "3"
check_contains "T9a: audit_fix_record_failed" "$t9_out" "DISPATCH_REFUSED:epic-555:audit_fix_record_failed"
check_eq "T9a: no record: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
# the refusals
for case_ in "out|orc-bot|$AB|audit_fix_not_in_scope" \
             "in|a-collaborator|$AB|audit_fix_not_audited" \
             "in|orc-bot|ffffffffffffffffffffffffffffffffffffffff|audit_fix_base_mismatch"; do
  IFS='|' read -r sc who base want <<< "$case_"
  audit_history; audit_marker "$sc" "$who"
  rm -rf "${SANDBOX}/po-cache/audit-fix"
  audit_fix epic-555-b "$base"
  check_eq "T9a: ${want} exits 3" "$t9_rc" "3"
  check_contains "T9a: ${want}" "$t9_out" "DISPATCH_REFUSED:epic-555:${want}"
  check_eq "T9a: ${want}: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
done
audit_history; audit_marker in
audit_fix epic-555-a
check_contains "T9a: a run that is not the last is refused" "$t9_out" "DISPATCH_REFUSED:epic-555:audit_fix_not_last_run:epic-555-b"
for args in "--audit-fix epic-555-b --audit-base $AB --person-start" "--audit-fix epic-555-b" \
            "--audit-fix epic-555-b --audit-base abc" "--audit-base $AB"; do
  t9_rc=0
  # shellcheck disable=SC2086
  t9_out=$(run_epic_keep 555 --item-id PVTI_other $args) || t9_rc=$?
  check_eq "T9a: usage ${args} exits 2" "$t9_rc" "2"
done
printf 'Ready\n' > "${SANDBOX}/board-status"

fresh_runs
plant_run epic-555-a 555 300 failed
plant_run epic-555-b 555 200 failed diagnosed "the first change made before the retry" epic-555-a
python3 - "${SANDBOX}/runs/epic-555-b/run.json" "$note_sha" <<'PY'
import json, sys
p, sha = sys.argv[1:3]
d = json.load(open(p)); d["retry"]["note_sha256"] = sha; json.dump(d, open(p, "w"))
PY
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" \
  --change "a wholly new change to the build steps" --note-file "$note") || t9_rc=$?
check_eq "T9r: the note of an earlier retry again -> exits 3" "$t9_rc" "3"
check_contains "T9r: a repeated note is change_repeated" "$t9_out" "DISPATCH_REFUSED:epic-555:change_repeated"

fresh_runs
plant_run epic-555-a 555 100 report
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry flake --diagnosis "$DIAG") || t9_rc=$?
check_eq "T9r: no FAILED run -> exits 3" "$t9_rc" "3"
check_contains "T9r: refused no_failed_run" "$t9_out" "DISPATCH_REFUSED:epic-555:no_failed_run"

fresh_runs
plant_run epic-555-a 555 100 failed
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry flake --diagnosis "$DIAG" --change "$CHANGE") || t9_rc=$?
check_contains "T9r: a flake retry takes no change" "$t9_out" "DISPATCH_REFUSED:epic-555:flake_takes_no_change"
printf '\x00binary' > "${SANDBOX}/bad-note.md"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" --change "$CHANGE" \
  --note-file "${SANDBOX}/bad-note.md") || t9_rc=$?
check_contains "T9r: a note with control characters is refused" "$t9_out" "DISPATCH_REFUSED:epic-555:note_has_control_characters"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry diagnosed --diagnosis "$DIAG" --change "$CHANGE" \
  --note-file "${SANDBOX}/no-such-note.md") || t9_rc=$?
check_contains "T9r: a missing note is refused" "$t9_out" "DISPATCH_REFUSED:epic-555:note_unreadable"

t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --auto-retry) || t9_rc=$?
check_eq "T9r: --auto-retry is refused as a usage error" "$t9_rc" "2"
check_contains "T9r: --auto-retry: the refusal says what to use" "$t9_out" "--retry flake --diagnosis-file PATH"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --diagnosis "$DIAG") || t9_rc=$?
check_eq "T9r: --diagnosis without --retry exits 2" "$t9_rc" "2"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry) || t9_rc=$?
check_eq "T9r: --retry with no kind exits 2" "$t9_rc" "2"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry sometimes --diagnosis "$DIAG") || t9_rc=$?
check_eq "T9r: an unknown kind exits 2" "$t9_rc" "2"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --bogus) || t9_rc=$?
check_eq "T9r: an unknown argument exits 2" "$t9_rc" "2"
check_eq "T9r: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""

printf '\n== T9s: escalate records a reason; the retry is then refused ==\n'
poact_plain() {
  PATH="${SANDBOX}/bin:${PATH}" PO_CACHE_DIR="${SANDBOX}/po-cache" bash "$POACT" "$@" 2>&1
}
fresh_runs
plant_run epic-555-a 555 100 failed
t9_rc=0
t9_out=$(poact_plain escalate --epic 555 --reason unexplained --detail "short") || t9_rc=$?
check_eq "T9s: a short detail exits 2" "$t9_rc" "2"
check_contains "T9s: detail_too_short" "$t9_out" "ESCALATE_REFUSED:epic-555:detail_too_short"
t9_rc=0
t9_out=$(poact_plain escalate --epic 555 --reason bored --detail "the owner log ends with no error at all") || t9_rc=$?
check_eq "T9s: an unknown reason exits 2" "$t9_rc" "2"
check_contains "T9s: reason_unknown" "$t9_out" "ESCALATE_REFUSED:epic-555:reason_unknown"
t9_rc=0
t9_out=$(poact_plain escalate --epic 555 --reason unexplained --detail "the owner log ends with no error at all") || t9_rc=$?
check_eq "T9s: escalate exits 0" "$t9_rc" "0"
check_eq "T9s: ESCALATED names the reason and the run" "$t9_out" "ESCALATED:epic-555:unexplained:epic-555-a"
check_contains "T9s: escalation.json is in the run dir" "$(cat "${SANDBOX}/runs/epic-555-a/escalation.json")" \
  '"reason": "unexplained"'
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --retry flake --diagnosis "$DIAG") || t9_rc=$?
check_contains "T9s: a retry of an escalated failure is refused" "$t9_out" "DISPATCH_REFUSED:epic-555:escalated"
printf 'Blocked\n' > "${SANDBOX}/board-status"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other) || t9_rc=$?
check_eq "T9s: a bare dispatch of an escalated Blocked item is refused (no plain retry)" "$t9_rc" "3"
check_contains "T9s: retry_flag_required" "$t9_out" "DISPATCH_REFUSED:epic-555:retry_flag_required"
t9_rc=0
t9_out=$(poact_plain retry-wait --epic 555 --fix 77) || t9_rc=$?
check_eq "T9s: retry-wait on an escalated failure exits 3" "$t9_rc" "3"
check_contains "T9s: RETRY_WAIT_REFUSED escalated" "$t9_out" "RETRY_WAIT_REFUSED:epic-555:escalated"
t9_rc=0
t9_out=$(run_epic_keep 555 --item-id PVTI_other --person-start) || t9_rc=$?
check_eq "T9s: a person's start (--person-start) goes" "$t9_rc" "0"
check_contains "T9s: the person's start is recorded" "$(cat "${SANDBOX}/supervisor.log")" "--person-start flag"
check_not_contains "T9s: a person's start has no retry record" "$(cat "${SANDBOX}/supervisor.log")" "--retry-kind"
printf 'Ready\n' > "${SANDBOX}/board-status"
fresh_runs
plant_run epic-555-a 555 100 failed
printf 'the owner log stops\nwith no error and no blocked.md\n' > "${SANDBOX}/scratch/detail.md"
t9_rc=0
t9_out=$(poact_plain escalate --epic 555 --reason unexplained --detail-file "${SANDBOX}/scratch/detail.md") || t9_rc=$?
check_eq "T9s: escalate --detail-file exits 0" "$t9_rc" "0"
check_contains "T9s: the detail file is one line in escalation.json" "$(cat "${SANDBOX}/runs/epic-555-a/escalation.json")" \
  '"detail": "the owner log stops with no error and no blocked.md"'

printf '\n== T9w: retry-wait records the fix issue a FAILED item waits for ==\n'
fresh_runs
plant_run epic-555-a 555 100 failed
t9_rc=0
t9_out=$(poact_plain retry-wait --epic 555 --fix 77) || t9_rc=$?
check_eq "T9w: exits 0" "$t9_rc" "0"
check_eq "T9w: RETRY_WAIT names the fix and the run" "$t9_out" "RETRY_WAIT:epic-555:fix-77:epic-555-a"
check_contains "T9w: retry-wait.json is in the run dir" "$(cat "${SANDBOX}/runs/epic-555-a/retry-wait.json")" '"fix": 77'
for bad in "--epic 555" "--epic 555 --fix abc" "--epic x --fix 77" "--epic 555 --fix 77 --bogus"; do
  t9_rc=0
  # shellcheck disable=SC2086
  t9_out=$(poact_plain retry-wait $bad) || t9_rc=$?
  check_eq "T9w: usage error (${bad}) exits 2" "$t9_rc" "2"
done
t9_rc=0
t9_out=$(poact_plain retry-wait --epic 555 --fix 555) || t9_rc=$?
check_eq "T9w: the epic itself is no fix issue (exit 2)" "$t9_rc" "2"
fresh_runs
plant_run epic-555-a 555 100 report
t9_rc=0
t9_out=$(poact_plain retry-wait --epic 555 --fix 77) || t9_rc=$?
check_eq "T9w: no FAILED run -> exits 3" "$t9_rc" "3"
check_contains "T9w: no_failed_run" "$t9_out" "RETRY_WAIT_REFUSED:epic-555:no_failed_run"
fresh_runs
plant_run epic-555-a 555 100 report
t9_rc=0
t9_out=$(poact_plain escalate --epic 555 --reason out_of_scope --detail "the fix is in another epic's area") || t9_rc=$?
check_eq "T9s: no FAILED run -> exits 3" "$t9_rc" "3"
check_contains "T9s: no_failed_run" "$t9_out" "ESCALATE_REFUSED:epic-555:no_failed_run"

printf '\n== T9f: flake-note copies the flake note of orc into the shared notes ==\n'
# po-act.sh's checkout is the stand-in repo (CFGMS_TEST_REPO_ROOT, in the sandbox)
FL_SCRATCH="${CFGMS_TEST_REPO_ROOT}/.pipeline-scratch/orc"
mkdir -p "$FL_SCRATCH" "${SANDBOX}/memory"
fresh_runs
plant_run epic-555-a 555 100 failed
printf 'A registry timeout in the image pull, with no code signal.\n' > "${FL_SCRATCH}/flake.md"
fl_note() { CFGMS_MEMORY_DIR="${SANDBOX}/memory" poact_plain flake-note "$@"; }
t9_rc=0
t9_out=$(fl_note --epic 555 --run epic-555-a --file "${FL_SCRATCH}/flake.md") || t9_rc=$?
check_eq "T9f: exits 0" "$t9_rc" "0"
check_eq "T9f: FLAKE_NOTE names the note" "$t9_out" "FLAKE_NOTE:epic-555:epic-555-a:areas/shared/memory/flake-555-epic-555-a.md"
fl_text="$(cat "${SANDBOX}/memory/areas/shared/memory/flake-555-epic-555-a.md")"
check_contains "T9f: the owner-note header" "$fl_text" $'area: shared\nauthor: orc\ndate: '
check_contains "T9f: the text of orc" "$fl_text" "A registry timeout in the image pull"
t9_rc=0
t9_out=$(fl_note --epic 555 --run epic-555-a --file "${FL_SCRATCH}/flake.md") || t9_rc=$?
check_eq "T9f: a second note for the same run exits 3" "${t9_rc}:${t9_out%% (*}" "3:FLAKE_NOTE_REFUSED:epic-555:exists"
printf 'a note outside the scratch folder of orc\n' > "${SANDBOX}/outside.md"
ln -s "${SANDBOX}/outside.md" "${FL_SCRATCH}/link.md"
for f in "${SANDBOX}/outside.md" "${FL_SCRATCH}/link.md" "${FL_SCRATCH}/../../../outside.md"; do
  t9_rc=0
  t9_out=$(fl_note --epic 555 --run epic-555-b --file "$f") || t9_rc=$?
  check_eq "T9f: refused outside the scratch folder (${f##*/})" "${t9_rc}:${t9_out%% (*}" \
    "3:FLAKE_NOTE_REFUSED:epic-555:file_outside_scratch"
done
head -c 17000 /dev/zero | tr '\0' 'x' > "${FL_SCRATCH}/big.md"
t9_rc=0
t9_out=$(fl_note --epic 555 --run epic-555-a --file "${FL_SCRATCH}/big.md") || t9_rc=$?
check_eq "T9f: a big file is refused" "${t9_rc}:${t9_out}" "3:FLAKE_NOTE_REFUSED:epic-555:file_too_large"
t9_rc=0
t9_out=$(fl_note --epic 555 --run epic-777-a --file "${FL_SCRATCH}/flake.md") || t9_rc=$?
check_eq "T9f: a run that is not the epic's is refused" "${t9_rc}:${t9_out%% (*}" "3:FLAKE_NOTE_REFUSED:epic-555:unknown_run"
for bad in "--epic 555 --run epic-555-a" "--epic x --run epic-555-a --file f" "--epic 555 --run ../x --file f" \
           "--epic 555 --run epic-555-a --file f --bogus"; do
  t9_rc=0
  # shellcheck disable=SC2086
  t9_out=$(fl_note $bad) || t9_rc=$?
  check_eq "T9f: usage error (${bad}) exits 2" "$t9_rc" "2"
done

printf '\n== T9t: run-failure prints the failure, read-only and bounded ==\n'
fresh_runs
plant_run epic-555-a 555 100 failed
t9_rc=0
t9_out=$(poact_plain run-failure epic-555-a) || t9_rc=$?
check_eq "T9t: exits 0" "$t9_rc" "0"
check_contains "T9t: first line" "$t9_out" "RUN_FAILURE:epic-555-a"
t9_nonce=$(printf '%s\n' "$t9_out" | sed -n '2s/^=== RUN-FAILURE DATA \([0-9a-f]*\) BEGIN ===$/\1/p')
check_eq "T9t: the data begins with a nonce marker" "$(( ${#t9_nonce} == 16 ))" "1"
check_eq "T9t: the data ends with the same marker" "$(printf '%s\n' "$t9_out" | tail -1)" \
  "=== RUN-FAILURE DATA ${t9_nonce} END ==="
t9_out2=$(poact_plain run-failure epic-555-a) || true
check_not_contains "T9t: a new nonce for each call" "$t9_out2" "DATA ${t9_nonce} BEGIN"
check_contains "T9t: end state and reason" "$t9_out" "state: FAILED  reason: owner_error"
check_contains "T9t: the error note" "$t9_out" "OWNER: RuntimeError: the owner container stopped"
check_contains "T9t: the supervisor log tail" "$t9_out" "supervisor log line 4"
fresh_runs
PLANT_LOG_LINES=5000 PLANT_LOG_PAD="$(printf 'x%.0s' $(seq 1 400))" plant_run epic-555-a 555 100 failed
t9_out=$(poact_plain run-failure epic-555-a) || true
check_eq "T9t: a large log is cut (at most 16000 characters, the cut line and the markers)" \
  "$(( ${#t9_out} <= 16250 ))" "1"
check_contains "T9t: a long line is cut" "$t9_out" " ..."
t9_rc=0
t9_out=$(poact_plain run-failure epic-555-nope) || t9_rc=$?
check_eq "T9t: an unknown run exits 3" "$t9_rc" "3"
check_contains "T9t: unknown_run" "$t9_out" "RUN_FAILURE_REFUSED:epic-555-nope:unknown_run"
t9_rc=0
t9_out=$(poact_plain run-failure '../etc') || t9_rc=$?
check_eq "T9t: a run id with a path exits 2" "$t9_rc" "2"

printf '\n== T9f: canon and memory default to the folders next to the cfgms checkout ==\n'
# CFGMS_TEST_REPO_ROOT is ${SANDBOX}/img-repo, so the defaults are
# ${SANDBOX}/cfgms-canon and ${SANDBOX}/cfgms-memory.
run_epic_noenv() { ( unset CFGMS_CANON_DIR CFGMS_MEMORY_DIR; run_epic "$@" ); }
t9_rc=0
t9_out=$(run_epic_noenv 4242) || t9_rc=$?
check_eq "T9f: no variable and no default folder -> exits 3" "$t9_rc" "3"
check_contains "T9f: the refusal names both resolved paths" "$t9_out" \
  "DISPATCH_REFUSED:epic-4242:no_canon_or_memory_dir (canon ${SANDBOX}/cfgms-canon, memory ${SANDBOX}/cfgms-memory:"
mkdir -p "${SANDBOX}/cfgms-canon"
t9_rc=0
t9_out=$(run_epic_noenv 4242) || t9_rc=$?
check_eq "T9f: only the canon default is there -> exits 3" "$t9_rc" "3"
check_eq "T9f: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
mkdir -p "${SANDBOX}/cfgms-memory"
t9_rc=0
t9_out=$(run_epic_noenv 4242) || t9_rc=$?
check_eq "T9f: both defaults are there -> exits 0" "$t9_rc" "0"
check_eq "T9f: the supervisor gets the default folders" "$(cat "${SANDBOX}/supervisor.log")" \
  "run epic 4242 --lease-key epic-4242 --lease-handoff --detach --item-id PVTI_fakeitem --canon-dir ${SANDBOX}/cfgms-canon --memory-dir ${SANDBOX}/cfgms-memory"
t9_rc=0
t9_out=$(CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 4242) || t9_rc=$?
check_contains "T9f: a set variable wins over a default that is there" "$(cat "${SANDBOX}/supervisor.log")" \
  "--canon-dir ${SANDBOX}/canon --memory-dir ${SANDBOX}/memory"
t9_rc=0
t9_out=$(CFGMS_CANON_DIR="${SANDBOX}/no-such-canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 4242) || t9_rc=$?
check_eq "T9f: a set variable that names no folder -> exits 3, the default is not used" "$t9_rc" "3"
check_contains "T9f: the refusal names the set path" "$t9_out" "no_canon_or_memory_dir (canon ${SANDBOX}/no-such-canon,"
rm -rf "${SANDBOX}/cfgms-canon" "${SANDBOX}/cfgms-memory"

printf '\n== T9g: a memory folder with a .git entry and no notes setup is refused ==\n'
# Agents write the memory folder: its .git is never trusted.
mkdir -p "${SANDBOX}/memory-git/.git" "${SANDBOX}/memory-gitfile" "${SANDBOX}/memory-gitlink"
: > "${SANDBOX}/memory-gitfile/.git"
ln -s "${SANDBOX}/points-nowhere" "${SANDBOX}/memory-gitlink/.git"
for t9_kind in git gitfile gitlink; do
  t9_rc=0
  t9_out=$(CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory-${t9_kind}" run_epic 4242) || t9_rc=$?
  check_eq "T9g (${t9_kind}): exits 3" "$t9_rc" "3"
  check_eq "T9g (${t9_kind}): the refusal names the entry and the way out" "$t9_out" \
    "DISPATCH_REFUSED:epic-4242:memory_dir_has_git (${SANDBOX}/memory-${t9_kind}/.git; no git directory of the notes at ${SANDBOX}/notes-git; run: po-act.sh notes-setup)"
  check_eq "T9g (${t9_kind}): the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
  check_eq "T9g (${t9_kind}): the entry is still there" \
    "$([[ -e "${SANDBOX}/memory-${t9_kind}/.git" || -L "${SANDBOX}/memory-${t9_kind}/.git" ]] && echo there)" "there"
done

printf '\n== T9h: with the notes set up, the launch moves the .git entry away and goes on ==\n'
git init -q --bare "${SANDBOX}/notes-git"
for t9_kind in git gitfile gitlink; do
  t9_rc=0
  t9_out=$(CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory-${t9_kind}" run_epic 4242) || t9_rc=$?
  check_eq "T9h (${t9_kind}): exits 0" "$t9_rc" "0"
  check_contains "T9h (${t9_kind}): a NOTE line says where the entry went" "$t9_out" \
    "DISPATCH_NOTE:epic-4242:memory_git_quarantined (${SANDBOX}/memory-${t9_kind}/.git -> ${SANDBOX}/notes-state/quarantine/git-"
  check_contains "T9h (${t9_kind}): launched" "$t9_out" "FSM_LAUNCHED:epic-4242:"
  check_eq "T9h (${t9_kind}): the entry is gone from the folder" \
    "$([[ -e "${SANDBOX}/memory-${t9_kind}/.git" || -L "${SANDBOX}/memory-${t9_kind}/.git" ]] || echo gone)" "gone"
done
check_eq "T9h: the link was moved as a link" \
  "$(find "${SANDBOX}/notes-state/quarantine" -maxdepth 1 -name 'git-*' -type l | wc -l | tr -d ' ')" "1"
: > "${SANDBOX}/memory-gitfile/.git"
chmod 500 "${SANDBOX}/notes-state/quarantine"
t9_rc=0
t9_out=$(CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory-gitfile" run_epic 4242) || t9_rc=$?
chmod 700 "${SANDBOX}/notes-state/quarantine"
check_eq "T9h: an entry that cannot be moved -> exits 3" "$t9_rc" "3"
check_eq "T9h: refused, remove it by hand" "$t9_out" \
  "DISPATCH_REFUSED:epic-4242:memory_dir_git_not_movable (${SANDBOX}/memory-gitfile/.git; remove it by hand)"
check_eq "T9h: not movable: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
rm -f "${SANDBOX}/memory-gitfile/.git"
rm -rf "${SANDBOX}/notes-git"
mkdir -p "${SANDBOX}/memory-git/.git"
# A host with no room: the capacity gate defers. The .git refusal comes first.
printf '#!/usr/bin/env bash\n[[ "$1" == capacity ]] && { echo "ram 99%%"; exit 1; }\nexit 0\n' > "${SANDBOX}/dispatch-full.sh"
chmod +x "${SANDBOX}/dispatch-full.sh"
run_epic_full_host() {  # run_epic_full_host <memory dir>: run_epic with the capacity gate on
  rm -rf "${SANDBOX}/runs"; mkdir -p "${SANDBOX}/runs"
  : > "${SANDBOX}/supervisor.log"
  PATH="${SANDBOX}/bin:${PATH}" CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" CFGMS_AGENT_CAPACITY_GATE=on \
  CFGMS_TEST_DISPATCH="${SANDBOX}/dispatch-full.sh" CFGMS_PO_HOST_CAPS=linux \
  PO_CACHE_DIR="${SANDBOX}/po-cache" CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="$1" \
  bash "$POACT" dispatch --epic 4242 2>&1
}
t9_out=$(run_epic_full_host "${SANDBOX}/memory") || true
check_contains "T9g: the stand-in host is full (a clean folder is deferred)" "$t9_out" "DISPATCH_DEFERRED:epic-4242:resources"
t9_out=$(run_epic_full_host "${SANDBOX}/memory-git") || true
check_contains "T9g: refused before the capacity gate" "$t9_out" "DISPATCH_REFUSED:epic-4242:memory_dir_has_git"
check_not_contains "T9g: not deferred" "$t9_out" "DISPATCH_DEFERRED"

printf '\n== T9j: a state directory of notes-sync that overlaps the memory folder is refused ==\n'
t9_rc=0
t9_out=$(CFGMS_MEMORY_STATE_DIR="${SANDBOX}/memory/st" CFGMS_CANON_DIR="${SANDBOX}/canon" \
  CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 4242) || t9_rc=$?
check_eq "T9j: state dir inside the memory folder -> refused, exits 3" "${t9_rc}:${t9_out}" \
  "3:DISPATCH_REFUSED:epic-4242:state_dir_in_folder (state directory ${SANDBOX}/memory/st, memory folder ${SANDBOX}/memory)"
check_eq "T9j: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""

printf '\n== T9i: a new owner needs 1 launch slot + the shared review reserve, a story one slot ==\n'
# The stand-in answers like agent-dispatch.sh capacity: the line, or --json.
mk_slots() {  # mk_slots <name> <raw_free_slots> <review_reserve> <free_slots line value>
  cat > "${SANDBOX}/dispatch-$1.sh" <<EOF
#!/usr/bin/env bash
if [[ "\$1" == capacity && "\${2:-}" == --json ]]; then
  echo '{"can_launch": true, "free_slots": $4, "raw_free_slots": $2, "review_reserve": $3, "reserve_applied": false}'
  exit 0
fi
[[ "\$1" == capacity ]] && { echo "CAPACITY_OK:slots=$4"; exit 0; }
exit 0
EOF
  chmod +x "${SANDBOX}/dispatch-$1.sh"
}
mk_slots idle1 1 1 1           # an idle host with 1 raw slot: only the reserve is left
mk_slots idle2 2 1 2           # 2 raw slots: the owner's slot + the shared reserve
mk_slots idle3 3 1 3
mk_slots noreserve 2 0 2
mk_slots noreserve1 1 0 1
mk_slots story1 1 1 1
run_epic_slots() {  # run_epic_slots <stand-in name>
  rm -rf "${SANDBOX}/runs"; mkdir -p "${SANDBOX}/runs"
  : > "${SANDBOX}/supervisor.log"
  PATH="${SANDBOX}/bin:${PATH}" CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" CFGMS_AGENT_CAPACITY_GATE=on \
  CFGMS_TEST_DISPATCH="${SANDBOX}/dispatch-$1.sh" CFGMS_PO_HOST_CAPS=linux \
  PO_CACHE_DIR="${SANDBOX}/po-cache" CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" \
  bash "$POACT" dispatch --epic 4242 2>&1
}
# The real gate gives the fields the owner rule reads, and applies the
# reserve once one agent runs (the reason for the rule).
# A fake docker answers the gate's runtime questions: no agent containers,
# and the sandbox as the image root whose disk it measures.
mkdir -p "${SANDBOX}/capbin"
printf '#!/usr/bin/env bash\n[[ "$1" == info ]] && echo "%s"\nexit 0\n' "$SANDBOX" > "${SANDBOX}/capbin/podman"
chmod +x "${SANDBOX}/capbin/podman"
real_cap() {  # real_cap <running>: agent-dispatch.sh capacity --json with a pinned running count
  # Injected host figures (cores, load, memory, disk, clock, runs): nothing
  # is read from the live host.
  printf 'MemTotal:       32505856 kB\nMemAvailable:   25165824 kB\n' > "${SANDBOX}/cap-meminfo"
  mkdir -p "${SANDBOX}/cap-runs"
  PATH="${SANDBOX}/capbin:${PATH}" CFGMS_TEST_SEAMS=1 CFGMS_TEST_CAPACITY_RUNNING="$1" \
    CFGMS_TEST_NCPU=16 CFGMS_TEST_LOADAVG="0.5 0.5 0.5" CFGMS_TEST_MEMINFO="${SANDBOX}/cap-meminfo" \
    CFGMS_TEST_NOW=1796040000 CFGMS_TEST_DISK="1000000000000 100000000000" CFGMS_FSM_RUNS_DIR="${SANDBOX}/cap-runs" \
    bash "${REPO_ROOT_REAL}/.claude/tooling/scripts/agent-dispatch.sh" capacity --json 2>/dev/null || true
}
check_eq "T9i: the real gate: idle -> no reserve; one agent runs -> reserve applied, free = raw - reserve" \
  "$(real_cap 0 | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["reserve_applied"], d["free_slots"] == d["raw_free_slots"], "review_reserve" in d)'):$(real_cap 1 | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["reserve_applied"], d["free_slots"] == max(0, d["raw_free_slots"] - d["review_reserve"]))')" \
  "False True True:True True"
t9_rc=0; t9_out=$(run_epic_slots idle1) || t9_rc=$?
check_eq "T9i: idle host, 1 raw slot, reserve 1 -> deferred (the reserve stays free for a validator or reviewer)" "${t9_rc}:${t9_out}" \
  "0:DISPATCH_DEFERRED:epic-4242:resources (raw_free_slots=1 need=2 (owner 1 + review reserve 1))"
check_eq "T9i: deferred: the supervisor never started" "$(cat "${SANDBOX}/supervisor.log")" ""
# When memory binds, the deferral carries the numbers of the memory gate (Issue #75).
cat > "${SANDBOX}/dispatch-memfull.sh" <<'EOF'
#!/usr/bin/env bash
if [[ "$1" == capacity && "${2:-}" == --json ]]; then
  echo '{"can_launch": true, "free_slots": 1, "raw_free_slots": 1, "review_reserve": 1, "binding": "mem", "memory_detail": "mem mode=live live_used=20000MB warming=1 burst=4096MB"}'
  exit 0
fi
[[ "$1" == capacity ]] && { echo "CAPACITY_OK:slots=1"; exit 0; }
exit 0
EOF
chmod +x "${SANDBOX}/dispatch-memfull.sh"
t9_rc=0; t9_out=$(run_epic_slots memfull) || t9_rc=$?
check_eq "T9i: memory binds -> the deferral shows the memory gate's numbers" "${t9_rc}:${t9_out}" \
  "0:DISPATCH_DEFERRED:epic-4242:resources (raw_free_slots=1 need=2 (owner 1 + review reserve 1) binding=mem (mem mode=live live_used=20000MB warming=1 burst=4096MB))"
t9_rc=0; t9_out=$(run_epic_slots idle2) || t9_rc=$?
check_contains "T9i: 2 raw slots, reserve 1 -> passes the capacity gate, launched" "${t9_rc}:${t9_out}" "FSM_LAUNCHED:epic-4242:"
check_not_contains "T9i: 2 raw slots, reserve 1 -> not deferred" "$t9_out" "DISPATCH_DEFERRED"
t9_rc=0; t9_out=$(run_epic_slots idle3) || t9_rc=$?
check_contains "T9i: 3 raw slots, reserve 1 -> launched" "${t9_rc}:${t9_out}" "FSM_LAUNCHED:epic-4242:"
t9_rc=0; t9_out=$(run_epic_slots noreserve) || t9_rc=$?
check_contains "T9i: 2 raw slots, no reserve -> launched" "${t9_rc}:${t9_out}" "FSM_LAUNCHED:epic-4242:"
t9_rc=0; t9_out=$(run_epic_slots noreserve1) || t9_rc=$?
check_contains "T9i: 1 raw slot, no reserve -> launched" "${t9_rc}:${t9_out}" "FSM_LAUNCHED:epic-4242:"
t9_rc=0
rm -rf "${SANDBOX}/runs"; mkdir -p "${SANDBOX}/runs"; printf 'Ready\n' > "${SANDBOX}/board-status"
t9_out=$(PATH="${SANDBOX}/bin:${PATH}" CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" CFGMS_AGENT_CAPACITY_GATE=on \
  CFGMS_TEST_DISPATCH="${SANDBOX}/dispatch-story1.sh" CFGMS_PO_HOST_CAPS=linux \
  PO_CACHE_DIR="${SANDBOX}/po-cache" bash "$POACT" dispatch 4242 2>&1) || t9_rc=$?
check_contains "T9i: a story with one free slot is still dispatched" "$t9_out" "DISPATCHED:4242"
check_not_contains "T9i: the story is not deferred" "$t9_out" "DISPATCH_DEFERRED"

printf '\n== T10: a second dispatch of an epic that runs is skipped ==\n'
t10_out=$(CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 4242)
: > "${SANDBOX}/supervisor.log"
t10_rc=0
t10_out=$(PATH="${SANDBOX}/bin:${PATH}" CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" CFGMS_AGENT_CAPACITY_GATE=off CFGMS_PO_HOST_CAPS=linux \
  PO_CACHE_DIR="${SANDBOX}/po-cache" CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" \
  bash "$POACT" dispatch --epic 4242 2>&1) || t10_rc=$?
check_eq "T10: exits 0" "$t10_rc" "0"
check_contains "T10: skipped, the run is named" "$t10_out" "DISPATCH_SKIPPED:epic-4242:run_"
check_eq "T10: no second supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""

printf '\n== T11: a claude_token refusal or deferral says what to do ==\n'
t11_rc=0
t11_out=$(FAKE_SUP_MODE="refused:claude_token_decrypt_failed" CFGMS_CANON_DIR="${SANDBOX}/canon" \
  CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 4242) || t11_rc=$?
check_eq "T11a: refused -> exits 3" "$t11_rc" "3"
check_contains "T11a: the reason" "$t11_out" "DISPATCH_REFUSED:epic-4242:claude_token_decrypt_failed (the long-life Claude token file"
check_contains "T11a: the way out" "$t11_out" "CFGMS_FSM_ALLOW_CREDENTIALS_FILE=1"
t11_rc=0
t11_out=$(FAKE_SUP_MODE="deferred:claude_token_timeout" CFGMS_CANON_DIR="${SANDBOX}/canon" \
  CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 4242) || t11_rc=$?
check_eq "T11b: deferred -> exits 0" "$t11_rc" "0"
check_contains "T11b: the reason and the text" "$t11_out" "DISPATCH_DEFERRED:epic-4242:claude_token_timeout (the long-life Claude token file"
t11_out=$(FAKE_SUP_MODE="refused:lease_not_held" CFGMS_CANON_DIR="${SANDBOX}/canon" \
  CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 4242) || true
check_not_contains "T11c: another refusal has no token text" "$t11_out" "Claude token"

printf '\n== T11d: a transient cause before the gates of an epic run is a deferral ==\n'
# The supervisor defers a fetch that cannot reach the remote and a GitHub call
# that runs out of time (test-fsm-epic.py: also that it releases the lease).
for t11_why in base_branch_fetch_failed github_timeout; do
  t11_rc=0
  t11_out=$(FAKE_SUP_MODE="deferred:${t11_why}" CFGMS_CANON_DIR="${SANDBOX}/canon" \
    CFGMS_MEMORY_DIR="${SANDBOX}/memory" run_epic 4242) || t11_rc=$?
  check_eq "T11d: ${t11_why} -> exits 0" "$t11_rc" "0"
  check_eq "T11d: ${t11_why} -> the last line" "$(printf '%s\n' "$t11_out" | tail -n 1)" \
    "DISPATCH_DEFERRED:epic-4242:${t11_why}"
  check_not_contains "T11d: ${t11_why} -> not dispatched" "$t11_out" "DISPATCHED_EPIC"
done

printf '\n== T12: resume of an epic run asks for the token before it starts the supervisor ==\n'
# a run that passed its gates and whose supervisor is gone: crashed
FAKE_SUP_MODE=gates_only CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" \
  run_epic 4242 >/dev/null || true
t12_run=$(ls "${SANDBOX}/runs" | grep '^epic-4242-fake-' | head -1 || true)
[[ -n "$t12_run" ]] || { bad "T12: the setup run exists" "no epic-4242-fake-* under runs"; t12_run="epic-4242-fake-none"; }
: > "${SANDBOX}/token.cred"
printf '#!/usr/bin/env bash\nexit 1\n' > "${SANDBOX}/bin/creds-no"
printf '#!/usr/bin/env bash\nexit 124\n' > "${SANDBOX}/bin/creds-slow"
chmod +x "${SANDBOX}/bin/creds-slow"
printf '#!/usr/bin/env bash\necho fake-token-value-0123456789\n' > "${SANDBOX}/bin/creds-yes"
chmod +x "${SANDBOX}/bin/creds-no" "${SANDBOX}/bin/creds-yes"
resume_epic() {
  : > "${SANDBOX}/supervisor.log"
  PATH="${SANDBOX}/bin:${PATH}" CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" CFGMS_AGENT_CAPACITY_GATE=off CFGMS_PO_HOST_CAPS=linux \
  PO_CACHE_DIR="${SANDBOX}/po-cache" CFGMS_AGENT_TOKEN_CRED="${SANDBOX}/token.cred" CFGMS_FSM_START_GRACE_SECS=0 \
  bash "$POACT" dispatch resume "$t12_run" 2>&1
}
t12_rc=0
t12_out=$(CFGMS_SYSTEMD_CREDS_BIN="${SANDBOX}/bin/creds-no" resume_epic) || t12_rc=$?
check_eq "T12a: token not readable -> exits 3" "$t12_rc" "3"
check_contains "T12a: refused with the reason and the text" "$t12_out" "FSM_RESUME_REFUSED:${t12_run}:claude_token_decrypt_failed (the long-life Claude token file"
check_eq "T12a: the supervisor was not started" "$(cat "${SANDBOX}/supervisor.log")" ""
t12_rc=0
t12_out=$(CFGMS_SYSTEMD_CREDS_BIN="${SANDBOX}/bin/creds-slow" resume_epic) || t12_rc=$?
check_eq "T12a: a read that timed out -> deferred, exits 0" "$t12_rc" "0"
check_contains "T12a: deferred with the reason" "$t12_out" "DISPATCH_DEFERRED:${t12_run}:claude_token_timeout (the long-life"
check_eq "T12a: deferred: the supervisor was not started" "$(cat "${SANDBOX}/supervisor.log")" ""
t12_out=$(CFGMS_SYSTEMD_CREDS_BIN="${SANDBOX}/bin/creds-no" CFGMS_FSM_ALLOW_CREDENTIALS_FILE=1 resume_epic) || true
check_contains "T12b: with the variable the supervisor is started" "$(cat "${SANDBOX}/supervisor.log")" "resume ${t12_run}"
t12_out=$(CFGMS_SYSTEMD_CREDS_BIN="${SANDBOX}/bin/creds-yes" resume_epic) || true
check_contains "T12c: token readable -> the supervisor is started" "$(cat "${SANDBOX}/supervisor.log")" "resume ${t12_run}"
check_not_contains "T12c: the token value is not printed" "$t12_out" "fake-token-value"

printf '\n== T13: resume of an epic run whose memory folder got a .git entry ==\n'
# the run recorded ${SANDBOX}/memory at its launch (run.json)
t13_resume() {
  CFGMS_SYSTEMD_CREDS_BIN="${SANDBOX}/bin/creds-yes" resume_epic
}
for t13_kind in dir file link; do
  case "$t13_kind" in
    dir)  mkdir "${SANDBOX}/memory/.git" ;;
    file) : > "${SANDBOX}/memory/.git" ;;
    link) ln -s "${SANDBOX}/points-nowhere" "${SANDBOX}/memory/.git" ;;
  esac
  t13_rc=0
  t13_out=$(t13_resume) || t13_rc=$?
  check_eq "T13 (${t13_kind}): no notes setup -> exits 3" "$t13_rc" "3"
  check_eq "T13 (${t13_kind}): refused with the entry and the way out" "$t13_out" \
    "FSM_RESUME_REFUSED:${t12_run}:memory_dir_has_git (${SANDBOX}/memory/.git; no git directory of the notes at ${SANDBOX}/notes-git; run: po-act.sh notes-setup)"
  check_eq "T13 (${t13_kind}): the supervisor was not started" "$(cat "${SANDBOX}/supervisor.log")" ""
  rm -rf "${SANDBOX}/memory/.git"
done
t13_out=$(t13_resume) || true
check_contains "T13: with the entry gone the supervisor is started" "$(cat "${SANDBOX}/supervisor.log")" "resume ${t12_run}"
git init -q --bare "${SANDBOX}/notes-git"
: > "${SANDBOX}/memory/.git"
t13_out=$(t13_resume) || true
check_contains "T13: notes set up: the entry is moved, a NOTE line" "$t13_out" \
  "FSM_RESUME_NOTE:${t12_run}:memory_git_quarantined (${SANDBOX}/memory/.git -> ${SANDBOX}/notes-state/quarantine/git-"
check_contains "T13: notes set up: the supervisor is started" "$(cat "${SANDBOX}/supervisor.log")" "resume ${t12_run}"
check_eq "T13: notes set up: the entry is gone" "$([[ -e "${SANDBOX}/memory/.git" ]] || echo gone)" "gone"
: > "${SANDBOX}/memory/.git"
chmod 500 "${SANDBOX}/notes-state/quarantine"
t13_rc=0
t13_out=$(t13_resume) || t13_rc=$?
chmod 700 "${SANDBOX}/notes-state/quarantine"
check_eq "T13: not movable -> exits 3, remove it by hand" "${t13_rc}:${t13_out}" \
  "3:FSM_RESUME_REFUSED:${t12_run}:memory_dir_git_not_movable (${SANDBOX}/memory/.git; remove it by hand)"
rm -f "${SANDBOX}/memory/.git"
rm -rf "${SANDBOX}/notes-git"

printf '\n== T14: resume of a run whose lease this host still holds renews it first ==\n'
# The lease was taken before the crash and can be close to its expiry; the
# supervisor's first renewal of a resumed run would come LEASE_RENEW_SECS
# later, after lease-gc has released it (cfgms-tooling issue #145). The
# helper stand-in writes its lease-renew call into supervisor.log, so the
# order of the renewal and the supervisor start reads from one file.
cat > "${SANDBOX}/renew-helper.sh" <<EOF
#!/usr/bin/env bash
if [[ "\$1" == lease-renew ]]; then
  printf 'helper %s\n' "\$*" >> "${SANDBOX}/supervisor.log"
  if [[ "\${MOCK_LEASE_RENEW:-ok}" == ok ]]; then echo "RENEWED:\$2:mock-host:exp=9999999999"; exit 0; fi
  echo "NOT_HOLDER:\$2:other-host"; exit 1
fi
exec bash "${MOCK_PIPELINE_HELPER}" "\$@"
EOF
chmod +x "${SANDBOX}/renew-helper.sh"
t14_resume() {
  : > "${SANDBOX}/supervisor.log"
  PATH="${SANDBOX}/bin:${PATH}" CFGMS_TEST_PIPELINE_HELPER="${SANDBOX}/renew-helper.sh" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" CFGMS_AGENT_CAPACITY_GATE=off CFGMS_PO_HOST_CAPS=linux \
  PO_CACHE_DIR="${SANDBOX}/po-cache" CFGMS_AGENT_TOKEN_CRED="${SANDBOX}/token.cred" CFGMS_FSM_START_GRACE_SECS=0 \
  CFGMS_SYSTEMD_CREDS_BIN="${SANDBOX}/bin/creds-yes" CFGMS_HOST_ID=mock-host \
  MOCK_LEASE_STATUS="HELD:epic-4242:mock-host:exp=9999999999:expired=false" \
  bash "$POACT" dispatch resume "$t12_run" 2>&1
}
t14_out=$(t14_resume) || true
t14_log="$(cat "${SANDBOX}/supervisor.log")"
check_contains "T14a: held here -> lease-renew of the run's key" "$t14_log" "helper lease-renew epic-4242 "
check_contains "T14a: the supervisor is started" "$t14_log" "resume ${t12_run}"
check_eq "T14a: the renewal comes before the supervisor start" \
  "$(grep -nE '^(helper lease-renew|resume )' "${SANDBOX}/supervisor.log" | cut -d' ' -f1-2 | tr '\n' ' ')" \
  "1:helper lease-renew 2:resume ${t12_run} "
t14_rc=0
t14_out=$(MOCK_LEASE_RENEW=not_holder t14_resume) || t14_rc=$?
check_eq "T14b: renewal not RENEWED -> exits 3" "$t14_rc" "3"
check_contains "T14b: refused with lease_renew_failed" "$t14_out" "FSM_RESUME_REFUSED:${t12_run}:lease_renew_failed"
check_contains "T14b: the renewal was asked" "$(cat "${SANDBOX}/supervisor.log")" "helper lease-renew epic-4242 "
check_not_contains "T14b: the supervisor was not started" "$(cat "${SANDBOX}/supervisor.log")" "resume "

printf '\n== T15: a lease of the old form (a host with an older tooling copy) ==\n'
# The name `story-<ITEM_ID>` that an older copy makes. Every start reads it
# before it takes the hashed name; release-story releases both. FAKE_PQ_STORY=0:
# an item with no issue (an issueless draft).
run_po() {  # <board status> <po-act args...>
  local status="$1"; shift
  rm -rf "${SANDBOX}/runs"; mkdir -p "${SANDBOX}/runs"
  printf '%s\n' "$status" > "${SANDBOX}/board-status"
  : > "${SANDBOX}/supervisor.log"; : > "${SANDBOX}/lease.log"
  PATH="${SANDBOX}/bin:${PATH}" \
  CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" \
  CFGMS_AGENT_CAPACITY_GATE=off \
  CFGMS_PO_HOST_CAPS=linux \
  PO_CACHE_DIR="${SANDBOX}/po-cache" \
  MOCK_LEASE_LOG="${SANDBOX}/lease.log" \
  bash "$POACT" "$@" 2>&1
}
HASHED="$(python3 "${SCRIPT_DIR}/../fsm/workkey.py" item-lease story PVTI_fakeitem)"
t15_rc=0
t15_out=$(MOCK_OLD_LEASE=held run_po Ready dispatch 4242) || t15_rc=$?
check_eq "T15a: story start, old name held: exits 0 (a skip)" "$t15_rc" "0"
check_contains "T15a: skipped for the old name" "$t15_out" "DISPATCH_SKIPPED:4242:lease_held (old-form story lease)"
check_not_contains "T15a: no hashed lease taken" "$(cat "${SANDBOX}/lease.log")" "lease-acquire ${HASHED}"
check_eq "T15a: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""
t15_rc=0
t15_out=$(MOCK_OLD_LEASE=held run_po "In Progress" dispatch --recover 4242) || t15_rc=$?
check_eq "T15b: dispatch --recover, old name held: exits 0 (a skip)" "$t15_rc" "0"
check_contains "T15b: --recover reads the old name too" "$t15_out" "DISPATCH_SKIPPED:4242:lease_held (old-form story lease)"
check_eq "T15b: the status stays" "$(cat "${SANDBOX}/board-status")" "In Progress"
check_eq "T15b: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""
t15_rc=0
t15_out=$(FAKE_PQ_STORY=0 MOCK_OLD_LEASE=held run_po Ready dispatch PVTI_fakeitem) || t15_rc=$?
check_eq "T15c: issueless draft start, old name held: exits 0" "$t15_rc" "0"
check_contains "T15c: skipped for the old name" "$t15_out" "DISPATCH_SKIPPED:PVTI_fakeitem:lease_held (old-form story lease)"
check_not_contains "T15c: nothing materialized" "$t15_out" "materialize"
check_not_contains "T15c: no hashed lease taken" "$(cat "${SANDBOX}/lease.log")" "lease-acquire ${HASHED}"
t15_rc=0
t15_out=$(FAKE_PQ_STORY=0 MOCK_OLD_LEASE=error run_po Ready dispatch PVTI_fakeitem) || t15_rc=$?
check_eq "T15c: old name unreadable: exits 3" "$t15_rc" "3"
check_contains "T15c: refused" "$t15_out" "DISPATCH_REFUSED:PVTI_fakeitem:lease_unreadable (old-form story lease)"
t15_rc=0
t15_out=$(MOCK_OLD_LEASE=held run_po Ready claim PVTI_fakeitem) || t15_rc=$?
check_eq "T15d: claim, old name held: exits 1" "$t15_rc" "1"
check_contains "T15d: CLAIM_LOST for the old name" "$t15_out" "CLAIM_LOST:PVTI_fakeitem (lease held or unreadable: old-form story lease)"
check_eq "T15d: the item stays Ready" "$(cat "${SANDBOX}/board-status")" "Ready"
check_not_contains "T15d: no hashed lease taken" "$(cat "${SANDBOX}/lease.log")" "lease-acquire ${HASHED}"
t15_rc=0
t15_out=$(run_po Ready release-story PVTI_fakeitem) || t15_rc=$?
check_eq "T15e: release-story exits 0" "$t15_rc" "0"
check_contains "T15e: releases the hashed name" "$(cat "${SANDBOX}/lease.log")" "lease-release ${HASHED}"
check_contains "T15e: releases the old name" "$(cat "${SANDBOX}/lease.log")" "lease-release story-PVTI_fakeitem"

printf '\n== T16: a private run'"'"'s slice branch never takes the plain branch path ==\n'
# The remote the run reads (CFGMS_FSM_REMOTE_URL): a bare repository in the
# sandbox, never GitHub.
T16_REMOTE="${SANDBOX}/t16-remote.git"
T16_SEED="${SANDBOX}/t16-seed"
git init -q --bare "$T16_REMOTE"
git init -q -b develop "$T16_SEED"
git -C "$T16_SEED" -c user.name=t -c user.email=t@t commit -q --allow-empty -m seed
for b in develop feature/present feature/run-912345678; do
  git -C "$T16_SEED" push -q "$T16_REMOTE" "develop:refs/heads/${b}"
done
run_branch() {  # <remote url> <branch>
  CFGMS_FSM_REMOTE_URL="$1" run_po Ready dispatch --branch "$2"
}
for b in feature/slice-abcdefgh-1 Feature/Slice-x feature/slice-; do
  t16_rc=0
  t16_out=$(run_branch "$T16_REMOTE" "$b") || t16_rc=$?
  check_eq "T16a: ${b}: exits 3" "$t16_rc" "3"
  check_contains "T16a: ${b}: refused" "$t16_out" "DISPATCH_REFUSED:${b}:keyed_slice_branch"
  check_eq "T16a: ${b}: no lease" "$(cat "${SANDBOX}/lease.log")" ""
  check_eq "T16a: ${b}: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""
done
t16_rc=0
t16_out=$(run_branch "${SANDBOX}/no-such-remote.git" feature/present) || t16_rc=$?
check_eq "T16b: remote read fails: exits 3" "$t16_rc" "3"
check_contains "T16b: refused" "$t16_out" "DISPATCH_REFUSED:feature/present:remote_branch_unreadable"
check_eq "T16b: no lease" "$(cat "${SANDBOX}/lease.log")" ""
t16_rc=0
t16_out=$(run_branch "$T16_REMOTE" feature/new-912345678) || t16_rc=$?
check_eq "T16c: new name with a private-range number: exits 3" "$t16_rc" "3"
check_contains "T16c: refused" "$t16_out" "DISPATCH_REFUSED:feature/new-912345678:private_number_new_branch"
check_eq "T16c: no lease" "$(cat "${SANDBOX}/lease.log")" ""
# the exact ref: `feature/x` is a new name when only `feature/x/feature/present`
# is on the remote (git ls-remote matches the pattern as a ref tail)
git -C "$T16_SEED" push -q "$T16_REMOTE" "develop:refs/heads/feature/x/feature/present"
t16_rc=0
t16_out=$(run_branch "$T16_REMOTE" feature/x-912345678) || t16_rc=$?
check_contains "T16c: a longer ref on the remote is no match" "$t16_out" \
  "DISPATCH_REFUSED:feature/x-912345678:private_number_new_branch"
git -C "$T16_SEED" push -q "$T16_REMOTE" "develop:refs/heads/a/feature/x-912345679"
t16_rc=0
t16_out=$(run_branch "$T16_REMOTE" feature/x-912345679) || t16_rc=$?
check_contains "T16c: a ref that ends in the name is no match" "$t16_out" \
  "DISPATCH_REFUSED:feature/x-912345679:private_number_new_branch"
# git ls-remote matches its pattern at the END of a ref: the ref
# refs/heads/refs/heads/feature/x-912345680 (a branch named
# refs/heads/feature/x-912345680) is listed for the name feature/x-912345680,
# and only the exact compare reads that name as absent
git -C "$T16_SEED" push -q "$T16_REMOTE" "develop:refs/heads/refs/heads/feature/x-912345680"
t16_rc=0
t16_out=$(run_branch "$T16_REMOTE" feature/x-912345680) || t16_rc=$?
check_contains "T16c: a ref listed by the tail match is no match" "$t16_out" \
  "DISPATCH_REFUSED:feature/x-912345680:private_number_new_branch"
for b in feature/present feature/run-912345678 feature/new-work; do
  t16_rc=0
  t16_out=$(run_branch "$T16_REMOTE" "$b") || t16_rc=$?
  check_not_contains "T16d: ${b}: not refused" "$t16_out" "DISPATCH_REFUSED"
  check_contains "T16d: ${b}: the lease is taken" "$(cat "${SANDBOX}/lease.log")" \
    "lease-acquire branch-${b//\//--}"
done
for verb in dispatch-fix resolve-conflict; do
  prefix=DISPATCH_FIX_REFUSED
  [[ "$verb" == resolve-conflict ]] && prefix=RESOLVE_CONFLICT_REFUSED
  t16_rc=0
  t16_out=$(FAKE_PR_HEAD_BRANCH=feature/slice-abcdefgh-2 run_po Ready "$verb" 4243) || t16_rc=$?
  check_eq "T16e: ${verb} of a keyed slice PR: exits 3" "$t16_rc" "3"
  check_contains "T16e: ${verb}: refused" "$t16_out" "${prefix}:4243:keyed_slice_branch"
  check_eq "T16e: ${verb}: no lease" "$(cat "${SANDBOX}/lease.log")" ""
  t16_rc=0
  t16_out=$(run_po Ready "$verb" 4243) || t16_rc=$?
  check_eq "T16f: ${verb}, no head branch in the answer: exits 3" "$t16_rc" "3"
  check_contains "T16f: ${verb}: refused" "$t16_out" "${prefix}:4243:head_branch_unknown"
  t16_rc=0
  t16_out=$(FAKE_PR_HEAD=fail run_po Ready "$verb" 4243) || t16_rc=$?
  check_eq "T16h: ${verb}, head read fails: exits 3" "$t16_rc" "3"
  check_contains "T16h: ${verb}: the known reason head_unknown" "$t16_out" "${prefix}:4243:head_unknown"
  t16_rc=0
  t16_out=$(FAKE_PR_HEAD_BRANCH=feature/story-4243-x run_po Ready "$verb" 4243) || t16_rc=$?
  check_not_contains "T16g: ${verb} of a plain PR passes the gate" "$t16_out" "keyed_slice_branch"
  check_not_contains "T16g: ${verb}: head branch read" "$t16_out" "head_branch_unknown"
done

echo ""
echo "-----------------------------------------"
printf 'PASS: %d checks\n' "$ran"
if [[ $fail -gt 0 ]]; then
  printf '%d FAILED\n' "$fail"
  exit 1
fi
exit 0
