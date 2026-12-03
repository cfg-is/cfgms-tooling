#!/usr/bin/env bash
# Tests for the orchestrator merge-lane author-trust gate (Issue #5065).
#
# The orchestrator merges PRs without asking, so it must leave out PRs from
# untrusted external authors unless a maintainer released them. The rules
# lived in po.md; since the PO flow was removed they live in
# .claude/commands/orc.md (present on cfgms develop before and after the
# removal). This test extracts orc.md's review-recommendation filter verbatim
# (drift guard) and runs it against a fixture preflight state, checks orc.md
# forbids `gh pr merge` and routes every merge through `po-act.sh enqueue`,
# and then runs the real `po-act.sh enqueue` trust check.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
# po-act.sh must not run the real `sg tss` from a suite (po_act_tss_reexec.test.sh)
export CFGMS_NO_TSS_REEXEC=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../../.." && pwd)"
ORCMD="${REPO_ROOT}/.claude/commands/orc.md"

[[ -f "$ORCMD" ]] || { printf 'FAIL: orc.md not found at %s\n' "$ORCMD" >&2; exit 1; }
command -v jq >/dev/null || { printf 'FAIL: jq not installed\n' >&2; exit 1; }

fail=0
check() {  # check <desc> <actual> <expected>
  if [[ "$2" == "$3" ]]; then printf '  ok    %s\n' "$1"
  else printf '  FAIL  %s\n        want: %q\n        got:  %q\n' "$1" "$3" "$2"; fail=$((fail + 1)); fi
}

echo ""
echo "po_lane_external_pr_gate.test.sh"

# --- orc.md's review filter leaves out unreleased external PRs ----------------
# The filter is the jq argument of the one `po-act.sh state` read that starts
# with the external-PR exclusion. Take it from orc.md verbatim, so a change to
# the documented filter is what this test runs.
EXCL_PREFIX='([.external_prs[]? | select(.is_released != true) | .pr]) as $q'
filter_line="$(grep -F "po-act.sh state '${EXCL_PREFIX}" "$ORCMD" | head -1 || true)"
if [[ -n "$filter_line" ]]; then
  printf '  ok    review filter with the external-PR exclusion present in orc.md\n'
else
  printf '  FAIL  review filter with the external-PR exclusion not found in orc.md\n'; fail=$((fail + 1))
fi
REVIEW_FILTER="${filter_line#*po-act.sh state \'}"
REVIEW_FILTER="${REVIEW_FILTER%\'*}"

FIXTURE='{"external_prs":[
 {"pr":2,"is_released":false},
 {"pr":3,"is_released":true}],
 "review_recommendations":[
 {"pr":1,"action":"spawn_acceptance_reviewer"},
 {"pr":2,"action":"spawn_acceptance_reviewer"},
 {"pr":3,"action":"spawn_acceptance_reviewer"}]}'
selected="$(jq -c "${REVIEW_FILTER} | [.[] | .pr]" <<<"$FIXTURE" 2>/dev/null || echo error)"
check "review filter keeps internal and released external PRs only" "$selected" "[1,3]"
released="$(jq -c "${REVIEW_FILTER} | [.[] | select(.released_external) | .pr]" <<<"$FIXTURE" 2>/dev/null || echo error)"
check "review filter marks the released external PR" "$released" "[3]"

# --- orc.md: quarantine and merge-path rules -----------------------------------
quar="$(grep -A2 'External PRs are in quarantine' "$ORCMD" || true)"
if [[ "$quar" == *'is_released == false'* && "$quar" == *'no enqueue'* ]]; then
  printf '  ok    quarantine rule gives an unreleased external PR no enqueue\n'
else
  printf '  FAIL  quarantine rule missing or lacks the no-enqueue rule\n'; fail=$((fail + 1))
fi

merge_rule="$(grep -A1 'Merge through `po-act.sh enqueue` only' "$ORCMD" || true)"
if [[ "$merge_rule" == *'Never'* && "$merge_rule" == *'`gh pr merge` in any form'* ]]; then
  printf '  ok    merge rule routes through po-act.sh enqueue and forbids gh pr merge\n'
else
  printf '  FAIL  merge rule missing or does not forbid gh pr merge\n'; fail=$((fail + 1))
fi

# The only line that may name `gh pr merge` is the prohibition ("... in any
# form"). Any other mention, whatever its flags or argument order
# (`gh pr merge --auto --squash <PR>`, `gh pr merge "$PR" --squash`), fails.
raw_merge="$(grep -F 'gh pr merge' "$ORCMD" | grep -vF 'in any form' || true)"
if [[ -z "$raw_merge" ]]; then
  printf '  ok    orc.md names gh pr merge only in the prohibition\n'
else
  printf '  FAIL  orc.md names gh pr merge outside the prohibition: %s\n' "$(head -1 <<<"$raw_merge")"; fail=$((fail + 1))
fi

