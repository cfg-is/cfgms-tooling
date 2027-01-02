#!/usr/bin/env bash
# Tests for po-act.sh stop-run <RUN_ID> (--reason TEXT | --reason-file PATH)
# (fsm/stop_request.py): every refusal prints one
# FSM_STOP_REFUSED:<RUN_ID>:<reason> line, exits 3 and writes no request file;
# a valid call prints FSM_STOP_QUEUED:<RUN_ID>, writes the request, and then
# FSM_STOPPED:<RUN_ID>:<status> once the run is no longer live, or
# FSM_STOP_PENDING:<RUN_ID> after CFGMS_STOP_WAIT_SECS.
#
# Hermetic: the run dirs are made here under a temp CFGMS_FSM_RUNS_DIR (a
# "live" run: its lock is held by a stand-in supervisor process,
# <dir>/scripts/fsm/supervisor.py, that writes its pid into the lock, and its
# heartbeat is fresh); leases go to mock-pipeline-helper.sh. HOME is a temp
# dir. The supervisor's side (the run ends FAILED(stopped_by_orc)) is tested
# in test-fsm-stop-request.py. A stand-in with no stop_request.py next to it
# is a supervisor too old to read the request: it is sent SIGTERM, then the
# run is abandoned (a stand-in `supervisor.py abandon`) and its item set
# Blocked (a stand-in project-queue.sh).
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

# The stand-in supervisor: it holds the run lock and writes its pid into it.
# CFGMS_TEST_DEAF=1: it ignores SIGTERM (a signal lost in the old loop) and
# exits by itself after 10 s, so it does not outlive the suite.
mkdir -p "$TMP/tool/scripts/fsm"
cat > "$TMP/tool/scripts/fsm/supervisor.py" <<'PY'
import fcntl, os, signal, sys, time
# supervisor.py resume <run_id> <lock> <ready>
deaf = bool(os.environ.get("CFGMS_TEST_DEAF"))
if deaf:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
fd = os.open(sys.argv[3], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
os.ftruncate(fd, 0)
os.write(fd, f"{os.getpid()}\n".encode())
open(sys.argv[4], "w").close()
time.sleep(10 if deaf else 300)
PY

# A stand-in `supervisor.py abandon <run> --reason R`: records its argv and
# ends the run ABANDONED, as the real one does. With a file
# <runs>/abandon-fails it fails once (the file is removed), as the real one
# does when a live supervisor still holds the run.
cat > "$TMP/abandon.py" <<'PY'
import json, os, sys
runs = os.environ["CFGMS_FSM_RUNS_DIR"]
with open(os.path.join(runs, "abandon-calls"), "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
if os.path.exists(os.path.join(runs, "abandon-fails")):
    os.remove(os.path.join(runs, "abandon-fails"))
    print(f"FSM_ABANDON_SKIPPED:{sys.argv[2]}:locked")
    sys.exit(4)
d = os.path.join(runs, sys.argv[2])
with open(os.path.join(d, "state.jsonl"), "a") as f:
    f.write(json.dumps({"type": "abandoned", "reason": sys.argv[4]}) + "\n")
    f.write(json.dumps({"type": "terminal_done", "state": "ABANDONED"}) + "\n")
print(f"FSM_ABANDONED:{sys.argv[2]}:{sys.argv[4]}:lease=released")
PY
export CFGMS_TEST_FSM_SUPERVISOR="$TMP/abandon.py"
# A stand-in project-queue.sh: records its argv.
cat > "$TMP/project-queue.sh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$CFGMS_FSM_RUNS_DIR/project-queue-calls"
SH
chmod +x "$TMP/project-queue.sh"
export CFGMS_TEST_PROJECT_QUEUE="$TMP/project-queue.sh"

# make_run <run_id> <mode> <live|crashed|done> [lease_key] [new|old]
# A live run's lock holder writes its pid into <dir>/holder.pid. "old": the
# run has a tooling snapshot with no stop_request.py, and its supervisor runs
# from that snapshot; "new" (the default): no snapshot.
make_run() {
  local d="$TMP/runs/$1"
  mkdir -p "$d/context" "$d/out" "$d/logs"
  python3 - "$d/run.json" "$2" "${4-epic-900}" <<'PY'
import json, sys
json.dump({"mode": sys.argv[2], "key": "epic-900", "epic": 900, "lease_key": sys.argv[3],
           "item_id": "PVTI_900"},
          open(sys.argv[1], "w"))
PY
  : > "$d/state.jsonl"
  date +%s > "$d/heartbeat"
  case "$3" in
    live)
      local sup="$TMP/tool/scripts/fsm/supervisor.py"
      if [[ "${5:-new}" == old ]]; then
        mkdir -p "$d/tooling/.claude/tooling/scripts/fsm"
        cp "$sup" "$d/tooling/.claude/tooling/scripts/fsm/supervisor.py"
        sup="$d/tooling/.claude/tooling/scripts/fsm/supervisor.py"
      fi
      python3 "$sup" resume "$1" "$d/lock" "$d/holder.ready" >/dev/null 2>&1 &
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

printf '\n== an old run: its supervisor cannot read the request ==\n'
make_run epic-904-live epic live epic-900 old
old_pid=$(cat "$TMP/runs/epic-904-live/holder.pid")
rc=0
out="$(CFGMS_STOP_WAIT_SECS=30 bash "$PO_ACT" stop-run epic-904-live --reason "$REASON" 2>&1)" || rc=$?
check "signalled, abandoned, stopped" "$out" "$(printf 'FSM_STOP_SIGNALLED:epic-904-live:%s\nFSM_ABANDONED:epic-904-live:stopped_by_orc:lease=released\nFSM_STOPPED:epic-904-live:abandoned' "$old_pid")"
check "exits 0" "$rc" "0"
check "the old supervisor is gone" "$(kill -0 "$old_pid" 2>/dev/null && echo alive || echo gone)" "gone"
check "abandon was called with stopped_by_orc" "$(cat "$TMP/runs/abandon-calls")" "abandon epic-904-live --reason stopped_by_orc"
check "the item is set Blocked" "$(cat "$TMP/runs/project-queue-calls")" "update-field PVTI_900 status Blocked"
check "the request file records the reason" "$(has_request epic-904-live)" "yes"

printf '\n== a lock holder that is not a supervisor is never signalled ==\n'
make_run epic-905-live epic live epic-900 old
d905="$TMP/runs/epic-905-live"
kill "$(cat "$d905/holder.pid")"
wait "$(cat "$d905/holder.pid")" 2>/dev/null || true
python3 - "$d905/lock" "$d905/holder2.ready" <<'PY' >/dev/null 2>&1 &
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR)
fcntl.flock(fd, fcntl.LOCK_EX)
os.ftruncate(fd, 0)
os.write(fd, f"{os.getpid()}\n".encode())
open(sys.argv[2], "w").close()
time.sleep(300)
PY
other=$!
HOLDER_PIDS+=("$other")
for _ in $(seq 1 100); do [[ -e "$d905/holder2.ready" ]] && break; sleep 0.1; done
refused "not a supervisor" epic-905-live old_supervisor_not_found epic-905-live --reason "$REASON"
check "the holder still runs" "$(kill -0 "$other" 2>/dev/null && echo alive || echo gone)" "alive"

printf '\n== the pid in the lock is a supervisor of another run ==\n'
make_run epic-906-live epic live epic-900 old
d906="$TMP/runs/epic-906-live"
kill "$(cat "$d906/holder.pid")"
wait "$(cat "$d906/holder.pid")" 2>/dev/null || true
other_sup=$(cat "$TMP/runs/epic-900-live/holder.pid")
python3 - "$d906/lock" "$d906/holder2.ready" "$other_sup" <<'PY' >/dev/null 2>&1 &
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR)
fcntl.flock(fd, fcntl.LOCK_EX)
os.ftruncate(fd, 0)
os.write(fd, f"{sys.argv[3]}\n".encode())
open(sys.argv[2], "w").close()
time.sleep(300)
PY
HOLDER_PIDS+=("$!")
for _ in $(seq 1 100); do [[ -e "$d906/holder2.ready" ]] && break; sleep 0.1; done
refused "another run's supervisor" epic-906-live old_supervisor_not_found epic-906-live --reason "$REASON"
check "that supervisor still runs" "$(kill -0 "$other_sup" 2>/dev/null && echo alive || echo gone)" "alive"

