#!/usr/bin/env bash
# Tests for po-act.sh stop-run <RUN_ID> (--reason TEXT | --reason-file PATH)
# (fsm/stop_request.py): every refusal prints one
# FSM_STOP_REFUSED:<RUN_ID>:<reason> line, exits 3 and writes no request file;
# a valid call prints FSM_STOP_QUEUED:<RUN_ID>, writes the request, and then
# FSM_STOPPED:<RUN_ID>:<status> once the run is no longer live, or
# FSM_STOP_PENDING:<RUN_ID> after CFGMS_STOP_WAIT_SECS.
#
# Hermetic: the run dirs are made here under a temp CFGMS_FSM_RUNS_DIR (a
# "live" run: its lock is held by a small holder process and its heartbeat is
# fresh); leases go to mock-pipeline-helper.sh. HOME is a temp dir. The
# supervisor's side (the run ends FAILED(stopped_by_orc)) is tested in
# test-fsm-stop-request.py.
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
echo "po_act_stop_run.test.sh"

TMP="$(mktemp -d)"
HOLDER_PIDS=()
cleanup() {
  local p
  for p in "${HOLDER_PIDS[@]}"; do kill "$p" 2>/dev/null || true; done
  rm -rf "$TMP"
}
trap cleanup EXIT

export HOME="$TMP/home"
mkdir -p "$HOME" "$TMP/cfgms" "$TMP/cache" "$TMP/runs"
export CFGMS_TEST_REPO_ROOT="$TMP/cfgms"
export PO_CACHE_DIR="$TMP/cache"
export CLAUDE_CODE_SESSION_ID="po-act-stop-run-test"
export CFGMS_FSM_RUNS_DIR="$TMP/runs"
export CFGMS_TEST_PIPELINE_HELPER="$MOCK_PIPELINE_HELPER"
export CFGMS_HOST_ID="mock-host"
export CFGMS_STOP_WAIT_SECS=0
export MOCK_LEASE_STATUS="HELD:epic-900:mock-host:exp=9999999999:expired=false"
REASON="Slice PR 6883 conflicts with develop and the founder holds it, so the run cannot move."

# make_run <run_id> <mode> <live|crashed|done> [lease_key]
# A live run's lock holder writes its pid into <dir>/holder.pid.
make_run() {
  local d="$TMP/runs/$1"
  mkdir -p "$d/context" "$d/out" "$d/logs"
  python3 - "$d/run.json" "$2" "${4-epic-900}" <<'PY'
import json, sys
json.dump({"mode": sys.argv[2], "key": "epic-900", "epic": 900, "lease_key": sys.argv[3]},
          open(sys.argv[1], "w"))
PY
  : > "$d/state.jsonl"
  date +%s > "$d/heartbeat"
  case "$3" in
    live)
      python3 - "$d/lock" "$d/holder.ready" <<'PY' &
import fcntl, sys, time
f = open(sys.argv[1], "w")
fcntl.flock(f, fcntl.LOCK_EX)
open(sys.argv[2], "w").close()
time.sleep(300)
PY
      HOLDER_PIDS+=("$!")
      echo "$!" > "$d/holder.pid"
      for _ in $(seq 1 100); do [[ -e "$d/holder.ready" ]] && break; sleep 0.1; done
      ;;
    done)
      printf '{"type": "terminal_done", "state": "FAILED"}\n' > "$d/state.jsonl"
      ;;
    *)
      touch -d '1 hour ago' "$d/run.json" "$d/state.jsonl" "$d/heartbeat"
      ;;
  esac
}

has_request() { [[ -e "$TMP/runs/$1/stop-request.json" ]] && echo yes || echo no; }

out="" rc=0
stop() {  # stop <args...>: sets $out and $rc
  rc=0
  out="$(bash "$PO_ACT" stop-run "$@" 2>&1)" || rc=$?
}

# refused <desc> <run_id> <reason> <args...>
refused() {
  local desc="$1" run="$2" reason="$3"
  shift 3
  stop "$@"
  check "$desc: the refusal line" "$out" "FSM_STOP_REFUSED:${run}:${reason}"
  check "$desc: exits 3" "$rc" "3"
  if [[ -d "$TMP/runs/$run" ]]; then
    check "$desc: no request file" "$(has_request "$run")" "no"
  fi
}

make_run epic-900-live epic live
make_run epic-900-crashed epic crashed
make_run epic-900-ended epic done
make_run story-42-live issue live
make_run epic-900-nolease epic live ""

printf '\n== refusals ==\n'
refused "invalid_run_id" "bad_id" invalid_run_id 'bad/id' --reason "$REASON"
refused "unknown_run" "epic-900-none" unknown_run epic-900-none --reason "$REASON"
refused "not_epic" "story-42-live" not_epic story-42-live --reason "$REASON"
refused "not_live (crashed)" "epic-900-crashed" "not_live:crashed" epic-900-crashed --reason "$REASON"
refused "not_live (ended)" "epic-900-ended" "not_live:done" epic-900-ended --reason "$REASON"
MOCK_LEASE_STATUS="HELD:epic-900:other-host:exp=9999999999:expired=false" \
  refused "lease_not_held (another host)" "epic-900-live" lease_not_held epic-900-live --reason "$REASON"
