#!/bin/bash
# autoreview.sh: review every open slice PR of our own repository when its head is green, one at a time,
# oldest first. Skips forks (external PRs are in quarantine), drafts, conflicts and heads that have a
# review already ($D/reviewed/<PR>-<head>). A slice of an epic whose board item is Blocked, or whose
# status cannot be read, is not reviewed (the reviewer enqueues on PASS). One instance only. Ends after HOURS. Log: $D/autoreview.log.
source "$(dirname "${BASH_SOURCE[0]}")/orc-lib.sh"
LOAD_MAX=${REVIEW_LOAD_MAX:-40}; review_env
R="$D/reviewed"; mkdir -p "$R"
exec 9> "$R/.lock"; flock -n 9 || { echo "another autoreview runs"; exit 1; }
say() { echo "$(date +%T) $*" | tee -a "$D/autoreview.log"; }
slices() {
  gh pr list --repo "$GH_REPO_ID" --state open --limit 50 \
    --json number,headRefOid,headRefName,isCrossRepository,isDraft,mergeStateStatus \
    --jq 'sort_by(.number)[]|select((.isCrossRepository|not) and (.isDraft|not) and (.mergeStateStatus!="DIRTY")
      and (.headRefName|test("^feature/(epic-[0-9]+-slice|slice-[a-z2-7]{8})-[0-9]+$")))|"\(.number) \(.headRefOid) \(.headRefName)"' 2>/dev/null
}
# held BRANCH: the branch is a slice of an epic at Blocked, or the status cannot be read. A keyed slice
# (of a private run) names no issue, so it has no board hold here, as in the preflight.
held() {
  [[ "$1" =~ ^feature/epic-([0-9]+)-slice- ]] || return 1
  local id st
  id=$("$S/project-queue.sh" item-for-issue "${BASH_REMATCH[1]}" 2>/dev/null)
  st=$("$S/project-queue.sh" get-item "$id" 2>/dev/null | jq -r '.status // ""' 2>/dev/null)
  [ -z "$st" ] || [ "$st" = Blocked ]
}
end=$(( $(date +%s) + ${HOURS:-12}*3600 ))
while [ "$(date +%s)" -lt $end ]; do
  while read -r p h b; do
    [ -n "$p" ] && [ ! -e "$R/$p-$h" ] || continue
    green "$p" && room || continue
    held "$b" && continue
    names | grep -q 'review-pr-' && continue
    o=$(launch "$S/agent-dispatch.sh" review-pr "$p" 2>&1 | grep -E '^(REVIEW_(DISP|REF|DEF)|IMAGE|DISPATCH)')
    if grep -q REVIEW_DISPATCHED <<< "$o"; then
      say "$p $h review starts"; sleep 20
      while names | grep -q "review-pr-$p\$"; do sleep 10; done
      b=$(review_bodies "$p" | jq -r 'last // ""')
      if grep -q "Reviewed head: $h" <<< "$b"; then
        touch "$R/$p-$h"
        say "VERDICT $p $h $(grep -oE 'Acceptance Review — [A-Z]+' <<< "$b" | head -1)"
        grep -E '^\| *[0-9]+ *\|' <<< "$b" | cut -c1-700
      else
        say "$p $h: review ended with no verdict for this head"; sleep 300
      fi
    elif grep -qE ':resources|^(REVIEW|DISPATCH)_DEFERRED' <<< "$o"; then :
    else say "$p $h $o"; touch "$R/$p-$h"; fi
  done < <(slices)
  sleep 40
done
echo AUTOREVIEW_END
