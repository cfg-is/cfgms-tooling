#!/usr/bin/env bash
# Tests for the memory dimension of the host admission gate
# (agent-dispatch.sh _capacity_compute, Issue #75).
#
#   CFGMS_AGENT_MEM_MODE=live (default): used = (MemTotal - MemAvailable)
#     + warming agents x CFGMS_AGENT_MEM_BURST_MB. Warming: an agent container
#     started less than CFGMS_AGENT_MEM_WARMUP_SECONDS ago (or restarting, or
#     with a start time in the future), or an in-flight FSM run between
#     containers.
#   CFGMS_AGENT_MEM_MODE=reserve: used = max(live, running x CFGMS_AGENT_MEM_MB).
#   live falls back to reserve when MemAvailable or a start time cannot be read.
#
# No real containers: a fake `docker` / `podman` on PATH answers `ps`, `info`
# and `inspect` from files; /proc/meminfo is replaced by CFGMS_TEST_MEMINFO and
# the clock by CFGMS_TEST_NOW (both read only with CFGMS_TEST_SEAMS=1); the FSM
# run index reads an empty temp dir.
#
# Run: bash scripts/tests/capacity_memory.test.sh
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
export CFGMS_NO_TSS_REEXEC=1
export CFGMS_TEST_SEAMS=1   # the clock, meminfo and running-count seams need it

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DISPATCH="${SCRIPT_DIR}/../agent-dispatch.sh"
PREFLIGHT="${SCRIPT_DIR}/../po-cycle-preflight.py"

fail=0; ran=0
check() {   # check <desc> <actual> <expected>
  ran=$((ran + 1))
  if [[ "$2" == "$3" ]]; then printf '  ok    %s\n' "$1"
  else printf '  FAIL  %s\n        want: %q\n        got:  %q\n' "$1" "$3" "$2"; fail=$((fail + 1)); fi
}
check_contains() {
  ran=$((ran + 1))
  if [[ "$2" == *"$3"* ]]; then printf '  ok    %s\n' "$1"
  else printf '  FAIL  %s\n        want substr: %q\n        actual:      %q\n' "$1" "$3" "$2"; fail=$((fail + 1)); fi
}

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
FAKEBIN="$TMP/bin"; mkdir -p "$FAKEBIN"
export FAKE_STATE="$TMP/state"; mkdir -p "$FAKE_STATE"
export CFGMS_FSM_RUNS_DIR="$TMP/runs"; mkdir -p "$CFGMS_FSM_RUNS_DIR"
export CFGMS_TEST_WORKTREE_BASE="$TMP/wt"
unset CFGMS_FSM_RUN_ID CFGMS_TEST_CAPACITY_RUNNING CFGMS_AGENT_MEM_MODE CFGMS_AGENT_MEM_BURST_MB \
      CFGMS_AGENT_MEM_WARMUP_SECONDS CFGMS_AGENT_MEM_PROBE_TIMEOUT CFGMS_AGENT_MEM_MB \
      CFGMS_AGENT_MEM_CEIL CFGMS_AGENT_REVIEW_RESERVE CFGMS_AGENT_CAPACITY_GATE 2>/dev/null || true

# One fake for both programs. $FAKE_STATE/ids: one container id per line.
# $FAKE_STATE/inspect: the status|startedAt rows `inspect` prints.
# $FAKE_STATE/labels: the "<name><TAB><run_id>" rows it prints for the
# .Config.Labels template (container_label_rows, the FSM run_id listing; no
# file means no container carries a run_id). FAKE_INSPECT_RC / _SLEEP change
# the start-time inspect's exit code / make it slow. Every call is logged.
cat > "$FAKEBIN/fake-runtime" <<'EOF'
#!/usr/bin/env bash
prog="$(basename "$0")"
echo "$prog $*" >> "$FAKE_STATE/calls"
case "${1:-}" in
  ps)
    case "$*" in
      *" -q"*|*"-q "*|*" -q") cat "$FAKE_STATE/ids" 2>/dev/null ;;
      *) echo "fake-runtime: unexpected ps template $*" >&2; exit 99 ;;
    esac ;;
  info) echo "$FAKE_STATE/root" ;;
  inspect)
    if [[ "$*" == *".Config.Labels"* ]]; then
      if [[ -s "$FAKE_STATE/labels" ]]; then cat "$FAKE_STATE/labels"
      else sed 's#.*#/agent\t#' "$FAKE_STATE/ids"; fi
      exit 0
    fi
    [[ -n "${FAKE_INSPECT_SLEEP:-}" ]] && sleep "$FAKE_INSPECT_SLEEP"
    cat "$FAKE_STATE/inspect" 2>/dev/null
    exit "${FAKE_INSPECT_RC:-0}" ;;
  *) echo "fake-runtime: unexpected $*" >&2; exit 99 ;;
