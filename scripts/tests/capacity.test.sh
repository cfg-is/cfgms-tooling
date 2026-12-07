#!/usr/bin/env bash
# Tests for the resource-based admission gate (agent-dispatch.sh capacity) and its
# integration into po-act.sh dispatch paths. The gate replaces the hand-tuned
# container-count cap: a new agent is admitted only while the host stays under its
# ceilings (RAM/disk 90% reservation, CPU 75% of cores by measured 1-min load,
# 2xncpu backstop).
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
# po-act.sh must not run the real `sg tss` from a suite (po_act_tss_reexec.test.sh)
export CFGMS_NO_TSS_REEXEC=1
export CFGMS_TEST_SEAMS=1   # CFGMS_TEST_CAPACITY_RUNNING is read only with this flag

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DISPATCH="${SCRIPT_DIR}/../agent-dispatch.sh"
PO_ACT="${SCRIPT_DIR}/../po-act.sh"

fail=0; ran=0
check_contains() {
  local d="$1" hay="$2" needle="$3"; ran=$((ran + 1))
  if [[ "$hay" == *"$needle"* ]]; then printf '  ok    %s\n' "$d"
  else printf '  FAIL  %s\n        want substr: %q\n        actual:      %q\n' "$d" "$needle" "$hay"; fail=$((fail + 1)); fi
}
check_not_contains() {
  local d="$1" hay="$2" needle="$3"; ran=$((ran + 1))
  if [[ "$hay" != *"$needle"* ]]; then printf '  ok    %s\n' "$d"
  else printf '  FAIL  %s — should NOT contain %q\n        actual: %q\n' "$d" "$needle" "$hay"; fail=$((fail + 1)); fi
}
check_rc() {
  local d="$1" a="$2" e="$3"; ran=$((ran + 1))
  if [[ "$a" == "$e" ]]; then printf '  ok    %s (rc=%s)\n' "$d" "$a"
  else printf '  FAIL  %s want rc %s got %s\n' "$d" "$e" "$a"; fail=$((fail + 1)); fi
}

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

# The gate counts agent containers (`ps`) and measures the disk that holds
# the runtime's images (`info`). A fake docker answers both: no agent
# containers, and a scratch directory as the image root.
RT_BIN="$TMP/rtbin"; mkdir -p "$RT_BIN" "$TMP/rtroot"
cat > "$RT_BIN/docker" <<DOCKER_EOF
#!/usr/bin/env bash
case "\$1" in
  info) echo "$TMP/rtroot" ;;
esac
exit 0
DOCKER_EOF
chmod +x "$RT_BIN/docker"
export PATH="$RT_BIN:$PATH"

echo ""
echo "capacity.test.sh — resource admission gate"
echo "------------------------------------------"

# T1: an impossible disk ceiling forces CAPACITY_FULL (rc1), binding = disk.
# The mem/cpu ceilings are pinned to 1.0 (cannot bind) so disk is unambiguously
# the reported binding resource regardless of live host memory/CPU state —
# _capacity_compute's reason = min(slots, key=slots.get) picks "mem" over "disk"
# on a tie, and slots["mem"] hits 0 whenever the host is already memory-full
# (Issue #4364), which previously made this case host-load-dependent.
rc=0; out="$(bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
# (host-dependent OK/FULL — only assert the format is one of the two)
check_contains "capacity prints CAPACITY_ status" "$out" "CAPACITY_"
rc=0
out="$(CFGMS_AGENT_DISK_CEIL=0.0 CFGMS_AGENT_MEM_CEIL=1.0 CFGMS_AGENT_CPU_CEIL=1.0 \
       bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "0% disk ceiling -> CAPACITY_FULL:disk" "$out" "CAPACITY_FULL:disk"
check_rc "forced-full exits 1" "$rc" "1"

# T1-env: a genuinely memory-full host must not change T1's result. Export
# CFGMS_AGENT_MEM_CEIL=0.0 into the surrounding environment (simulating the
# memory-full host from Issue #4364) and re-run T1's exact command — its own
# CFGMS_AGENT_MEM_CEIL=1.0 assignment overrides the inherited one for that
# invocation, so the outcome must be identical to T1 above.
export CFGMS_AGENT_MEM_CEIL=0.0
rc=0
out="$(CFGMS_AGENT_DISK_CEIL=0.0 CFGMS_AGENT_MEM_CEIL=1.0 CFGMS_AGENT_CPU_CEIL=1.0 \
       bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "T1 immune to memory-full host env" "$out" "CAPACITY_FULL:disk"
