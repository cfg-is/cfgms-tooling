#!/bin/bash
# wait-event.sh: ends (one wake of orc) at the first event that needs orc, or after HOURS; collects 90 s
# more so that events come in groups. A merge is handled here (sync, repair-note, notes-sync; log
# $D/merges.log) and wakes orc only for an epic in $D/wake-on-merge.txt or for work that is no slice.
# Cleans old agent data when the disk gets full.
source "$(dirname "${BASH_SOURCE[0]}")/orc-lib.sh"
HERE="$(cd "$_orc_here" && pwd)"; X="$S/po-act.sh"; B="origin/$CFGMS_BASE_BRANCH"
end=$(( $(date +%s) + ${HOURS:-2}*3600 )); O=$(mktemp)
setsid "$S/pipeline-watch.sh" watch > "$O" 2>&1 & W=$!
trap 'kill -- -$W 2>/dev/null; rm -f "$O"' EXIT
P='state=(REPORT|FAILED)|held_new|external|prs_red|checks_red|rror'
T="$D/last-merge"; [ -f "$T" ] || git rev-parse "$B" > "$T"
avail() { df --output=avail -BG / | tail -1 | tr -dc 0-9; }
# merged: handle each commit since the last one; print the ones that need orc
merged() {
  local a b w=0 s e p r
  "$X" sync >/dev/null 2>&1
  a=$(cat "$T"); b=$(git rev-parse "$B"); [ "$a" != "$b" ] || return 1
  while read -r s; do
    e=$(grep -oE 'Issue #[0-9]+' <<< "$s" | tail -1 | tr -dc 0-9); p=$(grep -oE '\(#[0-9]+\)$' <<< "$s" | tr -dc 0-9)
    r=$("$X" repair-note "${e:-0}" "${p:-0}" 2>&1 < /dev/null | tail -1); echo "$(date +%T) MERGED $s | $r" >> "$D/merges.log"
    if [ -z "$e" ] || grep -qx "$e" "$D/wake-on-merge.txt" 2>/dev/null; then echo "MERGED $s | $r"; w=1; fi
  done < <(git log --reverse --format='%h %s' "$a..$b")
  echo "$b" > "$T"; "$X" notes-sync >/dev/null 2>&1
  [ $w = 1 ]
}
n=0; m=0
while [ "$(date +%s)" -lt $end ]; do
  sleep 30; n=$((n+1))
  c=$(grep -c merged "$O"); if [ "$c" -gt $m ] || [ $((n%20)) = 0 ]; then m=$c; merged && break; fi
  if grep -qE "$P" "$O"; then sleep 90; grep -E "$P" "$O" | cut -c1-200; break; fi
  kill -0 $W 2>/dev/null || { echo "WATCHER_ENDED"; tail -3 "$O"; break; }
  if [ $((n%60)) = 0 ]; then
    a=$(bash "$HERE/owner-asks.sh" | cut -c1-220); [ -z "$a" ] || { echo "OWNER_ASKS"; echo "$a"; break; }
    if [ "$(avail)" -lt "${CFGMS_ORC_DISK_CLEAN_GB:-115}" ]; then
      CFGMS_AGENT_GO_CACHE_MAX_AGE="${CFGMS_AGENT_GO_CACHE_MAX_AGE:-3h}" CFGMS_FSM_RUN_RETENTION_HOURS="${CFGMS_FSM_RUN_RETENTION_HOURS:-120}" \
        timeout 600 "$S/agent-dispatch.sh" cleanup-stale >/dev/null 2>&1
      [ "$(avail)" -ge "${CFGMS_ORC_DISK_LOW_GB:-85}" ] || { echo "DISK_LOW after cleanup"; break; }
    fi
  fi
done
read -r _ load5 _ < "$LOADAVG"
echo "--- $(date +%T) $(avail)G free load $load5"
podman ps --format '{{.Names}} {{.Status}}' | grep -E 'validate|review|owner' | sed 's/cfg-//' | tr '\n' ';'; echo
tail -4 "$D/merges.log" 2>/dev/null | cut -c1-200
grep VERDICT "$D/autoreview.log" 2>/dev/null | tail -4 | cut -c1-110