esac
EOF
chmod +x "$FAKEBIN/fake-runtime"
ln -s fake-runtime "$FAKEBIN/docker"
ln -s fake-runtime "$FAKEBIN/podman"
export PATH="$FAKEBIN:$PATH"
export CFGMS_CONTAINER_RUNTIME=docker

# 30 GiB host, 10 GiB in use: the measured case of the issue.
MEMINFO="$TMP/meminfo"
printf 'MemTotal:       31457280 kB\nMemFree:         1000000 kB\nMemAvailable:   20971520 kB\n' > "$MEMINFO"
export CFGMS_TEST_MEMINFO="$MEMINFO"
NOW=1796040000                       # 2026-11-30T... UTC, a fixed clock
export CFGMS_TEST_NOW="$NOW"
# The other host figures are injected too, never read from the live host:
# 16 cores, 5-min load 0.5, 1 TB disk with 100 GB used (M13 drops the seam
# flag on purpose to prove the seams are ignored without it).
export CFGMS_TEST_NCPU=16 CFGMS_TEST_LOADAVG="0.5 0.5 0.5" CFGMS_TEST_DISK="1000000000000 100000000000"

iso() { python3 -c 'import sys,datetime; print(datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z"))' "$1"; }
OLD="$(iso $((NOW - 7200)))"         # 2 h ago: past the warm-up window
NEW="$(iso $((NOW - 60)))"           # 1 min ago: warming
FUTURE="$(iso $((NOW + 300)))"       # clock skew

# containers <row>...: each row is "status|startedAt"; ids c1..cN
containers() {
  : > "$FAKE_STATE/ids"; : > "$FAKE_STATE/inspect"; : > "$FAKE_STATE/calls"; : > "$FAKE_STATE/labels"
  local i=0 row
  for row in "$@"; do
    i=$((i + 1)); echo "c$i" >> "$FAKE_STATE/ids"; echo "$row" >> "$FAKE_STATE/inspect"
  done
}
# Only memory is measured here: disk, CPU and the launch limit cannot bind.
# The warming mechanics below are written for a 0.90 memory ceiling and a
# 4096 MB burst held for 600 s, pinned here; the defaults (0.75: MemAvailable
# above 25%; a 1024 MB burst for 300 s, Issue #149) are tested in
# capacity.test.sh T7d/T7g and in M10 and M14 below. Live mode admits while
# used is under the budget: slots = ceil((budget - used) / burst).
NEUTRAL=(CFGMS_AGENT_DISK_GB=0 CFGMS_AGENT_CPU_LOAD=0 CFGMS_AGENT_DISK_CEIL=1.0 CFGMS_AGENT_CPU_CEIL=1.0
         CFGMS_AGENT_LAUNCH_LIMIT=0 CFGMS_AGENT_MEM_CEIL=0.90
         CFGMS_AGENT_MEM_BURST_MB=4096 CFGMS_AGENT_MEM_WARMUP_SECONDS=600)
cap_json() { env "${NEUTRAL[@]}" "$@" bash "$DISPATCH" capacity --json 2>/dev/null || true; }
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

echo ""
echo "capacity_memory.test.sh — memory gate (live use + burst for warming agents)"
echo "--------------------------------------------------------------------------"

# --- M1: the measured case. 5 agents, all past the window, 10 GiB in use. ---
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD"
j="$(cap_json)"
check "M1 live: default mode is live" "$(field "$j" memory.mode)" "live"
check "M1 live: no fallback" "$(field "$j" memory.fallback)" "False"
check "M1 live: long-running agents count at live use (used 10240 MB)" "$(field "$j" memory.used_mb)" "10240"
check "M1 live: no warming agent" "$(field "$j" memory.warming)" "0"
check "M1 live: 5 memory slots (ceil((27648-10240)/4096): admitted while under)" "$(field "$j" per_slot.mem)" "5"
check "M1 live: an owner start fits (mem slots >= 1 + review reserve)" \
  "$(( $(field "$j" per_slot.mem) >= 1 + $(field "$j" review_reserve) ))" "1"