check_rc "forced-full exits 1 (env mem-full)" "$rc" "1"
unset CFGMS_AGENT_MEM_CEIL

# T1-mem: an impossible mem ceiling forces CAPACITY_FULL (rc1), binding = mem.
# Mirrors T1: pins disk/cpu to 1.0 so mem is unambiguously the binding resource,
# and is host-load-independent (mem_ceil=0.0 always yields slots["mem"]=0).
rc=0
out="$(CFGMS_AGENT_MEM_CEIL=0.0 CFGMS_AGENT_DISK_CEIL=1.0 CFGMS_AGENT_CPU_CEIL=1.0 \
       bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "0% mem ceiling -> CAPACITY_FULL:mem" "$out" "CAPACITY_FULL:mem"
check_rc "mem-forced-full exits 1" "$rc" "1"

# T2: --json reports can_launch=false under the impossible ceiling.
out="$(CFGMS_AGENT_DISK_CEIL=0.0 CFGMS_AGENT_MEM_CEIL=1.0 CFGMS_AGENT_CPU_CEIL=1.0 \
       bash "$DISPATCH" capacity --json 2>/dev/null)" || true
check_contains "json can_launch false" "$out" '"can_launch": false'
check_contains "json names binding resource" "$out" '"binding"'

# T3: zero per-agent sizes + full ceilings -> room available (CAPACITY_OK).
# CFGMS_AGENT_CPU_LOAD=0 neutralizes the load-based CPU gate (per<=0 -> unbounded),
# the CPU analog of the zero-size mem/disk reservations, so only ceilings decide.
rc=0
out="$(CFGMS_AGENT_MEM_MB=0 CFGMS_AGENT_DISK_GB=0 CFGMS_AGENT_CPU_LOAD=0 \
       CFGMS_AGENT_MEM_CEIL=1.0 CFGMS_AGENT_DISK_CEIL=1.0 CFGMS_AGENT_CPU_CEIL=1.0 \
       bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "abundant resources -> CAPACITY_OK" "$out" "CAPACITY_OK"
check_rc "CAPACITY_OK exits 0" "$rc" "0"

# T3b: the CPU dimension is load-based — a 0% CPU ceiling forces CAPACITY_FULL:cpu
# (any nonzero load exceeds a zero budget) even with RAM/disk abundant. Proves the
# gate reads live load, not a per-agent core reservation.
rc=0
out="$(CFGMS_AGENT_MEM_MB=0 CFGMS_AGENT_DISK_GB=0 \
       CFGMS_AGENT_MEM_CEIL=1.0 CFGMS_AGENT_DISK_CEIL=1.0 CFGMS_AGENT_CPU_CEIL=0.0 \
       bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "0% cpu ceiling -> CAPACITY_FULL:cpu" "$out" "CAPACITY_FULL:cpu"
check_rc "cpu-forced-full exits 1" "$rc" "1"

# ---------------------------------------------------------------------------
# T3c: review slot reserve. Every dimension except the 2xncpu count backstop is
# neutralized, and the running count is pinned through the test seam, so the raw
# free-slot count is exactly 2*ncpu - running.
#   - A launch (dev/fix/resolve/resume, the default kind) needs 1 + reserve free
#     slots, so one slot always stays open for an acceptance review.
#   - A review needs only 1.
#   - The reserve does not apply on an idle host (running == 0), so a host whose
#     total capacity is one slot can still start dev work.
#   - CFGMS_AGENT_REVIEW_RESERVE=0 restores the old behavior.
# ---------------------------------------------------------------------------
NCPU="$(python3 -c 'import os; print(os.cpu_count() or 1)')"
abundant=(CFGMS_AGENT_MEM_MB=0 CFGMS_AGENT_DISK_GB=0 CFGMS_AGENT_CPU_LOAD=0
          CFGMS_AGENT_MEM_CEIL=1.0 CFGMS_AGENT_DISK_CEIL=1.0 CFGMS_AGENT_CPU_CEIL=1.0)
one_left=$(( 2 * NCPU - 1 ))
two_left=$(( 2 * NCPU - 2 ))

rc=0
out="$(env "${abundant[@]}" CFGMS_TEST_CAPACITY_RUNNING="$one_left" \
       bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "1 raw slot: launch refused, binding review_reserve" "$out" "CAPACITY_FULL:review_reserve"
