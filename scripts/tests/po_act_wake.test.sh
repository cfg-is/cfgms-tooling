#!/usr/bin/env bash
# Tests for po-act.sh wake <RUN_ID> --slice <N> --note-file <PATH>
# (fsm/wake.py; cfgms-tooling #170): every refusal prints one
# FSM_WAKE_REFUSED:<RUN_ID>:<reason> line, exits 3 and writes no request file;
# a valid call prints FSM_WAKE_QUEUED:<RUN_ID>:<N> and writes one.
#
# Hermetic: the run dirs are made here under a temp CFGMS_FSM_RUNS_DIR (a
# "live" run: its lock is held by a small holder process and its heartbeat is
# fresh); leases go to mock-pipeline-helper.sh. HOME is a temp dir.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
# po-act.sh must not run the real `sg tss` from a suite (po_act_tss_reexec.test.sh)
export CFGMS_NO_TSS_REEXEC=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PO_ACT="${SCRIPT_DIR}/../po-act.sh"
MOCK_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh"

fail=0; ran=0
check() {  # check <desc> <actual> <expected>
  ran=$((ran + 1))
  if [[ "$2" == "$3" ]]; then printf '  ok    %s\n' "$1"
  else printf '  FAIL  %s\n        want: %q\n        got:  %q\n' "$1" "$3" "$2"; fail=$((fail + 1)); fi
}

echo ""
echo "po_act_wake.test.sh"

TMP="$(mktemp -d)"
HOLDER_PIDS=()
cleanup() {
  local p
  for p in "${HOLDER_PIDS[@]}"; do kill "$p" 2>/dev/null || true; done
  rm -rf "$TMP"
}
trap cleanup EXIT

export HOME="$TMP/home"
mkdir -p "$HOME" "$TMP/cfgms" "$TMP/cache" "$TMP/runs" "$TMP/memory/areas/shared/epics/900"
export CFGMS_TEST_REPO_ROOT="$TMP/cfgms"
export PO_CACHE_DIR="$TMP/cache"
export CLAUDE_CODE_SESSION_ID="po-act-wake-test"
export CFGMS_FSM_RUNS_DIR="$TMP/runs"
export CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER"
export CFGMS_HOST_ID="mock-host"
MEM="$TMP/memory"
NOTE="$MEM/areas/shared/epics/900/orc-ci-100-abc1234.md"
printf '# CI log of slice 1\n\nTestHello failed.\n' > "$NOTE"
HELD_HERE="HELD:epic-900:mock-host:exp=9999999999:expired=false"
export MOCK_LEASE_STATUS="$HELD_HERE"

# make_run <run_id> <mode> <live|crashed> [lease_key]
make_run() {
  local d="$TMP/runs/$1"
  mkdir -p "$d/context" "$d/out" "$d/logs"
  python3 - "$d/run.json" "$2" "$MEM" "${4-epic-900}" <<'PY'
import json, sys
json.dump({"mode": sys.argv[2], "key": "epic-900", "epic": 900, "memory_dir": sys.argv[3],
           "lease_key": sys.argv[4]}, open(sys.argv[1], "w"))
PY
  : > "$d/state.jsonl"
  date +%s > "$d/heartbeat"
  if [[ "$3" == live ]]; then
    python3 - "$d/lock" "$d/holder.ready" <<'PY' &
import fcntl, sys, time
f = open(sys.argv[1], "w")
fcntl.flock(f, fcntl.LOCK_EX)
open(sys.argv[2], "w").close()
time.sleep(300)
PY
    HOLDER_PIDS+=("$!")
    for _ in $(seq 1 100); do [[ -e "$d/holder.ready" ]] && break; sleep 0.1; done
  else
    touch -d '1 hour ago' "$d/run.json" "$d/state.jsonl" "$d/heartbeat"
  fi
}

# requests <run_id>: the request files of the run (no temp files)
requests() {
  local d="$TMP/runs/$1/wake-requests"
  [[ -d "$d" ]] || { echo 0; return; }
  find "$d" -maxdepth 1 -type f ! -name '.*' | wc -l | tr -d ' '
}

out="" rc=0
wake() {  # wake <args...>: sets $out and $rc
  rc=0
  out="$(bash "$PO_ACT" wake "$@" 2>&1)" || rc=$?
}

# refused <desc> <run_id> <reason> <args...>
refused() {
  local desc="$1" run="$2" reason="$3"
  shift 3
  wake "$@"
  check "$desc: the refusal line" "$out" "FSM_WAKE_REFUSED:${run}:${reason}"
  check "$desc: exits 3" "$rc" "3"
  if [[ -d "$TMP/runs/$run" ]]; then
    check "$desc: no request file" "$(requests "$run")" "0"
  fi
}

