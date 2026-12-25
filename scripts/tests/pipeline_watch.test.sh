#!/usr/bin/env bash
# Hermetic tests for pipeline-watch.sh — the event watcher that replaces the
# a fixed loop cadence with edge-triggered wake-ups.
#
# Covers:
#  - first tick baselines silently (no spurious wake on arm)
#  - develop SHA move emits `merged`
#  - a vanished cfg-agent-* container emits `container_exited`
#  - a container past the stall threshold emits `container_stalled` ONCE
#  - FSM runs: `container_exited` once when a run reaches a terminal state (or
#    its run dir disappears), `container_stalled reason=heartbeat` once for a
#    hung or crashed run, nothing for a run first seen terminal; run-labelled
#    containers are left out of the per-container tracking; the real
#    runindex.py rows probe drives the same events from real run dirs
#  - a rising board count emits `board_up`; a falling one does not
#  - a PR settling green/red emits checks_green/checks_red, once per transition
#  - a still-pending PR emits nothing
#  - drained streak: only `full_cycle` increments, `work` resets, bundle is inert
#  - invalid record-cycle result exits 2
#  - held questions and Reeve hand-offs: `held_new` / `handoff_new` once per file
#    name, the open/settled rule, first run, restart, unreadable folders, and
#    sanitised names
#  - single-instance guard: two racing starts yield one watcher and one startup
#    cycle; a stale pid file is reclaimed; the EXIT trap removes only its own
#    pid file; a live-but-unsignalable pid counts as running
#
# All probes are stubbed via the *_CMD env overrides: no docker, no gh, no network.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WATCH="${SCRIPT_DIR}/../pipeline-watch.sh"

if [[ ! -f "${WATCH}" ]]; then
  printf 'FAIL: pipeline-watch.sh not found at %s\n' "${WATCH}" >&2
  exit 1
fi

TMP="$(mktemp -d)"; trap 'rm -rf "${TMP}"' EXIT
export PO_CACHE_DIR="${TMP}/cache"
# Every probe of the FSM run index reads this sandbox, never the host's runs.
export CFGMS_FSM_RUNS_DIR="${TMP}/fsm-runs"
# The validator and PR-head probes are stubbed too (empty unless a test sets them).
export PIPELINE_WATCH_VALIDATORS_CMD="${PIPELINE_WATCH_VALIDATORS_CMD:-printf ''}"
export PIPELINE_WATCH_HEADS_CMD="${PIPELINE_WATCH_HEADS_CMD:-printf ''}"
# The slow tier's gh-usage snapshot (#172) is a no-op unless a test runs it;
# the watcher's own gh usage log goes to the sandbox, as on a host.
export PIPELINE_WATCH_SNAPSHOT_CMD="${PIPELINE_WATCH_SNAPSHOT_CMD:-:}"
# The review-run collect of the fast tick touches no host record folder unless
# a test points it at a sandbox.
export PIPELINE_WATCH_COLLECT_CMD="${PIPELINE_WATCH_COLLECT_CMD:-:}"
export CFGMS_GH_USAGE_DIR="${TMP}/gh-usage"
export CFGMS_GH_USAGE_CONTAINER_FILES="${TMP}/no-such-container-marker"
# The held-question probe reads these sandbox folders, never the host clones.
export CFGMS_MEMORY_DIR="${TMP}/memory"
export CFGMS_CANON_DIR="${TMP}/canon"

ran=0; fail=0
check_contains() {
  local d="$1" hay="$2" needle="$3"; ran=$((ran + 1))
  if [[ "${hay}" == *"${needle}"* ]]; then printf '  ok    %s\n' "${d}"
  else printf '  FAIL  %s\n        want substr: %q\n        actual:      %q\n' "${d}" "${needle}" "${hay}"; fail=$((fail + 1)); fi
}
check_not_contains() {
  local d="$1" hay="$2" needle="$3"; ran=$((ran + 1))
  if [[ "${hay}" != *"${needle}"* ]]; then printf '  ok    %s\n' "${d}"
  else printf '  FAIL  %s — should NOT contain %q\n        actual: %q\n' "${d}" "${needle}" "${hay}"; fail=$((fail + 1)); fi
}
check_eq() {
  local d="$1" a="$2" e="$3"; ran=$((ran + 1))
  if [[ "${a}" == "${e}" ]]; then printf '  ok    %s\n' "${d}"
  else printf '  FAIL  %s want %q got %q\n' "${d}" "${e}" "${a}"; fail=$((fail + 1)); fi
}

fast() { PIPELINE_WATCH_SHA_CMD="printf '%s\n' '$1'" \
         PIPELINE_WATCH_CONTAINERS_CMD="printf '%b' '$2'" \
         PIPELINE_WATCH_FSM_CMD="${FSM_ROWS_CMD:-printf ''}" \
         PIPELINE_WATCH_STALL_MIN="${3:-90}" \
         bash "${WATCH}" tick-fast 2>&1; }

slow() { PIPELINE_WATCH_BOARD_CMD="${TMP}/board.sh" \
         PIPELINE_WATCH_PRS_CMD="printf '%b' '$1'" \
         bash "${WATCH}" tick-slow 2>&1; }

# Stub board probe: reads the count for a status out of a file the test writes.
cat > "${TMP}/board.sh" <<'BOARDEOF'
#!/usr/bin/env bash
cat "${PO_CACHE_DIR}/../board_${1}" 2>/dev/null || echo 0
BOARDEOF
chmod +x "${TMP}/board.sh"
set_board() { printf '%s\n' "$2" > "${TMP}/board_$1"; }

echo ""
echo "pipeline_watch.test.sh — event watcher"
echo "--------------------------------------"

# --- fast tick: baseline is silent -----------------------------------------
out="$(fast "sha-aaa" 'cfg-agent-100\t5\n')"
check_eq "first fast tick emits nothing (baseline)" "${out}" ""

# --- develop SHA move -------------------------------------------------------
out="$(fast "sha-bbb" 'cfg-agent-100\t6\n')"
check_contains "SHA move emits merged" "${out}" "EVENT merged develop_sha=sha-bbb"

out="$(fast "sha-bbb" 'cfg-agent-100\t7\n')"
check_not_contains "unchanged SHA is silent" "${out}" "merged"

# --- container exit ---------------------------------------------------------
out="$(fast "sha-bbb" '')"
check_contains "vanished container emits container_exited" "${out}" "EVENT container_exited name=cfg-agent-100"

out="$(fast "sha-bbb" '')"
check_not_contains "already-gone container is not re-reported" "${out}" "container_exited"

# --- stall detection, edge-triggered ---------------------------------------
out="$(fast "sha-bbb" 'cfg-agent-200\t10\n' 90)"
check_not_contains "young container does not stall" "${out}" "container_stalled"

out="$(fast "sha-bbb" 'cfg-agent-200\t95\n' 90)"
check_contains "old container emits container_stalled" "${out}" "EVENT container_stalled name=cfg-agent-200 age_min=95"

out="$(fast "sha-bbb" 'cfg-agent-200\t96\n' 90)"
check_not_contains "stalled container is reported only once" "${out}" "container_stalled"

# --- slow tick: board counts ------------------------------------------------
set_board Ready 2; set_board Fix 0; set_board Failed 0
# An already-green PR on the FIRST slow tick must be silent: that transition
# happened before the watcher was armed, so it is not a wake-worthy event.
out="$(slow '4040\tsuccess\n')"
check_eq "first slow tick emits nothing, even with a green PR" "${out}" ""

set_board Ready 5
out="$(slow '')"
check_contains "rising Ready count emits board_up" "${out}" "EVENT board_up status=Ready count=5 prev=2"

set_board Ready 1
out="$(slow '')"
check_not_contains "falling Ready count is silent" "${out}" "board_up"

set_board Fix 3
out="$(slow '')"
check_contains "rising Fix count emits board_up" "${out}" "EVENT board_up status=Fix count=3 prev=0"

# --- slow tick: PR check rollups -------------------------------------------
set_board Fix 3
out="$(slow '4040\tpending\n')"
check_not_contains "a PR falling back to pending emits nothing" "${out}" "checks_"

out="$(slow '4040\tsuccess\n')"
check_contains "PR settling green emits checks_green" "${out}" "EVENT checks_green pr=4040"

out="$(slow '4040\tsuccess\n')"
check_not_contains "steady green PR is not re-reported" "${out}" "checks_green"

out="$(slow '4040\tfailure\n')"
check_contains "green to red emits checks_red" "${out}" "EVENT checks_red pr=4040"

