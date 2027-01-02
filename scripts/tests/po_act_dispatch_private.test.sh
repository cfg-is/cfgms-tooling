#!/usr/bin/env bash
# Behavioural test for `po-act.sh dispatch --private <ITEM_ID>`: the start of
# an owner run for a Ready private item (EPIC-DESIGN.md §9a).
#
#   - the start refuses while agent-dispatch.sh has no keyed slice review
#     (the capability line), before it reads the board;
#   - a board without the WorkKey field refuses with a clear text and
#     creates nothing;
#   - an empty WorkKey gets a new token under the item's hashed mutex
#     lease; the run starts with `run epic <N> --private-token <T>` and the
#     `w-<T>` lease;
#   - two starts, a crash between the steps, and a person who edits or
#     clears WorkKey;
#   - no output, log or lease key holds the item's title, body or ID where
#     it would become public.
#
# Hermetic: lib-fsm-launch.sh provides the image gate and the supervisor
# stand-in; this file adds a project-queue.sh stand-in for one private item
# with a WorkKey field, and a pipeline-helper.sh stand-in whose leases are
# files (and which refuses a lease key like the real one, through
# lib/private-range.sh). gh is not on the path for any call. No GitHub call.
set -euo pipefail
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
export CFGMS_NO_TSS_REEXEC=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TOOLS="$(cd "${SCRIPT_DIR}/.." && pwd)"
POACT="${TOOLS}/po-act.sh"
WORKKEY="${TOOLS}/fsm/workkey.py"
# shellcheck source=lib-fsm-launch.sh
source "${SCRIPT_DIR}/lib-fsm-launch.sh"

fail=0; ran=0
ok()   { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad()  { ran=$((ran + 1)); fail=$((fail + 1)); printf '  FAIL  %s\n        %s\n' "$1" "${2:-}"; }
check_eq() {
  if [[ "$2" == "$3" ]]; then ok "$1"; else bad "$1" "want: ${3}  actual: ${2}"; fi
}
check_contains() {
  if [[ "$2" == *"$3"* ]]; then ok "$1"; else bad "$1" "want substring: ${3}  actual: ${2}"; fi
}
check_not_contains() {
  if [[ "$2" != *"$3"* ]]; then ok "$1"; else bad "$1" "must NOT contain: ${3}"; fi
}

echo ""
echo "po_act_dispatch_private.test.sh"
echo "-------------------------------"

SANDBOX="$(mktemp -d)"
trap 'rm -rf "$SANDBOX"' EXIT
fsm_launch_fakes "$SANDBOX"
export CFGMS_MEMORY_GIT_DIR="${SANDBOX}/notes-git" CFGMS_MEMORY_STATE_DIR="${SANDBOX}/notes-state"
mkdir -p "${SANDBOX}/canon" "${SANDBOX}/memory" "${SANDBOX}/leases"

ITEM="PVTI_privitem01"
OTHER="PVTI_privitem02"
SECRET_TITLE="TITLE-SECRET-q7"
SECRET_BODY="BODY-SECRET-z3"
MUTEX="$(python3 "$WORKKEY" item-lease wkey "$ITEM")"
PRIV_BODY=$'<!-- private-security-draft -->\n'"${SECRET_BODY}"$'\n## Dependencies\nNone\n'

# The reviewer side: a stand-in agent-dispatch.sh with or without the line.
printf '#!/usr/bin/env bash\n# cfgms-capability: keyed-slice-review\n' > "${SANDBOX}/dispatch-ready.sh"
printf '#!/usr/bin/env bash\n# no keyed review yet\n' > "${SANDBOX}/dispatch-old.sh"

# The private item. WorkKey in <sandbox>/wk-<item> (no file: empty); no
# WorkKey field on the board with FAKE_NO_FIELD=1. FAKE_SET_OTHER: a second
# writer that sets another value right after this start's write.
# FAKE_TITLE2: the title from the 2nd read of the item on. FAKE_WK2: the
# WorkKey that get-work-key answers from its 2nd read on (a person edits the
# key between the first read and the read under the run lease).
cat > "${SANDBOX}/priv-pq.sh" <<'EOF'
#!/usr/bin/env bash
d="${FSM_LAUNCH_FAKES_DIR}"
printf 'project-queue %s\n' "$*" >> "$d/pq.log"
wk() { cat "$d/wk-$1" 2>/dev/null || true; }
case "$1" in
  get-item)
    [[ "$2" == "$FAKE_ITEM" ]] || exit 1
    reads=$(( $(cat "$d/item-reads" 2>/dev/null || echo 0) + 1 )); printf '%s\n' "$reads" > "$d/item-reads"
    FAKE_READS="$reads" WK="$(wk "$2")" python3 -c '
