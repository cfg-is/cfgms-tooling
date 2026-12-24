#!/usr/bin/env bash
# Tests for the resource-based admission gate (agent-dispatch.sh capacity) and its
# integration into po-act.sh dispatch paths. The gate replaces the hand-tuned
# container-count cap: a new agent is admitted only while the host stays under its
# ceilings from measured use (MemAvailable above 25%, disk 90% reservation, 5-min
# load plus fresh agents under 65% of cores), the owner limit (launches) and the
# 2xncpu backstop (Issue #149).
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

# Every case reads injected host figures, never the live host's load, memory,
# disk, core count, clock or containers (a busy host made T1 read
# CAPACITY_FULL:mem from live memory). A case that needs other figures sets
# them itself. 16 cores, 5-min load 0.5, 31 GiB with 24 GiB available,
# 1 TB disk with 100 GB used.
printf 'MemTotal:       32505856 kB\nMemAvailable:   25165824 kB\n' > "$TMP/meminfo-base"
export CFGMS_TEST_NCPU=16 CFGMS_TEST_LOADAVG="0.5 0.5 0.5" CFGMS_TEST_MEMINFO="$TMP/meminfo-base" \
       CFGMS_TEST_NOW=1796040000 CFGMS_TEST_DISK="1000000000000 100000000000"
unset CFGMS_AGENT_MEM_CEIL CFGMS_AGENT_CPU_CEIL CFGMS_AGENT_DISK_CEIL CFGMS_AGENT_MEM_MB CFGMS_AGENT_DISK_GB \
      CFGMS_AGENT_CPU_LOAD CFGMS_AGENT_LAUNCH_LIMIT CFGMS_AGENT_REVIEW_RESERVE CFGMS_AGENT_FRESH_SECONDS \
      CFGMS_AGENT_MEM_MODE CFGMS_AGENT_MEM_BURST_MB CFGMS_AGENT_MEM_WARMUP_SECONDS CFGMS_AGENT_CAPACITY_GATE \
      CFGMS_TEST_CAPACITY_RUNNING 2>/dev/null || true

# The gate counts agent containers (`ps`), reads their start times
# (`inspect`) and measures the disk that holds the runtime's images (`info`).
# A fake podman answers all three from files: $FAKE_STATE/ids (one container
# id per line; none by default) and $FAKE_STATE/inspect (the status|startedAt
# rows). FAKE_INSPECT_RC makes the start-time inspect fail.
RT_BIN="$TMP/rtbin"; mkdir -p "$RT_BIN" "$TMP/rtroot"
export FAKE_STATE="$TMP/state"; mkdir -p "$FAKE_STATE"
cat > "$RT_BIN/podman" <<DOCKER_EOF
#!/usr/bin/env bash
case "\$1" in
  info) echo "$TMP/rtroot" ;;
  ps) cat "\$FAKE_STATE/ids" 2>/dev/null ;;
  inspect)
    if [[ "\$*" == *".Config.Labels"* ]]; then
      sed 's#.*#/agent\t#' "\$FAKE_STATE/ids" 2>/dev/null
      exit 0
    fi
    cat "\$FAKE_STATE/inspect" 2>/dev/null
    exit "\${FAKE_INSPECT_RC:-0}" ;;