check_rc "1 raw slot: launch exits 1" "$rc" "1"

rc=0
out="$(env "${abundant[@]}" CFGMS_TEST_CAPACITY_RUNNING="$one_left" \
       bash "$DISPATCH" capacity --kind review 2>/dev/null)" || rc=$?
check_contains "1 raw slot: review admitted" "$out" "CAPACITY_OK:slots=1"
check_rc "1 raw slot: review exits 0" "$rc" "0"

rc=0
out="$(env "${abundant[@]}" CFGMS_TEST_CAPACITY_RUNNING="$two_left" \
       bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "2 raw slots: launch admitted with 1 usable" "$out" "CAPACITY_OK:slots=1"
check_rc "2 raw slots: launch exits 0" "$rc" "0"

rc=0
out="$(env "${abundant[@]}" CFGMS_TEST_CAPACITY_RUNNING="$one_left" CFGMS_AGENT_REVIEW_RESERVE=0 \
       bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "reserve=0: launch admitted on the last slot" "$out" "CAPACITY_OK:slots=1"
check_rc "reserve=0: launch exits 0" "$rc" "0"

out="$(env "${abundant[@]}" CFGMS_TEST_CAPACITY_RUNNING=0 \
       bash "$DISPATCH" capacity --json 2>/dev/null)" || true
check_contains "idle host: reserve not applied" "$out" '"reserve_applied": false'
check_contains "json reports the configured reserve" "$out" '"review_reserve": 1'
check_contains "json reports the kind" "$out" '"kind": "launch"'

out="$(env "${abundant[@]}" CFGMS_TEST_CAPACITY_RUNNING="$one_left" \
       bash "$DISPATCH" capacity --json 2>/dev/null)" || true
check_contains "json: reserve applied when busy" "$out" '"reserve_applied": true'
check_contains "json: raw slots reported" "$out" '"raw_free_slots": 1'
check_contains "json: launch cannot launch" "$out" '"can_launch": false'

out="$(env "${abundant[@]}" CFGMS_TEST_CAPACITY_RUNNING="$one_left" \
       bash "$DISPATCH" capacity --json --kind review 2>/dev/null)" || true
check_contains "json: review kind can launch" "$out" '"can_launch": true'
check_contains "json: review kind reported" "$out" '"kind": "review"'

rc=0
out="$(env "${abundant[@]}" bash "$DISPATCH" capacity --kind bogus 2>&1)" || rc=$?
check_rc "unknown --kind exits 2" "$rc" "2"

# review-pr is the only launch path that passes the review kind.
src="$(cat "$DISPATCH")"
check_contains "review-pr gate uses the review kind under the capacity lock" "$src" '_capacity_gate_locked "${pr_num}" "REVIEW_REFUSED" review'
check_contains "review-pr gives the lock back once docker run -d returned" "$src" '# The container exists: it counts toward the capacity gate now.
      _capacity_lock_release'
check_contains "review-pr EXIT trap gives the lock back" "$src" "trap '_capacity_lock_release; [ -n \"\${REVIEW_LEASE_RELEASE_ON_EXIT:-}\" ]"

# T3b: the host capacity lock is one file for review-pr (flock) and the slice
# validator (fsm/validator.py CapacityLock): while one holds it, the other is
# refused. A holder must give it back before the next caller is admitted.
VHOME="$TMP/vhome"
FSM_DIR="${SCRIPT_DIR}/../fsm"
lock_env=(CFGMS_VALIDATOR_HOME="$VHOME" CFGMS_CAPACITY_LOCK_WAIT_SECS=0
          CFGMS_TEST_REPO_ROOT="$TMP" CFGMS_TEST_CAPACITY_RUNNING=0 "${abundant[@]}")
# shellcheck disable=SC2016
bash_gate='source "$1" >/dev/null 2>&1 || exit 9
if _capacity_gate_locked 77 REVIEW_REFUSED review; then echo ADMITTED; else echo REFUSED; fi'

rc=0
out="$(env "${lock_env[@]}" bash -c "$bash_gate" _ "$DISPATCH" 2>&1)" || rc=$?
check_contains "lock free: review-pr is admitted" "$out" "ADMITTED"
check_contains "the lock file is in the validator home" "$(ls "$VHOME" 2>&1)" "capacity.lock"