out="$(slow '4040\tfailure\n4041\tsuccess\n')"
check_contains "a second PR settling green is reported" "${out}" "EVENT checks_green pr=4041"
check_not_contains "steady red PR is not re-reported" "${out}" "checks_red"

# --- drained streak ---------------------------------------------------------
bash "${WATCH}" record-cycle work >/dev/null
out="$(bash "${WATCH}" record-cycle drained bundle)"
check_contains "a drained BUNDLE does not increment the streak" "${out}" "DRAINED_STREAK:0/2"

out="$(bash "${WATCH}" record-cycle drained full_cycle)"
check_contains "a drained full cycle increments to 1" "${out}" "DRAINED_STREAK:1/2"

out="$(bash "${WATCH}" record-cycle drained full_cycle)"
check_contains "a second drained full cycle reaches the limit" "${out}" "DRAINED_STREAK:2/2"

out="$(bash "${WATCH}" record-cycle work full_cycle)"
check_contains "work resets the streak" "${out}" "DRAINED_STREAK:0/2"

rc=0; out="$(bash "${WATCH}" record-cycle nonsense 2>&1)" || rc=$?
check_eq "invalid result exits 2" "${rc}" "2"
check_contains "invalid result explains itself" "${out}" "must be drained|work"

# --- state / usage ----------------------------------------------------------
out="$(bash "${WATCH}" state)"
check_contains "state prints the develop SHA" "${out}" "develop_sha=sha-bbb"
check_contains "state prints the drained streak" "${out}" "drained_streak=0"

out="$(bash "${WATCH}" --help)"
check_contains "usage lists record-cycle" "${out}" "record-cycle"

# --- FSM runs: run-terminal and stale-heartbeat events ----------------------
fsm() { PIPELINE_WATCH_FSM_CMD="printf '%b' '$1'" bash "${WATCH}" tick-fsm 2>&1; }
bash "${WATCH}" reset >/dev/null
out="$(fsm 'r-done\tdone\tREPORT\tcfg-agent-41\t3\tstory-41\n')"
check_eq "a run first seen terminal emits nothing" "${out}" ""
out="$(fsm 'r42\tlive\tVALIDATE\tcfg-agent-42\t0\tstory-42\n')"
check_eq "a live run emits nothing" "${out}" ""
out="$(fsm 'r42\tlive\tPUBLISH\tcfg-agent-42\t0\tstory-42\n')"
check_eq "a live run moving between states emits nothing" "${out}" ""
out="$(fsm 'r42\tdone\tREPORT\tcfg-agent-42\t1\tstory-42\n')"
check_eq "a run reaching a terminal state emits container_exited once" "${out}" \
  "EVENT container_exited name=cfg-agent-42 run=r42 state=REPORT"
out="$(fsm 'r42\tdone\tREPORT\tcfg-agent-42\t2\tstory-42\n')"
check_eq "a terminal run is reported only once" "${out}" ""
out="$(fsm 'r43\tlive\tAGENT\tcfg-agent-pr-fix-43\t0\tpr-43\n')"
out="$(fsm 'r43\thung\tAGENT\tcfg-agent-pr-fix-43\t7\tpr-43\n')"
check_eq "a stale heartbeat (hung) emits container_stalled" "${out}" \
  "EVENT container_stalled name=cfg-agent-pr-fix-43 age_min=7 run=r43 reason=heartbeat"
out="$(fsm 'r43\tcrashed\tAGENT\tcfg-agent-pr-fix-43\t9\tpr-43\n')"
check_eq "a stall is reported only once (hung -> crashed)" "${out}" ""
out="$(fsm 'r43\tdone\tFAILED\tcfg-agent-pr-fix-43\t9\tpr-43\n')"
check_eq "the stalled run's terminal state is still reported" "${out}" \
  "EVENT container_exited name=cfg-agent-pr-fix-43 run=r43 state=FAILED"
out="$(fsm 'r46\tcrashed\tAGENT\tcfg-agent-46\t30\tstory-46\n')"
out="$(fsm 'r46\tabandoned\tABANDONED\tcfg-agent-46\t31\tstory-46\n')"
check_eq "an abandoned run emits container_exited once" "${out}" \
  "EVENT container_exited name=cfg-agent-46 run=r46 state=ABANDONED"
out="$(fsm 'r44\tlive\tSNAPSHOT\tcfg-agent-44\t0\tstory-44\n')"
out="$(fsm '')"
check_eq "an open run whose run dir disappeared emits container_exited state=gone" "${out}" \
  "EVENT container_exited name=cfg-agent-44 run=r44 state=gone"

# A run whose `## Protected Paths` section unlocked nothing (runindex.py rows
# flags column): one event per run while it is not terminal.
bash "${WATCH}" reset >/dev/null
out="$(fsm 'r50\tlive\tAGENT\tcfg-agent-epic-50\t0\tepic-50\tprotected_paths_unapproved\n')"
check_eq "an unapproved Protected Paths run emits protected_paths_unapproved" "${out}" \
  "EVENT protected_paths_unapproved name=cfg-agent-epic-50 run=r50"
out="$(fsm 'r50\tlive\tAGENT\tcfg-agent-epic-50\t1\tepic-50\tprotected_paths_unapproved\n')"
check_eq "the unapproved event is emitted only once per run" "${out}" ""
r50='r50\tlive\tAGENT\tcfg-agent-epic-50\t2\tepic-50\tprotected_paths_unapproved\n'
out="$(fsm "${r50}"'r51\tlive\tAGENT\tcfg-agent-epic-51\t0\tepic-51\t-\n')"
check_eq "a run without the flag emits nothing" "${out}" ""
out="$(fsm "${r50}"'r51\tlive\tAGENT\tcfg-agent-epic-51\t1\tepic-51\t-\nr52\tdone\tDONE\tcfg-agent-epic-52\t0\tepic-52\tprotected_paths_unapproved\n')"
check_eq "a terminal run with the flag emits no unapproved event" "${out}" ""
out="$(bash "${WATCH}" state)"
check_contains "state prints the unapproved runs" "${out}" "fsm_unapproved="

# fast_tick runs the FSM probe too.
bash "${WATCH}" reset >/dev/null
fast "sha-f1" '' >/dev/null
FSM_ROWS_CMD="printf '%b' 'r45\tlive\tAGENT\tcfg-agent-45\t0\tstory-45\n'" fast "sha-f1" '' >/dev/null
out="$(FSM_ROWS_CMD="printf '%b' 'r45\tdone\tNO_OP\tcfg-agent-45\t0\tstory-45\n'" fast "sha-f1" '')"
check_contains "tick-fast emits the FSM run-terminal event" "${out}" \
  "EVENT container_exited name=cfg-agent-45 run=r45 state=NO_OP"

# The real container probe leaves run-labelled (FSM) containers out: their
# exits and ages are per session, not per run.
mkdir -p "${TMP}/fakebin"
cat > "${TMP}/fakebin/podman" <<'DOCKEREOF'
#!/usr/bin/env bash
# Labels come from `inspect` .Config.Labels (container_label_rows); a
# `ps --format` template is never asked for. The start time is podman's Go
# time.Time String (`2026-12-02 21:54:40.285198244 +0100 CET`).
case "$1" in
  ps) [[ "$*" == *" -q"* ]] && printf 'id50\nid51\nid52\n' ;;
  inspect)
    case "$*" in
      *.Config.Labels*) printf '/cfg-agent-50\t\n/cfg-agent-51\trun-51\n/cfg-agent-review-pr-52\t\n' ;;
      *StartedAt*) TZ=Europe/Paris date -d '-200 minutes' '+%Y-%m-%d %H:%M:%S.%N %z %Z' ;;
      *) exit 125 ;;
    esac ;;
esac
DOCKEREOF
chmod +x "${TMP}/fakebin/podman"
for rt in podman; do
  bash "${WATCH}" reset >/dev/null
  out="$(PATH="${TMP}/fakebin:${PATH}" CFGMS_CONTAINER_RUNTIME="${rt}" \
         PIPELINE_WATCH_SHA_CMD="printf 'sha-x\n'" \
         PIPELINE_WATCH_FSM_CMD="printf ''" PIPELINE_WATCH_STALL_MIN=90 \
         bash "${WATCH}" tick-fast 2>&1)"
  check_contains "${rt}: an unlabelled agent container past the threshold stalls" "${out}" \
    "EVENT container_stalled name=cfg-agent-50"
  check_not_contains "${rt}: a run-labelled (FSM) container is not tracked per container" "${out}" "cfg-agent-51"
  check_contains "${rt}: state lists only unlabelled containers" "$(bash "${WATCH}" state)" \
    "containers=cfg-agent-50 cfg-agent-review-pr-52"