import json, os
title = os.environ["FAKE_TITLE"]
if int(os.environ["FAKE_READS"]) >= 2 and os.environ.get("FAKE_TITLE2"):
    title = os.environ["FAKE_TITLE2"]
print(json.dumps({"item_id": os.environ["FAKE_ITEM"], "issue_num": None,
                  "status": os.environ.get("FAKE_STATUS", "Ready"), "title": title,
                  "body": os.environ.get("FAKE_PQ_BODY", ""),
                  "fields": {"WorkKey": os.environ["WK"]}}))'
    ;;
  get-work-key)
    [[ "${FAKE_NO_FIELD:-0}" == 1 ]] && { echo "Error: the project has no WorkKey text field" >&2; exit 4; }
    wreads=$(( $(cat "$d/wk-reads" 2>/dev/null || echo 0) + 1 )); printf '%s\n' "$wreads" > "$d/wk-reads"
    if [[ -n "${FAKE_WK2:-}" && "$wreads" -ge 2 ]]; then echo "WORKKEY:${FAKE_WK2}"; exit 0; fi
    echo "WORKKEY:$(wk "$2")" ;;
  set-work-key)
    [[ "${FAKE_NO_FIELD:-0}" == 1 ]] && exit 4
    printf '%s' "$3" > "$d/wk-$2"
    [[ -n "${FAKE_SET_OTHER:-}" ]] && printf '%s' "$FAKE_SET_OTHER" > "$d/wk-$2"
    echo "WORKKEY_SET:$3" ;;
  list-work-keys)
    [[ "${FAKE_NO_FIELD:-0}" == 1 ]] && exit 4
    ITEM_WK="$(wk "$FAKE_ITEM")" python3 -c '
import json, os
rows = [{"item_id": os.environ["FAKE_ITEM"], "work_key": os.environ["ITEM_WK"]}]
rows += json.loads(os.environ.get("FAKE_OTHER_KEYS", "[]"))
print(json.dumps(rows))' ;;
  update-field) echo OK ;;
  *) echo OK ;;
esac
EOF
chmod +x "${SANDBOX}/priv-pq.sh"

# Leases as files <sandbox>/leases/<key> = "<holder> <exp>"; the key rule of
# the real lease-acquire (lib/private-range.sh).
cat > "${SANDBOX}/priv-helper.sh" <<EOF
#!/usr/bin/env bash
source "${TOOLS}/lib/private-range.sh"
d="${SANDBOX}"
printf '%s\n' "\$*" >> "\$d/helper.log"
me="\${CFGMS_HOST_ID:-host-a}"
now=\$(date +%s)
f="\$d/leases/\${2:-none}"
case "\$1" in
  lease-acquire)
    if why=\$(private_lease_key_refused "\$2"); then echo "ACQUIRE_REFUSED:\$why"; exit 3; fi
    if [[ -f "\$f" ]]; then
      read -r holder exp < "\$f"
      if (( exp > now )); then echo "HELD:\$2:\$holder:exp=\$exp"; exit 1; fi
      echo "\$me \$(( now + \${3:-3600} ))" > "\$f"; echo "RECLAIMED:\$2:\$me (was \$holder)"; exit 0
    fi
    echo "\$me \$(( now + \${3:-3600} ))" > "\$f"; echo "ACQUIRED:\$2:\$me:exp=0"; exit 0 ;;
  lease-release) rm -f "\$f"; echo "RELEASED:\$2" ;;
  lease-status)
    [[ -f "\$f" ]] || { echo "FREE:\$2"; exit 0; }
    read -r holder exp < "\$f"
    expired=false; (( exp > now )) || expired=true
    echo "HELD:\$2:\$holder:exp=\$exp:expired=\$expired" ;;
  *) echo "UNEXPECTED_HELPER_CALL:\$1" >&2; exit 9 ;;