esac
exit 0
DOCKER_EOF
chmod +x "$RT_BIN/podman"
export PATH="$RT_BIN:$PATH"
# The FSM run index reads an empty directory, never the host's runs.
export CFGMS_FSM_RUNS_DIR="$TMP/runs"; mkdir -p "$CFGMS_FSM_RUNS_DIR"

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
# The owner limit is off here (CFGMS_AGENT_LAUNCH_LIMIT=0): the backstop is the
# shared dimension under test. T7 tests the owner limit.
# ---------------------------------------------------------------------------
NCPU="$CFGMS_TEST_NCPU"
abundant=(CFGMS_AGENT_MEM_MB=0 CFGMS_AGENT_DISK_GB=0 CFGMS_AGENT_CPU_LOAD=0
          CFGMS_AGENT_MEM_CEIL=1.0 CFGMS_AGENT_DISK_CEIL=1.0 CFGMS_AGENT_CPU_CEIL=1.0
          CFGMS_AGENT_LAUNCH_LIMIT=0)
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
# T7: the gate admits from measured use (Issue #149). A 16-core / 31 GiB host
# through the seams (CFGMS_TEST_NCPU, CFGMS_TEST_LOADAVG, CFGMS_TEST_MEMINFO,
# CFGMS_TEST_NOW); containers and their start times through the fake docker.
# Defaults under test: CPU ceiling 0.65 x 16 = 10.4, 1.5 per fresh agent,
# fresh window 180 s, MemAvailable floor 25% (ceiling 0.75), owner limit 12,
# review reserve 1, burst 4096 MB for an agent started < 600 s ago.
# ---------------------------------------------------------------------------
NOW=1796040000
iso() { python3 -c 'import sys,datetime; print(datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z"))' "$1"; }
OLD="$(iso $((NOW - 7200)))"      # 2 h ago: neither fresh nor warming
FRESH="$(iso $((NOW - 60)))"      # 1 min ago: fresh (CPU) and warming (memory)
PAST_FRESH="$(iso $((NOW - 400)))" # past the 300 s fresh and warm-up windows
containers() {   # containers <n> <startedAt>: n running containers c1..cn
  : > "$FAKE_STATE/ids"; : > "$FAKE_STATE/inspect"
  local i
  for ((i = 1; i <= $1; i++)); do echo "c$i" >> "$FAKE_STATE/ids"; echo "running|$2" >> "$FAKE_STATE/inspect"; done
}
# 31 GiB total, 24 GiB available: the measured host of the issue.
printf 'MemTotal:       32505856 kB\nMemAvailable:   25165824 kB\n' > "$TMP/meminfo-quiet"
# 7 GiB available: under the 25% floor.
printf 'MemTotal:       32505856 kB\nMemAvailable:    7340032 kB\n' > "$TMP/meminfo-low"
host=(CFGMS_TEST_NCPU=16 CFGMS_TEST_NOW="$NOW" CFGMS_TEST_MEMINFO="$TMP/meminfo-quiet" CFGMS_AGENT_DISK_GB=0)
unset CFGMS_TEST_CAPACITY_RUNNING
cap() { env "${host[@]}" "$@" bash "$DISPATCH" capacity 2>/dev/null; }
capj() { env "${host[@]}" "$@" bash "$DISPATCH" capacity --json 2>/dev/null || true; }
field() {   # field <json> <dotted.path>...: one value, or a tuple of several
  printf '%s' "$1" | python3 -c '
import json, sys
d = json.load(sys.stdin)
def get(path):
    v = d
    for k in path.split("."):
        v = v[k]
    return v
vals = [get(p) for p in sys.argv[1:]]
print(vals[0] if len(vals) == 1 else tuple(vals))' "${@:2}"
}

# T7a: quiet host, 9 owners running for hours, 5-min load 0.7: admitted.
# The old floor (9 x 1.5 = 13.5 > 0.9 x 16 - 1.5) said CAPACITY_FULL:cpu here.
containers 9 "$OLD"
rc=0; out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7")" || rc=$?
check_contains "T7a quiet host, 9 idle owners: admitted up to the owner limit (12 - 9)" "$out" "CAPACITY_OK:slots=3"
check_rc "T7a quiet host: exit 0" "$rc" "0"
j="$(capj CFGMS_TEST_LOADAVG="0.7 0.7 0.7")"
check_contains "T7a: no running agent is fresh, CPU used is the 5-min load" \
  "$(field "$j" cpu.fresh cpu.used cpu.budget per_slot.cpu)" "(0, 0.7, 10.4, 7)"
check_contains "T7a: the owner limit binds the launch, not CPU" "$(field "$j" launch_slots owner_free_slots)" "(3, 3)"
# The same host at the issue's highest 5-min load (8.4) keeps one CPU slot.
j="$(capj CFGMS_TEST_LOADAVG="0.7 8.4 8.4")"
check_contains "T7a: the 5-min load is read, not the 1-min load" "$(field "$j" cpu.load5 per_slot.cpu)" "(8.4, 2)"
# 11 running: one owner left; 12 running: the owner limit holds.
containers 11 "$OLD"
out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7")" || true
check_contains "T7a quiet host, 11 running: the last owner place" "$out" "CAPACITY_OK:slots=1"

