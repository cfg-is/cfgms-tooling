#!/bin/bash
# prtests.sh: run the validator for each "<PR> <full head>" line of $D/pr-tests.txt, in order, until each
# head has a result. validate-pr can answer DISPATCHED and then defer before its container starts, with
# no retry: this job looks for the container and tries again. MAX validators in all. The file is read
# again each round; edit it freely. One instance only. Ends after HOURS.
source "$(dirname "${BASH_SOURCE[0]}")/orc-lib.sh"
L="$D/pr-tests.txt"; MAX=${MAX:-5}; ceil="$CONF/cpu-load-ceiling-prtests"; again="$D/.prtests-retried"; touch "$L"
exec 7> "$D/.prtests.lock"; flock -n 7 || { echo "another prtests runs"; exit 1; }
echo "${CFGMS_ORC_PRTESTS_CEILING:-36}" > "$ceil"
status() { gh api "repos/$GH_REPO_ID/commits/$1/status" --jq '[.statuses[]|select(.context=="validator")|.state][0]' 2>/dev/null; }
drop() { awk -v p="$1" -v h="$2" '!($1==p && $2==h)' "$L" > "$L.new"; mv "$L.new" "$L"; }
runs() { names | grep -q "^cfg-validate-pr-$1\$"; }
end=$(( $(date +%s) + ${HOURS:-12}*3600 ))
while [ "$(date +%s)" -lt $end ]; do
  while read -r p h _; do
    [[ "$p" =~ ^[0-9]+$ ]] || continue
    runs "$p" && continue
    s=$(status "$h")
    # "error" is the host, not the change: one more run of the same head
    if [ "$s" = error ] && ! grep -qx "$h" "$again" 2>/dev/null; then s=again; fi
    case "$s" in success|failure|error) say "$p ${h:0:7} validator=$s"; drop "$p" "$h"; continue ;; esac
    cur=$(gh pr view "$p" --repo "$GH_REPO_ID" --json headRefOid --jq .headRefOid 2>/dev/null)
    [ -z "$cur" ] || [ "$cur" = "$h" ] || { say "$p head moved, removed"; drop "$p" "$h"; continue; }
    { [ "$(names | grep -c '^cfg-validate-')" -lt "$MAX" ] && [ "$(free_mb)" -gt "${CFGMS_ORC_PRTESTS_MIN_FREE_MB:-7000}" ]; } || break
    o=$(launch "${NOGATE[@]}" "CFGMS_AGENT_LAUNCH_LIMIT=${CFGMS_AGENT_LAUNCH_LIMIT:-20}" \
      "CFGMS_PR_VALIDATE_MAX=${CFGMS_PR_VALIDATE_MAX:-6}" "CFGMS_PR_VALIDATE_TIMEOUT_MIN=${CFGMS_PR_VALIDATE_TIMEOUT_MIN:-110}" \
      "CFGMS_CPU_LOAD_CEILING_FILE=$ceil" "$S/agent-dispatch.sh" validate-pr "$p" --head "$h" 2>&1 | grep -E '^(VALIDATE|DISPATCH)' | tail -1)
    sleep 45
    if runs "$p"; then
      say "$p ${h:0:7} RUNS"; [ "$s" = again ] && echo "$h" >> "$again"
    else say "$p ${h:0:7} not started: $o"; fi
    break
  done < <(cat "$L")
  sleep 60
done
echo PRTESTS_END