esac
EOF
chmod +x "${SANDBOX}/priv-helper.sh"

# gh must not run.
printf '#!/bin/sh\necho "GH_CALLED: $*" >> "%s/gh.log"\nexit 1\n' "$SANDBOX" > "${SANDBOX}/bin/gh"
chmod +x "${SANDBOX}/bin/gh"

reset_board() {  # a clean board, no runs, no leases, empty WorkKey
  rm -rf "${SANDBOX}/runs" "${SANDBOX}/leases"; mkdir -p "${SANDBOX}/runs" "${SANDBOX}/leases"
  rm -f "${SANDBOX}"/wk-* "${SANDBOX}/item-reads"
  : > "${SANDBOX}/supervisor.log"; : > "${SANDBOX}/helper.log"; : > "${SANDBOX}/pq.log"
}
run_private() {  # run_private <item id> [more args]
  rm -f "${SANDBOX}/item-reads" "${SANDBOX}/wk-reads"
  PATH="${SANDBOX}/bin:${PATH}" \
  CFGMS_TEST_PIPELINE_HELPER="${SANDBOX}/priv-helper.sh" \
  CFGMS_TEST_PROJECT_QUEUE="${SANDBOX}/priv-pq.sh" \
  CFGMS_TEST_DISPATCH="${TEST_DISPATCH:-${SANDBOX}/dispatch-ready.sh}" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" \
  CFGMS_AGENT_CAPACITY_GATE=off CFGMS_PO_HOST_CAPS=linux \
  CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" \
  CFGMS_HOST_ID="${HOST:-host-a}" \
  FAKE_ITEM="$ITEM" FAKE_TITLE="$SECRET_TITLE" FAKE_PQ_BODY="${BODY:-$PRIV_BODY}" \
  PO_CACHE_DIR="${SANDBOX}/po-cache" \
  bash "$POACT" dispatch --private "$@" 2>&1
}
wk_of() { cat "${SANDBOX}/wk-$1" 2>/dev/null || true; }
fake_run() {  # fake_run <token>: an ended run of this host for the item
  FAKE_T="$1" FAKE_I="$ITEM" python3 "${SCRIPT_DIR}/fsm_fakes/ended_private_run.py"
}
no_secret() {  # no_secret <desc> <text>
  check_not_contains "$1: no title" "$2" "$SECRET_TITLE"
  check_not_contains "$1: no body" "$2" "$SECRET_BODY"
}

printf '\n== P1: the start refuses while the reviewer side is not there ==\n'
reset_board
rc=0; out=$(TEST_DISPATCH="${SANDBOX}/dispatch-old.sh" run_private "$ITEM") || rc=$?
check_eq "P1: exits 3" "$rc" "3"
check_contains "P1: says why" "$out" "DISPATCH_REFUSED:private-${ITEM}:private_review_not_ready"
check_eq "P1: the board is not read" "$(cat "${SANDBOX}/pq.log")" ""
check_eq "P1: no lease" "$(cat "${SANDBOX}/helper.log")" ""
check_eq "P1: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""

printf '\n== P2: a board with no WorkKey field: a clear refusal, nothing made ==\n'
reset_board
rc=0; out=$(FAKE_NO_FIELD=1 run_private "$ITEM") || rc=$?
check_eq "P2: exits 3" "$rc" "3"
check_contains "P2: names the field" "$out" "DISPATCH_REFUSED:private-${ITEM}:work_key_field_missing"
check_contains "P2: says a person adds it" "$out" "a person adds it once"
check_eq "P2: no WorkKey write" "$(grep -c 'set-work-key' "${SANDBOX}/pq.log" || true)" "0"
check_eq "P2: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""