# Python holds the lock; review-pr (wait 0) is refused.
# shellcheck disable=SC2016
py_hold='import subprocess, sys
sys.path.insert(0, sys.argv[1])
import validator
lock = validator.CapacityLock()
assert lock.try_acquire()
r = subprocess.run(["bash", "-c", sys.argv[2], "_", sys.argv[3]], capture_output=True, text=True)
print(r.stdout + r.stderr)
lock.release()
r = subprocess.run(["bash", "-c", sys.argv[2], "_", sys.argv[3]], capture_output=True, text=True)
print("AFTER:" + r.stdout)'
out="$(env "${lock_env[@]}" python3 -c "$py_hold" "$FSM_DIR" "$bash_gate" "$DISPATCH" 2>&1)" || true
check_contains "validator holds the lock: review-pr refused" "$out" "REVIEW_REFUSED:77:resources (capacity lock busy)"
check_contains "validator released the lock: review-pr admitted" "$out" "AFTER:ADMITTED"

# review-pr holds the lock (admitted, container not started yet); the
# validator cannot take it until _capacity_lock_release.
# shellcheck disable=SC2016
bash_hold='source "$1" >/dev/null 2>&1 || exit 9
_capacity_gate_locked 77 REVIEW_REFUSED review >/dev/null || exit 8
try='"'"'import sys; sys.path.insert(0, sys.argv[1]); import validator; l = validator.CapacityLock(); print("PY:" + str(l.try_acquire())); l.release()'"'"'
python3 -c "$try" "$2"
_capacity_lock_release
python3 -c "$try" "$2"'
out="$(env "${lock_env[@]}" bash -c "$bash_hold" _ "$DISPATCH" "$FSM_DIR" 2>&1)" || true
check_contains "review-pr holds the lock: validator refused" "$(head -1 <<<"$out")" "PY:False"
check_contains "review-pr released the lock: validator takes it" "$(tail -1 <<<"$out")" "PY:True"

# A full gate gives the lock back (refused with no lock held).
# shellcheck disable=SC2016
bash_full='source "$1" >/dev/null 2>&1 || exit 9
_capacity_gate_locked 77 REVIEW_REFUSED review || true
echo "FD=${CAPACITY_LOCK_FD:-none}"'
out="$(env "${lock_env[@]}" CFGMS_TEST_CAPACITY_RUNNING=$(( 2 * NCPU )) bash -c "$bash_full" _ "$DISPATCH" 2>&1)" || true
check_contains "full gate: review-pr refused for resources" "$out" "REVIEW_REFUSED:77:resources"
check_contains "full gate: no lock kept" "$out" "FD=none"

# The lock file is opened without following a symlink (as the Python side's
# O_NOFOLLOW): a symlink at the lock path is refused, the target untouched.
VHOME_LINK="$TMP/vhome-link"; mkdir -p "$VHOME_LINK"
ln -s "$TMP/lock-target" "$VHOME_LINK/capacity.lock"
out="$(env "${lock_env[@]}" CFGMS_VALIDATOR_HOME="$VHOME_LINK" bash -c "$bash_gate" _ "$DISPATCH" 2>&1)" || true
check_contains "symlinked lock file: review-pr refused" "$out" "REVIEW_REFUSED:77:resources (capacity lock unavailable)"
check_not_contains "symlinked lock file: not admitted" "$out" "ADMITTED"
check_contains "symlinked lock file: the target is not created" "$(ls "$TMP" 2>&1)" "vhome-link"
check_not_contains "symlinked lock file: the target is not created (no file)" "$(ls "$TMP" 2>&1)" "lock-target"

# A host without flock: the gate runs without the lock, with one warning line
# on stderr; the review is not refused.
NOFLOCK="$TMP/noflock"; mkdir -p "$NOFLOCK"
IFS=: read -r -a path_dirs <<<"$PATH"
for d in "${path_dirs[@]}"; do
  for f in "$d"/*; do
    n="${f##*/}"
    [[ "$n" == flock || -e "$NOFLOCK/$n" || ! -x "$f" ]] || ln -s "$f" "$NOFLOCK/$n"
  done