done

# End to end with the real probe (runindex.py rows) over real run dirs.
bash "${WATCH}" reset >/dev/null
FSMLIB="${SCRIPT_DIR}/../fsm"
mkrun() {   # mkrun <run_id> <mode> <target> -- a crashed run (no lock, old run.json)
  python3 - "$FSMLIB" "$1" "$2" "$3" <<'PYEOF'
import os, sys, time
sys.path.insert(0, sys.argv[1])
import state
r = state.RunDir(sys.argv[2])
r.create({"mode": sys.argv[3], "target": sys.argv[4], "key": f"pr-{sys.argv[4]}"})
r.append("transition", frm="PREPARE", event="gates_ok", to="AGENT", kind="fix", reason="")
old = time.time() - 3600
for f in ("run.json", "state.jsonl"):
    os.utime(r.p(f), (old, old))
PYEOF
}
finish() { python3 - "$FSMLIB" "$1" <<'PYEOF'
import sys
sys.path.insert(0, sys.argv[1])
import state
r = state.RunDir(sys.argv[2])
r.append("transition", frm="AGENT", event="error", to="FAILED", kind="", reason="agent_error")
r.append("terminal_done", state="FAILED")
PYEOF
}
mkrun "pr-60-20261107T000000Z-aaaaaa" fix-pr 60
out="$(bash "${WATCH}" tick-fsm 2>&1)"
check_contains "real probe: a crashed run emits container_stalled" "${out}" \
  "EVENT container_stalled name=cfg-agent-pr-fix-60 age_min=60 run=pr-60-20261107T000000Z-aaaaaa reason=heartbeat"
finish "pr-60-20261107T000000Z-aaaaaa"
out="$(bash "${WATCH}" tick-fsm 2>&1)"
check_eq "real probe: the run's terminal state emits container_exited" "${out}" \
  "EVENT container_exited name=cfg-agent-pr-fix-60 run=pr-60-20261107T000000Z-aaaaaa state=FAILED"

# --- drained shutdown exits CLEANLY ----------------------------------------
# Regression: the EXIT trap referenced a `local` pidfile, so it ran after the
# function returned, hit `set -u`, and turned the clean drained shutdown into
# exit 1 with a stale pid file left behind. The stop event fired correctly and
# the watcher still died dirty — so asserting on the event alone would not have
# caught it. Assert the exit code and the pid file.
# `reset` first, so this is a genuine cold start (issue #4130: a start with
# prior state is a resume and no longer zeroes the streak). A zero limit makes
# the very first tick satisfy `streak >= limit`, exercising the shutdown path.
bash "${WATCH}" reset >/dev/null
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=0 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-x\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 20 bash "${WATCH}" watch 2>&1)" || rc=$?
check_contains "drained shutdown emits the stop event" "${out}" "EVENT stop reason=drained"
check_not_contains "drained shutdown does not report unbound variable" "${out}" "unbound variable"
check_eq "drained shutdown exits 0" "${rc}" "0"
ran=$((ran + 1))
if [[ ! -f "${PO_CACHE_DIR}/watch/watch.pid" ]]; then printf '  ok    pid file is removed on shutdown\n'
else printf '  FAIL  pid file left behind after shutdown\n'; fail=$((fail + 1)); fi

# --- a re-arm is a RESUME, not a cold start (issue #4130) -------------------
# The harness Monitor that hosts this watcher caps a watch at 30 minutes, so a
# long-lived `/orc watch` IS a chain of restarts. Each start used to zero
# drained_streak and last_full and re-emit `full_cycle reason=startup`, which
# (a) demanded a full cycle -- measured $1.24-$2.37 each -- every 30 minutes
# against a design rate of one per two hours, (b) made the interval branch
# unreachable because last_full could never age past FULL_INTERVAL, and (c)
# made the drained shutdown unreachable because the streak never survived to
# reach the limit. All three assertions below fail on revert.
bash "${WATCH}" reset >/dev/null

# A genuine cold start must still ask for its cycle -- the fix must not silence
# a first arm, only a resume.
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=0 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-r\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 20 bash "${WATCH}" watch 2>&1)" || rc=$?
check_contains "a cold start still emits the startup cycle" "${out}" "EVENT full_cycle reason=startup"

# One drained full cycle: streak 1 of 2.
bash "${WATCH}" record-cycle drained full_cycle >/dev/null

# Re-arm. State exists, so this is a resume: no startup event, streak intact.
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=2 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-r\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 4 bash "${WATCH}" watch 2>&1)" || rc=$?
check_not_contains "a re-arm does not re-emit the startup cycle" "${out}" "full_cycle reason=startup"
# Pin that it STAYED UP and stayed quiet. Without this, the assertion above
# passes just as well if the watcher refused to start or died on line 1 — the
# captured output in that case is also free of a startup line.
check_eq "and the re-arm stayed up for the whole window" "${rc}" "124"
streak="$(bash "${WATCH}" state | awk -F= '/^drained_streak=/{print $2}' | tr -d ' ')"
check_eq "a re-arm preserves the drained streak" "${streak}" "1"

# Second drained full cycle, across that restart: streak 2 of 2. The shutdown
# must now be reachable -- it never was while every start zeroed the streak.
bash "${WATCH}" record-cycle drained full_cycle >/dev/null
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=2 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-r\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 20 bash "${WATCH}" watch 2>&1)" || rc=$?
check_contains "a drained streak spanning a re-arm still stops the watcher" "${out}" "EVENT stop reason=drained cycles=2"
check_eq "that shutdown exits 0" "${rc}" "0"

# --- the interval cycle is reachable across a re-arm (issue #4130) ----------
# last_full must be carried forward, not reset, or `now - last_full` can never
# reach FULL_INTERVAL across restarts shorter than it. Seeded stale here, so a
# resume's first tick is already due.
bash "${WATCH}" reset >/dev/null
mkdir -p "${PO_CACHE_DIR}/watch"
# Seeded through the state file directly: `state` reads it and `reset` clears
# it, but no subcommand WRITES a chosen timestamp. This couples the test to
# sset()'s one-file-per-key layout — if that ever changes, this seed and the
# future-dated one below are what break.
printf '%s\n' "$(( $(date +%s) - 9000 ))" > "${PO_CACHE_DIR}/watch/last_full"
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=99 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=7200 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-r\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 4 bash "${WATCH}" watch 2>&1)" || rc=$?
check_contains "a stale last_full fires the interval cycle after a re-arm" "${out}" "EVENT full_cycle reason=interval"
check_not_contains "and does not relabel it as a startup cycle" "${out}" "reason=startup"

# --- the drained stop is not a sticky terminal state (review of PR #4131) ---
# Making the shutdown reachable created a new trap: nothing cleared the streak
# when the watcher stopped on it, so the next arm resumed (no startup event),
# hit the drained check on its first tick and exited again — while the
# start-path baseline had already eaten whatever change prompted the re-arm.
bash "${WATCH}" reset >/dev/null
# Seed last_full so this start is a RESUME. A cold start legitimately zeroes
# the streak, which would make the stop unreachable and the assertions vacuous.
mkdir -p "${PO_CACHE_DIR}/watch"
printf '%s\n' "$(date +%s)" > "${PO_CACHE_DIR}/watch/last_full"
bash "${WATCH}" record-cycle drained full_cycle >/dev/null
bash "${WATCH}" record-cycle drained full_cycle >/dev/null
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=2 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-s\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 20 bash "${WATCH}" watch 2>&1)" || rc=$?
check_contains "the drained shutdown fires" "${out}" "EVENT stop reason=drained"
streak="$(bash "${WATCH}" state | awk -F= '/^drained_streak=/{print $2}' | tr -d ' ')"
check_eq "stopping on drained clears the streak" "${streak}" "0"

# Re-arming after that stop must stay up, not die on a stale streak.
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=2 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-s\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 4 bash "${WATCH}" watch 2>&1)" || rc=$?
check_not_contains "a re-arm after a drained stop does not stop again" "${out}" "reason=drained"
check_eq "and it stays up for the whole window" "${rc}" "124"

# --- a resume whose baseline moved emits one catch-up cycle ------------------
# The start-path baseline is a DROP, not a deferral. On a cold start the
# startup cycle covers it; on a resume nothing would, so a gap in which real
# state changed would be silently lost.
bash "${WATCH}" reset >/dev/null
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=0 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-g1\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 20 bash "${WATCH}" watch 2>&1)" || rc=$?
check_contains "cold start baselines at the first SHA" "${out}" "reason=startup"

