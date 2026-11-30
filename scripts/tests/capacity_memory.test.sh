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
# the clock by CFGMS_TEST_NOW; the FSM run index reads an empty temp dir.
#
# Run: bash scripts/tests/capacity_memory.test.sh
set -euo pipefail
export CFGMS_NO_TSS_REEXEC=1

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
# $FAKE_STATE/inspect: the rows `inspect` prints. FAKE_INSPECT_RC / _SLEEP
# change its exit code / make it slow. Every call is logged with its name.
cat > "$FAKEBIN/fake-runtime" <<'EOF'
#!/usr/bin/env bash
prog="$(basename "$0")"
echo "$prog $*" >> "$FAKE_STATE/calls"
case "${1:-}" in
  ps)
    case "$*" in
      *" -q"*|*"-q "*|*" -q") cat "$FAKE_STATE/ids" 2>/dev/null ;;
      *) : ;;            # the run_id label listing: no FSM containers
    esac ;;
  info) echo "$FAKE_STATE/root" ;;
  inspect)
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

iso() { python3 -c 'import sys,datetime; print(datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z"))' "$1"; }
OLD="$(iso $((NOW - 7200)))"         # 2 h ago: past the warm-up window
NEW="$(iso $((NOW - 60)))"           # 1 min ago: warming
FUTURE="$(iso $((NOW + 300)))"       # clock skew

# containers <row>...: each row is "status|startedAt"; ids c1..cN
containers() {
  : > "$FAKE_STATE/ids"; : > "$FAKE_STATE/inspect"; : > "$FAKE_STATE/calls"
  local i=0 row
  for row in "$@"; do
    i=$((i + 1)); echo "c$i" >> "$FAKE_STATE/ids"; echo "$row" >> "$FAKE_STATE/inspect"
  done
}
# Only memory is measured here: disk and CPU cannot bind.
NEUTRAL=(CFGMS_AGENT_DISK_GB=0 CFGMS_AGENT_CPU_LOAD=0 CFGMS_AGENT_DISK_CEIL=1.0 CFGMS_AGENT_CPU_CEIL=1.0)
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
check "M1 live: 4 memory slots ((27648-10240)//4096)" "$(field "$j" per_slot.mem)" "4"
check "M1 live: an owner start fits (mem slots >= 2 + review reserve)" \
  "$(( $(field "$j" per_slot.mem) >= 2 + $(field "$j" review_reserve) ))" "1"
j="$(cap_json CFGMS_AGENT_MEM_MODE=reserve)"
check "M1 reserve: mode reserve, no fallback" "$(field "$j" memory.mode memory.fallback)" "('reserve', False)"
check "M1 reserve: 5 x 4096 counted (used 20480 MB)" "$(field "$j" memory.used_mb)" "20480"
check "M1 reserve: 1 memory slot" "$(field "$j" per_slot.mem)" "1"
check "M1 reserve: an owner start is held (mem slots < 2 + review reserve)" \
  "$(( $(field "$j" per_slot.mem) >= 2 + $(field "$j" review_reserve) ))" "0"

# --- M2: 6 agents: reserve binds on memory, live does not. The FULL line says why.
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD" "running|$OLD"
rc=0; out="$(env "${NEUTRAL[@]}" CFGMS_AGENT_MEM_MODE=reserve bash "$DISPATCH" capacity 2>/dev/null)" || rc=$?
check_contains "M2 reserve: CAPACITY_FULL:mem" "$out" "CAPACITY_FULL:mem:slots=0"
check_contains "M2 reserve: the line shows mode and reservation" "$out" "mode=reserve live_used=10240MB running=6 per_agent=4096MB reserved=24576MB"
check "M2 reserve: exit 1" "$rc" "1"
j="$(cap_json)"
check "M2 live: 4 memory slots" "$(field "$j" per_slot.mem)" "4"

