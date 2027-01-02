#!/usr/bin/env bash
# Hermetic tests for scripts/orc: the orchestrator's host scripts run in a temp cfgms checkout whose
# tooling helpers, podman, gh, make, free, df and sleep are stand-ins. No network, no container.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
source "$HERE/lib-test-runtime.sh"
ORC="$HERE/../orc"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
unset HOURS CAP MAX LOAD_MAX REVIEW_LOAD_MAX CFGMS_BASE_BRANCH
while IFS= read -r v; do unset "$v"; done < <(compgen -e | grep '^CFGMS_ORC_' || true)
export GIT_CONFIG_GLOBAL=/dev/null GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
FAKE="$TMP/bin"; mkdir -p "$FAKE"; export PATH="$FAKE:$PATH"

ran=0; fail=0
ok()  { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad() { ran=$((ran + 1)); fail=$((fail + 1)); printf '  FAIL  %s\n' "$1"; printf '%s\n' "$2" | sed 's/^/        /'; }
has() { if grep -qE -- "$3" <<< "$2"; then ok "$1"; else bad "$1" "want /$3/ in: $2"; fi; }
hasnt() { if grep -qE -- "$3" <<< "$2"; then bad "$1" "unwanted /$3/ in: $2"; else ok "$1"; fi; }
eq() { if [[ "$2" == "$3" ]]; then ok "$1"; else bad "$1" "want '$3' got '$2'"; fi; }

fake() { cat > "$1"; chmod +x "$1"; }
fake "$FAKE/podman" <<'E'
#!/usr/bin/env bash
echo "podman $*" >> "$ORC_T_WORLD/calls"
case "$*" in
  "ps --format {{.Names}}") cat "$ORC_T_WORLD/ps" ;;
  "ps --format {{.Created}}|{{.Names}}") awk '{printf "%03d|%s\n", NR, $0}' "$ORC_T_WORLD/ps" ;;
  "ps --format"*) sed 's/$/ Up/' "$ORC_T_WORLD/ps" ;;
  *State.Pid*) echo 42 ;;
  *CpuShares*) echo 0 ;;
