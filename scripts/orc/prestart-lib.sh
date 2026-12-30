# shellcheck shell=bash
# prestart-lib.sh: checks before an owner starts. Sourced by starts.sh after orc-lib.sh. Needed work
# (## Dependencies) is checked by `po-act.sh dispatch --epic` itself.
# $D/start-not-while.txt: "<issue> <epic whose owner must not run>", one pair per line, # = comment.
FSM_RUNS="${CFGMS_FSM_RUNS_DIR:-$HOME/.cache/cfgms-fsm-runs}"

# main_ok: prints the reason and returns 1 when the base branch is not proven good. Unknown is not good.
main_ok() {
  local h j bad b="$CFGMS_BASE_BRANCH"
  git fetch -q origin "$b" 2>/dev/null || { echo "cannot read origin/$b"; return 1; }
  h=$(git rev-parse "origin/$b")
  [ "$(git rev-parse HEAD)" = "$h" ] || { echo "the checkout is not at origin/$b: run po-act.sh sync"; return 1; }
  j=$(gh run list --repo "$GH_REPO_ID" --commit "$h" --limit 60 --json status,conclusion,workflowName,event 2>/dev/null) \
    || { echo "cannot read the runs of $b"; return 1; }
  [ "$(jq '[.[]|select(.event=="merge_group" and .conclusion=="success")]|length' <<< "$j")" -gt 0 ] \
    || { echo "no passed queue run for ${h:0:9}"; return 1; }
  bad=$(jq -r '[.[]|select(.conclusion=="failure" or .conclusion=="timed_out" or .conclusion=="startup_failure")
    |.workflowName]|unique|join(", ")' <<< "$j")
  [ -z "$bad" ] || { echo "failed on $b ${h:0:9}: $bad"; return 1; }
  timeout 300 make -s check-gosec-load-length >/dev/null 2>&1 \
    || { echo "the load-length check fails on $b ${h:0:9}"; return 1; }
}

# entry_ok ENTRY ISSUE: 1 = the run that the entry names is gone, 2 = an owner that clashes runs.
entry_ok() {
  local r="" e
  case $1 in
    resume:*) r=${1#resume:} ;;
    *@*@*) r=${1#*@}; r=${r%@*} ;;
    *@*) echo "entry has no base sha"; return 1 ;;
  esac
  [ -z "$r" ] || [ -f "$FSM_RUNS/$r/state.jsonl" ] || { echo "run folder $r is gone"; return 1; }
  [ -f "$D/start-not-while.txt" ] || return 0
  for e in $(awk -v n="$2" '$1==n{print $2}' "$D/start-not-while.txt"); do
    if names | grep -qx "cfg-owner-$e"; then echo "wait: owner $e runs"; return 2; fi
  done
  return 0
}
