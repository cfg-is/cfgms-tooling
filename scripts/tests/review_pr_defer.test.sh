#!/usr/bin/env bash
# review-pr starts nothing while a required check of the PR head has not
# reported (REVIEW_DEFERRED, exit 0). A failed check, a read error, --force and
# a gate that is off keep the old path. Hermetic: gh and podman are stand-ins.
# TOOLING_SCRIPTS overrides the scripts folder (used for mutation runs).
set -euo pipefail
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
export CFGMS_NO_TSS_REEXEC=1
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DISPATCH="${TOOLING_SCRIPTS:-${SCRIPT_DIR}/..}/agent-dispatch.sh"
export CFGMS_AGENT_CAPACITY_GATE=off
export CFGMS_TEST_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh"

T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T/.claude/tooling/scripts" "$T/.claude/agents" "$T/scripts"
: > "$T/.claude/agents/acceptance-reviewer.md"; : > "$T/.claude/pipeline.yaml"
HEAD=1111111111111111111111111111111111111111

# The stand-in answers the reads as gh prints them after --jq. Statuses and
# check runs are answered for GH_HEAD only; any other sha reads all green.
cat > "$T/gh" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "$GH_LOG"
for a in "$@"; do
  case "$a" in
    *collaborators*permission*) echo admin; exit 0 ;;
    */rulesets/*) [[ -n "${GH_RULES_FAIL:-}" ]] && exit 1; printf '%b\n' "${GH_RULES:-}"; exit 0 ;;
    */commits/${GH_HEAD}/statuses*) printf '%b' "${GH_STATUSES:-}"; exit 0 ;;
    */commits/${GH_HEAD}/check-runs*) printf '%b' "${GH_RUNS:-}"; exit 0 ;;
    */commits/*/statuses*) printf 'ctxA\tsuccess\nctxB\tsuccess\nvalidator\tsuccess\n'; exit 0 ;;
    */commits/*/check-runs*) exit 0 ;;
  esac
done
[[ "$1" == pr ]] && { cat "$GH_FIXTURE"; exit 0; }
exit 0
STUB
cat > "$T/podman" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "$DOCKER_LOG"
exit 0
STUB
# The project item lookup of a story or slice PR.
cat > "$T/.claude/tooling/scripts/project-queue.sh" <<'STUB'
#!/usr/bin/env bash
[[ "$1" == item-for-issue ]] && { echo PVTI_test; exit 0; }
echo '{"item_id":"PVTI_test"}'
STUB
chmod +x "$T/gh" "$T/podman" "$T/.claude/tooling/scripts/project-queue.sh"

fail=0; ran=0
# run_case <desc> <branch> <statuses> <runs> <expect-regex> <deferred yes|no> [env...]
# EXTRA_ARG is added to the call; MERGE, DRAFT and BODY shape the PR. A review
# that goes on is made to stop at the lease (MOCK_LEASE=held), before any clone
# or container work: REVIEW_REFUSED:...:lease_held.
run_case() {
  local desc="$1" branch="$2" statuses="$3" runs="$4" expect="$5" deferred="$6"; shift 6
  ran=$((ran + 1))
  printf '{"state":"OPEN","headRefName":"%s","headRefOid":"%s","body":"%s","labels":[],"headRepositoryOwner":{"login":"cfg-is"},"author":{"login":"jrdnr"},"mergeStateStatus":"%s","isDraft":%s}' \
    "$branch" "$HEAD" "${BODY:-Fixes #4242}" "${MERGE:-CLEAN}" "${DRAFT:-false}" > "$T/meta.json"
  : > "$T/gh.log"; : > "$T/docker.log"
  local out rc=0
  out=$(env GH_FIXTURE="$T/meta.json" GH_LOG="$T/gh.log" DOCKER_LOG="$T/docker.log" GH_HEAD="$HEAD" \
        GH_RULES='ctxA\nctxB\nvalidator' GH_STATUSES="$statuses" GH_RUNS="$runs" \
        PATH="$T:$PATH" CFGMS_TEST_CREDS_STATUS=CREDS_OK:test CFGMS_TEST_REPO_ROOT="$T" \
        CFGMS_VALIDATOR_GATE=1 CFGMS_ADVERSARIAL_REVIEW_GATE=off MOCK_LEASE=held "$@" "$DISPATCH" review-pr ${EXTRA_ARG:-} 4242 2>&1 | head -3) || rc=$?
  local first="${out%%$'\n'*}" good=true
  [[ "$first" =~ $expect ]] || good=false
  # Nothing started: podman may be asked (ps), never told to run or build.
  if [[ "$deferred" == yes ]] && grep -qE '^(run|build|create|start) ' "$T/docker.log"; then good=false; fi
  if [[ "$deferred" == yes && "$rc" != 0 ]]; then good=false; fi
  if $good; then printf '  ok    %s\n' "$desc"
  else printf '  FAIL  %s\n        expected=%q got=%q\n' "$desc" "$expect" "$first"; fail=$((fail + 1)); fi
}

echo "review-pr defers while a required check has not reported"
GREEN_S='ctxA\tsuccess\nctxB\tsuccess\nvalidator\tsuccess\n'
GOON='^REVIEW_REFUSED:4242:lease_held'
run_case "missing context -> REVIEW_DEFERRED ...:missing" feature/story-4242-agent \
  'ctxA\tsuccess\nctxB\tsuccess\n' '' '^REVIEW_DEFERRED:4242:validator:missing$' yes
run_case "pending status -> REVIEW_DEFERRED ...:pending" feature/story-4242-agent \
  'ctxA\tsuccess\nctxB\tsuccess\nvalidator\tpending\n' '' '^REVIEW_DEFERRED:4242:validator:pending$' yes
run_case "running check run -> pending" feature/story-4242-agent \
  "$GREEN_S" 'ctxB\tin_progress\t\n' '^REVIEW_DEFERRED:4242:ctxB:pending$' yes
run_case "all green -> review goes on" feature/story-4242-agent "$GREEN_S" '' "$GOON" no
run_case "failed status -> review goes on (today's way)" feature/story-4242-agent \
  'ctxA\tsuccess\nvalidator\tsuccess\nctxB\tfailure\n' '' "$GOON" no
run_case "failed check run next to a missing context -> review goes on" feature/story-4242-agent \
  'validator\tsuccess\n' 'ctxB\tcompleted\tfailure\n' "$GOON" no
run_case "gh error reading the rules -> review goes on" feature/story-4242-agent \
  '' '' "$GOON" no GH_RULES_FAIL=1
run_case "slice PR, check missing -> deferred too" feature/epic-12-slice-3 \
  'ctxA\tsuccess\n' '' '^REVIEW_DEFERRED:4242:ctxB:missing$' yes
run_case "slice PR, all green -> review goes on" feature/epic-12-slice-3 "$GREEN_S" '' "$GOON" no
EXTRA_ARG=--force run_case "--force skips the wait" feature/story-4242-agent \
  'ctxA\tsuccess\n' '' "$GOON" no
run_case "validator gate off: validator is not waited for" feature/story-4242-agent \
  'ctxA\tsuccess\nctxB\tsuccess\n' '' "$GOON" no CFGMS_VALIDATOR_GATE=0

# A PR that review-pr refuses without a container keeps that line, also when
# its checks are missing (a conflicted PR runs no workflow at all).
MERGE=DIRTY run_case "DIRTY with missing checks -> merge_conflicts, not deferred" feature/story-4242-agent \
  '' '' '^REVIEW_REFUSED:4242:merge_conflicts' no
DRAFT=true BODY=x run_case "draft no-story PR with missing checks -> no_story_draft" chore/x \
  '' '' '^REVIEW_REFUSED:4242:no_story_draft' no

# Only the PR head counts: any other sha reads all green in the stand-in, the
# head itself has nothing.
run_case "statuses of another sha do not count" feature/story-4242-agent \
  '' '' '^REVIEW_DEFERRED:4242:ctxA:missing$' yes

# Pagination: both reads ask for 100 per page on every page (log of the last run).
ran=$((ran + 1))
if grep -q -- "--paginate.*commits/${HEAD}/statuses?per_page=100" "$T/gh.log" \
   && grep -q -- "--paginate.*commits/${HEAD}/check-runs?per_page=100" "$T/gh.log"; then
  printf '  ok    %s\n' "reads are paginated, 100 per page"
else printf '  FAIL  reads are paginated, 100 per page\n'; fail=$((fail + 1)); fi

echo
echo "ran ${ran} assertions; failures: ${fail}"
exit "$fail"