j="$(cap_json CFGMS_AGENT_MEM_MODE=reserve)"
check "M1 reserve: mode reserve, no fallback" "$(field "$j" memory.mode memory.fallback)" "('reserve', False)"
check "M1 reserve: 5 x 4096 counted (used 20480 MB)" "$(field "$j" memory.used_mb)" "20480"
check "M1 reserve: 1 memory slot" "$(field "$j" per_slot.mem)" "1"
check "M1 reserve: an owner start is held (mem slots < 1 + review reserve)" \
  "$(( $(field "$j" per_slot.mem) >= 1 + $(field "$j" review_reserve) ))" "0"

# --- M2: 6 agents: reserve binds on memory, live does not. The FULL line says why.
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD"
rc=0; out="$(env "${NEUTRAL[@]}" CFGMS_AGENT_MEM_MODE=reserve bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "M2 reserve: CAPACITY_FULL:mem" "$out" "CAPACITY_FULL:mem:slots=0"
check_contains "M2 reserve: the line shows mode and reservation" "$out" "mode=reserve live_used=10240MB running=6 per_agent=4096MB reserved=24576MB"
check "M2 reserve: exit 1" "$rc" "1"
j="$(cap_json)"
check "M2 live: 5 memory slots" "$(field "$j" per_slot.mem)" "5"

# --- M3: recent agents reserve a burst. ---
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$NEW" "running|$NEW"
j="$(cap_json)"
check "M3: 2 warming containers" "$(field "$j" memory.warming_containers)" "2"
check "M3: burst reserved 2 x 4096" "$(field "$j" memory.reserved_mb)" "8192"
check "M3: used = live + burst" "$(field "$j" memory.used_mb)" "18432"
check "M3: 3 memory slots (ceil((27648-18432)/4096))" "$(field "$j" per_slot.mem)" "3"
j="$(cap_json CFGMS_AGENT_MEM_BURST_MB=1024)"
check "M3 burst=1024: reserved 2048, slot 1024" "$(field "$j" memory.reserved_mb memory.slot_mb)" "(2048, 1024)"
check "M3 burst=1024: 15 slots ((27648-12288)//1024)" "$(field "$j" per_slot.mem)" "15"
j="$(cap_json CFGMS_AGENT_MEM_WARMUP_SECONDS=30)"
check "M3 warm-up 30 s: a 60 s old agent is not warming" "$(field "$j" memory.warming)" "0"
j="$(cap_json CFGMS_AGENT_MEM_BURST_MB= CFGMS_AGENT_MEM_MB=2048)"
check "M3: the burst defaults to 1024 MB" "$(field "$j" memory.burst_mb)" "1024"
j="$(cap_json CFGMS_AGENT_MEM_BURST_MB= CFGMS_AGENT_MEM_MB=512)"
check "M3: the default burst is never above CFGMS_AGENT_MEM_MB" "$(field "$j" memory.burst_mb)" "512"

# --- M4: states and clock skew. ---
containers "running|$FUTURE"
check "M4: a start time in the future is warming" "$(field "$(cap_json)" memory.warming)" "1"
containers "restarting|$OLD"
check "M4: a restarting container is warming" "$(field "$(cap_json)" memory.warming)" "1"
containers "paused|$OLD"
j="$(cap_json)"
check "M4: an old paused container is not warming, no fallback" \
  "$(field "$j" memory.warming memory.fallback)" "(0, False)"
containers "exited|$NEW"
j="$(cap_json)"
check "M4: a container that exited after the listing is not warming, no fallback" \
  "$(field "$j" memory.warming memory.fallback)" "(0, False)"
containers "running|$(iso $((NOW - 60)) | sed 's/Z$/+01:00/')"
check "M4: an RFC 3339 offset is applied (+01:00 makes it 61 min old)" "$(field "$(cap_json)" memory.warming)" "0"