# --- M3: recent agents reserve a burst. ---
containers "running|$OLD" "running|$OLD" "running|$OLD" "running|$NEW" "running|$NEW"
j="$(cap_json)"
check "M3: 2 warming containers" "$(field "$j" memory.warming_containers)" "2"
check "M3: burst reserved 2 x 4096" "$(field "$j" memory.reserved_mb)" "8192"
check "M3: used = live + burst" "$(field "$j" memory.used_mb)" "18432"
check "M3: 2 memory slots" "$(field "$j" per_slot.mem)" "2"
j="$(cap_json CFGMS_AGENT_MEM_BURST_MB=1024)"
check "M3 burst=1024: reserved 2048, slot 1024" "$(field "$j" memory.reserved_mb memory.slot_mb)" "(2048, 1024)"
check "M3 burst=1024: 15 slots ((27648-12288)//1024)" "$(field "$j" per_slot.mem)" "15"
j="$(cap_json CFGMS_AGENT_MEM_WARMUP_SECONDS=30)"
check "M3 warm-up 30 s: a 60 s old agent is not warming" "$(field "$j" memory.warming)" "0"
j="$(cap_json CFGMS_AGENT_MEM_MB=2048)"
check "M3: burst defaults to CFGMS_AGENT_MEM_MB" "$(field "$j" memory.burst_mb)" "2048"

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
check "M6 seam: live mode, running pinned, memory from live use" "$(field "$j" running per_slot.mem)" "(6, 4)"

# --- M7: two starts decided in one cycle cannot over-commit. ---
# Host with 10 GiB used and no agents: 4 memory slots. Each granted start is
# an agent that the next decision counts as warming (its container, or its
# FSM run before the container), so the slots go down by one each time.
containers
j="$(cap_json)"
check "M7: idle host, 4 memory slots" "$(field "$j" per_slot.mem)" "4"
mkdir -p "$CFGMS_FSM_RUNS_DIR/story-1-a"; echo '{"mode": "issue", "target": "1"}' > "$CFGMS_FSM_RUNS_DIR/story-1-a/run.json"
j="$(cap_json)"
check "M7: grant 1 as an FSM run with no container yet is warming" \
  "$(field "$j" memory.warming_runs per_slot.mem)" "(1, 3)"
containers "running|$(iso "$NOW")"
j="$(cap_json)"
check "M7: grant 2's new container is warming too" \
  "$(field "$j" memory.warming per_slot.mem)" "(2, 2)"
rm -rf "$CFGMS_FSM_RUNS_DIR/story-1-a"
# The preflight plans with the same slots: 4 raw, reserve 1 -> one owner (2 slots).
containers
j="$(cap_json)"
starts="$(printf '%s' "$j" | python3 -c '
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("pf", sys.argv[1]); pf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pf)
cap = json.load(sys.stdin)
cap["raw_free_slots"] = cap["per_slot"]["mem"]          # memory only: the host CPU count does not matter here
cap["binding"] = "mem"
epics = [{"number": n, "title": "e", "kind": "epic"} for n in (1, 2, 3)]
board = {"ready": [{"number": n, "item_id": "I%d" % n} for n in (1, 2, 3)]}
recs = pf.compute_owner_start_recommendations(epics, board, [], [], free_slots=pf.capacity_free_slots(cap),
                                              capacity_detail=pf.capacity_hold_detail(cap))
print([r["action"] for r in recs], recs[-1].get("resources_detail", "")[:60])' "$PREFLIGHT")"
check "M7: preflight gives one start of three from 4 slots, holds show the numbers" "$starts" \
  "['start', 'hold', 'hold'] binding=mem (mem mode=live live_used=10240MB warming=0 burst"

# --- M8: podman goes through the runtime abstraction and its time format. ---
containers "running|$(python3 -c 'import sys,datetime; t=datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone(datetime.timedelta(hours=-5))); print(t.strftime("%Y-%m-%d %H:%M:%S.675678923 -0500 EST"))' $((NOW - 60)))" \
           "running|$(python3 -c 'import sys,datetime; t=datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone.utc); print(t.strftime("%Y-%m-%d %H:%M:%S.1 +0000 UTC"))' $((NOW - 7200)))"
j="$(cap_json CFGMS_CONTAINER_RUNTIME=podman)"
check "M8 podman: one warming of two, no fallback" \
  "$(field "$j" memory.warming memory.fallback)" "(1, False)"
calls="$(cat "$FAKE_STATE/calls")"
check_contains "M8 podman: podman inspect was called" "$calls" "podman inspect --format {{.State.Status}}|{{.State.StartedAt}} c1 c2"
check "M8 podman: docker was not called" "$(grep -c '^docker ' "$FAKE_STATE/calls" || true)" "0"

echo ""
if [[ "$fail" -eq 0 ]]; then printf 'capacity_memory.test.sh: PASS (%d checks)\n' "$ran"; exit 0
else printf 'capacity_memory.test.sh: FAIL (%d/%d failed)\n' "$fail" "$ran"; exit 1; fi