printf '\n== P3: an empty WorkKey gets a token; the run starts keyed by it ==\n'
reset_board
rc=0; out=$(run_private "$ITEM") || rc=$?
check_eq "P3: exits 0" "$rc" "0"
T="$(wk_of "$ITEM")"
check_eq "P3: WorkKey holds a token" "$(printf '%s' "$T" | grep -cE '^[a-z2-7]{8}$' || true)" "1"
N="$(python3 "$WORKKEY" number-of "$T")"
check_contains "P3: WORK_KEY_SET" "$out" "WORK_KEY_SET:${ITEM}:${T}"
check_contains "P3: DISPATCHED_PRIVATE" "$out" "DISPATCHED_PRIVATE:${ITEM}:${T}"
check_eq "P3: the supervisor runs the private epic" "$(cat "${SANDBOX}/supervisor.log")" \
  "run epic ${N} --lease-key w-${T} --lease-handoff --detach --item-id ${ITEM} --private-token ${T} --canon-dir ${SANDBOX}/canon --memory-dir ${SANDBOX}/memory"
helper_log="$(cat "${SANDBOX}/helper.log")"
order="$(grep -E '^lease-(acquire|release)' "${SANDBOX}/helper.log" | cut -d' ' -f1-2 | tr '\n' '|')"
check_eq "P3: mutex, release, then the run lease" "$order" \
  "lease-acquire ${MUTEX}|lease-release ${MUTEX}|lease-acquire w-${T}|"
check_not_contains "P3: no lease key names the item" "$helper_log" "PVTI_"
check_eq "P3: the run lease is held (handed to the run)" "$(test -f "${SANDBOX}/leases/w-${T}" && echo held)" "held"
check_eq "P3: the mutex is free" "$(test -f "${SANDBOX}/leases/${MUTEX}" && echo held || echo free)" "free"
no_secret "P3 output" "$out"
no_secret "P3 run index" "$(cat "${SANDBOX}"/runs/*/run.json 2>/dev/null; cat "${SANDBOX}"/runs/launch-logs/* 2>/dev/null)"
check_eq "P3: no gh call" "$(cat "${SANDBOX}/gh.log" 2>/dev/null || true)" ""

printf '\n== P4: a second start of the same item does not start a second run ==\n'
rc=0; out=$(HOST=host-b run_private "$ITEM") || rc=$?
check_eq "P4: exits 0 (a skip)" "$rc" "0"
check_contains "P4: skipped" "$out" "DISPATCH_SKIPPED:private-${ITEM}"
check_eq "P4: still one supervisor run" "$(wc -l < "${SANDBOX}/supervisor.log" | tr -d ' ')" "1"
check_eq "P4: the WorkKey is unchanged" "$(wk_of "$ITEM")" "$T"
# The other host with no local run: the run lease w-T stops it.
mv "${SANDBOX}/runs" "${SANDBOX}/runs-host-a"; mkdir -p "${SANDBOX}/runs"
rc=0; out=$(HOST=host-b run_private "$ITEM") || rc=$?
check_contains "P4: another host is stopped by the run lease" "$out" "DISPATCH_SKIPPED:private-${ITEM}:lease_held"
check_eq "P4: still one supervisor run (2)" "$(wc -l < "${SANDBOX}/supervisor.log" | tr -d ' ')" "1"
rm -rf "${SANDBOX}/runs"; mv "${SANDBOX}/runs-host-a" "${SANDBOX}/runs"

printf '\n== P5: two hosts make the key at the same time: one at a time ==\n'
reset_board
echo "host-b $(( $(date +%s) + 600 ))" > "${SANDBOX}/leases/${MUTEX}"
rc=0; out=$(run_private "$ITEM") || rc=$?
check_eq "P5: exits 0 (a skip)" "$rc" "0"
check_contains "P5: the mutex is held" "$out" "DISPATCH_SKIPPED:private-${ITEM}:lease_held"
check_eq "P5: no WorkKey write" "$(grep -c 'set-work-key' "${SANDBOX}/pq.log" || true)" "0"
# The other host wrote its key and released the mutex: this start uses it.
rm -f "${SANDBOX}/leases/${MUTEX}"; printf 'k7m2q7xa' > "${SANDBOX}/wk-${ITEM}"
rc=0; out=$(run_private "$ITEM") || rc=$?
check_contains "P5: the key of the other host is used" "$out" "DISPATCHED_PRIVATE:${ITEM}:k7m2q7xa"
check_eq "P5: no second key" "$(grep -c 'set-work-key' "${SANDBOX}/pq.log" || true)" "0"
# A writer that changes the key right after this start wrote it.
reset_board
rc=0; out=$(FAKE_SET_OTHER=abcdefgh run_private "$ITEM") || rc=$?
check_eq "P5: a changed key after the write: exits 3" "$rc" "3"
check_contains "P5: work_key_changed" "$out" "DISPATCH_REFUSED:private-${ITEM}:work_key_changed"
check_eq "P5: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""
check_eq "P5: the mutex is free again" "$(ls "${SANDBOX}/leases")" ""