MOCK_LEASE_STATUS="FREE:epic-900" \
  refused "lease_not_held (free)" "epic-900-live" lease_not_held epic-900-live --reason "$REASON"
refused "lease_not_held (no lease key)" "epic-900-nolease" lease_not_held epic-900-nolease --reason "$REASON"
refused "reason_missing" "epic-900-live" reason_needs_one_of_reason_or_reason_file epic-900-live
refused "reason_too_short" "epic-900-live" reason_too_short epic-900-live --reason "too short"
refused "reason_too_few_words" "epic-900-live" reason_too_few_words epic-900-live --reason "aaaaaaaaaaaaaaaaaaaaaaaaa"
refused "reason_too_long" "epic-900-live" reason_too_long epic-900-live --reason "$(printf 'word %.0s' $(seq 1 500))"
printf '%s\n' "$REASON" > "$TMP/reason.md"
refused "both reason forms" "epic-900-live" reason_needs_one_of_reason_or_reason_file epic-900-live \
  --reason "$REASON" --reason-file "$TMP/reason.md"
ln -s "$TMP/reason.md" "$TMP/reason-link.md"
refused "reason_file a link" "epic-900-live" reason_file_unreadable epic-900-live --reason-file "$TMP/reason-link.md"

printf '\n== a valid call, the run still live ==\n'
stop epic-900-live --reason "$REASON"
check "queued, then pending" "$out" "$(printf 'FSM_STOP_QUEUED:epic-900-live\nFSM_STOP_PENDING:epic-900-live')"
check "exits 0" "$rc" "0"
check "the request file" "$(has_request epic-900-live)" "yes"
check "the request holds the reason" \
  "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["reason"])' "$TMP/runs/epic-900-live/stop-request.json")" \
  "$REASON"
check "the request is outside context/ and out/" \
  "$(find "$TMP/runs/epic-900-live" -name stop-request.json | sed "s|$TMP/runs/epic-900-live/||")" "stop-request.json"

# ends_while_waiting <run_id> <to> <reason>: a stand-in supervisor that, once
# the request is there, ends the run (a transition and a terminal record) and
# gives up the run lock. Sets $out and $rc of the stop-run call.
ends_while_waiting() {
  make_run "$1" epic live
  local d="$TMP/runs/$1" ender
  python3 - "$d" "$(cat "$d/holder.pid")" "$2" "$3" <<'EOF' &
import json, os, signal, sys, time
d, pid, to, why = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
for _ in range(300):
    if os.path.exists(os.path.join(d, "stop-request.json")):
        with open(os.path.join(d, "state.jsonl"), "a") as f:
            f.write(json.dumps({"type": "transition", "to": to, "reason": why}) + "\n")
            f.write(json.dumps({"type": "terminal_done", "state": to}) + "\n")
        os.kill(pid, signal.SIGTERM)
        break
    time.sleep(0.1)
EOF
  ender=$!
  rc=0
  out="$(CFGMS_STOP_WAIT_SECS=30 bash "$PO_ACT" stop-run "$1" --reason-file "$TMP/reason.md" 2>&1)" || rc=$?
  wait "$ender" || true
}

printf '\n== a valid call, the run ends while po-act waits ==\n'
ends_while_waiting epic-901-live FAILED stopped_by_orc
check "queued, then stopped" "$out" "$(printf 'FSM_STOP_QUEUED:epic-901-live\nFSM_STOPPED:epic-901-live')"
check "exits 0" "$rc" "0"
ends_while_waiting epic-902-live REPORT ""
check "a run that was ending anyway is not reported as stopped" "$out" \
  "$(printf 'FSM_STOP_QUEUED:epic-902-live\nFSM_STOP_ENDED_OTHERWISE:epic-902-live:REPORT:-')"
ends_while_waiting epic-903-live FAILED owner_idle
check "a run that failed for another reason is not reported as stopped" "$out" \
  "$(printf 'FSM_STOP_QUEUED:epic-903-live\nFSM_STOP_ENDED_OTHERWISE:epic-903-live:FAILED:owner_idle')"

printf '\n== usage ==\n'
stop epic-900-live --reason "$REASON" --extra
check "an unknown argument: exits 2" "$rc" "2"
stop epic-900-live --reason
check "--reason with no value: exits 2" "$rc" "2"
check "help lists stop-run" \
  "$(bash "$PO_ACT" help 2>&1 | grep -c '^  stop-run <RUN_ID> (--reason TEXT | --reason-file PATH)' || true)" "1"

echo ""
printf 'PASS: %d checks\n' "$((ran - fail))"
if [[ $fail -gt 0 ]]; then
  printf '%d FAILED\n' "$fail"
  exit 1
fi