# --- M5: fallbacks to the strict reservation (fail closed). ---
fallback_case() {   # fallback_case <desc> <reason> [env...]
  local desc="$1" reason="$2"; shift 2
  local j; j="$(cap_json "$@")"
  check "M5 $desc: falls back to reserve ($reason)" \
    "$(field "$j" memory.mode memory.fallback memory.fallback_reason)" \
    "('reserve', True, '$reason')"
  # MemTotal comes from the host (sysconf) when the meminfo file is absent:
  # the slot count then depends on the host, so it is not checked there.
  [[ "${SKIP_SLOTS:-0}" == 1 ]] && return 0
  check "M5 $desc: strict slots (5 x 4096 -> 1)" "$(field "$j" per_slot.mem)" "1"
}
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|0001-01-01T00:00:00Z"
fallback_case "no start time (zero time)" "start_time_unreadable"
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|not-a-time"
fallback_case "garbage start time" "start_time_unreadable"
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|"
fallback_case "empty start time" "start_time_unreadable"
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD"
fallback_case "inspect exits non-zero" "start_time_probe_failed" FAKE_INSPECT_RC=1
start=$SECONDS
fallback_case "inspect too slow" "start_time_probe_timeout" FAKE_INSPECT_SLEEP=5 CFGMS_AGENT_MEM_PROBE_TIMEOUT=1
check "M5 inspect too slow: the gate does not wait for it (< 5 s each)" "$(( (SECONDS - start) < 9 ))" "1"
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD"
head -n 4 "$FAKE_STATE/inspect" > "$FAKE_STATE/inspect.short"; mv "$FAKE_STATE/inspect.short" "$FAKE_STATE/inspect"
fallback_case "fewer rows than containers" "start_time_rows_mismatch"
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD"
printf 'MemTotal:       31457280 kB\n' > "$TMP/meminfo-noavail"
fallback_case "no MemAvailable" "meminfo_unreadable" CFGMS_TEST_MEMINFO="$TMP/meminfo-noavail"
SKIP_SLOTS=1 fallback_case "no meminfo file" "meminfo_unreadable" CFGMS_TEST_MEMINFO="$TMP/absent"
j="$(cap_json CFGMS_TEST_MEMINFO="$TMP/absent")"
check "M5 no meminfo file: MemTotal comes from sysconf, the gate still limits" \
  "$(field "$j" memory.total_mb | grep -c '^[0-9][0-9]*$'),$(field "$j" per_slot.mem | grep -c '^[0-9][0-9]*$')" "1,1"
fallback_case "unknown mode value" "mode_invalid" CFGMS_AGENT_MEM_MODE=bogus
rc=0; out="$(env "${NEUTRAL[@]}" CFGMS_AGENT_MEM_CEIL=0.5 FAKE_INSPECT_RC=1 bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "M5: the FULL line names the fallback and why" "$out" "fallback=reserve(start_time_probe_failed)"

# --- M6: the test seam CFGMS_TEST_CAPACITY_RUNNING keeps working. ---
containers "running|$OLD"
j="$(cap_json CFGMS_AGENT_MEM_MODE=reserve CFGMS_TEST_CAPACITY_RUNNING=6)"
check "M6 seam: reserve counts the pinned 6 agents" "$(field "$j" running memory.reserved_mb per_slot.mem)" "(6, 24576, 0)"
j="$(cap_json CFGMS_TEST_CAPACITY_RUNNING=6)"
check "M6 seam: live mode, running pinned, memory from live use" "$(field "$j" running per_slot.mem)" "(6, 5)"

# --- M7: two starts decided in one cycle cannot over-commit. ---
# Host with 10 GiB used and no agents: 4 memory slots. Each granted start is
# an agent that the next decision counts as warming (its container, or its
# FSM run before the container), so the slots go down by one each time.
containers
j="$(cap_json)"
check "M7: idle host, 5 memory slots" "$(field "$j" per_slot.mem)" "5"
mkdir -p "$CFGMS_FSM_RUNS_DIR/story-1-a"; echo '{"mode": "issue", "target": "1"}' > "$CFGMS_FSM_RUNS_DIR/story-1-a/run.json"
j="$(cap_json)"
check "M7: grant 1 as an FSM run with no container yet is warming" \
  "$(field "$j" memory.warming_runs per_slot.mem)" "(1, 4)"
containers "running|$(iso "$NOW")"
j="$(cap_json)"
check "M7: grant 2's new container is warming too" \
  "$(field "$j" memory.warming per_slot.mem)" "(2, 3)"
