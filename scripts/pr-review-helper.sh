#!/usr/bin/env bash
# Helper for /pr-review, pr-reviewer agent, and ci-verify skill.
# Wraps commands that contain $(), Go-template quotes, or pipe+regex
# patterns so Claude Code can invoke them without triggering approval prompts.
set -euo pipefail

# The cfgms base branch (CFGMS_BASE_BRANCH, default main) that doc-scan
# diffs against. The ruleset ID below names the base-branch ruleset, which
# stays the same ruleset when its condition moves to another branch.
# shellcheck source=lib/base-branch.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/base-branch.sh"
# Count this helper's gh commands in the host usage log (host only; #172).
# shellcheck source=lib/gh-usage.sh
_gh_usage_lib="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/gh-usage.sh"
if [[ -f "$_gh_usage_lib" ]]; then source "$_gh_usage_lib" pr-review-helper; fi

usage() {
  cat <<'EOF'
Usage: pr-review-helper.sh <command> [args...]

Commands:
  doc-scan                Scan for internal tracking documents in PR diff
  pre-review     <NUM>   Fetch origin, check dirty state, check unpushed commits
  diff-scan      <NUM>   Scan PR diff for test quality issues (mocks, skips, etc.)
  ci-details     <NUM>   Get CI failure details (head branch + recent runs)
  pr-overview    <NUM>   Fetch PR metadata (title, body, base, head, files)
  pr-checks      <NUM>   Run gh pr checks --required
  required-wait  <SHA>   One line: is every required context on SHA reported and done
  pr-diff        <NUM>   Get full PR diff
EOF
  exit 1
}