# The SHA moved while the watcher was down.
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=99 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-g2\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 4 bash "${WATCH}" watch 2>&1)" || rc=$?
check_contains "a resume whose baseline moved emits a catch-up cycle" "${out}" "EVENT full_cycle reason=resume_gap"
check_not_contains "and does not replay the gap event by event" "${out}" "EVENT merged"

# A quiet resume stays silent — the catch-up must not fire on every re-arm.
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=99 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-g2\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 4 bash "${WATCH}" watch 2>&1)" || rc=$?
check_not_contains "a quiet resume emits no catch-up cycle" "${out}" "full_cycle"

# --- a future-dated last_full is a cold start, not a dead watcher -----------
# Syntax alone is not enough: an NTP step back, a suspend/resume or a snapshot
# restore leaves last_full ahead of the clock, `now - last_full` stays negative
# forever, and the 2-hourly safety net is silently dead. The pre-#4130 code
# self-healed this by re-stamping last_full on every start.
bash "${WATCH}" reset >/dev/null
mkdir -p "${PO_CACHE_DIR}/watch"
# Seeded through the state file directly: `state` reads and `reset` clears, but
# no subcommand WRITES a chosen timestamp. If the state layout ever changes,
# this and the stale-last_full seed above are what break — see sset().
printf '%s\n' "$(( $(date +%s) + 86400 ))" > "${PO_CACHE_DIR}/watch/last_full"
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=0 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=7200 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-f\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 20 bash "${WATCH}" watch 2>&1)" || rc=$?
check_contains "a future-dated last_full takes the cold-start path" "${out}" "EVENT full_cycle reason=startup"

# --- the single-instance guard is atomic (issue #4137) ----------------------
# The guard read the pid file, checked it, then wrote it, as three separate
# steps. Two starts racing from cold state both read "nobody running", both
# wrote, and both emitted `full_cycle reason=startup` — each one a full cycle.
# The window is two lines wide, too narrow to hit reliably by launching two
# processes, so a `cat` shim on PATH holds every read of the pid file open for
# a second. On the unguarded read-check-write both starters sit in that read
# together and both get through. With the check and the write serialised, the
# second starter's read happens after the first has written, and it refuses.
mkdir -p "${TMP}/slowbin"
REAL_CAT="$(command -v cat)"
cat > "${TMP}/slowbin/cat" <<CATEOF
#!/usr/bin/env bash
for a in "\$@"; do [[ "\${a}" == *watch.pid ]] && sleep 1; done
exec "${REAL_CAT}" "\$@"
CATEOF
chmod +x "${TMP}/slowbin/cat"

race_start() {
  PATH="${TMP}/slowbin:${PATH}" \
  PIPELINE_WATCH_DRAINED_LIMIT=99 \
  PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
  PIPELINE_WATCH_SHA_CMD="printf 'sha-race\n'" \
  PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
  PIPELINE_WATCH_BOARD_CMD="echo 0" \
  PIPELINE_WATCH_PRS_CMD="printf ''" \
  timeout 6 bash "${WATCH}" watch > "$1" 2>&1
}

bash "${WATCH}" reset >/dev/null
rc_a=0; rc_b=0
race_start "${TMP}/race_a" & pid_a=$!
race_start "${TMP}/race_b" & pid_b=$!
wait "${pid_a}" || rc_a=$?
wait "${pid_b}" || rc_b=$?
race_out="$("${REAL_CAT}" "${TMP}/race_a" "${TMP}/race_b")"
check_eq "two racing starts emit exactly one startup cycle" \
  "$(grep -c 'full_cycle reason=startup' <<<"${race_out}" || true)" "1"
# One stays up for the whole window (124), the other refuses (1).
check_eq "exactly one racing start exits non-zero and the other stays up" \
  "$(printf '%s\n' "${rc_a}" "${rc_b}" | sort | tr '\n' ' ')" "1 124 "
check_contains "the refused start names the winner's pid" "${race_out}" "already running (pid "

# --- a stale pid file does not block a start --------------------------------
# A crashed watcher leaves its pid file behind. The guard must reclaim it, or
# one crash locks the host out until someone deletes the file by hand.
bash "${WATCH}" reset >/dev/null
mkdir -p "${PO_CACHE_DIR}/watch"
( exit 0 ) & dead_pid=$!
wait "${dead_pid}" || true
printf '%s\n' "${dead_pid}" > "${PO_CACHE_DIR}/watch/watch.pid"
rc=0
out="$(PIPELINE_WATCH_DRAINED_LIMIT=99 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-stale\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf ''" \
       timeout 4 bash "${WATCH}" watch 2>&1)" || rc=$?
check_not_contains "a stale pid file is not read as a running watcher" "${out}" "already running"
check_eq "and the start over a stale pid file stays up" "${rc}" "124"

# --- the EXIT trap removes only its own pid file ----------------------------
# The trap removed the pid file unconditionally. If another instance's pid is
# in it by then, an exiting watcher deletes the live one's claim and the next
# start runs alongside it. Overwrite the file mid-run and check it survives.
bash "${WATCH}" reset >/dev/null
rc=0
PIPELINE_WATCH_DRAINED_LIMIT=0 \
PIPELINE_WATCH_FAST=3 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
PIPELINE_WATCH_SHA_CMD="printf 'sha-trap\n'" \
PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
PIPELINE_WATCH_BOARD_CMD="echo 0" \
PIPELINE_WATCH_PRS_CMD="printf ''" \
timeout 20 bash "${WATCH}" watch > "${TMP}/trap_out" 2>&1 & trap_pid=$!
for _ in 1 2 3 4 5 6 7 8 9 10; do
  [[ -s "${PO_CACHE_DIR}/watch/watch.pid" ]] && break
  sleep 0.2
done
printf '424242\n' > "${PO_CACHE_DIR}/watch/watch.pid"
wait "${trap_pid}" || rc=$?
check_eq "the watcher still exits cleanly" "${rc}" "0"
check_eq "its EXIT trap leaves another instance's pid file in place" \
  "$("${REAL_CAT}" "${PO_CACHE_DIR}/watch/watch.pid" 2>/dev/null || true)" "424242"

# --- a live pid this user cannot signal counts as running -------------------
# `kill -0` fails with EPERM on a live process owned by another user. Reading
# that failure as "dead" fails the guard open on a shared host. PID 1 is live
# and root-owned on Linux, so a non-root run gets EPERM for it. As root the
# signal succeeds, and elsewhere PID 1 may not exist, so neither case exercises
# EPERM — the check is reported as not applicable rather than passed.
if [[ -d /proc/1 && "$(id -u)" != "0" ]]; then
  bash "${WATCH}" reset >/dev/null
  mkdir -p "${PO_CACHE_DIR}/watch"
  printf '1\n' > "${PO_CACHE_DIR}/watch/watch.pid"
  rc=0
  out="$(PIPELINE_WATCH_DRAINED_LIMIT=99 \
         PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
         PIPELINE_WATCH_SHA_CMD="printf 'sha-eperm\n'" \
         PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
         PIPELINE_WATCH_BOARD_CMD="echo 0" \
         PIPELINE_WATCH_PRS_CMD="printf ''" \
         timeout 4 bash "${WATCH}" watch 2>&1)" || rc=$?
  check_contains "a live pid owned by another user is read as running" "${out}" "already running (pid 1)"
  check_eq "and the start refuses" "${rc}" "1"
  check_eq "and does not overwrite that pid file" \
    "$("${REAL_CAT}" "${PO_CACHE_DIR}/watch/watch.pid")" "1"
else
  printf '  n/a   EPERM guard: needs Linux /proc and a non-root user to reach EPERM\n'
fi

# --- the watcher ends with its host or its reader (issue #5098) -------------
# The harness Monitor that hosts the watcher is not always able to end it: the
# orphan keeps watch.pid and the next arm fails with "already running". Two
# defences, both tested here.
orphan_env() {
  export PIPELINE_WATCH_DRAINED_LIMIT=99 \
    PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
    PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
    PIPELINE_WATCH_BOARD_CMD="echo 0" \
    PIPELINE_WATCH_PRS_CMD="printf ''"
}
# proc_gone <pid> — true when the process is absent or only a zombie (an
# un-reaped orphan still answers `kill -0`).
proc_gone() {
  local st
  [[ -d "/proc/$1" ]] || { kill -0 "$1" 2>/dev/null && return 1 || return 0; }
  st="$(awk '{print $3}' "/proc/$1/stat" 2>/dev/null || true)"
  [[ -z "${st}" || "${st}" == "Z" ]]
}
# wait_gone <pid> <seconds> — poll in 0.2s steps.
wait_gone() {
  local i
  for ((i = 0; i < $2 * 5; i++)); do
    proc_gone "$1" && return 0
    sleep 0.2
  done
  return 1
}
wait_pidfile() {
  local i
  for ((i = 0; i < 50; i++)); do
    [[ -s "${PO_CACHE_DIR}/watch/watch.pid" ]] && return 0
    sleep 0.2
  done
  return 1
}