# --- M7b: a run whose container is running holds no extra reservation. ---
# The container carries the run's run_id label; container_label_rows reads it
# (inspect .Config.Labels) and `reserved --running-run-ids` drops the run, so
# the run and its container count once, not twice. Both runtimes.
for rt in docker podman; do
  containers "running|$OLD"
  printf '/cfg-agent-1\tstory-1-a\n' > "$FAKE_STATE/labels"
  j="$(cap_json CFGMS_CONTAINER_RUNTIME="$rt")"
  check "M7b $rt: the run of a running FSM container reserves nothing" \
    "$(field "$j" running memory.warming_runs)" "(1, 0)"
  check_contains "M7b $rt: run_id read through the .Config.Labels inspect" \
    "$(cat "$FAKE_STATE/calls")" "$rt inspect --type container --format {{.Name}}"
  : > "$FAKE_STATE/labels"            # the same container without the label
  j="$(cap_json CFGMS_CONTAINER_RUNTIME="$rt")"
  check "M7b $rt: without the run_id label the run reserves a slot too" \
    "$(field "$j" running memory.warming_runs)" "(2, 1)"
done
rm -rf "$CFGMS_FSM_RUNS_DIR/story-1-a"
# The preflight plans with the same slots: 4 raw, reserve 1 -> three owners
# (1 launch slot each; the reserve stays free for validators and reviewers).
containers
j="$(cap_json)"
starts="$(printf '%s' "$j" | python3 -c '
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("pf", sys.argv[1]); pf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pf)
cap = json.load(sys.stdin)
cap["raw_free_slots"] = cap["per_slot"]["mem"]          # memory only: the host CPU count does not matter here
cap["binding"] = "mem"
cap["owner_free_slots"] = max(0, cap["raw_free_slots"] - cap["review_reserve"])   # the same rule from these slots
epics = [{"number": n, "title": "e", "kind": "epic"} for n in (1, 2, 3, 4, 5)]
board = {"ready": [{"number": n, "item_id": "I%d" % n} for n in (1, 2, 3, 4, 5)]}
recs = pf.compute_owner_start_recommendations(epics, board, [], [], free_slots=pf.capacity_free_slots(cap),
                                              capacity_detail=pf.capacity_hold_detail(cap))
print([r["action"] for r in recs], recs[-1].get("resources_detail", "")[:60])' "$PREFLIGHT")"
check "M7: preflight gives four starts of five from 5 slots, holds show the numbers" "$starts" \
  "['start', 'start', 'start', 'start', 'hold'] binding=mem (mem mode=live live_used=10240MB warming=0 burst"

# --- M8: podman goes through the runtime abstraction and its time format. ---
containers "running|$(python3 -c 'import sys,datetime; t=datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone(datetime.timedelta(hours=-5))); print(t.strftime("%Y-%m-%d %H:%M:%S.675678923 -0500 EST"))' $((NOW - 60)))" \
           "running|$(python3 -c 'import sys,datetime; t=datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone.utc); print(t.strftime("%Y-%m-%d %H:%M:%S.1 +0000 UTC"))' $((NOW - 7200)))"
j="$(cap_json CFGMS_CONTAINER_RUNTIME=podman)"
check "M8 podman: one warming of two, no fallback" \
  "$(field "$j" memory.warming memory.fallback)" "(1, False)"
calls="$(cat "$FAKE_STATE/calls")"
check_contains "M8 podman: podman inspect was called" "$calls" "podman inspect --format {{.State.Status}}|{{.State.StartedAt}} c1 c2"
check "M8 podman: docker was not called" "$(grep -c '^docker ' "$FAKE_STATE/calls" || true)" "0"

# --- M9: total memory unreadable at all (no meminfo, no sysconf: native Windows
# Python): the memory gate is skipped, as before Issue #75. A sitecustomize on
# PYTHONPATH removes os.sysconf from the gate's Python.
mkdir -p "$TMP/nosysconf"
printf 'import os\ntry:\n    del os.sysconf\nexcept AttributeError:\n    pass\n' > "$TMP/nosysconf/sitecustomize.py"
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD"
j="$(cap_json PYTHONPATH="$TMP/nosysconf" CFGMS_TEST_MEMINFO="$TMP/absent")"
check "M9 no total memory: mode skipped, no fallback" "$(field "$j" memory.mode memory.fallback)" "('skipped', False)"
check "M9 no total memory: memory does not limit (no mem slot)" \
  "$(printf '%s' "$j" | python3 -c 'import json,sys; print("mem" in json.load(sys.stdin)["per_slot"])')" "False"