# T7b: the owner limit holds a launch, never a review, and is a setting.
containers 12 "$OLD"
rc=0; out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7")" || rc=$?
check_contains "T7b 12 running: launch held by the owner limit" "$out" "CAPACITY_FULL:launch_limit:slots=0 (running=12 limit=12)"
check_rc "T7b owner limit: exit 1" "$rc" "1"
out="$(env "${host[@]}" CFGMS_TEST_LOADAVG="0.7 0.7 0.7" bash "$DISPATCH" capacity --kind review 2>/dev/null)" || rc=$?
check_contains "T7b 12 running: a review is not held by the owner limit" "$out" "CAPACITY_OK"
out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7" CFGMS_AGENT_LAUNCH_LIMIT=14)" || true
check_contains "T7b CFGMS_AGENT_LAUNCH_LIMIT=14: two more owners" "$out" "CAPACITY_OK:slots=2"
out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7" CFGMS_AGENT_LAUNCH_LIMIT=0)" || true
check_contains "T7b CFGMS_AGENT_LAUNCH_LIMIT=0: no owner limit, the shared slots decide (7 CPU - reserve 1)" "$out" "CAPACITY_OK:slots=6"

# T7c: a burst of fresh launches is held; the guard counts fresh agents only.
# Memory does not bind here (CFGMS_AGENT_MEM_MB=0), so CPU is the binding.
host+=(CFGMS_AGENT_MEM_MB=0)
containers 7 "$FRESH"
rc=0; out="$(cap CFGMS_TEST_LOADAVG="0.5 0.5 0.5")" || rc=$?
check_contains "T7c 7 agents started 1 min ago: held on CPU (0.5 + 7 x 1.5 > 10.4)" "$out" "CAPACITY_FULL:cpu:slots=0"
check_contains "T7c: the held line shows the numbers" "$out" "cpu load5=0.5 fresh=7 per_agent=1.5 used=11.0 budget=10.4"
check_rc "T7c burst held: exit 1" "$rc" "1"
containers 7 "$PAST_FRESH"
j="$(capj CFGMS_TEST_LOADAVG="0.5 0.5 0.5")"
check_contains "T7c the same agents 400 s old: past the fresh window, CPU admits" \
  "$(field "$j" cpu.fresh per_slot.cpu can_launch)" "(0, 7, True)"
containers 7 "$FRESH"
j="$(capj CFGMS_TEST_LOADAVG="0.5 0.5 0.5" CFGMS_AGENT_FRESH_SECONDS=30)"
check_contains "T7c CFGMS_AGENT_FRESH_SECONDS=30: a 60 s old agent is not fresh" "$(field "$j" cpu.fresh cpu.fresh_seconds)" "(0, 30)"
# An in-flight FSM run between containers counts as fresh.
containers 0 "$OLD"
mkdir -p "$CFGMS_FSM_RUNS_DIR/story-1-a"; echo '{"mode": "issue", "target": "1"}' > "$CFGMS_FSM_RUNS_DIR/story-1-a/run.json"
j="$(capj CFGMS_TEST_LOADAVG="0.5 0.5 0.5")"
check_contains "T7c an in-flight FSM run with no container yet is fresh" "$(field "$j" cpu.fresh_runs cpu.fresh)" "(1, 1)"
rm -rf "$CFGMS_FSM_RUNS_DIR/story-1-a"
# Start times that cannot be read: every running agent counts as fresh.
containers 9 "$OLD"
rc=0; out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7" FAKE_INSPECT_RC=1)" || rc=$?
check_contains "T7c start times unreadable: fail closed, every agent fresh" "$out" "CAPACITY_FULL:cpu:slots=0"
check_contains "T7c start times unreadable: the line names why" "$out" "fallback=start_time_probe_failed"
# A load that cannot be read uses the reservation estimate (running x 1.5).
j="$(capj CFGMS_TEST_LOADAVG="bogus")"
check_contains "T7c load unreadable: running x 1.5, noted" "$(field "$j" cpu.load5 cpu.fallback)" "(13.5, 'loadavg_unreadable')"

# T7d: low MemAvailable holds; 24 GiB available admits (T7a).
unset 'host[${#host[@]}-1]'   # memory measured again
containers 3 "$OLD"
rc=0; out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7" CFGMS_TEST_MEMINFO="$TMP/meminfo-low")" || rc=$?
check_contains "T7d MemAvailable 7 GiB of 31 (under 25%): held on memory" "$out" "CAPACITY_FULL:mem:slots=0"
check_rc "T7d low memory: exit 1" "$rc" "1"
j="$(capj CFGMS_TEST_LOADAVG="0.7 0.7 0.7")"
check_contains "T7d MemAvailable 24 GiB: budget 0.75 x 31744 MB, 17 burst slots of 1024 MB (admitted while under)" \
  "$(field "$j" memory.budget_mb memory.used_mb per_slot.mem)" "(23808, 7168, 17)"