[[ $# -ge 1 ]] || usage

cmd="$1"; shift

case "$cmd" in

  doc-scan)
    echo "=== Changed docs in PR ==="
    git diff --name-only "${CFGMS_BASE_BRANCH}...HEAD" -- docs/ 2>/dev/null | grep -iE '(status|summary|validation|report|review|sprint|milestone|story-[0-9]+)' || echo "(none)"

    echo "=== Version-specific internal reports ==="
    git ls-files docs/ 2>/dev/null | grep -E 'v[0-9]+\.[0-9]+\.[0-9]+' || echo "(none)"

    echo "=== New docs with Story references ==="
    changed_docs=$(git diff --name-only "${CFGMS_BASE_BRANCH}...HEAD" -- docs/ 2>/dev/null || true)
    if [[ -n "$changed_docs" ]]; then
      echo "$changed_docs" | xargs grep -l "Story #[0-9]" 2>/dev/null || echo "(none)"
    else
      echo "(no changed docs)"
    fi

    echo "DOC_SCAN_DONE"
    ;;

  pre-review)
    [[ $# -eq 1 ]] || { echo "pre-review requires a PR number"; exit 1; }
    num="$1"

    # Fetch latest from origin
    echo "FETCH:start"
    git fetch origin 2>&1 || echo "FETCH:failed"
    echo "FETCH:done"

    # Check dirty state
    dirty=$(git status --porcelain 2>/dev/null)
    if [[ -n "$dirty" ]]; then
      echo "DIRTY:true"
      echo "$dirty"
    else
      echo "DIRTY:false"
    fi

    # Check for unpushed commits on current branch
    current_branch=$(git branch --show-current 2>/dev/null || echo "")
    if [[ -n "$current_branch" ]]; then
      upstream="origin/${current_branch}"
      unpushed=$(git log "${upstream}..HEAD" --oneline 2>/dev/null || echo "")
      if [[ -n "$unpushed" ]]; then
        echo "UNPUSHED:true"
        echo "$unpushed"
      else
        echo "UNPUSHED:false"
      fi
    fi

    echo "PRE_REVIEW_DONE"
    ;;

  diff-scan)
    [[ $# -eq 1 ]] || { echo "diff-scan requires a PR number"; exit 1; }
    num="$1"

    echo "=== Test Quality Scan ==="
    # Scan for mocks, skips, stubs, fakes in Go files
    gh pr diff "$num" -- '*.go' 2>/dev/null | grep -n -E 't\.Skip|mock|Mock|fake|Fake|stub|Stub|TODO|HACK|FIXME' || echo "(no test quality issues found)"

    echo "=== Security Scan ==="
    # Scan for potential security issues
    gh pr diff "$num" -- '*.go' 2>/dev/null | grep -n -E 'hardcoded|password|secret|token.*=.*"|sql\.Query.*\+|fmt\.Sprintf.*SELECT|Sprintf.*INSERT' || echo "(no security patterns found)"

    echo "DIFF_SCAN_DONE"
    ;;

  ci-details)
    [[ $# -eq 1 ]] || { echo "ci-details requires a PR number"; exit 1; }
    num="$1"

    head_branch=$(gh pr view "$num" --json headRefName -q .headRefName 2>/dev/null || echo "unknown")
    echo "HEAD_BRANCH:${head_branch}"

    if [[ "$head_branch" != "unknown" ]]; then
      echo "=== Recent Runs ==="
      gh run list --branch "$head_branch" --limit 5 --json conclusion,name,status,headBranch 2>/dev/null || echo "(no runs found)"
    fi

    echo "CI_DETAILS_DONE"
    ;;

  pr-overview)
    [[ $# -eq 1 ]] || { echo "pr-overview requires a PR number"; exit 1; }
    gh pr view "$1" --json title,body,baseRefName,headRefName,state,author,files 2>/dev/null || echo "ERROR:failed to fetch PR"
    ;;

  pr-checks)
    # Reports every required status check AND every required context that has not
    # reported at all. `gh pr checks --required` only lists contexts that produced a
    # check run, so a required context that never ran is silently absent from its
    # table — reading that table alone, a caller can conclude "all green" while
    # required contexts were never evaluated (observed on PR #3486: 1 of 10 contexts
    # reported). The MISSING lines below close that gap by diffing the reported set
    # against the live `Develop Branch Protection` ruleset.
    [[ $# -eq 1 ]] || { echo "pr-checks requires a PR number"; exit 1; }

    checks_out=$(gh pr checks "$1" --required 2>/dev/null) && checks_rc=0 || checks_rc=$?
    if [[ -n "$checks_out" ]]; then
      echo "$checks_out"
    fi

    # gh exit codes: 0 all passed, 8 some pending, 1 some failed or PR/checks absent.
    case "$checks_rc" in
      0) echo "CHECKS_RC:0 (all reported required checks passed)" ;;
      8) echo "CHECKS_RC:8 (at least one required check is still pending)" ;;
      *) if [[ -z "$checks_out" ]]; then
           echo "CHECKS:no required checks or PR not found"
         fi
         echo "CHECKS_RC:${checks_rc} (at least one required check failed, or none reported)" ;;
    esac

    required_out=$(gh api "repos/${GH_REPO:-cfg-is/cfgms}/rulesets/${CFGMS_DEVELOP_RULESET_ID:-11647684}" \
      --jq '.rules[]|select(.type=="required_status_checks").parameters.required_status_checks[].context' \
      2>/dev/null) || required_out=""

    if [[ -z "$required_out" ]]; then
      echo "REQUIRED_SET:unavailable — could not read the ruleset; completeness NOT verified"
    else
      echo "REQUIRED_SET:$(echo "$required_out" | grep -c .) contexts required by the ruleset"
      # `grep -v` exits 1 on an empty stream (PR not found / no checks reported);
      # under `set -e` that would abort before the MISSING lines are printed, which
      # is precisely the case where they matter most. Tolerate it explicitly.
      reported=$(printf '%s\n' "$checks_out" | cut -f1 | grep -v '^$' | sort -u || true)
      missing=0
      while IFS= read -r ctx; do
        [[ -n "$ctx" ]] || continue
        if ! printf '%s\n' "$reported" | grep -Fxq "$ctx"; then
          echo "MISSING:${ctx}"
          missing=$((missing + 1))
        fi
      done <<< "$required_out"
      echo "MISSING_COUNT:${missing}"
    fi

    echo "PR_CHECKS_DONE"
    ;;

  required-wait)
    # One line for the commit <SHA>: REQUIRED_WAIT:ok | failed:<ctx> |
    # pending:<ctx> | missing:<ctx> | unknown. The required contexts come from
    # the same ruleset as pr-checks. Statuses and check runs are read for <SHA>
    # only (100 per page, all pages), so an older head never counts. A failed
    # context wins over a missing or pending one. The `validator` context
    # counts only while its gate is live (lib/validator-gate.sh). Any read
    # error: unknown. Used by agent-dispatch.sh review-pr to start no review
    # before the checks have reported.
    [[ $# -eq 1 && "$1" =~ ^[0-9a-f]{40}$ ]] || { echo "required-wait requires a 40-character commit sha"; exit 1; }
    rw_sha="$1"
    rw_repo="${GH_REPO:-cfg-is/cfgms}"
    # shellcheck source=lib/validator-gate.sh
    source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/validator-gate.sh"
    rw_required=$(gh api "repos/${rw_repo}/rulesets/${CFGMS_DEVELOP_RULESET_ID:-11647684}" \
      --jq '.rules[]|select(.type=="required_status_checks").parameters.required_status_checks[].context' \
      2>/dev/null) || rw_required=""
    rw_statuses=""; rw_runs=""
    if [[ -z "$rw_required" ]] \
       || ! rw_statuses=$(gh api --paginate "repos/${rw_repo}/commits/${rw_sha}/statuses?per_page=100" \
            --jq '.[]|[.context,.state]|@tsv' 2>/dev/null) \
       || ! rw_runs=$(gh api --paginate "repos/${rw_repo}/commits/${rw_sha}/check-runs?per_page=100" \
            --jq '.check_runs[]|[.name,.status,.conclusion]|@tsv' 2>/dev/null); then
      echo "REQUIRED_WAIT:unknown"
      exit 0
    fi
    rw_skip_validator=true
    validator_gate_live && rw_skip_validator=false
    # Statuses come newest first: the first row of a context is its state.
    rw_first_bad=""; rw_failed=""
    while IFS= read -r ctx; do
      [[ -n "$ctx" ]] || continue
      [[ "$ctx" == validator && "$rw_skip_validator" == true ]] && continue
      st=$(printf '%s\n' "$rw_statuses" | awk -F'\t' -v c="$ctx" '$1 == c { print $2; exit }')
      runs=$(printf '%s\n' "$rw_runs" | awk -F'\t' -v c="$ctx" '$1 == c')
      verdict=missing
      case "$st" in
        success) verdict=ok ;;
        pending) verdict=pending ;;
        failure|error) verdict=failed ;;
      esac
      if [[ -n "$runs" ]]; then
        run_v=ok
        while IFS=$'\t' read -r _n r_status r_concl; do
          if [[ "$r_status" != completed ]]; then run_v=pending
          else
            case "$r_concl" in
              success|skipped|neutral) ;;
              *) run_v=failed; break ;;
            esac
          fi
        done <<< "$runs"
        # Merge: failed > pending > ok > missing.
        case "$run_v:$verdict" in
          failed:*|*:failed) verdict=failed ;;
          pending:*|*:pending) verdict=pending ;;
          *) verdict=ok ;;
        esac
      fi
      case "$verdict" in
        failed) rw_failed="$ctx"; break ;;
        pending|missing) [[ -n "$rw_first_bad" ]] || rw_first_bad="${verdict}:${ctx}" ;;
      esac
    done <<< "$rw_required"
    if [[ -n "$rw_failed" ]]; then echo "REQUIRED_WAIT:failed:${rw_failed}"
    elif [[ -n "$rw_first_bad" ]]; then echo "REQUIRED_WAIT:${rw_first_bad}"
    else echo "REQUIRED_WAIT:ok"; fi
    ;;

  pr-diff)
    [[ $# -eq 1 ]] || { echo "pr-diff requires a PR number"; exit 1; }
    gh pr diff "$1" 2>/dev/null || echo "ERROR:failed to fetch diff"
    ;;

  *)
    echo "Unknown command: $cmd"
    usage
    ;;
esac