check "M9 no total memory: the detail says the gate is skipped" "$(field "$j" memory_detail)" \
  "memory unreadable on this host: gate skipped (as before)"
check "M9 no total memory: the launch is not held on memory" "$(field "$j" binding | grep -c '^mem$' || true)" "0"
j="$(cap_json PYTHONPATH="$TMP/nosysconf" CFGMS_TEST_MEMINFO="$TMP/meminfo-noavail")"
check "M9 MemTotal known, MemAvailable unreadable, no sysconf: strict reservation" \
  "$(field "$j" memory.mode memory.fallback_reason per_slot.mem)" "('reserve', 'meminfo_unreadable', 1)"
j="$(cap_json PYTHONPATH="$TMP/nosysconf")"
check "M9 no sysconf, meminfo readable: live as usual" "$(field "$j" memory.mode per_slot.mem)" "('live', 5)"

# --- M10: invalid settings use their default and say so; JSON stays valid. ---
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$NEW" "running|$NEW"
bad_setting() {   # bad_setting <var> <value> <dotted.path> <expected default>
  local j; j="$(cap_json "$1=$2")"
  check "M10 $1=$2: default used ($4)" "$(field "$j" "$3")" "$4"
  check_contains "M10 $1=$2: the detail says so" "$(field "$j" memory_detail)" "setting $1 invalid: default used"
}
for v in -4096 0 nan inf abc; do bad_setting CFGMS_AGENT_MEM_BURST_MB "$v" memory.burst_mb 1024; done
for v in -4096 0 nan inf abc; do
  j="$(cap_json CFGMS_AGENT_MEM_BURST_MB="$v")"
  check "M10 CFGMS_AGENT_MEM_BURST_MB=$v: 2 warming still reserve the default 2 x 1024, 15 slots" \
    "$(field "$j" memory.reserved_mb per_slot.mem)" "(2048, 15)"
done
for v in 0 -5 nan inf; do bad_setting CFGMS_AGENT_MEM_WARMUP_SECONDS "$v" memory.warmup_seconds 300; done
j="$(cap_json CFGMS_AGENT_MEM_WARMUP_SECONDS=0)"
check "M10 warm-up 0: the burst is not disabled (2 warming)" "$(field "$j" memory.warming)" "2"
for v in -1 nan inf; do bad_setting CFGMS_AGENT_MEM_MB "$v" memory.per_agent_mb 4096; done
j="$(cap_json CFGMS_AGENT_MEM_BURST_MB= CFGMS_AGENT_MEM_MB=0)"
check "M10 CFGMS_AGENT_MEM_MB=0 keeps its old meaning (memory does not bind), no note" \
  "$(field "$j" per_slot.mem memory.notes)" "(999, [])"
for v in 0 -1 nan inf; do
  j="$(cap_json CFGMS_AGENT_MEM_PROBE_TIMEOUT="$v")"
  check "M10 CFGMS_AGENT_MEM_PROBE_TIMEOUT=$v: the probe still runs (no fallback)" \
    "$(field "$j" memory.mode memory.warming)" "('live', 2)"
  check_contains "M10 CFGMS_AGENT_MEM_PROBE_TIMEOUT=$v: the detail says so" "$(field "$j" memory_detail)" \
    "setting CFGMS_AGENT_MEM_PROBE_TIMEOUT invalid: default used"
done
# An internal error (here a ceiling of nan) gives valid JSON and the strict path.
j="$(cap_json CFGMS_AGENT_MEM_CEIL=nan)"
check "M10 internal error: valid JSON, strict, with a reason" \
  "$(field "$j" memory.mode memory.fallback memory.fallback_reason per_slot.mem)" \
  "('reserve', True, 'internal_error:ValueError', 0)"
rc=0; out="$(env "${NEUTRAL[@]}" CFGMS_AGENT_MEM_CEIL=nan bash "$DISPATCH" capacity 2>&1)" || rc=$?
check "M10 internal error: line mode holds on memory with the reason, no traceback" "$rc:$out" \
  "1:CAPACITY_FULL:mem:slots=0 (mem mode=reserve slots=0 fallback=reserve(internal_error:ValueError))"