# T7e: the review reserve holds an owner start only near a ceiling.
containers 4 "$OLD"
j="$(capj CFGMS_TEST_LOADAVG="0.7 0.7 0.7" CFGMS_AGENT_MEM_MB=0)"
check_contains "T7e quiet host: the reserve is applied but does not hold (7 CPU slots - 1)" \
  "$(field "$j" reserve_applied free_slots can_launch)" "(True, 6, True)"
rc=0; out="$(cap CFGMS_TEST_LOADAVG="0.7 9.5 9.5")" || rc=$?
check_contains "T7e near the CPU ceiling (load5 9.5 of 10.4: 1 slot left): the reserve holds the owner" "$out" "CAPACITY_FULL:review_reserve:slots=0"
out="$(env "${host[@]}" CFGMS_TEST_LOADAVG="0.7 9.5 9.5" bash "$DISPATCH" capacity --kind review 2>/dev/null)" || true
check_contains "T7e near the CPU ceiling: a review takes the reserved slot" "$out" "CAPACITY_OK:slots=1"

# T7f: CFGMS_AGENT_CAPACITY_GATE=off reaches the gate itself, so every caller
# of `agent-dispatch.sh capacity` (po-act.sh, fsm/adapters.py capacity_ok,
# review-pr) is admitted. Before Issue #149 only callers that checked the
# variable themselves were.
containers 12 "$FRESH"
rc=0; out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7" CFGMS_AGENT_MEM_MB=0 CFGMS_AGENT_CAPACITY_GATE=off)" || rc=$?
check_contains "T7f gate off: a full host is admitted, the line says so" "$out" "CAPACITY_OK:slots=1 (gate off)"
check_rc "T7f gate off: exit 0" "$rc" "0"
j="$(capj CFGMS_TEST_LOADAVG="0.7 0.7 0.7" CFGMS_AGENT_MEM_MB=0 CFGMS_AGENT_CAPACITY_GATE=off)"
check_contains "T7f gate off: JSON can launch, owner slot, gate off, real binding kept" \
  "$(field "$j" can_launch owner_free_slots gate binding)" "(True, 1, 'off', 'cpu')"
j="$(capj CFGMS_TEST_LOADAVG="0.7 0.7 0.7" CFGMS_AGENT_MEM_MB=0)"
check_contains "T7f gate on (default): the same host is full" "$(field "$j" can_launch gate)" "(False, 'on')"

# T7g: the review scenarios of PR #157 (orc), with every default (no
# CFGMS_AGENT_MEM_BURST_MB override): 16 cores, 31 GiB, 5-min load 0.7.
j="$(capj CFGMS_TEST_LOADAVG="0.7 0.7 0.7")"
check_contains "T7g defaults: burst 1024 MB for agents started in the last 300 s" \
  "$(field "$j" memory.burst_mb memory.warmup_seconds cpu.fresh_seconds)" "(1024, 300, 300)"
# (C) 12 GiB available (39%), 4 idle agents: admitted.
printf 'MemTotal:       32505856 kB\nMemAvailable:   12582912 kB\n' > "$TMP/meminfo-12g"
containers 4 "$OLD"
rc=0; out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7" CFGMS_TEST_MEMINFO="$TMP/meminfo-12g")" || rc=$?
check_contains "T7g (C) 12 GiB available, 4 idle agents: admitted (5 memory slots - reserve 1)" "$out" "CAPACITY_OK:slots=4"
check_rc "T7g (C): exit 0" "$rc" "0"
j="$(capj CFGMS_TEST_LOADAVG="0.7 0.7 0.7" CFGMS_TEST_MEMINFO="$TMP/meminfo-12g")"
check_contains "T7g (C): an owner start fits" "$(field "$j" owner_free_slots)" "4"
# (B) the issue's measured host: 24 GiB available, 7 old agents and 3
# started 4, 7 and 9 minutes ago: admitted up to the launch limit (12 - 10).
: > "$FAKE_STATE/ids"; : > "$FAKE_STATE/inspect"
for i in 1 2 3 4 5 6 7; do echo "c$i" >> "$FAKE_STATE/ids"; echo "running|$OLD" >> "$FAKE_STATE/inspect"; done
for age in 240 420 540; do
  echo "c$age" >> "$FAKE_STATE/ids"; echo "running|$(iso $((NOW - age)))" >> "$FAKE_STATE/inspect"