esac
E
# gh: the canned JSON of the first two words (with `api`: the file api.<last path part>) through --jq
fake "$FAKE/gh" <<'E'
#!/usr/bin/env bash
echo "gh $*" >> "$ORC_T_WORLD/calls"
f="$ORC_T_WORLD/gh.$1.$2"; [ "$1" != api ] || { f=${2##*/}; f="$ORC_T_WORLD/gh.api.${f%%\?*}"; }
[ -f "$f" ] || exit 1
q=.; while [ $# -gt 0 ]; do [ "$1" != --jq ] || q=$2; shift; done
exec jq -r "$q" "$f"
E
fake "$FAKE/make" <<'E'
#!/usr/bin/env bash
[ ! -e "$ORC_T_WORLD/make-fails" ]
E
printf '#!/bin/sh\nprintf "h\\nMem: 1 1 1 1 1 %%s\\n" "${FREE_MB:-9000}"\n' | fake "$FAKE/free"
printf '#!/bin/sh\nprintf "h\\n%%s\\n" "${DF:-50}"\n' | fake "$FAKE/df"
# sleep: does not wait; the call after SLEEPS ends the script, so an endless loop ends
fake "$FAKE/sleep" <<'E'
#!/usr/bin/env bash
echo "sleep $1" >> "$ORC_T_WORLD/calls"
/bin/sleep 0.02
[ ! -x "$ORC_T_WORLD/on-sleep" ] || "$ORC_T_WORLD/on-sleep"
[ "$(grep -c '^sleep' "$ORC_T_WORLD/calls")" -le "${SLEEPS:-1}" ] || kill "$PPID"
E

A=$(printf 'a%.0s' {1..40}); RUN=epic-11-20260101T000000Z-abc123
# world: a fresh checkout with stand-in helpers; ORC_T_WORLD is its data folder
world() {
  ORC_T_WORLD="$TMP/w$((ran + fail))-$RANDOM"; export ORC_T_WORLD
  export HOME="$ORC_T_WORLD/home" CFGMS_ORC_REPO="$ORC_T_WORLD/cfgms" CFGMS_GH_USAGE_DIR="$ORC_T_WORLD/usage" CFGMS_ORC_LOADAVG_FILE="$ORC_T_WORLD/load"
  export CFGMS_FSM_RUNS_DIR="$ORC_T_WORLD/runs"
  D="$ORC_T_WORLD/cfgms/.pipeline-scratch/orc"; T="$ORC_T_WORLD/cfgms/.claude/tooling/scripts"; C="$HOME/.config/cfgms"
  mkdir -p "$D" "$T" "$C" "$ORC_T_WORLD/runs/$RUN"; : > "$ORC_T_WORLD/ps"; : > "$ORC_T_WORLD/calls"; : > "$ORC_T_WORLD/runs/$RUN/state.jsonl"; echo "1 2.0 3" > "$ORC_T_WORLD/load"
  git init -q -b main "$ORC_T_WORLD/cfgms"; git -C "$ORC_T_WORLD/cfgms" commit -q --allow-empty -m base
  git clone -q --bare "$ORC_T_WORLD/cfgms" "$ORC_T_WORLD/origin.git"; git -C "$ORC_T_WORLD/cfgms" remote add origin "$ORC_T_WORLD/origin.git"; git -C "$ORC_T_WORLD/cfgms" fetch -q
  echo '[{"event":"merge_group","conclusion":"success","workflowName":"q"}]' > "$ORC_T_WORLD/gh.run.list"
  local s
  for s in po-act.sh agent-dispatch.sh project-queue.sh pipeline-helper.sh pr-review-helper.sh pipeline-watch.sh; do
    fake "$T/$s" <<'E'
#!/usr/bin/env bash
b=${0##*/}; echo "$b $* gate=${CFGMS_AGENT_CAPACITY_GATE:-} ceil=${CFGMS_CPU_LOAD_CEILING_FILE##*/}" >> "$ORC_T_WORLD/calls"
[ ! -x "$ORC_T_WORLD/hook.$b.$1" ] || exec "$ORC_T_WORLD/hook.$b.$1" "$@"
cat "$ORC_T_WORLD/out.$b.$1" 2>/dev/null; exit 0
E
  done
  echo item1 > "$ORC_T_WORLD/out.project-queue.sh.item-for-issue"; echo '{"status":"Ready"}' > "$ORC_T_WORLD/out.project-queue.sh.get-item"
  echo 'PROTECTED:11:no_section' > "$ORC_T_WORLD/out.pipeline-helper.sh.protected-status"
  echo 'DISPATCHED_EPIC:11' > "$ORC_T_WORLD/out.po-act.sh.dispatch"
  printf 'CHECKS_RC:0\nMISSING_COUNT:0\n' > "$ORC_T_WORLD/out.pr-review-helper.sh.pr-checks"
}
# run SCRIPT ARGS...: output in $out, exit code in $rc, the recorded calls in $calls
run() { local s=$1; shift; rc=0; out=$(timeout 60 bash "$ORC/$s" "$@" 2>&1) || rc=$?; calls=$(cat "$ORC_T_WORLD/calls"); }
comment() { jq -n --arg h "$1" --arg v "$2" --arg a "${3:-MEMBER}" '{authorAssociation:$a, body:"<!-- cfgms-acceptance-review -->\n## Acceptance Review — \($v)\nReviewed head: \($h)\n| 1 | finding |"}'; }

echo "orc_scripts.test.sh"

# --- orc-lib ---
world; rc=0; out=$(CFGMS_ORC_REPO="$ORC_T_WORLD" bash "$ORC/ready-not-listed.sh" 2>&1) || rc=$?
eq "a folder that is no cfgms checkout stops the script" "$rc" 2

# --- starts ---
world; printf '# note\n11\n12\n' > "$D/start-list.txt"; SLEEPS=0 run starts.sh
has "starts: dispatches the first entry" "$calls" "po-act.sh dispatch --epic 11 --item-id item1 gate= ceil=cpu-load-ceiling-owner-11"
eq "starts: a started entry leaves the list" "$(cat "$D/start-list.txt")" $'# note\n12'
eq "starts: opens the owner's ceiling file" "$(cat "$C/cpu-load-ceiling-owner-11")" 38
has "starts: small quota for the start" "$calls" "podman update --cpu-quota 80000 .* cfg-owner-11"

world; echo "11@$RUN@$A" > "$D/start-list.txt"; echo x > "$D/fix-11-diagnosis.md"; SLEEPS=0 run starts.sh
has "starts: a fix entry gives run, base and diagnosis" "$calls" "--audit-fix $RUN --audit-base $A --diagnosis-file .*fix-11-diagnosis.md --change-file .*fix-11-change.md"
world; echo "resume:$RUN" > "$D/start-list.txt"; echo FSM_RESUMED:x > "$ORC_T_WORLD/out.po-act.sh.dispatch"; SLEEPS=0 run starts.sh
has "starts: resume" "$calls" "dispatch resume $RUN"
world; echo "resume:epic-11-gone" > "$D/start-list.txt"; SLEEPS=0 run starts.sh
has "starts: a lost run is removed" "$out" "#11 NOT STARTED: run folder epic-11-gone is gone, removed"; eq "starts: list empty after it" "$(cat "$D/start-list.txt")" ""
hasnt "starts: a lost run starts nothing" "$calls" "po-act.sh dispatch"
world; echo "DISPATCH_REFUSED:epic-11:run_resumable:$RUN" > "$ORC_T_WORLD/out.po-act.sh.dispatch"; echo 11 > "$D/start-list.txt"
printf '#!/bin/sh\nif [ "$2" = resume ]; then echo DISPATCH_DEFERRED:x; else cat "$ORC_T_WORLD/out.po-act.sh.dispatch"; fi\n' | fake "$ORC_T_WORLD/hook.po-act.sh.dispatch"; SLEEPS=0 run starts.sh
eq "starts: a resumable run is resumed first; a deferral keeps the entry" "$(cat "$D/start-list.txt")" "resume:$RUN"
world; printf '11\n12\n' > "$D/start-list.txt"; echo "11 99" > "$D/start-not-while.txt"; echo cfg-owner-99 > "$ORC_T_WORLD/ps"; SLEEPS=0 run starts.sh
eq "starts: a clash goes to the end" "$(tr '\n' ' ' < "$D/start-list.txt")" "12 11 "
world; echo 11 > "$D/start-list.txt"; touch "$ORC_T_WORLD/make-fails"; SLEEPS=0 run starts.sh
has "starts: waits while main fails its check" "$out" "NO START, main: the load-length check fails"; hasnt "starts: no dispatch then" "$calls" "po-act.sh dispatch"
world; echo 11 > "$D/start-list.txt"; echo '[{"event":"merge_group","conclusion":"success"},{"event":"push","conclusion":"failure","workflowName":"Scan"}]' > "$ORC_T_WORLD/gh.run.list"; SLEEPS=0 run starts.sh
has "starts: names the failed workflow of main" "$out" "failed on main .*: Scan"
world; echo 11 > "$D/start-list.txt"; echo '[]' > "$ORC_T_WORLD/gh.run.list"; SLEEPS=0 run starts.sh
has "starts: unknown main is not good" "$out" "no passed queue run"
world; echo 11 > "$D/start-list.txt"; echo cfg-owner-1 > "$ORC_T_WORLD/ps"; CAP=1 SLEEPS=0 run starts.sh; hasnt "starts: CAP holds" "$calls" "po-act.sh dispatch"
for v in "FREE_MB=100" "DF=95"; do world; echo 11 > "$D/start-list.txt"; export "${v?}"; SLEEPS=0 run starts.sh; unset "${v%=*}"; hasnt "starts: no room ($v)" "$calls" "po-act.sh dispatch"; done
world; echo 11 > "$D/start-list.txt"; echo '{"status":"Blocked"}' > "$ORC_T_WORLD/out.project-queue.sh.get-item"; SLEEPS=0 run starts.sh; has "starts: not at Ready" "$out" "#11 not at Ready, removed"
world; echo 11 > "$D/start-list.txt"; echo 'PROTECTED:11:pending' > "$ORC_T_WORLD/out.pipeline-helper.sh.protected-status"; SLEEPS=0 run starts.sh; has "starts: protected paths not approved" "$out" "#11 protected paths not approved"
world; echo 11 > "$D/start-list.txt"; exec 5> "$D/.launch.lock"; flock 5; CFGMS_ORC_LAUNCH_WAIT_SECS=0 SLEEPS=0 run starts.sh; exec 5>&-
eq "starts: a busy launch lock keeps the entry" "$(cat "$D/start-list.txt")" 11
world; echo 11 > "$D/start-list.txt"; printf '#!/bin/sh\nexit 75\n' | fake "$ORC_T_WORLD/hook.po-act.sh.dispatch"; SLEEPS=3 run starts.sh
eq "starts: a child that exits 75 is not a busy lock" "$(grep -c 'po-act.sh dispatch' <<< "$calls")" 1
world; printf '11  # later\n' > "$D/start-list.txt"; echo '{"status":"Blocked"}' > "$ORC_T_WORLD/out.project-queue.sh.get-item"; SLEEPS=0 run starts.sh
has "starts: blanks and a comment do not make a fix entry" "$out" "#11 not at Ready, removed"; eq "starts: that line leaves the list" "$(cat "$D/start-list.txt")" ""
world; exec 5> "$D/.starts.lock"; flock 5; run starts.sh; exec 5>&-; eq "starts: one instance" "$rc" 1

# --- ready-not-listed ---
world; echo '[{"issue_num":1,"item_id":"a","title":"A"},{"issue_num":2,"item_id":"b","title":"B"},{"issue_num":3,"item_id":"c","title":"C"}]' > "$ORC_T_WORLD/out.project-queue.sh.list-by-status"
echo 1 > "$D/start-list.txt"; echo "2 later" > "$D/ready-known.txt"; run ready-not-listed.sh; eq "ready-not-listed: only the unknown one" "$out" "NEW READY 3 c C"

# --- autoreview ---
prs() { jq -n --arg h "$A" '[{number:5,headRefOid:$h,headRefName:"feature/epic-11-slice-1",isCrossRepository:false,isDraft:false,mergeStateStatus:"CLEAN"},
  {number:6,headRefOid:$h,headRefName:"feature/epic-11-slice-2",isCrossRepository:true,isDraft:false,mergeStateStatus:"CLEAN"},
  {number:7,headRefOid:$h,headRefName:"feature/story-7",isCrossRepository:false,isDraft:false,mergeStateStatus:"CLEAN"},
  {number:8,headRefOid:$h,headRefName:"feature/epic-11-slice-3",isCrossRepository:false,isDraft:true,mergeStateStatus:"CLEAN"},
  {number:9,headRefOid:$h,headRefName:"feature/epic-11-slice-4",isCrossRepository:false,isDraft:false,mergeStateStatus:"DIRTY"}]' > "$ORC_T_WORLD/gh.pr.list"; }
world; prs; echo REVIEW_DISPATCHED:5:x > "$ORC_T_WORLD/out.agent-dispatch.sh.review-pr"; { comment "$A" PASS; comment "$A" FAIL NONE; } | jq -s '{comments:.}' > "$ORC_T_WORLD/gh.pr.view"; run autoreview.sh
has "autoreview: verdict, not from an outside account" "$out" "VERDICT 5 $A Acceptance Review — PASS"
has "autoreview: review starts with the gate off" "$calls" "agent-dispatch.sh review-pr 5 gate=off"
hasnt "autoreview: no fork, story, draft or conflict" "$calls" "review-pr [6789]"
if [[ -e "$D/reviewed/5-$A" ]]; then ok "autoreview: the head is recorded"; else bad "autoreview: the head is recorded" "$out"; fi
has "autoreview: verdict in the log" "$(cat "$D/autoreview.log")" "VERDICT 5"
: > "$ORC_T_WORLD/calls"; SLEEPS=0 run autoreview.sh; hasnt "autoreview: a reviewed head is not repeated" "$calls" "review-pr"
world; prs; echo REVIEW_DEFERRED:5:validator:missing > "$ORC_T_WORLD/out.agent-dispatch.sh.review-pr"; SLEEPS=0 run autoreview.sh
eq "autoreview: a deferral is not recorded" "$(ls "$D/reviewed")" ""
world; prs; printf 'CHECKS_RC:1\nMISSING_COUNT:0\n' > "$ORC_T_WORLD/out.pr-review-helper.sh.pr-checks"; SLEEPS=0 run autoreview.sh; hasnt "autoreview: not green, no review" "$calls" "agent-dispatch.sh"
world; prs; echo '{"status":"Blocked"}' > "$ORC_T_WORLD/out.project-queue.sh.get-item"; SLEEPS=0 run autoreview.sh
hasnt "autoreview: no review while the epic is Blocked" "$calls" "agent-dispatch.sh"
eq "autoreview: a held head is not recorded" "$(ls "$D/reviewed")" ""
world; prs; : > "$ORC_T_WORLD/out.project-queue.sh.get-item"; SLEEPS=0 run autoreview.sh
hasnt "autoreview: an unread status holds" "$calls" "agent-dispatch.sh"

# --- two-reviews ---
view() { jq -s --arg h "$A" '{state:"OPEN",headRefOid:$h,comments:.}' > "$ORC_T_WORLD/gh.pr.view"; }
hook() { printf '#!/usr/bin/env bash\n%s\n' "$1" | fake "$ORC_T_WORLD/hook.agent-dispatch.sh.review-pr"; }
world; view < /dev/null; comment "$A" "$(echo PASS)" > "$ORC_T_WORLD/one"
hook 'echo REVIEW_DISPATCHED:5; jq --slurpfile c "$ORC_T_WORLD/one" ".comments+=\$c" "$ORC_T_WORLD/gh.pr.view" > "$ORC_T_WORLD/v" && mv "$ORC_T_WORLD/v" "$ORC_T_WORLD/gh.pr.view"'
SLEEPS=5 run two-reviews.sh 5 "$A"; has "two-reviews: both reviews" "$(tr '\n' ' ' <<< "$out")" "review 1: 1 ## Acceptance Review — PASS .*review 2: 2 ## Acceptance Review — PASS"
eq "two-reviews: exactly two starts" "$(grep -c 'agent-dispatch.sh review-pr' <<< "$calls")" 2
world; comment "$A" PASS | view; hook 'echo REVIEW_REFUSED:x'; SLEEPS=5 run two-reviews.sh 5 "$A" --second-only
eq "two-reviews: --second-only starts one" "$(grep -c 'agent-dispatch.sh review-pr' <<< "$calls")" 1
world; comment "$A" FAIL | view; SLEEPS=5 run two-reviews.sh 5 "$A" --second-only; hasnt "two-reviews: no second after a FAIL" "$calls" "agent-dispatch.sh"
world; comment "$A" PASS | view; SLEEPS=3 DF=99 run two-reviews.sh 5 "$A" --second-only; hasnt "two-reviews: no review 2 without room" "$calls" "agent-dispatch.sh"
world; run two-reviews.sh 5 short; eq "two-reviews: needs a full head" "$rc" 2

# --- prtests ---
st() { echo "{\"statuses\":[{\"context\":\"validator\",\"state\":\"$1\"}]}" > "$ORC_T_WORLD/gh.api.status"; }
world; view < /dev/null; echo "5 $A" > "$D/pr-tests.txt"; echo '{"statuses":[]}' > "$ORC_T_WORLD/gh.api.status"; echo VALIDATE_DISPATCHED:5 > "$ORC_T_WORLD/out.agent-dispatch.sh.validate-pr"; run prtests.sh
has "prtests: starts the validator with its own ceiling file" "$calls" "validate-pr 5 --head $A gate= ceil=cpu-load-ceiling-prtests"
has "prtests: DISPATCHED with no container is not a start" "$out" "5 aaaaaaa not started: VALIDATE_DISPATCHED:5"; has "prtests: the line stays" "$(cat "$D/pr-tests.txt")" "^5 "
world; view < /dev/null; echo "5 $A" > "$D/pr-tests.txt"; st success; SLEEPS=0 run prtests.sh; has "prtests: result" "$out" "5 aaaaaaa validator=success"; eq "prtests: done line removed" "$(cat "$D/pr-tests.txt")" ""
world; view < /dev/null; echo "5 $A" > "$D/pr-tests.txt"; st error; printf '#!/bin/sh\necho cfg-validate-pr-5 > "$ORC_T_WORLD/ps"\n' | fake "$ORC_T_WORLD/hook.agent-dispatch.sh.validate-pr"; run prtests.sh
has "prtests: a host error runs again" "$out" "5 aaaaaaa RUNS"; : > "$ORC_T_WORLD/ps"; : > "$ORC_T_WORLD/calls"; SLEEPS=0 run prtests.sh; has "prtests: once only" "$out" "validator=error"
world; view < /dev/null; echo "5 ${A//a/b}" > "$D/pr-tests.txt"; echo '{"statuses":[]}' > "$ORC_T_WORLD/gh.api.status"; SLEEPS=0 run prtests.sh; has "prtests: moved head removed" "$out" "head moved, removed"
world; view < /dev/null; echo "5 $A" > "$D/pr-tests.txt"; echo '{"statuses":[]}' > "$ORC_T_WORLD/gh.api.status"; echo cfg-validate-x > "$ORC_T_WORLD/ps"; MAX=1 SLEEPS=0 run prtests.sh; hasnt "prtests: MAX holds" "$calls" "validate-pr"

# --- balance ---
cgroups() { export CFGMS_ORC_PROC_DIR="$ORC_T_WORLD/proc" CFGMS_ORC_CGROUP_DIR="$ORC_T_WORLD/cg"; mkdir -p "$ORC_T_WORLD/proc/42" "$ORC_T_WORLD/cg/x"; echo 0::/x/container > "$ORC_T_WORLD/proc/42/cgroup"; echo "max 100000" > "$ORC_T_WORLD/cg/x/cpu.max"; echo 100 > "$ORC_T_WORLD/cg/x/cpu.weight"; }
world; cgroups; printf 'cfg-owner-11\nother\n' > "$ORC_T_WORLD/ps"; SLEEPS=0 run balance.sh
has "balance: quota with no validator" "$calls" "update --cpu-quota 250000 --cpu-period 100000 --cpu-shares 256 cfg-owner-11"
hasnt "balance: other containers untouched" "$calls" "update.* other"; eq "balance: ceiling just above the load" "$(cat "$C/cpu-load-ceiling")" 5
if compgen -G "$C/*[*]*" > /dev/null; then bad "balance: no file named *" "$(ls "$C")"; else ok "balance: no file named *"; fi
world; cgroups; { echo cfg-owner-11; for i in 1 2 3 4 5 6 7; do echo "cfg-validate-epic-$i-v1"; done; } > "$ORC_T_WORLD/ps"; echo 'cfg-validate-epic-7-* 40000' > "$D/prio-tests.txt"; SLEEPS=0 run balance.sh
has "balance: quota with many validators" "$calls" "--cpu-quota 60000 .*cfg-owner-11"; eq "balance: low ceiling with many" "$(cat "$C/cpu-load-ceiling")" 10
has "balance: an old test goes first" "$calls" "--cpu-shares 8192 cfg-validate-epic-4-v1"; hasnt "balance: a young one does not" "$calls" "8192 cfg-validate-epic-[56]-v1"
has "balance: shares from prio-tests.txt" "$calls" "--cpu-shares 40000 cfg-validate-epic-7-v1"
world; cgroups; printf 'cfg-owner-1\ncfg-owner-2\ncfg-validate-epic-1-v1\ncfg-validate-epic-2-v1\n' > "$ORC_T_WORLD/ps"; echo "repair 1 the broken gate" > "$D/red-main"; touch "$C/cpu-load-ceiling-owner-1" "$C/cpu-load-ceiling-owner-2"; SLEEPS=0 run balance.sh
eq "balance: red main holds all but the repair" "$(cat "$C"/cpu-load-ceiling{,-owner-1,-owner-2,-starts} | tr '\n' ' ')" "1 60 1 60 "
has "balance: the repair owner gets CPU" "$calls" "--cpu-quota 600000 .*--cpu-shares 4096 cfg-owner-1"
has "balance: the repair test gets CPU" "$calls" "--cpu-shares 40000 cfg-validate-epic-1-v1"; has "balance: a lost test gets little" "$calls" "--cpu-shares 512 cfg-validate-epic-2-v1"

# --- owner-asks, wait-event ---
notes() { mkdir -p "$ORC_T_WORLD/cfgms-memory/areas/x/epics/11"; }
world; notes; touch "$ORC_T_WORLD/cfgms-memory/areas/x/epics/11/owner-to-orc-1.md"; echo "WAITING for orc: rebase" > "$ORC_T_WORLD/cfgms-memory/areas/x/epics/11/state.md"; run owner-asks.sh
has "owner-asks: file and line" "$(tr '\n' ' ' <<< "$out")" "FILE .*owner-to-orc-1.md .*state.md \| WAITING for orc: rebase"; run owner-asks.sh; eq "owner-asks: each once" "$out" ""
watch() { printf '#!/bin/sh\n%s\nexec /bin/sleep 30\n' "$1" | fake "$ORC_T_WORLD/hook.pipeline-watch.sh.watch"; }
world; watch 'echo "EVENT container_exited state=REPORT"'; printf '#!/bin/sh\n/bin/sleep 0.3\n' | fake "$ORC_T_WORLD/on-sleep"; SLEEPS=9 run wait-event.sh; has "wait-event: wakes for a finished run" "$out" "state=REPORT"
upstream() { git clone -q "$ORC_T_WORLD/origin.git" "$ORC_T_WORLD/up"; git -C "$ORC_T_WORLD/up" commit -q --allow-empty -m "$1"; git -C "$ORC_T_WORLD/up" push -q origin HEAD:main; printf '#!/bin/sh\ngit fetch -q\n' | fake "$ORC_T_WORLD/hook.po-act.sh.sync"; echo REPAIR_NOTE_NONE > "$ORC_T_WORLD/out.po-act.sh.repair-note"; }
world; watch 'echo "EVENT merged"'; git -C "$ORC_T_WORLD/cfgms" rev-parse HEAD > "$D/last-merge"; upstream "x: slice (Issue #11) (#5)"; printf '#!/bin/sh\n/bin/sleep 0.3\n' | fake "$ORC_T_WORLD/on-sleep"
SLEEPS=2 run wait-event.sh; has "wait-event: a slice merge is handled" "$calls" "po-act.sh repair-note 11 5"; hasnt "wait-event: and does not wake" "$out" "^MERGED"; eq "wait-event: merge point moved" "$(cat "$D/last-merge")" "$(git -C "$ORC_T_WORLD/up" rev-parse HEAD)"
world; watch 'echo "EVENT merged"'; git -C "$ORC_T_WORLD/cfgms" rev-parse HEAD > "$D/last-merge"; echo 11 > "$D/wake-on-merge.txt"; upstream "x: slice (Issue #11) (#5)"; printf '#!/bin/sh\n/bin/sleep 0.3\n' | fake "$ORC_T_WORLD/on-sleep"
SLEEPS=9 run wait-event.sh; has "wait-event: wakes for a listed epic" "$out" "^MERGED .*#11"
world; watch 'exit 0'; SLEEPS=99 run wait-event.sh; has "wait-event: says that the watcher ended" "$out" WATCHER_ENDED
world; watch ''; notes; SLEEPS=99 DF=50 run wait-event.sh; has "wait-event: disk low after a cleanup" "$out" "DISK_LOW"; has "wait-event: cleanup ran" "$calls" "agent-dispatch.sh cleanup-stale gate= "

# --- test-complete-facts ---
world; echo "{\"headRefOid\":\"$A\",\"mergeCommit\":{\"oid\":\"$A\"}}" > "$ORC_T_WORLD/gh.pr.view"; st success; echo '{"check_runs":[{"name":"fleet-e2e-tests","id":7,"conclusion":"success"},{"name":"other","id":8,"conclusion":"success"}]}' > "$ORC_T_WORLD/gh.api.check-runs"
run test-complete-facts.sh 5; has "facts: validator" "$out" "PR 5: validator on the head aaaaaaaaa: success"; has "facts: job" "$out" "fleet-e2e-tests: job 7, success"; hasnt "facts: only the named jobs" "$out" "job 8"
echo '{"headRefOid":"x","mergeCommit":null}' > "$ORC_T_WORLD/gh.pr.view"; run test-complete-facts.sh 5; has "facts: not merged gives no facts" "$out" "PR 5: not merged"

# --- audit-done ---
audit() { mkdir -p "$ORC_T_WORLD/cfgms/.pipeline-scratch/audit"; echo "run $RUN $3" > "$ORC_T_WORLD/cfgms/.pipeline-scratch/audit/context-11.md"
  jq -n --arg v "$1" --arg m "$2" --arg b "$A" '{results:[{epic:11,verdict:$v,mode:$m,gaps:(if $v=="COMPLETE" then [] else ["g1"] end),handoffs:[],gapScope:"in",baseSha:$b,closeoutComment:"done"}]}|{result:tojson}' > "$ORC_T_WORLD/o.json"; { echo "noise {"; cat "$ORC_T_WORLD/o.json"; } > "$ORC_T_WORLD/o"
  echo "AUDIT_CLOSED:11:COMPLETE" > "$ORC_T_WORLD/out.po-act.sh.audit-close"; }
adone() { rc=0; out=$(cd / && python3 "$ORC/audit-done.py" "$ORC_T_WORLD/o" "$@" 2>&1) || rc=$?; calls=$(cat "$ORC_T_WORLD/calls"); }
world; audit COMPLETE full ""; adone; has "audit-done: closes a COMPLETE" "$calls" "audit-close 11 --verdict COMPLETE --expect-run $RUN .*--mode full --base $A"; eq "audit-done: closeout file" "$(cat "$D/closeout-11.md")" "done"
world; audit INCOMPLETE full ""; adone; has "audit-done: prints the gaps" "$out" "GAP g1"; hasnt "audit-done: no close with gaps" "$calls" audit-close
world; audit COMPLETE full "1234-0a1b2c3d 1235-0a1b2c3d"; adone; has "audit-done: stops on open findings" "$out" "STOP: findings to repair 1234-0a1b2c3d,1235-0a1b2c3d"
echo evidence > "$D/closeout-11.md"; adone --repaired=1234-0a1b2c3d --listed=1235-0a1b2c3d; has "audit-done: passes repaired and listed on" "$calls" "--repaired 1234-0a1b2c3d --listed 1235-0a1b2c3d"; eq "audit-done: keeps the evidence" "$(cat "$D/closeout-11.md")" evidence
world; audit COMPLETE full "repair_unknown"; adone; has "audit-done: stops on an unreadable list" "$out" "STOP: the list"; hasnt "audit-done: no close then" "$calls" audit-close
world; audit COMPLETE incremental ""; adone --full; has "audit-done: --full needs a full audit" "$out" "STOP: --full"; hasnt "audit-done: no close then either" "$calls" audit-close
world; audit COMPLETE full ""; echo "AUDIT_CONTEXT:11:f:mode=full:why=-" > "$ORC_T_WORLD/out.po-act.sh.audit-context"
printf '#!/bin/sh\ncase "$*" in *incremental*) echo AUDIT_CLOSE_REFUSED:11:complete_needs_full_audit; exit 3;; esac; echo AUDIT_CLOSED:11\n' | fake "$ORC_T_WORLD/hook.po-act.sh.audit-close"; adone --full
has "audit-done: --full order" "$(grep -oE 'mode incremental|audit-context 11|mode full' <<< "$calls" | tr '\n' ',')" "^mode incremental,audit-context 11,mode full,$"; has "audit-done: --full closes" "$out" "AUDIT_CLOSED:11"
echo "AUDIT_CONTEXT:11:f:mode=incremental:why=-" > "$ORC_T_WORLD/out.po-act.sh.audit-context"; adone --full; has "audit-done: --full stops without a full record" "$out" "recorded no full audit"
echo "nothing" > "$ORC_T_WORLD/o"; adone; has "audit-done: no result" "$out" NO_RESULT

echo
if [[ $fail -eq 0 ]]; then echo "orc_scripts.test.sh: PASS ($ran checks)"; else echo "orc_scripts.test.sh: FAIL ($fail/$ran failed)"; exit 1; fi