printf '\n== P6: a crash between the steps ==\n'
# a. after the mutex, before the WorkKey write: the mutex lease expires
reset_board
echo "host-a $(( $(date +%s) - 5 ))" > "${SANDBOX}/leases/${MUTEX}"
rc=0; out=$(run_private "$ITEM") || rc=$?
check_eq "P6a: exits 0" "$rc" "0"
check_contains "P6a: starts after the expired mutex" "$out" "DISPATCHED_PRIVATE:${ITEM}:"
# b. after the WorkKey write, before the run lease: the key stays, no new one
reset_board
printf 'k7m2q7xa' > "${SANDBOX}/wk-${ITEM}"
rc=0; out=$(run_private "$ITEM") || rc=$?
check_contains "P6b: the written key is used" "$out" "DISPATCHED_PRIVATE:${ITEM}:k7m2q7xa"
check_eq "P6b: no mutex taken" "$(grep -c "lease-acquire ${MUTEX}" "${SANDBOX}/helper.log" || true)" "0"
# c. after the run lease, before the run: the lease expires, the start goes on
reset_board
printf 'k7m2q7xa' > "${SANDBOX}/wk-${ITEM}"
echo "host-a $(( $(date +%s) - 5 ))" > "${SANDBOX}/leases/w-k7m2q7xa"
rc=0; out=$(run_private "$ITEM") || rc=$?
check_contains "P6c: starts after the expired run lease" "$out" "DISPATCHED_PRIVATE:${ITEM}:k7m2q7xa"
# d. a run lease not expired: skipped, the key stays
reset_board
printf 'k7m2q7xa' > "${SANDBOX}/wk-${ITEM}"
echo "host-a $(( $(date +%s) + 600 ))" > "${SANDBOX}/leases/w-k7m2q7xa"
rc=0; out=$(run_private "$ITEM") || rc=$?
check_contains "P6d: a live run lease: skipped" "$out" "DISPATCH_SKIPPED:private-${ITEM}:lease_held"
check_eq "P6d: the key stays" "$(wk_of "$ITEM")" "k7m2q7xa"

printf '\n== P7: a person edits or clears WorkKey ==\n'
reset_board
fake_run k7m2q7xa
printf 'abcdefgh' > "${SANDBOX}/wk-${ITEM}"
rc=0; out=$(run_private "$ITEM") || rc=$?
check_eq "P7: an edited key after a run: exits 3" "$rc" "3"
check_contains "P7: work_key_changed" "$out" "DISPATCH_REFUSED:private-${ITEM}:work_key_changed"
rm -f "${SANDBOX}/wk-${ITEM}"
rc=0; out=$(run_private "$ITEM") || rc=$?
check_contains "P7: a cleared key after a run" "$out" "DISPATCH_REFUSED:private-${ITEM}:work_key_cleared"
check_eq "P7: no new key is written over a cleared one" "$(grep -c 'set-work-key' "${SANDBOX}/pq.log" || true)" "0"
reset_board
printf 'NOT A KEY' > "${SANDBOX}/wk-${ITEM}"
rc=0; out=$(run_private "$ITEM") || rc=$?
check_contains "P7: a value that is no token" "$out" "DISPATCH_REFUSED:private-${ITEM}:work_key_invalid"
# the shape check of the first read refuses it (not a later step)
check_contains "P7: refused at the first WorkKey read" "$out" \
  "work_key_invalid (the WorkKey field holds no public token: a person corrects or clears it)"