done
rc=0; out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7")" || rc=$?
check_contains "T7g (B) 24 GiB available, 7 old + 3 recent agents: admitted to the launch limit" "$out" "CAPACITY_OK:slots=2"
j="$(capj CFGMS_TEST_LOADAVG="0.7 0.7 0.7")"
check_contains "T7g (B): only the 240 s old agent is fresh; owner starts fit" \
  "$(field "$j" memory.warming cpu.fresh owner_free_slots)" "(1, 1, 2)"
# (H) 4 agents started 200 s ago, live use 7 of 31 GiB: admitted.
containers 4 "$(iso $((NOW - 200)))"
rc=0; out="$(cap CFGMS_TEST_LOADAVG="0.7 0.7 0.7")" || rc=$?
check_contains "T7g (H) 4 agents started 200 s ago, 7 of 31 GiB used: admitted" "$out" "CAPACITY_OK:slots=2"
j="$(capj CFGMS_TEST_LOADAVG="0.7 0.7 0.7")"
check_contains "T7g (H): memory used 7168 + 4 x 1024, 13 memory slots; CPU binds (0.7 + 4 x 1.5)" \
  "$(field "$j" memory.used_mb per_slot.mem per_slot.cpu binding)" "(11264, 13, 3, 'cpu')"

# T7h: with the gate off, a setting that breaks the computation still admits
# (the FSM probe reads this answer).
for bad in CFGMS_AGENT_REVIEW_RESERVE=nan CFGMS_AGENT_CPU_LOAD=nan CFGMS_AGENT_CPU_CEIL=inf; do
  rc=0; out="$(cap CFGMS_AGENT_CAPACITY_GATE=off "$bad")" || rc=$?
  check_contains "T7h gate off, $bad: admitted" "$rc:$out" "0:CAPACITY_OK:slots="
  rc=0; out="$(env "${host[@]}" CFGMS_AGENT_CAPACITY_GATE=off "$bad" bash "$DISPATCH" capacity --json 2>/dev/null)" || rc=$?
  check_contains "T7h gate off, $bad: JSON admits" "$rc:$(field "$out" can_launch gate)" "0:(True, 'off')"
done
containers 0 "$OLD"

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

# gh stub: dispatch-fix reads the PR head once (Issue #5401): the commit and
# the head branch in one call. GH_HEAD overrides the commit.
GH_BIN="$TMP/ghbin"; mkdir -p "$GH_BIN"
cat > "$GH_BIN/gh" <<'GH_EOF'
#!/usr/bin/env bash
case "$*" in
  *headRefOid,headRefName*)
    printf '%s\t%s\n' "${GH_HEAD-1111111111111111111111111111111111111111}" feature/story-4242-agent; exit 0 ;;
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
# to the next gate, the image staleness gate (a podman stub reports an image
# label that matches no checkout, so the launch is refused there, before any
# lease or run).
cat > "$GH_BIN/podman" <<'DOCKER_EOF'
#!/usr/bin/env bash
case "$1" in inspect) echo "not-this-checkout" ;; esac
exit 0
DOCKER_EOF
chmod +x "$GH_BIN/podman"
out="$(CFGMS_TEST_DISPATCH="$MOCK" \
       CFGMS_TEST_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh" \
       CFGMS_TEST_WORKTREE_BASE="$TMP/wt" \
       CFGMS_AGENT_CAPACITY_GATE=off \
       bash "$PO_ACT" dispatch-fix 4242 2>&1)" || true
check_not_contains "bypass -> no DEFERRED" "$out" "DISPATCH_FIX_DEFERRED"
check_contains "bypass -> advanced past the capacity gate to the image gate" "$out" \
  "DISPATCH_FIX_REFUSED:4242:image_stale"
rm -f "$GH_BIN/podman"

# T6: an unreadable PR head is refused before the capacity gate (Issue #5401).
out="$(GH_HEAD="" CFGMS_TEST_DISPATCH="$MOCK" \
       CFGMS_TEST_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh" \
       CFGMS_TEST_WORKTREE_BASE="$TMP/wt" \
       bash "$PO_ACT" dispatch-fix 4242 2>&1)" || true
check_contains "empty head -> DISPATCH_FIX_REFUSED head_unknown" "$out" "DISPATCH_FIX_REFUSED:4242:head_unknown"

echo ""
if [[ "$fail" -eq 0 ]]; then printf 'capacity.test.sh: PASS (%d checks)\n' "$ran"; exit 0
else printf 'capacity.test.sh: FAIL (%d/%d failed)\n' "$fail" "$ran"; exit 1; fi
