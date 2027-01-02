#!/bin/bash
# test-complete-facts.sh <PR>...: facts for a criterion "`make test-complete` passes", proven by parts: for
# each merged PR its validator status on the head and the merge queue jobs on the merge commit (id, name,
# result). Put the output in the audit context file before a full audit of an issue with that criterion.
[ $# -gt 0 ] || { echo "usage: test-complete-facts.sh <PR>..." >&2; exit 2; }
source "$(dirname "${BASH_SOURCE[0]}")/orc-lib.sh"
R=repos/$GH_REPO_ID
cat <<'TEXT'
- The criterion "`make test-complete` passes" is proven by parts. The command is a list of targets: `make test-agent-complete` (validator) holds test-commit, test-fast, test-production-critical, build-cross-validate, test-frontend and the in-process E2E scenarios; `test-integration-docker` runs the same go test line as the merge queue job "Postgres Integration Tests (Linux)"; the integration packages of `test-e2e-fast` run in "Controller Integration Tests (Linux) (run)".
TEXT
for p in "$@"; do
  j=$(gh pr view "$p" --repo "$GH_REPO_ID" --json headRefOid,mergeCommit --jq '"\(.headRefOid) \(.mergeCommit.oid)"' 2>/dev/null); h=${j% *}; m=${j#* }
  [[ "$m" =~ ^[0-9a-f]{40}$ ]] || { echo "- PR $p: not merged or not readable, no facts."; continue; }
  v=$(gh api "$R/commits/$h/status" --jq '[.statuses[]|select(.context=="validator")][0]|"\(.state): \(.description)"' 2>/dev/null)
  echo "- PR $p: validator on the head ${h:0:9}: $v. Merge queue jobs on ${m:0:9}:"
  for pg in 1 2; do
    gh api "$R/commits/$m/check-runs?per_page=100&page=$pg" --jq '.check_runs[]
      |select(.name|test("Postgres Integration Tests|Controller Integration Tests \\(Linux\\) \\(run\\)|^fleet-e2e-tests"))
      |"  - \(.name): job \(.id), \(.conclusion)"' 2>/dev/null
  done | sort -u
done
echo '- A change that touches only documents skips the `(run)` jobs; the last code change is the one that counts. The closeout says "by parts" and claims no run of the single command. It mentions no private project item.'
