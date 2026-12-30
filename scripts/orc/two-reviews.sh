#!/bin/bash
# two-reviews.sh <PR> <full head> [--second-only]: two reviews of one head, for a no-story PR of class
# claude_dir (autoreview.sh takes slices only). Waits until every required check of the head is green,
# starts review 1, and after its PASS starts review 2. --second-only: something else starts review 1.
# prtests.sh runs the validator, if the head has none. Never enqueues.
p=$1; h=$2
[[ "$p" =~ ^[0-9]+$ && "$h" =~ ^[0-9a-f]{40}$ ]] || { echo "usage: two-reviews.sh <PR> <full head> [--second-only]" >&2; exit 2; }
source "$(dirname "${BASH_SOURCE[0]}")/orc-lib.sh"
LOAD_MAX=${REVIEW_LOAD_MAX:-42}; review_env
start() { launch "$S/agent-dispatch.sh" review-pr "$p" 2>&1 | grep -E '^(REVIEW_|DISPATCH|IMAGE)'; }
at_head() { [ "$(gh pr view "$p" --repo "$GH_REPO_ID" --json headRefOid,state --jq '.state+" "+.headRefOid' 2>/dev/null)" = "OPEN $h" ]; }
later() { grep -qE 'resources|DEFERRED|in_flight' <<< "$1"; }
# wait_reviews N: until the head has N reviews; r = "<count> <first line of the last one>"
wait_reviews() {
  for _ in $(seq 1 480); do
    r=$(review_bodies "$p" | jq -r --arg h "$h" 'map(select(contains($h)))
      | "\(length) \(last // "" | split("\n") | map(select(startswith("## Acceptance"))) | first // "")"')
    [ "${r%% *}" -ge "$1" ] 2>/dev/null && return 0
    [ "$(gh pr view "$p" --repo "$GH_REPO_ID" --json state --jq .state 2>/dev/null)" = OPEN ] || { echo "not open any more: $r"; exit 0; }
    sleep 45
  done
  echo TIMEOUT; exit 1
}
if [ "$3" != --second-only ]; then
  x=0; started=
  for _ in $(seq 1 400); do
    if ! at_head; then
      x=$((x+1)); [ $x -le 5 ] || { echo "head moved or not open"; exit 0; }
      sleep 30; continue
    fi
    if green "$p" && room; then
      o=$(start); echo "$o" | cut -c1-200
      grep -q REVIEW_DISPATCHED <<< "$o" && { started=1; break; }
      later "$o" || exit 1
    fi
    sleep 60
  done
  [ -n "$started" ] || { echo TIMEOUT; exit 1; }
fi
wait_reviews 1; echo "review 1: $r"; grep -q PASS <<< "$r" || exit 0
# Review 2 starts under the same conditions as review 1: the same head, open, and room on this host.
x=0; o=
for _ in $(seq 1 60); do
  if ! at_head; then
    x=$((x+1)); [ $x -le 5 ] || { echo "head moved or not open"; exit 0; }
  elif room; then
    o=$(start); later "$o" || break
  fi
  sleep 40
done
echo "$o" | cut -c1-200; grep -q REVIEW_DISPATCHED <<< "$o" || exit 0
wait_reviews 2; echo "review 2: $r"