# Every enqueue_merge row must route to po-act.sh enqueue (Issue #5389).
rows="$(grep -F '| `enqueue_merge` |' "$ORCMD" || true)"
bad_rows="$(grep -vF 'po-act.sh enqueue' <<<"$rows" || true)"
if [[ -n "$rows" && -z "$bad_rows" ]]; then
  printf '  ok    every enqueue_merge row names po-act.sh enqueue\n'
else
  printf '  FAIL  enqueue_merge row missing or one does not name po-act.sh enqueue\n'; fail=$((fail + 1))
fi

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/bin"
cat > "$TMP/bin/gh" <<'GHEOF'
#!/usr/bin/env bash
echo "$*" >> "$GH_LOG"
case "$1 $2" in
  "pr view")
    case "$*" in
      *author,labels*) echo '{"author":{"login":"ext-user"},"labels":[{"name":"human-reviewed:ok"}]}' ;;
      *"--json author --jq"*) echo ext-user ;;
      *baseRefName*)   echo "${CFGMS_BASE_BRANCH:-develop}" ;;
      *headRefOid*)    cat "$HEAD_SHA_FILE" 2>/dev/null ;;
      *headRefName*)   echo feature/story-12-agent ;;
      *)               echo '' ;;
    esac ;;
  "pr comment") ;;
  *) ;;
esac
exit 0
GHEOF
chmod +x "$TMP/bin/gh"

SHA_A=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
printf '%s\n' "$SHA_A" > "$TMP/head_sha"

SHA_B=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb

run_enqueue() {  # run_enqueue <released_head_oid> <approvals> <actor_perm>
  : > "$TMP/gh.log"
  PATH="$TMP/bin:$PATH" GH_LOG="$TMP/gh.log" HEAD_SHA_FILE="$TMP/head_sha" \
    CFGMS_TEST_COLLAB_PERM=read CFGMS_TEST_ACTOR_LOGIN=maint CFGMS_TEST_ACTOR_PERM="$3" \
    CFGMS_TEST_HEAD_OID="$1" CFGMS_TEST_APPROVALS="$2" \
    bash "${REPO_ROOT}/.claude/tooling/scripts/po-act.sh" enqueue 9999 2>&1 || true
}
merged() { grep -q '^pr merge' "$TMP/gh.log" && echo merged || echo not_merged; }

out="$(run_enqueue "$SHA_A" "maint $SHA_A" triage)"
check "external, not released (label actor lacks push) -> refused" "$(grep -c 'ENQUEUE_REFUSED:9999:external_author' <<<"$out")" "1"
check "external, not released -> no gh pr merge issued" "$(merged)" "not_merged"

# A normal (non-force) push after the approval -- committer date backdated or
# not, it is never read -- moves the head to SHA B, which nobody approved.
out="$(run_enqueue "$SHA_B" "maint $SHA_A" push)"
check "released, normal push after approval -> refused" "$(grep -c 'ENQUEUE_REFUSED:9999:external_author' <<<"$out")" "1"
check "released, normal push after approval -> no gh pr merge issued" "$(merged)" "not_merged"

out="$(run_enqueue "$SHA_A" "" push)"
check "label without head approval -> refused" "$(grep -c 'ENQUEUE_REFUSED:9999:external_author' <<<"$out")" "1"

out="$(run_enqueue "$SHA_A" "maint $SHA_A" push)"
check "released, approved head unchanged -> not refused" "$(grep -c 'ENQUEUE_REFUSED' <<<"$out")" "0"

# Merge is bound to the head SHA captured before the trust check, so a push
# between the check and the merge cannot be merged.
check "released, head unchanged -> merge bound to checked head" \
  "$(grep -c -- "^pr merge 9999 .*--match-head-commit ${SHA_A}\$" "$TMP/gh.log")" "1"

# TOCTOU: the author leaves unapproved SHA A as head while enqueue captures it,
# then swaps to the approved SHA B for the trust check. The check must judge
# the captured SHA A, not a second head lookup, so the release does not cover it.
out="$(run_enqueue "$SHA_B" "maint $SHA_B" push)"
check "head swapped to approved SHA after capture -> refused" "$(grep -c 'ENQUEUE_REFUSED:9999:external_author' <<<"$out")" "1"
check "head swapped to approved SHA after capture -> no gh pr merge issued" "$(merged)" "not_merged"

# Approval exists on the captured SHA but the live head has moved -> refused.
out="$(run_enqueue "$SHA_B" "maint $SHA_A" push)"
check "approval on captured SHA but live head moved -> refused" "$(grep -c 'ENQUEUE_REFUSED:9999:external_author' <<<"$out")" "1"

# Unknown head -> refuse before any merge.
: > "$TMP/head_sha"
out="$(run_enqueue "$SHA_A" "maint $SHA_A" push)"
check "head SHA unreadable -> refused" "$(grep -c 'ENQUEUE_REFUSED:9999:head_unknown' <<<"$out")" "1"
check "head SHA unreadable -> no gh pr merge issued" "$(merged)" "not_merged"

[[ $fail -eq 0 ]] || { printf '%d check(s) failed\n' "$fail"; exit 1; }
echo "all checks passed"