make_run epic-900-live epic live
make_run epic-900-crashed epic crashed
make_run story-42-live issue live
make_run epic-900-nolease epic live ""

printf '\n== refusals ==\n'
refused "invalid_run_id" "bad_id" invalid_run_id 'bad/id' --slice 1 --note-file "$NOTE"
refused "unknown_run" "epic-900-none" unknown_run epic-900-none --slice 1 --note-file "$NOTE"
refused "not_epic" "story-42-live" not_epic story-42-live --slice 1 --note-file "$NOTE"
refused "not_live" "epic-900-crashed" "not_live:crashed" epic-900-crashed --slice 1 --note-file "$NOTE"
MOCK_LEASE_STATUS="HELD:epic-900:other-host:exp=9999999999:expired=false" \
  refused "lease_not_held (another host)" "epic-900-live" lease_not_held epic-900-live --slice 1 --note-file "$NOTE"
MOCK_LEASE_STATUS="FREE:epic-900" \
  refused "lease_not_held (free)" "epic-900-live" lease_not_held epic-900-live --slice 1 --note-file "$NOTE"
refused "lease_not_held (no lease key)" "epic-900-nolease" lease_not_held epic-900-nolease --slice 1 --note-file "$NOTE"
for bad in 0 -1 x 1.5; do
  refused "invalid_slice ($bad)" "epic-900-live" invalid_slice epic-900-live --slice "$bad" --note-file "$NOTE"
done
printf 'x\n' > "$TMP/outside.md"
refused "note_not_in_memory (outside)" "epic-900-live" note_not_in_memory epic-900-live --slice 1 --note-file "$TMP/outside.md"
ln -s "$NOTE" "$MEM/areas/shared/link.md"
refused "note_not_in_memory (a symlink)" "epic-900-live" note_not_in_memory epic-900-live --slice 1 --note-file "$MEM/areas/shared/link.md"
ln -s "$MEM/areas/shared/epics" "$MEM/areas/dirlink"
refused "note_not_in_memory (a symlinked folder)" "epic-900-live" note_not_in_memory epic-900-live --slice 1 \
  --note-file "$MEM/areas/dirlink/900/orc-ci-100-abc1234.md"
refused "note_path_invalid (..)" "epic-900-live" note_path_invalid epic-900-live --slice 1 \
  --note-file "$MEM/areas/shared/../shared/epics/900/orc-ci-100-abc1234.md"
printf 'x\n' > "$MEM/areas/shared/a b.md"
refused "note_path_invalid (a space)" "epic-900-live" note_path_invalid epic-900-live --slice 1 --note-file "$MEM/areas/shared/a b.md"
head -c 16385 /dev/zero | tr '\0' 'x' > "$MEM/areas/shared/big.md"
refused "note_too_large" "epic-900-live" note_too_large epic-900-live --slice 1 --note-file "$MEM/areas/shared/big.md"

printf '\n== a valid call ==\n'
wake epic-900-live --slice 1 --note-file "$NOTE"
check "queued line" "$out" "FSM_WAKE_QUEUED:epic-900-live:1"
check "exits 0" "$rc" "0"
check "one request file" "$(requests epic-900-live)" "1"
req="$(find "$TMP/runs/epic-900-live/wake-requests" -maxdepth 1 -type f ! -name '.*' | head -1)"
check "the request: slice, path, sha256" \
  "$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["slice"], d["path"], d["sha256"])' "$req")" \
  "1 areas/shared/epics/900/orc-ci-100-abc1234.md $(sha256sum "$NOTE" | cut -d' ' -f1)"
check "the request is outside context/ and out/" "${req#"$TMP/runs/epic-900-live/"}" "wake-requests/${req##*/}"
# a relative path is taken from the current folder
rc=0
out="$(cd "$MEM/areas/shared" && bash "$PO_ACT" wake epic-900-live --slice 2 --note-file epics/900/orc-ci-100-abc1234.md 2>&1)" || rc=$?
check "a relative path: queued" "${rc}:${out}" "0:FSM_WAKE_QUEUED:epic-900-live:2"
check "two request files" "$(requests epic-900-live)" "2"

printf '\n== usage ==\n'
wake epic-900-live --slice 1
check "no --note-file: exits 2" "$rc" "2"
wake epic-900-live --slice 1 --note-file "$NOTE" --extra
check "an unknown argument: exits 2" "$rc" "2"
check "usage errors write no request" "$(requests epic-900-live)" "2"
check "help lists wake" "$(bash "$PO_ACT" help 2>&1 | grep -c '^  wake <RUN_ID> --slice <N> --note-file <PATH>' || true)" "1"

echo ""
printf 'PASS: %d checks\n' "$((ran - fail))"
if [[ $fail -gt 0 ]]; then
  printf '%d FAILED\n' "$fail"
  exit 1
fi