# Defence 2: kill the wrapper shell that is the watcher's direct parent.
bash "${WATCH}" reset >/dev/null
(
  orphan_env
  export PIPELINE_WATCH_SHA_CMD="printf 'sha-orphan\n'"
  bash -c "bash '${WATCH}' watch > '${TMP}/orphan_out' 2>&1 & wait" &
  echo $! > "${TMP}/wrapper_pid"
  wait_pidfile
  sleep 1
)
wrapper_pid="$(cat "${TMP}/wrapper_pid")"
orphan_pid="$(cat "${PO_CACHE_DIR}/watch/watch.pid" 2>/dev/null || true)"
check_eq "orphan test: the watcher's parent is the wrapper shell" \
  "$(awk '{print $4}' "/proc/${orphan_pid}/stat" 2>/dev/null || echo none)" "${wrapper_pid}"
kill -9 "${wrapper_pid}" 2>/dev/null || true
rc=0; wait_gone "${orphan_pid}" 3 || rc=$?
check_eq "defence 2: the watcher exits within 3s of its parent being killed" "${rc}" "0"
check_eq "defence 2: watch.pid is removed" \
  "$([[ -e "${PO_CACHE_DIR}/watch/watch.pid" ]] && echo present || echo absent)" "absent"
rc=0
out="$(orphan_env; PIPELINE_WATCH_SHA_CMD="printf 'sha-orphan\n'" \
       timeout 3 bash "${WATCH}" watch 2>&1)" || rc=$?
check_not_contains "a watch after the orphan exit does not print already running" "${out}" "already running"
check_eq "and that watch stays up" "${rc}" "124"

# Defence 3: the parent is PID 1 at a tick (not a change of parent).
bash "${WATCH}" reset >/dev/null
(
  orphan_env
  export PIPELINE_WATCH_SHA_CMD="printf 'sha-p1\n'" PIPELINE_WATCH_LIVE_PPID_CMD="echo 1"
  bash "${WATCH}" watch > "${TMP}/p1_out" 2>&1 &
  echo $! > "${TMP}/p1_pid"
  wait_pidfile
)
p1_pid="$(cat "${TMP}/p1_pid")"
rc=0; wait_gone "${p1_pid}" 3 || rc=$?
check_eq "defence 3: the watcher exits within two fast ticks when its parent is PID 1" "${rc}" "0"
check_eq "defence 3: watch.pid is removed" \
  "$([[ -e "${PO_CACHE_DIR}/watch/watch.pid" ]] && echo present || echo absent)" "absent"
kill "${p1_pid}" 2>/dev/null || true

# Defence 1: the reader of stdout goes away; the next emitted event fails.
bash "${WATCH}" reset >/dev/null
(
  orphan_env
  # A new SHA every tick: each tick emits `merged`, so a write is attempted
  # right after the reader (head, which stops after the startup line) is gone.
  export PIPELINE_WATCH_SHA_CMD='date +%s%N'
  # SIGPIPE ignored on entry, so only the write status can end the watcher;
  # without that the test would pass on SIGPIPE killing it, which proves nothing.
  trap '' PIPE
  bash "${WATCH}" watch 2>/dev/null | head -n 1 > "${TMP}/reader_out"
) &
reader_host=$!
wait_pidfile
pipe_pid="$(cat "${PO_CACHE_DIR}/watch/watch.pid" 2>/dev/null || true)"
rc=0; wait_gone "${pipe_pid}" 6 || rc=$?
check_eq "defence 1: the watcher exits when a write to stdout fails" "${rc}" "0"
check_eq "defence 1: watch.pid is removed" \
  "$([[ -e "${PO_CACHE_DIR}/watch/watch.pid" ]] && echo present || echo absent)" "absent"
kill "${pipe_pid}" 2>/dev/null || true   # only reached alive when the check failed
wait "${reader_host}" 2>/dev/null || true

# Healthy: live host and live reader, several ticks, still running.
bash "${WATCH}" reset >/dev/null
(
  orphan_env
  export PIPELINE_WATCH_SHA_CMD="printf 'sha-healthy\n'"
  exec bash "${WATCH}" watch > "${TMP}/healthy_out" 2>&1
) &
healthy_host=$!
wait_pidfile
healthy_pid="$(cat "${PO_CACHE_DIR}/watch/watch.pid" 2>/dev/null || true)"
sleep 4
rc=0; proc_gone "${healthy_pid}" || rc=$?
check_eq "a healthy watcher survives several ticks" "${rc}" "1"
check_eq "and still holds watch.pid" "$(cat "${PO_CACHE_DIR}/watch/watch.pid" 2>/dev/null || true)" "${healthy_pid}"
kill "${healthy_host}" 2>/dev/null || true
wait "${healthy_host}" 2>/dev/null || true

# --- merge-queue removal ------------------------------------------------------
# Queue checks run on a gh-readonly-queue ref, so the PR head's rollup stays
# green and checks_red never fires. The queue set is the only signal.
bash "${WATCH}" reset >/dev/null
qslow() { PIPELINE_WATCH_BOARD_CMD="${TMP}/board.sh" \
          PIPELINE_WATCH_PRS_CMD="printf ''" \
          PIPELINE_WATCH_QUEUE_CMD="printf '%b' '$1'" \
          PIPELINE_WATCH_REASON_CMD="printf ''; : " \
          PIPELINE_WATCH_PRSTATE_CMD="echo MERGED; : " \
          bash "${WATCH}" tick-slow 2>&1; }
out="$(qslow '7\tqueued\n8\tqueued\n9\topen\n')"
check_eq "first slow tick seeds the queue set silently" "${out}" ""
out="$(qslow '7\tqueued\n8\topen\n')"
check_contains "a PR that left the queue still open emits queue_removed" "${out}" "EVENT queue_removed pr=8 reason=left_queue"
check_not_contains "a PR still queued emits nothing" "${out}" "pr=7"
out="$(qslow '8\topen\n')"
check_not_contains "a PR that merged (no longer open) is not a removal" "${out}" "pr=7"
out="$(qslow '8\topen\n')"
check_not_contains "a removal is reported once" "${out}" "queue_removed"

# GitHub's reason is reported, and a removal that also closed the PR counts.
bash "${WATCH}" reset >/dev/null
qreason() { PIPELINE_WATCH_BOARD_CMD="${TMP}/board.sh" PIPELINE_WATCH_PRS_CMD="printf ''" \
            PIPELINE_WATCH_QUEUE_CMD="printf '%b' '$1'" \
            PIPELINE_WATCH_REASON_CMD="echo failed_checks; : " \
            PIPELINE_WATCH_PRSTATE_CMD="$2; : " \
            bash "${WATCH}" tick-slow 2>&1; }
qreason '21\tqueued\n22\tqueued\n23\tqueued\n' 'echo MERGED' >/dev/null
out="$(qreason '21\topen\n22\tqueued\n' 'echo MERGED')"
check_eq "exactly one queue_removed line, with the GitHub reason" "${out}" "EVENT queue_removed pr=21 reason=failed_checks"
bash "${WATCH}" reset >/dev/null
qreason '31\tqueued\n32\topen\n' 'echo CLOSED' >/dev/null
out="$(qreason '32\topen\n' 'echo CLOSED')"
check_eq "a removed-and-closed PR emits queue_removed" "${out}" "EVENT queue_removed pr=31 reason=failed_checks"
bash "${WATCH}" reset >/dev/null
qreason '41\tqueued\n42\topen\n' 'echo MERGED' >/dev/null
out="$(qreason '42\topen\n' 'echo MERGED')"
check_eq "a merged PR gone from the open list is silent" "${out}" ""