# --- M11: meminfo that is not consistent -> strict reservation. ---
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD"
printf 'MemTotal:       31457280 kB\nMemAvailable:   41457280 kB\n' > "$TMP/meminfo-bigavail"
printf 'MemTotal:       31457280 kB\nMemAvailable:   -1000 kB\n' > "$TMP/meminfo-negavail"
printf 'MemTotal:       -31457280 kB\nMemAvailable:   1000 kB\n' > "$TMP/meminfo-negtotal"
fallback_case "MemAvailable > MemTotal" "meminfo_inconsistent" CFGMS_TEST_MEMINFO="$TMP/meminfo-bigavail"
fallback_case "negative MemAvailable" "meminfo_inconsistent" CFGMS_TEST_MEMINFO="$TMP/meminfo-negavail"
SKIP_SLOTS=1 fallback_case "negative MemTotal" "meminfo_inconsistent" CFGMS_TEST_MEMINFO="$TMP/meminfo-negtotal"
j="$(cap_json CFGMS_AGENT_MEM_MODE=reserve CFGMS_TEST_MEMINFO="$TMP/meminfo-bigavail")"
check "M11 reserve mode: live use not counted, noted" \
  "$(field "$j" memory.live_used_mb memory.notes per_slot.mem)" "(None, ['meminfo_inconsistent: live use not counted'], 1)"
check_contains "M11: an unreadable value prints as unreadable, not None" "$(field "$j" memory_detail)" "live_used=unreadable "

# --- M12: fractional seconds of a start time count. ---
FRAC="$(python3 -c 'import sys,datetime; print(datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + ".500000000Z")' $((NOW - 600)))"
containers "running|$FRAC"
check "M12: started 599.5 s ago (fraction .5) is still warming" "$(field "$(cap_json)" memory.warming)" "1"
containers "running|$(python3 -c 'import sys,datetime; print(datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S") + ".5 +0000 UTC")' $((NOW - 600)))"
check "M12 podman format: started 599.5 s ago is still warming" "$(field "$(cap_json)" memory.warming)" "1"

# --- M13: without CFGMS_TEST_SEAMS=1 the seams are ignored. ---
REAL_NOW="$(date +%s)"
containers "running|$(iso $((REAL_NOW - 60)))"
printf 'MemTotal:       2048 kB\nMemAvailable:   1024 kB\n' > "$TMP/meminfo-tiny"
SEAMED=(CFGMS_TEST_NOW=$((REAL_NOW + 315360000)) CFGMS_TEST_MEMINFO="$TMP/meminfo-tiny" CFGMS_TEST_CAPACITY_RUNNING=6)
j="$(cap_json "${SEAMED[@]}")"
check "M13 with the flag: the seams are used" "$(field "$j" memory.total_mb memory.warming running)" "(2, 0, 6)"
j="$(cap_json CFGMS_TEST_SEAMS= "${SEAMED[@]}")"
check "M13 without the flag: the real meminfo, clock and running count are used" \
  "$(field "$j" running memory.warming_containers),$(( $(field "$j" memory.total_mb) > 2 ))" "(1, 1),1"

# --- M14: the default ceiling keeps MemAvailable above 25% of MemTotal (Issue #149).
# 30 GiB host: budget 0.75 x 30720 = 23040 MB.
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD"
j="$(cap_json CFGMS_AGENT_MEM_CEIL= CFGMS_AGENT_MEM_BURST_MB= CFGMS_AGENT_MEM_WARMUP_SECONDS=)"
check "M14 defaults: budget 23040 MB, 10240 used, 13 slots of 1024 MB" \
  "$(field "$j" memory.budget_mb memory.used_mb per_slot.mem)" "(23040, 10240, 13)"
printf 'MemTotal:       31457280 kB\nMemAvailable:    7340032 kB\n' > "$TMP/meminfo-under25"
rc=0; out="$(env "${NEUTRAL[@]}" CFGMS_AGENT_MEM_CEIL= CFGMS_AGENT_MEM_BURST_MB= CFGMS_TEST_MEMINFO="$TMP/meminfo-under25" bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "M14 MemAvailable 7 GiB of 30 (under 25%): held on memory" "$out" "CAPACITY_FULL:mem:slots=0"
check "M14 under 25%: exit 1" "$rc" "1"

echo ""
if [[ "$fail" -eq 0 ]]; then printf 'capacity_memory.test.sh: PASS (%d checks)\n' "$ran"; exit 0
else printf 'capacity_memory.test.sh: FAIL (%d/%d failed)\n' "$fail" "$ran"; exit 1; fi