check_not_contains "P7: the value is not printed" "$out" "NOT A KEY"
# the key changes after the board check, before the read under the run lease
reset_board
printf 'k7m2q7xa' > "${SANDBOX}/wk-${ITEM}"
rc=0; out=$(FAKE_WK2=abcdefgh run_private "$ITEM") || rc=$?
check_eq "P7: a key edited before the run lease: exits 3" "$rc" "3"
check_contains "P7: read again under the run lease" "$out" "DISPATCH_REFUSED:private-${ITEM}:work_key_changed"
check_contains "P7: the run lease was taken" "$(cat "${SANDBOX}/helper.log")" "lease-acquire w-k7m2q7xa"
check_eq "P7: the run lease is free again" "$(ls "${SANDBOX}/leases")" ""
check_eq "P7: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""
reset_board
printf 'k7m2q7xa' > "${SANDBOX}/wk-${ITEM}"
rc=0; out=$(FAKE_OTHER_KEYS="[{\"item_id\": \"${OTHER}\", \"work_key\": \"k7m2q7xa\"}]" run_private "$ITEM") || rc=$?
check_contains "P7: another item with the same key" "$out" "DISPATCH_REFUSED:private-${ITEM}:work_key_collision"
reset_board
rc=0; out=$(FAKE_TITLE2="${SECRET_TITLE}-edited" run_private "$ITEM") || rc=$?
check_contains "P7: the item changed after the first read" "$out" "DISPATCH_REFUSED:private-${ITEM}:item_changed"
check_eq "P7: the run lease is given back" "$(ls "${SANDBOX}/leases")" ""
no_secret "P7 output" "$out"

printf '\n== P8: the item must be a Ready private draft ==\n'
reset_board
rc=0; out=$(BODY=$'## Dependencies\nNone\n' run_private "$ITEM") || rc=$?
check_contains "P8: no marker" "$out" "DISPATCH_REFUSED:private-${ITEM}:not_a_private_item"
rc=0; out=$(FAKE_STATUS=Draft run_private "$ITEM") || rc=$?
check_contains "P8: not Ready" "$out" "DISPATCH_REFUSED:private-${ITEM}:not_ready"
rc=0; out=$(BODY="${PRIV_BODY}"$'## Protected Paths\n- x\n' run_private "$ITEM") || rc=$?
check_contains "P8: protected paths" "$out" "DISPATCH_REFUSED:private-${ITEM}:private_protected_paths"
rc=0; out=$(run_private "PVTI_notonboard") || rc=$?
check_contains "P8: an item that cannot be read" "$out" "DISPATCH_REFUSED:private-PVTI_notonboard:item_unreadable"
rc=0; out=$(run_private "913856925") || rc=$?
check_eq "P8: a number is no item: exits 3" "$rc" "3"
check_eq "P8: nothing written" "$(grep -c 'set-work-key' "${SANDBOX}/pq.log" || true)" "0"
no_secret "P8 output" "$out"

printf '\n== P9: a number of the private range is never an issue or a PR ==\n'
for args in "dispatch --epic 913856925" "dispatch 913856925" "enqueue 913856925" "review-pr #999999998"; do
  # shellcheck disable=SC2086
  rc=0; out=$(PATH="${SANDBOX}/bin:${PATH}" CFGMS_TEST_PIPELINE_HELPER="${SANDBOX}/priv-helper.sh" \
    CFGMS_TEST_PROJECT_QUEUE="${SANDBOX}/priv-pq.sh" bash "$POACT" $args 2>&1) || rc=$?
  check_eq "P9: ${args}: exits 3" "$rc" "3"
  check_contains "P9: ${args}: refused" "$out" "PRIVATE_RANGE_REFUSED:"
done
for args in "get-item 913856925" "item-for-issue 913856925"; do
  # shellcheck disable=SC2086
  rc=0; out=$(PATH="${SANDBOX}/bin:${PATH}" bash "${TOOLS}/project-queue.sh" $args 2>&1) || rc=$?
  check_eq "P9: project-queue ${args}: exits 2" "$rc" "2"
done
# shellcheck disable=SC2086
rc=0; out=$(PATH="${SANDBOX}/bin:${PATH}" bash "${TOOLS}/pipeline-helper.sh" view-issue 913856925 2>&1) || rc=$?
check_eq "P9: pipeline-helper: exits 3" "$rc" "3"
check_eq "P9: no gh call" "$(cat "${SANDBOX}/gh.log" 2>/dev/null || true)" ""

echo ""
echo "${ran} checks, ${fail} failed"
[[ "$fail" -eq 0 ]]