# --- resume gap names the PRs whose check state changed -----------------------
bash "${WATCH}" reset >/dev/null
gapwatch() { PIPELINE_WATCH_DRAINED_LIMIT=99 \
       PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_SLOW=9999 PIPELINE_WATCH_FULL=9999 \
       PIPELINE_WATCH_SHA_CMD="printf 'sha-h1\n'" \
       PIPELINE_WATCH_CONTAINERS_CMD="printf ''" \
       PIPELINE_WATCH_BOARD_CMD="echo 0" \
       PIPELINE_WATCH_PRS_CMD="printf '%b' '$1'" \
       PIPELINE_WATCH_QUEUE_CMD="printf '%b' '$2'" \
       PIPELINE_WATCH_REASON_CMD="printf ''; : " \
       PIPELINE_WATCH_PRSTATE_CMD="echo MERGED; : " \
       timeout 3 bash "${WATCH}" watch 2>&1 || true; }
out="$(gapwatch '5125\tpending\n5127\tpending\n5130\tpending\n5131\tpending\n' '5131\tqueued\n')"
check_contains "cold start" "${out}" "reason=startup"
out="$(gapwatch '5125\tsuccess\n5127\tsuccess\n5130\tfailure\n5131\tpending\n' '5131\topen\n')"
check_contains "resume lists green and red PRs" "${out}" "EVENT full_cycle reason=resume_gap prs_green=5125,5127 prs_red=5130"
check_not_contains "resume does not replay checks_green" "${out}" "EVENT checks_green"
check_not_contains "resume does not replay checks_red" "${out}" "EVENT checks_red"
check_contains "resume reports a queue removal from the gap" "${out}" "EVENT queue_removed pr=5131 reason=left_queue"
bash "${WATCH}" reset >/dev/null
gapwatch '5125\tpending\n' '' >/dev/null
out="$(gapwatch '5125\tsuccess\n' '')"
check_contains "an empty prs_red list is omitted" "${out}" "reason=resume_gap prs_green=5125"
check_not_contains "an empty prs_red list is omitted (no key)" "${out}" "prs_red"

# --- PR validator: container_exited for a validator container ----------------
bash "${WATCH}" reset >/dev/null
vt() { PIPELINE_WATCH_VALIDATORS_CMD="printf '%b' '$1'" bash "${WATCH}" tick-validators 2>&1; }
out="$(vt 'cfg-validate-pr-7\ncfg-validate-develop\ncfg-validate-77\n')"
check_eq "first validator tick is silent" "${out}" ""
out="$(vt 'cfg-validate-develop\n')"
check_eq "a gone PR validator emits container_exited" "${out}" "EVENT container_exited name=cfg-validate-pr-7"
out="$(vt '?\n')"
check_eq "an unreadable runtime emits nothing" "${out}" ""
out="$(vt '')"
check_eq "the set survived the unreadable tick" "${out}" "EVENT container_exited name=cfg-validate-develop"
out="$(bash "${WATCH}" state)"
check_contains "state lists the validators key" "${out}" "validators="
# fast_tick runs the validator tick
vt 'cfg-validate-pr-9\n' >/dev/null
out="$(PIPELINE_WATCH_VALIDATORS_CMD="printf ''" fast 'sha-v1' '')"
check_contains "fast tick reports a gone validator" "${out}" "EVENT container_exited name=cfg-validate-pr-9"

# --- PR validator: pr_head once per new head -----------------------------------
bash "${WATCH}" reset >/dev/null
H1=1111111111111111111111111111111111111111
H2=2222222222222222222222222222222222222222
ht() { PIPELINE_WATCH_HEADS_CMD="printf '%b' '$1'" bash "${WATCH}" tick-heads 2>&1; }
out="$(ht "7\t${H1}\n")"
check_eq "first heads tick seeds silently" "${out}" ""
out="$(ht "7\t${H1}\n")"
check_eq "same head: nothing" "${out}" ""
out="$(ht "7\t${H2}\n8\t${H1}\nbad\tline\n")"
check_contains "a new head emits pr_head" "${out}" "EVENT pr_head pr=7 head=${H2}"
check_contains "a new PR emits pr_head" "${out}" "EVENT pr_head pr=8 head=${H1}"
check_not_contains "a malformed row is ignored" "${out}" "bad"
out="$(ht '')"
check_eq "an empty probe emits nothing" "${out}" ""
out="$(ht "7\t${H2}\n8\t${H1}\n")"
check_eq "an empty probe kept the set" "${out}" ""
# slow_tick runs the heads tick
out="$(PIPELINE_WATCH_HEADS_CMD="printf '7\t${H1}\n'" PIPELINE_WATCH_QUEUE_CMD="printf ''" slow '')"
check_contains "slow tick reports a new head" "${out}" "EVENT pr_head pr=7 head=${H1}"

# --- PR validator: the validator status counts only while the gate is live -----
mkdir -p "${TMP}/bin"
cat > "${TMP}/bin/gh" <<'GHEOF'
#!/usr/bin/env bash
[[ "$1 $2" == "pr list" ]] || exit 1
printf '%s\n' '[{"number":5,"isDraft":false,"statusCheckRollup":[
  {"name":"unit-tests","status":"COMPLETED","conclusion":"SUCCESS"},
  {"context":"validator","state":"PENDING"}]}]'
GHEOF
chmod +x "${TMP}/bin/gh"
probe() { PATH="${TMP}/bin:${PATH}" PIPELINE_WATCH_PRS_CMD="" \
  bash -c 'source "$2"; source <(sed -n "/^probe_prs() {/,/^}/p" "$1"); probe_prs' \
    _ "${WATCH}" "${SCRIPT_DIR}/../lib/validator-gate.sh"; }
out="$(CFGMS_BASE_BRANCH=develop probe)"
check_eq "gate off: a pending validator does not hold the PR pending" "${out}" "$(printf '5\tsuccess')"
out="$(CFGMS_BASE_BRANCH=develop CFGMS_VALIDATOR_GATE=1 probe)"
check_eq "gate live: a pending validator holds the PR pending" "${out}" "$(printf '5\tpending')"
# the host gate file turns it on; CFGMS_VALIDATOR_GATE=0 overrides the file
printf 'live\n' > "${TMP}/gate"
out="$(CFGMS_BASE_BRANCH=develop CFGMS_VALIDATOR_GATE_FILE="${TMP}/gate" probe)"
check_eq "gate file live: a pending validator holds the PR pending" "${out}" "$(printf '5\tpending')"
out="$(CFGMS_BASE_BRANCH=develop CFGMS_VALIDATOR_GATE_FILE="${TMP}/gate" CFGMS_VALIDATOR_GATE=0 probe)"
check_eq "CFGMS_VALIDATOR_GATE=0 overrides the file" "${out}" "$(printf '5\tsuccess')"

# --- slow tick: one gh-usage snapshot, no event line (#172) -------------------
# The real path: the watcher runs pipeline-helper.sh gh-usage snapshot, which
# asks a fake gh for rate_limit and appends one snapshot line.
mkdir -p "${TMP}/snapbin"
cat > "${TMP}/snapbin/gh" <<'GHEOF'
#!/usr/bin/env bash
if [[ "$1 $2" == "api rate_limit" ]]; then
  printf 'rate_limit\n' >> "${SNAP_GH_LOG}"
  printf '%s\n' '{"resources":{"core":{"limit":5000,"used":10,"remaining":4990,"reset":1797442528},"graphql":{"limit":5000,"used":40,"remaining":4960,"reset":1797440666}}}'
  exit 0
fi
exit 1
GHEOF
chmod +x "${TMP}/snapbin/gh"
export SNAP_GH_LOG="${TMP}/snap-gh.log"
: > "${SNAP_GH_LOG}"
rm -rf "${CFGMS_GH_USAGE_DIR}"
out="$(PATH="${TMP}/snapbin:${PATH}" PIPELINE_WATCH_SNAPSHOT_CMD="" PIPELINE_WATCH_QUEUE_CMD="printf ''" slow '')"
check_eq "one slow tick asks gh for rate_limit once" "$(wc -l < "${SNAP_GH_LOG}" | tr -d ' ')" "1"
snap_lines="$(cat "${CFGMS_GH_USAGE_DIR}"/snapshots-*.jsonl 2>/dev/null | wc -l | tr -d ' ')"
check_eq "one slow tick appends one gh-usage snapshot" "${snap_lines}" "1"
check_contains "the snapshot holds the graphql numbers" \
  "$(cat "${CFGMS_GH_USAGE_DIR}"/snapshots-*.jsonl 2>/dev/null)" '"graphql":{"limit":5000,"remaining":4960,"reset":1797440666,"used":40}'