done
out="$(env "${lock_env[@]}" PATH="$NOFLOCK" bash -c "$bash_gate" _ "$DISPATCH" 2>&1)" || true
check_contains "no flock: review-pr admitted by the gate" "$out" "ADMITTED"
check_contains "no flock: one warning line" "$out" "WARNING: flock not found"
check_rc "no flock: exactly one warning line" "$(grep -c 'WARNING: flock not found' <<<"$out")" "1"
out="$(env "${lock_env[@]}" PATH="$NOFLOCK" CFGMS_TEST_CAPACITY_RUNNING=$(( 2 * NCPU )) bash -c "$bash_gate" _ "$DISPATCH" 2>&1)" || true
check_contains "no flock: a full gate still refuses" "$out" "REVIEW_REFUSED:77:resources"

# ---------------------------------------------------------------------------
# T4: po-act dispatch-fix defers when the host is out of capacity (before lease).
# Mock dispatch: trusted author + capacity reports FULL. Any other call fails.
# ---------------------------------------------------------------------------
MOCK="$TMP/mock-dispatch.sh"
cat > "$MOCK" <<'MOCK_EOF'
#!/usr/bin/env bash
case "${1:-}" in
  check-pr-author) echo "AUTHOR_TRUSTED:${2:-?}:cfg-agent"; exit 0 ;;
  capacity)        echo "CAPACITY_FULL:disk:slots=0"; exit 1 ;;
  *) echo "MOCK_UNEXPECTED:$*" >&2; exit 1 ;;
esac
MOCK_EOF
chmod +x "$MOCK"

# gh stub: dispatch-fix reads the PR head once (Issue #5401). GH_HEAD overrides it.
GH_BIN="$TMP/ghbin"; mkdir -p "$GH_BIN"
cat > "$GH_BIN/gh" <<'GH_EOF'
#!/usr/bin/env bash
case "$*" in
  *headRefOid*) printf '%s\n' "${GH_HEAD-1111111111111111111111111111111111111111}"; exit 0 ;;
  *) exit 0 ;;
esac
GH_EOF
chmod +x "$GH_BIN/gh"
export PATH="$GH_BIN:$PATH"

rc=0
out="$(CFGMS_TEST_DISPATCH="$MOCK" \
       CFGMS_TEST_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh" \
       CFGMS_TEST_WORKTREE_BASE="$TMP/wt" \
       bash "$PO_ACT" dispatch-fix 4242 2>&1)" || rc=$?
check_contains "dispatch-fix out of capacity -> DISPATCH_FIX_DEFERRED" "$out" "DISPATCH_FIX_DEFERRED:4242:resources"
check_not_contains "deferral does not reach launch" "$out" "LAUNCHED"
check_not_contains "deferral does not reach lease (no clone)" "$out" "CLONE_OK"

# T5: with the gate bypassed, dispatch-fix does NOT consult capacity and proceeds
# to the next gate, the image staleness gate (a docker stub reports an image
# label that matches no checkout, so the launch is refused there, before any
# lease or run).
cat > "$GH_BIN/docker" <<'DOCKER_EOF'
#!/usr/bin/env bash
case "$1" in inspect) echo "not-this-checkout" ;; esac
exit 0
DOCKER_EOF
chmod +x "$GH_BIN/docker"
out="$(CFGMS_TEST_DISPATCH="$MOCK" \
       CFGMS_TEST_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh" \
       CFGMS_TEST_WORKTREE_BASE="$TMP/wt" \
       CFGMS_AGENT_CAPACITY_GATE=off \
       bash "$PO_ACT" dispatch-fix 4242 2>&1)" || true
check_not_contains "bypass -> no DEFERRED" "$out" "DISPATCH_FIX_DEFERRED"
check_contains "bypass -> advanced past the capacity gate to the image gate" "$out" \
  "DISPATCH_FIX_REFUSED:4242:image_stale"
rm -f "$GH_BIN/docker"

# T6: an unreadable PR head is refused before the capacity gate (Issue #5401).
out="$(GH_HEAD="" CFGMS_TEST_DISPATCH="$MOCK" \
       CFGMS_TEST_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh" \
       CFGMS_TEST_WORKTREE_BASE="$TMP/wt" \
       bash "$PO_ACT" dispatch-fix 4242 2>&1)" || true
check_contains "empty head -> DISPATCH_FIX_REFUSED head_unknown" "$out" "DISPATCH_FIX_REFUSED:4242:head_unknown"

echo ""
if [[ "$fail" -eq 0 ]]; then printf 'capacity.test.sh: PASS (%d checks)\n' "$ran"; exit 0
else printf 'capacity.test.sh: FAIL (%d/%d failed)\n' "$fail" "$ran"; exit 1; fi