printf '\n== an old supervisor that does not exit ==\n'
CFGMS_TEST_DEAF=1 make_run epic-907-live epic live epic-900 old
rc=0
out="$(CFGMS_STOP_WAIT_SECS=3 bash "$PO_ACT" stop-run epic-907-live --reason "$REASON" 2>&1)" || rc=$?
check "signalled, not ended" "$out" "$(printf 'FSM_STOP_SIGNALLED:epic-907-live:%s\nFSM_STOP_SIGNALLED_NOT_ENDED:epic-907-live:still_live' "$(cat "$TMP/runs/epic-907-live/holder.pid")")"
check "exits 0" "$rc" "0"

printf '\n== the abandon fails, then stop-run again ==\n'
make_run epic-908-live epic live epic-900 old
: > "$TMP/runs/abandon-fails"
: > "$TMP/runs/project-queue-calls"
rc=0
out="$(CFGMS_STOP_WAIT_SECS=30 bash "$PO_ACT" stop-run epic-908-live --reason "$REASON" 2>&1)" || rc=$?
check "signalled, abandon failed" "$(printf '%s' "$out" | sed -n '2,3p')" \
  "$(printf 'FSM_ABANDON_SKIPPED:epic-908-live:locked\nFSM_STOP_SIGNALLED_NOT_ENDED:epic-908-live:abandon_failed')"
check "the item is set Blocked anyway" "$(cat "$TMP/runs/project-queue-calls")" "update-field PVTI_900 status Blocked"
rc=0
out="$(bash "$PO_ACT" stop-run epic-908-live 2>&1)" || rc=$?
check "the crashed old run is abandoned again (no reason needed: the request has it)" "$out" \
  "$(printf 'FSM_ABANDONED:epic-908-live:stopped_by_orc:lease=released\nFSM_STOPPED:epic-908-live:abandoned')"
check "exits 0" "$rc" "0"
refused "a crashed run with no request" "epic-900-crashed" "not_live:crashed" epic-900-crashed --reason "$REASON"
make_run epic-909-live epic live epic-900 old
kill "$(cat "$TMP/runs/epic-909-live/holder.pid")"
wait "$(cat "$TMP/runs/epic-909-live/holder.pid")" 2>/dev/null || true
printf '{"reason": "x"}\n' > "$TMP/runs/epic-909-live/stop-request.json"
MOCK_LEASE_STATUS="garbage" stop epic-909-live
check "a retry with an unreadable lease is refused" "$out" "FSM_STOP_REFUSED:epic-909-live:lease_not_held"
check "a retry with an unreadable lease: exits 3" "$rc" "3"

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