check_not_contains "the snapshot prints no event line" "${out}" "snapshot"
check_not_contains "the snapshot prints no rate_limit line" "${out}" "rate_limit"
# Whatever the snapshot command prints is discarded: it is not an event.
out="$(PIPELINE_WATCH_SNAPSHOT_CMD="printf 'EVENT bogus_snapshot\n'; printf 'snapshot_stderr_marker\n' >&2" \
  PIPELINE_WATCH_QUEUE_CMD="printf ''" slow '')"
check_not_contains "snapshot output never becomes an event line" "${out}" "bogus_snapshot"
check_not_contains "snapshot stderr is discarded too" "${out}" "snapshot_stderr_marker"

# --- held questions and Reeve hand-offs --------------------------------------------
HELD="${CFGMS_MEMORY_DIR}/held"; HAND="${CFGMS_MEMORY_DIR}/areas/shared/handoffs/reeve"
DEC="${CFGMS_CANON_DIR}/decisions"
mkdir -p "${HELD}" "${HAND}" "${DEC}"
held_file() { printf -- '---\nepic: %s\noutcome: %s\n---\nQuestion?\n' "$2" "$3" > "${HELD}/$1"; }
ht2() { bash "${WATCH}" tick-held 2>&1; }

bash "${WATCH}" reset >/dev/null
held_file 2026-12-20-100-old-open.md 100 held
held_file 2026-12-20-100-old-decided.md 100 decided
held_file 2026-12-20-100-old-sent.md 100 sent-back
held_file 2026-12-20-100-old-canon.md 100 held
printf 'Decision for 2026-12-20-100-old-canon.md: yes\n' > "${DEC}/d1.md"
printf 'x\n' > "${HAND}/100-run-a.md"
out="$(ht2)"
check_contains "first run: a held question that is still open is reported" "${out}" "EVENT held_new name=2026-12-20-100-old-open.md"
check_not_contains "first run: a decided file is not reported" "${out}" "old-decided"
check_not_contains "first run: a sent-back file is not reported" "${out}" "old-sent"
check_not_contains "first run: a file that canon names is not reported" "${out}" "old-canon"
check_contains "first run: an existing hand-off is reported (never recorded silently)" "${out}" "EVENT handoff_new name=100-run-a.md"
out="$(ht2)"
check_eq "second tick: the settled files are recorded, nothing is reported again" "${out}" ""

held_file 2026-12-21-100-new-decided.md 100 decided
printf 'x\n' > "${HAND}/100-run-b.md"
out="$(ht2)"
check_contains "after the first run a new held file is reported, open or not" "${out}" "EVENT held_new name=2026-12-21-100-new-decided.md"
check_contains "a new hand-off file is reported once" "${out}" "EVENT handoff_new name=100-run-b.md"
out="$(ht2)"
check_eq "the new files are not reported again" "${out}" ""

printf 'edited\n' >> "${HELD}/2026-12-21-100-new-decided.md"
printf 'edited\n' >> "${HAND}/100-run-b.md"
out="$(ht2)"
check_eq "an edit of a reported file does not report it again" "${out}" ""
rm -f "${HAND}/100-run-b.md"
out="$(ht2)"
check_eq "a removed hand-off file is silent" "${out}" ""
printf 'x\n' > "${HAND}/100-run-b.md"
out="$(ht2)"
check_contains "a hand-off file that came back is reported again" "${out}" "EVENT handoff_new name=100-run-b.md"

# files that are not plain .md files are left out
printf 'x\n' > "${HELD}/notes.txt"
ln -s "${HELD}/2026-12-20-100-old-open.md" "${HELD}/2026-12-22-100-link.md"
mkdir -p "${HAND}/dir.md"
out="$(ht2)"
check_eq "a non-.md file, a link and a folder are not reported" "${out}" ""
rm -f "${HELD}/notes.txt" "${HELD}/2026-12-22-100-link.md"; rmdir "${HAND}/dir.md"

# a held file that cannot be read makes the first run report (when in doubt, report)
bash "${WATCH}" reset >/dev/null
printf 'no front matter\n' > "${HELD}/odd-unparsable.md"
out="$(ht2)"
check_contains "first run: a held file that cannot be parsed is reported" "${out}" "EVENT held_new name=odd-unparsable.md"
check_contains "first run: with it, the epic's decided file is reported too" "${out}" "name=2026-12-20-100-old-decided.md"
rm -f "${HELD}/odd-unparsable.md"

# the hand-off folder does not exist at the first run (the real memory clone)
bash "${WATCH}" reset >/dev/null
mv "${HAND}" "${HAND}.away"
out="$(ht2)"
check_not_contains "no hand-off folder: nothing is reported for it" "${out}" "handoff_new"
check_eq "no hand-off folder: the state file is written, empty" "$(test -f "${PO_CACHE_DIR}/watch/handoff_seen" && echo yes)" "yes"
mv "${HAND}.away" "${HAND}"
rm -f "${HAND}"/*; printf 'x\n' > "${HAND}/100-run-first.md"
out="$(ht2)"
check_contains "the first file in a folder that did not exist is reported" "${out}" "EVENT handoff_new name=100-run-first.md"

# the state is deleted: files are reported again, never recorded silently
bash "${WATCH}" reset >/dev/null
out="$(ht2)"
check_contains "deleted state: a hand-off file is reported again" "${out}" "EVENT handoff_new name=100-run-first.md"

# an unreadable folder keeps its state (a mode-000 folder; skipped for root)
if [[ "$(id -u)" != "0" ]]; then
  chmod 000 "${HELD}" "${HAND}"
  out="$(ht2)"
  check_eq "an unreadable folder reports nothing" "${out}" ""
  chmod 755 "${HELD}" "${HAND}"
  out="$(ht2)"
  check_eq "the folder that comes back reports nothing it already reported" "${out}" ""
fi
# the memory folder itself is missing: nothing is recorded
mv "${CFGMS_MEMORY_DIR}" "${CFGMS_MEMORY_DIR}.away"
bash "${WATCH}" reset >/dev/null
out="$(ht2)"
check_eq "no memory folder: nothing is reported" "${out}" ""
check_eq "no memory folder: no state file is written" "$(test -f "${PO_CACHE_DIR}/watch/held_seen" && echo yes || echo no)" "no"
mv "${CFGMS_MEMORY_DIR}.away" "${CFGMS_MEMORY_DIR}"

# canon folder missing at the first run: held files wait, hand-offs go on
bash "${WATCH}" reset >/dev/null
mv "${DEC}" "${DEC}.away"
out="$(ht2)"
check_not_contains "no canon: held files cannot be told, none is reported" "${out}" "held_new"
check_contains "no canon: hand-offs are still reported" "${out}" "handoff_new"
mv "${DEC}.away" "${DEC}"
out="$(ht2)"
check_contains "canon back: the open question is reported" "${out}" "EVENT held_new name=2026-12-20-100-old-open.md"

# no cut on what is read: the newest of many held files and the last of many decisions count
rm -f "${HELD}"/* "${DEC}"/* "${HAND}"/*
bash "${WATCH}" reset >/dev/null
for i in $(seq -w 1 250); do held_file "2026-12-20-100-f${i}.md" 100 held; printf 'x\n' > "${DEC}/n${i}.md"; done
printf 'Decision for 2026-12-20-100-f250.md\n' > "${DEC}/zz-last.md"
out="$(PIPELINE_WATCH_HELD_LIMIT=1000 ht2)"
check_contains "250 held files: the first is reported" "${out}" "name=2026-12-20-100-f001.md"
check_contains "250 held files: the 249th is reported" "${out}" "name=2026-12-20-100-f249.md"
check_not_contains "a decision past the 200th settles its file" "${out}" "f250.md"
held_file 2026-12-30-100-newest.md 100 held
out="$(PIPELINE_WATCH_HELD_LIMIT=1000 ht2)"
check_eq "the newest held file is the only report" "${out}" "EVENT held_new name=2026-12-30-100-newest.md"

# the per-poll limit: the rest follows in the next poll
rm -f "${HELD}"/* "${DEC}"/* "${HAND}"/*
bash "${WATCH}" reset >/dev/null
ht2 >/dev/null
for i in 1 2 3 4 5; do printf 'x\n' > "${HAND}/h${i}.md"; done
out="$(PIPELINE_WATCH_HELD_LIMIT=2 ht2)"
check_eq "limit 2: two events in the first poll" "$(printf '%s\n' "${out}" | grep -c handoff_new)" "2"
out2="$(PIPELINE_WATCH_HELD_LIMIT=2 ht2)"
out3="$(PIPELINE_WATCH_HELD_LIMIT=2 ht2)"
out4="$(PIPELINE_WATCH_HELD_LIMIT=2 ht2)"
check_eq "limit 2: all five are reported over the polls, none twice" \
  "$(printf '%s\n%s\n%s\n%s\n' "${out}" "${out2}" "${out3}" "${out4}" | grep handoff_new | sort | uniq | wc -l | tr -d ' ')" "5"
check_eq "limit 2: five events in all" \
  "$(printf '%s\n%s\n%s\n%s\n' "${out}" "${out2}" "${out3}" "${out4}" | grep -c handoff_new)" "5"

# the default limit of 20 events per kind in one poll: the rest follows, none twice, none lost
rm -f "${HELD}"/* "${DEC}"/* "${HAND}"/*
bash "${WATCH}" reset >/dev/null
for i in $(seq -w 1 25); do held_file "2026-12-20-100-lim${i}.md" 100 held; printf 'x\n' > "${HAND}/lim${i}.md"; done
p1="$(ht2)"; p2="$(ht2)"; p3="$(ht2)"
check_eq "limit: 20 held events in the first poll" "$(printf '%s\n' "${p1}" | grep -c held_new)" "20"
check_eq "limit: 20 hand-off events in the first poll" "$(printf '%s\n' "${p1}" | grep -c handoff_new)" "20"
check_eq "limit: 5 held events in the second poll" "$(printf '%s\n' "${p2}" | grep -c held_new)" "5"
check_eq "limit: 5 hand-off events in the second poll" "$(printf '%s\n' "${p2}" | grep -c handoff_new)" "5"
check_eq "limit: nothing in the third poll" "${p3}" ""
check_eq "limit: 25 different held events in all" "$(printf '%s\n%s\n' "${p1}" "${p2}" | grep held_new | sort | uniq | wc -l | tr -d ' ')" "25"
check_eq "limit: 25 different hand-off events in all" "$(printf '%s\n%s\n' "${p1}" "${p2}" | grep handoff_new | sort | uniq | wc -l | tr -d ' ')" "25"

# names are data: other characters are cut and the event still names one file
rm -f "${HELD}"/* "${HAND}"/*
bash "${WATCH}" reset >/dev/null
ht2 >/dev/null
held_file $'2026-12-22-100-evil name\x1b[31m.md' 100 held
printf 'x\n' > "${HAND}/$(printf 'bad\tname;$(x).md')"
printf 'x\n' > "${HAND}/a b.md"; printf 'x\n' > "${HAND}/a?b.md"; printf 'x\n' > "${HAND}/a;b.md"
long="$(printf 'L%.0s' $(seq 1 150))"
printf 'x\n' > "${HAND}/${long}1.md"; printf 'x\n' > "${HAND}/${long}2.md"
out="$(ht2)"
check_contains "a held name is sanitised, with a hash" "${out}" "EVENT held_new name=2026-12-22-100-evil?name??31m.md~"
check_contains "a hand-off name is sanitised" "${out}" "EVENT handoff_new name=bad?name???x?.md~"
check_not_contains "no raw escape byte in the output" "${out}" $'\x1b'
check_not_contains "no raw tab in the output" "${out}" $'\t'
check_eq "names that differ only in unsafe characters stay different events" \
  "$(printf '%s\n' "${out}" | grep -E 'name=a[?;b]' | sort | uniq | wc -l | tr -d ' ')" "3"
check_eq "two names over 120 characters stay two events" \
  "$(printf '%s\n' "${out}" | grep -E 'name=L{120}~' | sort | uniq | wc -l | tr -d ' ')" "2"

# fast tick runs the held tick
held_file 2026-12-24-100-fast.md 100 held
out="$(fast "sha-held" '')"
check_contains "the fast tick reports a held question" "${out}" "EVENT held_new name=2026-12-24-100-fast.md"
out="$(bash "${WATCH}" state)"
check_contains "state shows held_seen" "${out}" "held_seen="

# the real watcher start: a file found by the baseline is reported, not dropped
bash "${WATCH}" reset >/dev/null
rm -f "${HELD}"/* "${HAND}"/*
held_file 2026-12-20-100-start-open.md 100 held
held_file 2026-12-20-100-start-decided.md 100 decided
wstart() { PIPELINE_WATCH_SHA_CMD="printf 'sha-w\n'" PIPELINE_WATCH_CONTAINERS_CMD="printf ''" PIPELINE_WATCH_FSM_CMD="printf ''" \
  PIPELINE_WATCH_BOARD_CMD="${TMP}/board.sh" PIPELINE_WATCH_PRS_CMD="printf ''" PIPELINE_WATCH_QUEUE_CMD="printf ''" \
  PIPELINE_WATCH_FAST=1 PIPELINE_WATCH_LIVE_PPID_CMD="echo 99999" timeout 3 bash "${WATCH}" watch 2>&1 || true; }
out="$(wstart)"
check_contains "cold start still asks for a cycle" "${out}" "EVENT full_cycle reason=startup"
check_contains "cold start reports an open held question from the baseline" "${out}" "EVENT held_new name=2026-12-20-100-start-open.md"
check_not_contains "cold start does not report a settled one" "${out}" "start-decided"
out="$(wstart)"
check_not_contains "a restart does not report old files again" "${out}" "held_new"
printf 'x\n' > "${HAND}/200-while-down.md"
out="$(wstart)"
check_contains "a file that came while the watcher was down is reported by the next start" "${out}" "EVENT handoff_new name=200-while-down.md"

# --- the fast tick collects the review runs that ended ----------------------------
# A keyed review's private findings are copied from its outbox at the next
# collect. The fast tick runs the collect, so the copy is made soon after the
# review container ends and not at some later review.
COLLECT_LOG="${TMP}/collect.log"; : > "${COLLECT_LOG}"
out="$(PIPELINE_WATCH_COLLECT_CMD="echo called >> '${COLLECT_LOG}'; printf 'EVENT bogus_collect\n'; printf 'collect_stderr_marker\n' >&2; exit 3" \
  fast "sha-bbb" '')"
check_eq "one fast tick runs the collect once" "$(wc -l < "${COLLECT_LOG}" | tr -d ' ')" "1"
check_not_contains "collect output never becomes an event line" "${out}" "bogus_collect"
check_not_contains "collect stderr is discarded too" "${out}" "collect_stderr_marker"
out="$(PIPELINE_WATCH_COLLECT_CMD="exit 3" fast "sha-ccc" '')"
check_contains "a failing collect does not stop the other events" "${out}" "EVENT merged develop_sha=sha-ccc"
out="$(PIPELINE_WATCH_COLLECT_CMD="echo called >> '${COLLECT_LOG}'" slow '')"
check_eq "a slow tick does not run the collect" "$(wc -l < "${COLLECT_LOG}" | tr -d ' ')" "1"

# The real command: a keyed review that ended with a private findings file
# gets its file copied by the fast tick, with a stand-in container runtime.
RR_BASE="${TMP}/review-records"; RR_BIN="${TMP}/rr-runtime"
cat > "${RR_BIN}" <<'RTEOF'
#!/usr/bin/env bash
case "$1" in ps) echo abc123 ;; inspect) echo "exited 0" ;; esac
RTEOF
chmod +x "${RR_BIN}"
rr_head="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
rr_line="$(CFGMS_REVIEW_RECORD_DIR="${RR_BASE}" python3 "${SCRIPT_DIR}/../review_record.py" start-keyed 4242 "${rr_head}" \
  "0000000000000000000000000000000000000000000000000000000000000000")"
rr_id="${rr_line%% *}"; rr_box="${rr_line#* }"
printf 'A finding, invented.\n' > "${rr_box}/private-findings.md"
printf '{"pr": 4242, "head": "%s", "verdict": "FAIL", "findings": 1}\n' "${rr_head}" > "${rr_box}/verdict.json"
out="$(CFGMS_REVIEW_RECORD_DIR="${RR_BASE}" CFGMS_REVIEW_RECORD_DOCKER="${RR_BIN}" PIPELINE_WATCH_COLLECT_CMD="" \
  fast "sha-ccc" '')"
check_eq "the fast tick copied the private findings of the ended review" \
  "$(cat "${RR_BASE}/private/${rr_id}.md" 2>/dev/null)" "A finding, invented."
check_not_contains "the real collect prints no event" "${out}" "EVENT"
check_eq "the ended review is counted" "$(ls "${RR_BASE}/runs" 2>/dev/null | wc -l | tr -d ' ')" "1"

echo "--------------------------------------"
printf 'ran %d, failed %d\n' "${ran}" "${fail}"
[[ "${fail}" -eq 0 ]] || exit 1
