#!/usr/bin/env bash
# A slice pull request of an owner-run epic (branch feature/epic-<N>-slice-<n>,
# fsm/epic.py) belongs to the epic run: its supervisor pushes the branch and
# the owner repairs it, at any time, also while a reviewer works.
#
#   po-act.sh dispatch-fix      -> DISPATCH_FIX_REFUSED:<pr>:slice_pr_owner_repairs
#   po-act.sh resolve-conflict  -> RESOLVE_CONFLICT_REFUSED:<pr>:slice_pr_owner_repairs
#   rebase-pr.sh                -> REBASE_REFUSED:<pr>:slice_pr_owner_repairs
#   po-act.sh enqueue           -> needs --head <reviewed commit>; refuses when the
#                                  head is another commit or the PR closes an
#                                  issue; drops a story argument (no "Fixes #N"
#                                  is written: it would close the epic)
#
# A no-story PR of class claude_dir (only .claude/ outside the settings files)
# needs two clean review runs of the head in the host's review records
# (review_record.py); the records live in a sandbox folder here.
#
# Hermetic: gh is a stand-in on PATH that answers from GH_* variables and
# records every call; check-pr-author is a stand-in that says "internal";
# sleep is a no-op.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
# po-act.sh must not run the real `sg tss` from a suite (po_act_tss_reexec.test.sh)
export CFGMS_NO_TSS_REEXEC=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
POACT="${SCRIPT_DIR}/../po-act.sh"
REBASE="${SCRIPT_DIR}/../rebase-pr.sh"

fail=0; ran=0
check() {  # check <description> <haystack> <needle> [not]
  ran=$((ran + 1))
  local found=false
  [[ "$2" == *"$3"* ]] && found=true
  if { [[ "${4:-}" == not ]] && ! $found; } || { [[ "${4:-}" != not ]] && $found; }; then
    printf '  ok    %s\n' "$1"
  else
    fail=$((fail + 1))
    printf '  FAIL  %s\n        %s: %s\n        actual: %s\n' "$1" \
      "$([[ "${4:-}" == not ]] && echo 'must not contain' || echo 'want')" "$3" "$2"
  fi
}

SANDBOX="$(mktemp -d)"
trap 'rm -rf "$SANDBOX"' EXIT
mkdir -p "$SANDBOX/bin" "$SANDBOX/home"
# The host's review records (review_record.py), and docker stand-ins: one
# shows no container (collect closes a pending run only after its grace time,
# and then as NONE: no exit code is left to read); one shows a container that
# exited with code 0, so its verdict counts.
RECORDS="$SANDBOX/records"
printf '#!/usr/bin/env bash\nexit 0\n' > "$SANDBOX/bin/docker-none"
chmod +x "$SANDBOX/bin/docker-none"
printf '#!/usr/bin/env bash\ncase "$1" in ps) echo c1 ;; inspect) echo "exited 0" ;; esac\n' > "$SANDBOX/bin/docker-exited0"
chmod +x "$SANDBOX/bin/docker-exited0"

cat > "$SANDBOX/bin/gh" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$GH_LOG"
case "$*" in
  "api graphql"*"closingIssuesReferences"*) [[ "$GH_CLOSES" == unreadable ]] && exit 1; printf '%s\n' "$GH_CLOSES" ;;
  "api graphql"*"dequeuePullRequest"*) exit 1 ;;          # "not in the queue"
  "api graphql"*'then "armed"'*) printf '%s\n' "$GH_AFTER_DEQUEUE" ;;   # dequeue's read of the result
  "api graphql"*) printf '%s\n' "$GH_STATE" ;;            # enqueue_state
  # the author login (po-act.sh enqueue): GH_AUTHOR, "unreadable" fails
  "pr view"*"--json author"*) [[ "${GH_AUTHOR:-}" == unreadable ]] && exit 1
                              [[ "${GH_AUTHOR:-}" == empty ]] && { echo; exit 0; }
                              printf '%s\n' "${GH_AUTHOR:-jrdnr}" ;;
  # _pr_head_gate (po-act.sh): the head commit and the head branch in one read
  "pr view"*"--json headRefOid,headRefName"*) [[ "$GH_BRANCH" == unreadable ]] && exit 1; printf '%s\t%s\n' "$GH_HEAD" "$GH_BRANCH" ;;
  "pr view"*"--jq .headRefName"*) [[ "$GH_BRANCH" == unreadable ]] && exit 1; printf '%s\n' "$GH_BRANCH" ;;
  "pr view"*"-q .id"*)            printf 'PR_node\n' ;;
  # GH_HEAD_MOVED: the head after the ADR rule's file read (a push in between)
  "pr view"*"--jq .headRefOid"*)
    if [[ -n "${GH_HEAD_MOVED:-}" && -e "$(dirname "$GH_LOG")/files-read" ]]; then printf '%s\n' "$GH_HEAD_MOVED"
    else printf '%s\n' "$GH_HEAD"; fi ;;
  "pr view"*"--jq .baseRefName"*) printf '%s\n' "${CFGMS_BASE_BRANCH:-main}" ;;
  # the PR body: GH_BODY (default "the claim"), "unreadable" fails
  "pr view"*"--jq .body"*)        [[ "${GH_BODY:-}" == unreadable ]] && exit 1
                                  printf '%s\n' "${GH_BODY:-the claim}" ;;
  "pr view"*"--json labels"*)     printf '%s\n' "${GH_LABELS:-}" ;;
  # the class reads of a no-story PR: GH_NS_FILES is "<file>|<old>|<status>"
  # rows separated by spaces; the tree has the .claude/tooling gitlink.
  "api repos/cfg-is/cfgms/pulls/7 --jq .changed_files") printf '%s\n' "$(wc -w <<< "$GH_NS_FILES")" ;;
  "api repos/cfg-is/cfgms/pulls/7/files"*)
    : > "$(dirname "$GH_LOG")/files-read"
    [[ "$GH_NS_FILES" == fail ]] && exit 1   # the read fails
    for r in $GH_NS_FILES; do
      IFS='|' read -r f o st <<< "$r"
      printf '{"filename":"%s","previous_filename":%s,"status":"%s"}\n' "$f" "$([[ -n "$o" ]] && printf '"%s"' "$o" || echo null)" "$st"
    done ;;
  # the merge base of base and head: GH_MERGE_BASE (default: the base, 1111...)
  "api repos/cfg-is/cfgms/compare/"*"--jq .merge_base_commit.sha") printf '%s\n' "${GH_MERGE_BASE:-1111111111111111111111111111111111111111}" ;;
  # a .md file's full text (raw): GH_MD_BASE at the base commit (1111...),
  # GH_MD_MB at the merge base 4444..., GH_MD_HEAD at any other; default:
  # the same frontmatter, another body. "missing" fails the read.
  "api -H Accept: application/vnd.github.raw repos/cfg-is/cfgms/contents/"*"?ref=4444444444444444444444444444444444444444")
    printf '%b' "${GH_MD_MB:----\\nname: x\\n---\\nold body\\n}" ;;
  "api -H Accept: application/vnd.github.raw repos/cfg-is/cfgms/contents/"*"?ref=1111111111111111111111111111111111111111")
    [[ "${GH_MD_BASE:-}" == missing ]] && exit 1
    printf '%b' "${GH_MD_BASE:----\\nname: x\\n---\\nold body\\n}" ;;
  "api -H Accept: application/vnd.github.raw repos/cfg-is/cfgms/contents/"*)
    [[ "${GH_MD_HEAD:-}" == missing ]] && exit 1
    printf '%b' "${GH_MD_HEAD:----\\nname: x\\n---\\nnew body\\n}" ;;
  "api repos/cfg-is/cfgms/git/trees/"*) printf '{"truncated":false,"tree":[{"path":".claude/tooling","mode":"160000"}]}\n' ;;
  # the tooling pointer check: old/new gitlink commits, .gitmodules, compares
  "api repos/cfg-is/cfgms/contents/.claude/tooling?ref=1111111111111111111111111111111111111111"*) printf '%s\n' 2222222222222222222222222222222222222222 ;;
  "api repos/cfg-is/cfgms/contents/.claude/tooling?ref="*) printf '%s\n' 3333333333333333333333333333333333333333 ;;
  "api repos/cfg-is/cfgms/contents/.gitmodules?ref=1111111111111111111111111111111111111111"*)
    printf '[submodule ".claude/tooling"]\n\tpath = .claude/tooling\n\turl = https://github.com/cfg-is/cfgms-tooling.git\n' | base64 -w0 ;;
  "api repos/cfg-is/cfgms-tooling/compare/main..."*) printf '%s\n' "${GH_CMP_MAIN:-behind}" ;;
  "api repos/cfg-is/cfgms-tooling/compare/"*) printf '%s\n' "${GH_CMP_FWD:-ahead}" ;;
  "api repos/cfg-is/cfgms/pulls/7 --jq .base.sha") printf '%s\n' "${GH_BASE_SHA-1111111111111111111111111111111111111111}" ;;
  "pr view"*)
    printf '{"number":7,"headRefName":"%s","baseRefName":"%s","state":"OPEN","isDraft":false,"headRepositoryOwner":{"login":"cfg-is"},"body":"the claim"}\n' "$GH_BRANCH" "${CFGMS_BASE_BRANCH:-main}" ;;
  "pr edit"*)  cat > /dev/null ;;
  "pr merge"*) ;;
  *) exit 1 ;;
esac
STUB
cat > "$SANDBOX/bin/dispatch-stub" <<'STUB'
#!/usr/bin/env bash
[[ "${1:-}" == check-pr-author ]] && exit 0
exit 1
STUB
printf '#!/usr/bin/env bash\nexit 0\n' > "$SANDBOX/bin/sleep"
chmod +x "$SANDBOX/bin/gh" "$SANDBOX/bin/dispatch-stub" "$SANDBOX/bin/sleep"

HEAD_A=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
HEAD_B=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
GH_CLOSES=0
GH_NS_FILES="docs/a.md||modified"
GH_LABELS=""
GH_STATE=queued
GH_AFTER_DEQUEUE=none

run() {  # run <branch> <command...>   (stdout+stderr in $out, exit code in $rc, gh calls in $calls)
  local branch="$1"; shift
  : > "$SANDBOX/gh.log"
  rm -f "$SANDBOX/files-read"
  rc=0
  out=$(GH_BODY="${GH_BODY:-}" GH_AUTHOR="${GH_AUTHOR:-}" GH_HEAD_MOVED="${GH_HEAD_MOVED:-}" GH_BRANCH="$branch" GH_HEAD="$HEAD_A" GH_CLOSES="$GH_CLOSES" GH_NS_FILES="$GH_NS_FILES" GH_MD_BASE="${GH_MD_BASE:-}" GH_MD_HEAD="${GH_MD_HEAD:-}" GH_MD_MB="${GH_MD_MB:-}" GH_MERGE_BASE="${GH_MERGE_BASE:-}" GH_LABELS="$GH_LABELS" GH_CMP_MAIN="${GH_CMP_MAIN:-}" GH_CMP_FWD="${GH_CMP_FWD:-}" CFGMS_TEST_TOKEN_LOGIN="${TOKEN_LOGIN-hostbot}" GH_STATE="$GH_STATE" GH_AFTER_DEQUEUE="$GH_AFTER_DEQUEUE" GH_LOG="$SANDBOX/gh.log" \
        PATH="$SANDBOX/bin:$PATH" HOME="$SANDBOX/home" \
        CFGMS_REVIEW_RECORD_DIR="$RECORDS" CFGMS_REVIEW_RECORD_DOCKER="$SANDBOX/bin/docker-none" \
        CFGMS_TEST_DISPATCH="$SANDBOX/bin/dispatch-stub" \
        CFGMS_TEST_PIPELINE_HELPER="$SCRIPT_DIR/mock-pipeline-helper.sh" \
        "$@" 2>&1) || rc=$?
  calls=$(cat "$SANDBOX/gh.log")
}

SLICE="feature/epic-6380-slice-1"
STORY="feature/story-12-agent"

echo ""
echo "slice_pr_guard.test.sh"
echo "----------------------"

printf '\n== the pipeline never repairs a slice ==\n'
run "$SLICE" "$POACT" dispatch-fix 7
check "dispatch-fix refuses a slice pull request" "$out" "DISPATCH_FIX_REFUSED:7:slice_pr_owner_repairs"
check "dispatch-fix on a slice exits 3" "$rc" "3"

run "$SLICE" "$POACT" resolve-conflict 7
check "resolve-conflict refuses a slice pull request" "$out" "RESOLVE_CONFLICT_REFUSED:7:slice_pr_owner_repairs"
check "resolve-conflict on a slice exits 3" "$rc" "3"

run "$SLICE" "$REBASE" 7
check "rebase-pr.sh refuses a slice pull request" "$out" "REBASE_REFUSED:7:slice_pr_owner_repairs"
check "rebase-pr.sh on a slice exits 3" "$rc" "3"

# Contrast: branches that are not a slice are not refused for this reason.
for other in "$STORY" feature/epic-6380-slice-1-agent feature/epic-6380-slice- xfeature/epic-1-slice-1; do
  run "$other" "$POACT" dispatch-fix 7
  check "dispatch-fix: '$other' is not treated as a slice" "$out" "slice_pr_owner_repairs" not
  run "$other" "$POACT" resolve-conflict 7
  check "resolve-conflict: '$other' is not treated as a slice" "$out" "slice_pr_owner_repairs" not
done

# A keyed slice (feature/slice-<T>-<n>, a slice of a private run) is a slice in
# every rule here.
KEYED="feature/slice-k7m2q5xa-2"
printf '\n== the pipeline never repairs a keyed slice ==\n'
run "$KEYED" "$POACT" dispatch-fix 7
check "dispatch-fix refuses a keyed slice" "$out" "DISPATCH_FIX_REFUSED:7:keyed_slice_branch"
check "dispatch-fix on a keyed slice exits 3" "$rc" "3"
run "$KEYED" "$POACT" resolve-conflict 7
check "resolve-conflict refuses a keyed slice" "$out" "RESOLVE_CONFLICT_REFUSED:7:keyed_slice_branch"
run "$KEYED" "$REBASE" 7
check "rebase-pr.sh refuses a keyed slice" "$out" "REBASE_REFUSED:7:keyed_slice_branch"
check "rebase-pr.sh on a keyed slice exits 3" "$rc" "3"
for other in feature/slice-K7m2q5xa-2 feature/slice-k7m2q5x0-2 feature/slice-k7m2q5xa-0 feature/slice-k7m2q5xa-2-agent xfeature/slice-k7m2q5xa-2; do
  run "$other" "$POACT" dispatch-fix 7
  check "dispatch-fix: '$other' is not treated as a keyed slice" "$out" "slice_pr_owner_repairs" not
  check "dispatch-fix: '$other' is in the keyed name space, so refused" "$out" "keyed_slice_branch"
  run "$other" "$POACT" resolve-conflict 7
  check "resolve-conflict: '$other' is not treated as a keyed slice" "$out" "slice_pr_owner_repairs" not
  check "resolve-conflict: '$other' is in the keyed name space, so refused" "$out" "keyed_slice_branch"
  run "$other" "$REBASE" 7
  check "rebase-pr.sh: '$other' is in the keyed name space, so refused" "$out" "REBASE_REFUSED:7:keyed_slice_branch"
  check "rebase-pr.sh: '$other' exits 3" "$rc" "3"
  run "$other" "$REBASE" 7
  check "rebase-pr.sh: '$other' is not treated as a keyed slice" "$out" "slice_pr_owner_repairs" not
done

printf '\n== enqueue: a story pull request (the path the slice checks compare with) ==\n'
run "$STORY" "$POACT" enqueue 7 12
check "story: enqueued" "$out" "ENQUEUED:7"
check "story: the closing reference is written into the body" "$calls" "pr edit 7"
check "story: the merge is bound to the head" "$calls" "pr merge 7 --repo cfg-is/cfgms --squash --match-head-commit ${HEAD_A}"
check "story: no slice note" "$out" "ENQUEUE_NOTE" not
run "$STORY" "$POACT" enqueue 7 12 --head "$HEAD_B"
check "story: --head for another commit is refused" "$out" "ENQUEUE_REFUSED:7:head_moved_since_review"
check "story: ... and nothing is merged" "$calls" "pr merge" not
check "story: ... and the body is not edited" "$calls" "pr edit" not
run "$STORY" "$POACT" enqueue 7 12 --head "$HEAD_A"
check "story: --head for the head is enqueued" "$out" "ENQUEUED:7"
run "$STORY" "$POACT" enqueue 7 --head nonsense
check "a --head that is no commit id is refused" "$out" "ENQUEUE_REFUSED:7:bad_head_argument"
check "... and nothing is merged" "$calls" "pr merge" not
run "$STORY" "$POACT" enqueue 7 --head
check "a --head with no value is refused" "$out" "ENQUEUE_REFUSED:7:bad_head_argument"
check "... and nothing is merged" "$calls" "pr merge" not
run "$STORY" "$POACT" enqueue 7 12 13
check "two story arguments: the first one is used, as before" "$out" "PATCHED_FIXES:7 (added Fixes #12)"
GH_STATE=SQUASH
run "$STORY" "$POACT" enqueue 7 12
check "story: armed for auto-merge counts as enqueued" "$out" "ENQUEUED:7"
check "story: ... and stays armed" "$calls" "--disable-auto" not
GH_STATE=queued
run unreadable "$POACT" enqueue 7 12
check "a branch that cannot be read refuses the enqueue" "$out" "ENQUEUE_REFUSED:7:branch_unknown"
check "... and writes no closing reference" "$calls" "pr edit" not
check "... and merges nothing" "$calls" "pr merge" not

printf '\n== enqueue: a pull request with no story ==\n'
NOSTORY="feature/tooling-pointer-c6a0f1a"
run "$NOSTORY" "$POACT" enqueue 7
check "no-story without --head is refused" "$out" "ENQUEUE_REFUSED:7:no_story_pr_needs_reviewed_head"
check "no-story without --head exits 3" "$rc" "3"
check "no-story without --head: nothing is merged" "$calls" "pr merge" not
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_B"
check "no-story whose head moved after the review is refused" "$out" "ENQUEUE_REFUSED:7:head_moved_since_review"
check "no-story whose head moved: nothing is merged" "$calls" "pr merge" not
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "no-story at the reviewed head: enqueued" "$out" "ENQUEUED:7"
check "no-story: the merge is bound to the reviewed head" "$calls" "pr merge 7 --repo cfg-is/cfgms --squash --match-head-commit ${HEAD_A}"
check "no-story: the body is not edited" "$calls" "pr edit" not

# The class at the head (no_story_class.py). The release hooks of
# agent-dispatch.sh stand in for the label actor, its permission and its
# approvals: a person released a head when the label is on, the actor is
# push+, and the actor approved exactly that head.
REL=(env CFGMS_TEST_ACTOR_LOGIN=maint CFGMS_TEST_ACTOR_PERM=admin CFGMS_TEST_HEAD_OID="$HEAD_A")
GH_NS_FILES=".claude/settings.json||modified docs/a.md||modified"
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class (settings), no release: refused" "$out" "ENQUEUE_REFUSED:7:no_story_needs_human_release (.claude/settings.json)"
check "the refusal names both ways" "$out" "a maintainer with another account applies human-reviewed:ok and approves this head; or the repository owner merges it in GitHub after reading it"
check "approval class, no release: nothing is merged" "$calls" "pr merge" not
GH_LABELS="human-reviewed:ok"
run "$NOSTORY" "${REL[@]}" CFGMS_TEST_APPROVALS="maint ${HEAD_B}" "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class, the person approved another commit: refused" "$out" "no_story_needs_human_release"
run "$NOSTORY" "${REL[@]}" CFGMS_TEST_APPROVALS="maint ${HEAD_A}" CFGMS_TEST_ACTOR_PERM=read "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class, the label actor is read-only: refused" "$out" "no_story_needs_human_release"
run "$NOSTORY" "${REL[@]}" CFGMS_TEST_APPROVALS="maint ${HEAD_A}" "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class, released for this head: enqueued" "$out" "ENQUEUED:7"
check "approval class, released: bound to the head" "$calls" "pr merge 7 --repo cfg-is/cfgms --squash --match-head-commit ${HEAD_A}"
# the token's own account (every agent holds it) cannot release class approval
TOKEN_LOGIN=maint run "$NOSTORY" "${REL[@]}" CFGMS_TEST_APPROVALS="maint ${HEAD_A}" "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class, released by the token's own account: refused" "$out" "no_story_needs_human_release"
TOKEN_LOGIN=MAINT run "$NOSTORY" "${REL[@]}" CFGMS_TEST_APPROVALS="maint ${HEAD_A}" "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class, the token account in another case: refused" "$out" "no_story_needs_human_release"
TOKEN_LOGIN="" run "$NOSTORY" "${REL[@]}" CFGMS_TEST_APPROVALS="maint ${HEAD_A}" "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class, token account unknown: refused (fail closed)" "$out" "no_story_needs_human_release"
GH_NS_FILES="docs/development/x.md||modified"
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "docs/development is class approval at enqueue" "$out" "no_story_needs_human_release (docs/development/x.md)"
GH_NS_FILES=".claude/settings.json||modified docs/a.md||modified"
GH_LABELS=""
run "$NOSTORY" "${REL[@]}" CFGMS_TEST_APPROVALS="maint ${HEAD_A}" "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class, an approval but no label: refused" "$out" "no_story_needs_human_release"
for ap in docs/product/vision.md docs/architecture/decisions/031-x.md .claude/settings.local.json .claude/hooks/x.sh \
          .claude/pipeline.yaml .claude/skills/a/run.sh .claude/skills/a/hooks/b.md; do
  GH_NS_FILES="${ap}||modified"
  run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
  check "approval class ($ap), no release: refused" "$out" "ENQUEUE_REFUSED:7:no_story_needs_human_release (${ap})"
done
# an agent .md whose frontmatter block differs between base and head, or
# that cannot be read: approval
for h in '---\nname: x\ntools: Read, Bash\n---\nnew body\n' '---\nname: y\n---\nnew body\n' missing; do
  GH_NS_FILES=".claude/agents/x.md||modified"
  GH_MD_HEAD="$h"
  run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
  check "approval class (head ${h:0:24}), no release: refused" "$out" "ENQUEUE_REFUSED:7:no_story_needs_human_release (.claude/agents/x.md)"
done
GH_MD_HEAD=""
# the merge base is read too: a head that matches the base tip but not the
# merge base is approval; a merge base that cannot be read is approval
GH_NS_FILES=".claude/agents/x.md||modified"
GH_MERGE_BASE=4444444444444444444444444444444444444444
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, the same frontmatter at merge base, base and head: not approval" "$out" "no_story_needs_human_release" not
GH_MD_MB='---\nname: x\ntools: Read\n---\nold body\n'
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class (head differs from the merge base), no release: refused" "$out" "ENQUEUE_REFUSED:7:no_story_needs_human_release (.claude/agents/x.md)"
GH_MD_MB=""
GH_MERGE_BASE=unreadable
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class (merge base unreadable), no release: refused" "$out" "ENQUEUE_REFUSED:7:no_story_needs_human_release (.claude/agents/x.md)"
GH_MERGE_BASE=""
# a new agent file with frontmatter: approval
GH_NS_FILES=".claude/agents/new.md||added"
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "approval class (a new agent file), no release: refused" "$out" "ENQUEUE_REFUSED:7:no_story_needs_human_release (.claude/agents/new.md)"
GH_NS_FILES="docs/a.md|.claude/settings.json|renamed"
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "a rename out of .claude/settings.json counts the old name: refused" "$out" "no_story_needs_human_release (.claude/settings.json)"
GH_NS_FILES=".claude/tooling||modified go.mod||modified"
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "product code at the head: refused" "$out" "ENQUEUE_REFUSED:7:no_story_product_code (go.mod)"
check "product code: nothing is merged" "$calls" "pr merge" not
GH_NS_FILES=""
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "files that cannot be read: refused" "$out" "ENQUEUE_REFUSED:7:no_story_files_unknown"
GH_NS_FILES="fail"
run "adr/issue-7" "$POACT" enqueue 7 --head "$HEAD_A"
check "file read fails (ADR rule), adr/ branch: refused" "$out" "ENQUEUE_REFUSED:7:adr_files_unknown"
check "file read fails (ADR rule): nothing is merged" "$calls" "pr merge" not
run "$STORY" "$POACT" enqueue 7 12 --head "$HEAD_A"
check "file read fails, story branch: the ADR rule does not read files" "$calls" "pulls/7/files" not
check "file read fails, story branch: enqueued as before" "$out" "ENQUEUED:7"
GH_NS_FILES="docs/architecture/decisions/038-a.md||added"
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "an ADR change with no release: refused as approval" "$out" "ENQUEUE_REFUSED:7:no_story_needs_human_release"
check "an ADR change with no release: nothing is merged" "$calls" "pr merge" not
run "$STORY" "$POACT" enqueue 7 12 --head "$HEAD_A"
check "an ADR change on a story branch: allowed (today's behaviour)" "$out" "ENQUEUED:7"
check "an ADR change on a story branch: no ADR refusal" "$out" "adr_" not
GH_NS_FILES="docs/a.md||added"
run "adr/issue-7" "$POACT" enqueue 7 --head "$HEAD_A"
check "an adr/ branch of class auto: refused" "$out" "ENQUEUE_REFUSED:7:adr_change_not_approval_class"
check "an adr/ branch of class auto: nothing is merged" "$calls" "pr merge" not
run "adr/issue-7" "$POACT" enqueue 7 12 --head "$HEAD_A"
check "an adr/ branch with a story argument: refused" "$out" "ENQUEUE_REFUSED:7:adr_change_needs_no_story_approval"
# The attack: a story-linked ADR PR. adr/issue-7 whose body or commit closes
# an issue (GitHub's closing reference), no story argument: the story way.
GH_NS_FILES="docs/architecture/decisions/038-a.md||added"
GH_CLOSES=12
run "adr/issue-7" "$POACT" enqueue 7 --head "$HEAD_A"
check "adr/issue-7 with a closing reference: refused" "$out" "ENQUEUE_REFUSED:7:adr_change_needs_no_story_approval"
check "adr/issue-7 with a closing reference: nothing is merged" "$calls" "pr merge" not
run "adr/issue-7" "$POACT" enqueue 7
check "adr/issue-7 with a closing reference, no --head: refused by the ADR rule" "$out" "ENQUEUE_REFUSED:7:adr_change_needs_no_story_approval"
GH_HEAD_MOVED=9999999999999999999999999999999999999999 run "adr/issue-7" "$POACT" enqueue 7 12
check "adr/ branch: a push during the file read refuses" "$out" "ENQUEUE_REFUSED:7:head_moved_during_adr_check"
check "adr/ branch: a push during the file read: nothing is merged" "$calls" "pr merge" not
GH_HEAD_MOVED=9999999999999999999999999999999999999999 run "$STORY" "$POACT" enqueue 7 12
check "story branch: no ADR file read, no second head read" "$out" "head_moved_during_adr_check" not
run "ADR/issue-7" "$POACT" enqueue 7 --head "$HEAD_A"
check "ADR/issue-7 (upper case) with a closing reference: refused" "$out" "ENQUEUE_REFUSED:7:adr_change_needs_no_story_approval"
run "Adr/Issue-7" "$POACT" enqueue 7 12 --head "$HEAD_A"
check "Adr/Issue-7 with a story argument: refused" "$out" "ENQUEUE_REFUSED:7:adr_change_needs_no_story_approval"
run "feature/x" "$POACT" enqueue 7 --head "$HEAD_A"
check "an ADR change with a closing reference on another branch: no ADR refusal" "$out" "adr_" not
GH_CLOSES=0
# == class claude_dir: two clean review runs of the head, from the host's records ==
body_sha() {  # body_sha <PR body>: its body hash (review_record.py body_sha256)
  printf '%s' "$1" | sha256sum | cut -d' ' -f1
}
# rec <run_id> <head> <verdict> [findings] [pr] [PR body the run was started with, default "the claim"]
#   -- a counted record, as collect writes it
rec() {
  mkdir -p "$RECORDS/runs"
  chmod 700 "$RECORDS" "$RECORDS/runs"
  printf '{"repo":"cfg-is/cfgms","pr":%s,"head":"%s","body":"%s","run_id":"%s","verdict":"%s","findings":%s}\n' \
    "${5:-7}" "$2" "$(body_sha "${6:-the claim}")" "$1" "$3" "${4:-0}" > "$RECORDS/runs/$1.json"
  chmod 600 "$RECORDS/runs/$1.json"
}
R1=r20261201T000000Z-7-0000000000000001
R2=r20261201T000000Z-7-0000000000000002
R3=r20261201T000000Z-7-0000000000000003
for cd in .claude/agents/x.md .claude/commands/x.md .claude/tooling; do
  GH_NS_FILES="${cd}||modified"
  rm -rf "$RECORDS"
  run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
  check "claude_dir ($cd), no records: refused with the count" "$out" "ENQUEUE_REFUSED:7:claude_dir_needs_two_clean_reviews (have 0 at aaaaaaa)"
  check "claude_dir ($cd), no records: exits 3" "$rc" "3"
  check "claude_dir ($cd), no records: nothing is merged" "$calls" "pr merge" not
  check "claude_dir ($cd): a person's release is not asked for" "$out" "no_story_needs_human_release" not
done
GH_NS_FILES=".claude/agents/x.md||modified docs/a.md||modified"
rm -rf "$RECORDS"
rec "$R1" "$HEAD_A" PASS
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, one clean run: refused" "$out" "ENQUEUE_REFUSED:7:claude_dir_needs_two_clean_reviews (have 1 at aaaaaaa)"
check "claude_dir, one clean run: nothing is merged" "$calls" "pr merge" not
rec "$R2" "$HEAD_A" PASS
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, two clean runs of the head: enqueued" "$out" "ENQUEUED:7"
check "claude_dir, two clean runs: bound to the head" "$calls" "pr merge 7 --repo cfg-is/cfgms --squash --match-head-commit ${HEAD_A}"
rec "$R3" "$HEAD_A" FAIL 2
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, two PASS and a FAIL of the head: refused" "$out" "ENQUEUE_REFUSED:7:claude_dir_needs_two_clean_reviews (have 2 at aaaaaaa)"
check "claude_dir, a FAIL: says the FAIL blocks" "$out" "FAILED this head"
check "claude_dir, a FAIL: nothing is merged" "$calls" "pr merge" not
rm -rf "$RECORDS"
# a PASS and a FAIL with PR body b1, then the body is edited to b2
# (cfgms-tooling #205): only runs started with the current body count
rec "$R1" "$HEAD_A" PASS 0 7 "the claim: one file"
rec "$R2" "$HEAD_A" FAIL 2 7 "the claim: one file"
GH_BODY="the claim: one file" run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, a FAIL with the current body: refused" "$out" "ENQUEUE_REFUSED:7:claude_dir_needs_two_clean_reviews (have 1 at aaaaaaa)"
GH_BODY="the claim: two files" run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, body edited: runs of the old body count for nothing" "$out" "ENQUEUE_REFUSED:7:claude_dir_needs_two_clean_reviews (have 0 at aaaaaaa)"
check "claude_dir, body edited: the old FAIL does not block" "$out" "FAILED this head" not
rec "$R3" "$HEAD_A" PASS 0 7 "the claim: two files"
GH_BODY="the claim: two files" run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, one clean run with the new body: refused" "$out" "ENQUEUE_REFUSED:7:claude_dir_needs_two_clean_reviews (have 1 at aaaaaaa)"
check "claude_dir, one clean run with the new body: nothing is merged" "$calls" "pr merge" not
rec r20261201T000000Z-7-0000000000000004 "$HEAD_A" PASS 0 7 "the claim: two files"
GH_BODY="the claim: two files" run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, two clean runs with the new body: enqueued" "$out" "ENQUEUED:7"
check "claude_dir, two clean runs with the new body: bound to the head" "$calls" "pr merge 7 --repo cfg-is/cfgms --squash --match-head-commit ${HEAD_A}"
GH_BODY=unreadable run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, the body cannot be read: refused" "$out" "ENQUEUE_REFUSED:7:pr_body_unknown"
check "claude_dir, the body cannot be read: nothing is merged" "$calls" "pr merge" not
# a record from before body hashes never counts
rm -rf "$RECORDS"
rec "$R1" "$HEAD_A" PASS
rec "$R2" "$HEAD_A" PASS
sed -i 's/"body":"[0-9a-f]*",//' "$RECORDS/runs/$R2.json"
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, a record with no body hash is not counted" "$out" "(have 1 at aaaaaaa)"
rm -rf "$RECORDS"
rec "$R1" "$HEAD_B" PASS
rec "$R2" "$HEAD_B" PASS
rec "$R3" "$HEAD_A" PASS
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, clean runs of an older head do not count" "$out" "ENQUEUE_REFUSED:7:claude_dir_needs_two_clean_reviews (have 1 at aaaaaaa)"
rm -rf "$RECORDS"
rec "$R1" "$HEAD_A" PASS
rec "$R2" "$HEAD_A" PASS 0 8
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, a clean run of another PR does not count" "$out" "(have 1 at aaaaaaa)"
rm -rf "$RECORDS"
rec "$R1" "$HEAD_A" PASS
rec "$R2" "$HEAD_A" PASS
chmod 644 "$RECORDS/runs/$R2.json"
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, a record others can read is not counted" "$out" "(have 1 at aaaaaaa)"
chmod 600 "$RECORDS/runs/$R2.json"
chmod 777 "$RECORDS/runs"
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, a record folder others can write: refused (fail closed)" "$out" "ENQUEUE_REFUSED:7:claude_dir_review_records_unknown (at aaaaaaa)"
check "claude_dir, untrusted folder: nothing is merged" "$calls" "pr merge" not
chmod 700 "$RECORDS/runs"
# a verdict that only sits in a container's outbox is not counted until the
# host collects it, and the host takes the PR and head from its own record
rm -rf "$RECORDS"
rec "$R1" "$HEAD_A" PASS
mkdir -p "$RECORDS/pending" "$RECORDS/outbox/$R2"
chmod 700 "$RECORDS/pending" "$RECORDS/outbox" "$RECORDS/outbox/$R2"
printf '{"repo":"cfg-is/cfgms","pr":7,"head":"%s","body":"%s","run_id":"%s","started_at":"x"}\n' "$HEAD_A" "$(body_sha "the claim")" "$R2" > "$RECORDS/pending/$R2.json"
chmod 600 "$RECORDS/pending/$R2.json"
printf '{"pr":7,"head":"%s","verdict":"PASS","findings":0}\n' "$HEAD_A" > "$RECORDS/outbox/$R2/verdict.json"
run "$NOSTORY" env CFGMS_TEST_REVIEW_RECORD_NOW="$(( $(date +%s) + 10 ))" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, a run inside its grace time is not counted yet" "$out" "(have 1 at aaaaaaa)"
run "$NOSTORY" env CFGMS_REVIEW_RECORD_DOCKER="$SANDBOX/bin/docker-exited0" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, the host collects a run whose container exited 0: enqueued" "$out" "ENQUEUED:7"
rm -rf "$RECORDS"
# no container left to show the exit code: after the grace time the run is
# closed as NONE and its PASS is not counted
rec "$R1" "$HEAD_A" PASS
mkdir -p "$RECORDS/pending" "$RECORDS/outbox/$R3"
chmod 700 "$RECORDS/pending" "$RECORDS/outbox" "$RECORDS/outbox/$R3"
printf '{"repo":"cfg-is/cfgms","pr":7,"head":"%s","body":"%s","run_id":"%s","started_at":"x"}\n' "$HEAD_A" "$(body_sha "the claim")" "$R3" > "$RECORDS/pending/$R3.json"
chmod 600 "$RECORDS/pending/$R3.json"
printf '{"pr":7,"head":"%s","verdict":"PASS","findings":0}\n' "$HEAD_A" > "$RECORDS/outbox/$R3/verdict.json"
run "$NOSTORY" env CFGMS_TEST_REVIEW_RECORD_NOW="$(( $(date +%s) + 3600 ))" "$POACT" enqueue 7 --head "$HEAD_A"
check "claude_dir, no container left after the grace time: the PASS is not counted" "$out" "(have 1 at aaaaaaa)"
check "claude_dir, no exit code: nothing is merged" "$calls" "pr merge" not
rm -rf "$RECORDS"
# the tooling pointer is class claude_dir; with two clean runs it is still
# checked at enqueue
GH_NS_FILES=".claude/tooling||modified"
rec "$R1" "$HEAD_A" PASS
rec "$R2" "$HEAD_A" PASS
GH_CMP_MAIN=ahead
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "pointer not on tooling main: refused at enqueue" "$out" "ENQUEUE_REFUSED:7:tooling_pointer_not_on_main"
check "pointer not on main: nothing is merged" "$calls" "pr merge" not
GH_CMP_MAIN=""
GH_CMP_FWD=behind
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "pointer moved backward: refused at enqueue" "$out" "ENQUEUE_REFUSED:7:tooling_pointer_not_forward"
GH_CMP_FWD=""
# A base commit that cannot be read (empty, or an error body) is unknown, never
# the default branch's pointer.
run "$NOSTORY" env GH_BASE_SHA="" "$POACT" enqueue 7 --head "$HEAD_A"
check "base commit unreadable: refused at enqueue" "$out" "ENQUEUE_REFUSED:7:tooling_pointer_unknown"
check "base commit unreadable: nothing is merged" "$calls" "pr merge" not
run "$NOSTORY" env GH_BASE_SHA='{"message":"Not Found"}' "$POACT" enqueue 7 --head "$HEAD_A"
check "base read returns an error body: refused at enqueue" "$out" "ENQUEUE_REFUSED:7:tooling_pointer_unknown"
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "pointer released, on main and forward: enqueued" "$out" "ENQUEUED:7"
rm -rf "$RECORDS"
GH_LABELS=""
GH_NS_FILES="docs/a.md||modified"
GH_CLOSES=12
run "$NOSTORY" "$POACT" enqueue 7
check "a PR that GitHub closes an issue with is not no-story: no head needed" "$out" "no_story_pr_needs_reviewed_head" not
GH_CLOSES=0

printf '\n== enqueue: a slice ==\n'
run "$SLICE" "$POACT" enqueue 7 6380 --head "$HEAD_A"
check "slice: enqueued" "$out" "ENQUEUED:7"
check "slice: the story argument is dropped, and said so" "$out" "ENQUEUE_NOTE:7:slice_pr_story_argument_ignored"
check "slice: the body is not edited (no closing reference for the epic)" "$calls" "pr edit" not
check "slice: no PATCHED_FIXES" "$out" "PATCHED_FIXES" not
check "slice: the merge is bound to the reviewed head" "$calls" "pr merge 7 --repo cfg-is/cfgms --squash --match-head-commit ${HEAD_A}"

run "$SLICE" "$POACT" enqueue 7 --head "$HEAD_A"
check "slice with no story argument: enqueued, no note" "$out" "ENQUEUED:7"
check "slice with no story argument: no note" "$out" "ENQUEUE_NOTE" not

run "$SLICE" "$POACT" enqueue 7
check "slice without --head is refused" "$out" "ENQUEUE_REFUSED:7:slice_pr_needs_reviewed_head"
check "slice without --head exits 3" "$rc" "3"
check "slice without --head: nothing is merged" "$calls" "pr merge" not

run "$SLICE" "$POACT" enqueue 7 --head "$HEAD_B"
check "slice whose head moved after the review is refused" "$out" "ENQUEUE_REFUSED:7:head_moved_since_review"
check "slice whose head moved: exits 3" "$rc" "3"
check "slice whose head moved: nothing is merged" "$calls" "pr merge" not

GH_CLOSES=1
run "$SLICE" "$POACT" enqueue 7 --head "$HEAD_A"
check "slice that closes an issue is refused" "$out" "ENQUEUE_REFUSED:7:slice_pr_closes_an_issue"
check "slice that closes an issue: nothing is merged" "$calls" "pr merge" not
GH_CLOSES=unreadable
run "$SLICE" "$POACT" enqueue 7 --head "$HEAD_A"
check "slice whose closing references cannot be read is refused" "$out" "ENQUEUE_REFUSED:7:slice_pr_closes_an_issue"
check "slice whose closing references cannot be read: nothing is merged" "$calls" "pr merge" not
GH_CLOSES=0

# A slice is queued or nothing: armed auto-merge would take a later round
# that nobody reviewed.
for st in SQUASH none; do
  GH_STATE="$st"
  run "$SLICE" "$POACT" enqueue 7 --head "$HEAD_A"
  check "slice not queued after the merge call (state $st) is refused" "$out" "ENQUEUE_REFUSED:7:slice_pr_not_queued"
  check "slice not queued (state $st): auto-merge is disarmed" "$calls" "pr merge 7 --repo cfg-is/cfgms --disable-auto"
  check "slice not queued (state $st): not reported as enqueued" "$out" "ENQUEUED:7" not
done
# The same for a no-story PR: a later push would ride the arming.
for st in SQUASH none; do
  GH_STATE="$st"
  run feature/tooling-pointer-c6a0f1a "$POACT" enqueue 7 --head "$HEAD_A"
  check "no-story not queued after the merge call (state $st) is refused" "$out" "ENQUEUE_REFUSED:7:no_story_pr_not_queued"
  check "no-story not queued (state $st): auto-merge is disarmed" "$calls" "pr merge 7 --repo cfg-is/cfgms --disable-auto"
  check "no-story not queued (state $st): not reported as enqueued" "$out" "ENQUEUED:7" not
done
GH_STATE=queued

printf '\n== enqueue: a keyed slice (a slice of a private run) ==\n'
run "$KEYED" "$POACT" enqueue 7 --head "$HEAD_A"
check "keyed slice: enqueued, with no story argument and no Fixes line" "$out" "ENQUEUED:7"
check "keyed slice: it is not a no-story PR (no class read, no records needed)" "$out" "no_story_pr" not
check "keyed slice: the body is not edited (no closing reference)" "$calls" "pr edit" not
check "keyed slice: no PATCHED_FIXES" "$out" "PATCHED_FIXES" not
check "keyed slice: the merge is bound to the reviewed head" "$calls" "pr merge 7 --repo cfg-is/cfgms --squash --match-head-commit ${HEAD_A}"
run "$KEYED" "$POACT" enqueue 7 6380 --head "$HEAD_A"
check "keyed slice: a story argument is dropped, and said so" "$out" "ENQUEUE_NOTE:7:slice_pr_story_argument_ignored"
check "keyed slice with a story argument: the body is not edited" "$calls" "pr edit" not
run "$KEYED" "$POACT" enqueue 7
check "keyed slice without --head is refused" "$out" "ENQUEUE_REFUSED:7:slice_pr_needs_reviewed_head"
check "keyed slice without --head: nothing is merged" "$calls" "pr merge" not
run "$KEYED" "$POACT" enqueue 7 --head "$HEAD_B"
check "keyed slice whose head moved after the review is refused" "$out" "ENQUEUE_REFUSED:7:head_moved_since_review"
check "keyed slice whose head moved: nothing is merged" "$calls" "pr merge" not
GH_CLOSES=1
run "$KEYED" "$POACT" enqueue 7 --head "$HEAD_A"
check "keyed slice that closes an issue is refused" "$out" "ENQUEUE_REFUSED:7:slice_pr_closes_an_issue"
GH_CLOSES=unreadable
run "$KEYED" "$POACT" enqueue 7 --head "$HEAD_A"
check "keyed slice whose closing references cannot be read is refused" "$out" "ENQUEUE_REFUSED:7:slice_pr_closes_an_issue"
GH_CLOSES=0
for st in SQUASH none; do
  GH_STATE="$st"
  run "$KEYED" "$POACT" enqueue 7 --head "$HEAD_A"
  check "keyed slice not queued after the merge call (state $st) is refused" "$out" "ENQUEUE_REFUSED:7:slice_pr_not_queued"
  check "keyed slice not queued (state $st): auto-merge is disarmed" "$calls" "pr merge 7 --repo cfg-is/cfgms --disable-auto"
done
GH_STATE=queued
# a name in the keyed name space that is not the exact form is refused: it takes
# neither the slice way nor the story or no-story way (no closing reference is
# ever written for it)
for other in feature/slice-K7m2q5xa-2 feature/slice-k7m2q5x0-2 feature/slice-k7m2q5xa-0 feature/slice-k7m2q5xa-2-agent xfeature/slice-k7m2q5xa-2; do
  for extra in "" "6380"; do
    run "$other" "$POACT" enqueue 7 $extra --head "$HEAD_A"
    check "near-miss '$other' (story '$extra'): refused keyed_slice_branch" "$out" "ENQUEUE_REFUSED:7:keyed_slice_branch"
    check "near-miss '$other' (story '$extra'): body not edited, nothing merged" "$calls" "pr edit" not
    check "near-miss '$other' (story '$extra'): nothing merged" "$calls" "pr merge" not
  done
done
# a keyed slice with a story argument: the story way is never taken
run "$KEYED" "$POACT" enqueue 7 6380 --head "$HEAD_A"
check "keyed slice with a story argument: no closing reference written" "$out" "PATCHED_FIXES" not
check "keyed slice with a story argument: the body is not edited" "$calls" "pr edit" not

printf '\n== rerun: a comment on a keyed pull request passes the public-text guard ==\n'
EMPTY_RUNS="$SANDBOX/no-runs"
mkdir -p "$EMPTY_RUNS"
export CFGMS_FSM_RUNS_DIR="$EMPTY_RUNS"
run "$KEYED" "$POACT" rerun 7 "a plain note"
check "keyed slice: no guard data, the comment is refused (fail closed)" "$out" "PUBLIC_TEXT_GUARD_UNAVAILABLE"
check "keyed slice: nothing is re-run or posted" "$calls" "pr comment" not
check "keyed slice: nothing is re-run" "$calls" "run rerun" not
run "$KEYED" "$POACT" rerun 7
check "keyed slice: no comment, the verb goes on as before" "$out" "no_failing_runs"
for other in feature/slice-K7m2q5xa-2 xfeature/slice-k7m2q5xa-2; do
  run "$other" "$POACT" rerun 7 "a plain note"
  check "near-miss '$other': the comment is refused" "$out" "PUBLIC_TEXT_GUARD_UNAVAILABLE"
  check "near-miss '$other': nothing posted" "$calls" "pr comment" not
done
run unreadable "$POACT" rerun 7 "a plain note"
check "branch unreadable: the comment is refused (fail closed)" "$out" "could not be read"
check "branch unreadable: nothing posted" "$calls" "pr comment" not
for b in "$SLICE" "$STORY"; do
  run "$b" "$POACT" rerun 7 "a plain note"
  check "'$b': a comment is not held back by the keyed guard" "$out" "no_failing_runs"
done
unset CFGMS_FSM_RUNS_DIR

printf '\n== class dependency: only a Dependabot PR that passes the gate, one clean run ==\n'
# The gate (dependabot_gate.py) reads every GitHub answer from its fixture
# (CFGMS_TEST_DEPENDABOT_FIXTURE); without one the stand-in gh fails the
# reads, which must refuse (fail closed). GH_AUTHOR is the gh login.
DEPBR="dependabot/go_modules/x-1"
DEP_FX="$SANDBOX/dep-fixture.json"
dep_fx() {  # dep_fx [<extra opts as JSON members>]
  python3 "$SCRIPT_DIR/dependabot_fixture.py" \
    "{\"head\": \"$HEAD_A\", \"ref\": \"$DEPBR\", \"files\": [[\"go.mod\", \"modified\"], [\"go.sum\", \"modified\"]]${1:+, $1}}" > "$DEP_FX"
}
dep_fx
export CFGMS_TEST_DEPENDABOT_FIXTURE="$DEP_FX"
GH_AUTHOR=app/dependabot
GH_NS_FILES="go.mod||modified go.sum||modified"
rm -rf "$RECORDS"
run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
check "dependency (Dependabot), no records: refused with the count" "$out" "ENQUEUE_REFUSED:7:dependency_needs_one_clean_review (have 0 at aaaaaaa"
check "dependency (Dependabot), no records: nothing is merged" "$calls" "pr merge" not
rec "$R1" "$HEAD_A" PASS
run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
check "dependency (Dependabot), one clean run of the head: enqueued" "$out" "ENQUEUED:7"
check "dependency (Dependabot), one clean run: bound to the head" "$calls" "pr merge 7 --repo cfg-is/cfgms --squash --match-head-commit ${HEAD_A}"
# the body is upstream text: it is read only for its body hash (the review
# records count runs of the current body), never for a story
body_story_reads=$(grep -cx '.*--jq \.body' <<< "$calls" || true)
check "dependency (Dependabot): the body is not read for a story" "$body_story_reads" "0"
check "dependency (Dependabot): the body is read for its hash" "$calls" '--json body --jq .body // ""'
GH_BODY="the claim, edited" run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
check "dependency (Dependabot), a clean run with an older body: refused" "$out" "ENQUEUE_REFUSED:7:dependency_needs_one_clean_review (have 0 at aaaaaaa"
check "dependency (Dependabot): no Fixes line is written" "$calls" "pr edit" not
# a story argument: refused, whatever the records say
run "$DEPBR" "$POACT" enqueue 7 4242 --head "$HEAD_A"
check "Dependabot PR with a story argument: refused" "$out" "ENQUEUE_REFUSED:7:dependabot_pr_takes_no_story"
check "Dependabot PR with a story argument: nothing is merged" "$calls" "pr merge" not
# a closing reference GitHub reads does not make it a story PR
GH_CLOSES=4242
run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
check "Dependabot PR closing an issue: still the dependency way, enqueued" "$out" "ENQUEUED:7"
GH_CLOSES=0
# the author cannot be read: refused
GH_AUTHOR=unreadable
run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
check "author unreadable: refused" "$out" "ENQUEUE_REFUSED:7:author_unknown"
GH_AUTHOR=empty
run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
check "author empty: refused" "$out" "ENQUEUE_REFUSED:7:author_unknown"
GH_AUTHOR=app/dependabot
rec "$R2" "$HEAD_A" FAIL 1
run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
check "dependency (Dependabot), a PASS and a FAIL of the head: refused" "$out" "ENQUEUE_REFUSED:7:dependency_needs_one_clean_review (have 1 at aaaaaaa, 1 FAILED)"
check "dependency (Dependabot), a FAIL: nothing is merged" "$calls" "pr merge" not
rm -rf "$RECORDS"
rec "$R1" "$HEAD_A" PASS
# the gate refuses: product code, even with a clean run
for bad in '"uid": 1' '"commits": [{"author": {"id": 5}, "committer": {"id": 19864447}, "commit": {"verification": {"verified": true}}}]' \
           '"contents": {"head:go.mod": {"type": "file", "text": "module example.com/m\n\ngo 1.22\n\nrequire golang.org/x/text v0.3.8\n\nreplace golang.org/x/text => ../t\n"}}' \
           '"contents": {"head:go.sum": {"type": "symlink", "text": null}}'; do
  dep_fx "$bad"
  run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
  check "dependency paths, gate refuses (${bad:0:24}): product code" "$out" "ENQUEUE_REFUSED:7:no_story_product_code (go.mod)"
  check "dependency paths, gate refuses (${bad:0:24}): nothing is merged" "$calls" "pr merge" not
done
dep_fx
unset CFGMS_TEST_DEPENDABOT_FIXTURE
GH_AUTHOR=jrdnr
run "$NOSTORY" "$POACT" enqueue 7 --head "$HEAD_A"
check "dependency paths, an agent's own no-story PR: product code" "$out" "ENQUEUE_REFUSED:7:no_story_product_code (go.mod)"
check "dependency paths, an agent's own PR: nothing is merged" "$calls" "pr merge" not
export CFGMS_TEST_DEPENDABOT_FIXTURE="$DEP_FX"
GH_AUTHOR=app/dependabot
dep_fx '"files": [["go.mod", "modified"], ["pkg/x.go", "modified"]]'
GH_NS_FILES="go.mod||modified pkg/x.go||modified"
run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
check "Dependabot + a .go file: not class dependency, refused" "$out" "ENQUEUE_REFUSED:7:dependabot_pr_not_dependency_class (product_code go.mod)"
check "Dependabot + a .go file: nothing is merged" "$calls" "pr merge" not
dep_fx '"files": [["go.sum", "modified"], [".github/workflows/ci.yml", "modified"]]'
GH_NS_FILES="go.sum||modified .github/workflows/ci.yml||modified"
run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
check "Dependabot + a workflow file: not class dependency, refused" "$out" "ENQUEUE_REFUSED:7:dependabot_pr_not_dependency_class (product_code .github/workflows/ci.yml)"
check "Dependabot + a workflow file: nothing is merged" "$calls" "pr merge" not
GH_NS_FILES="docs/a.md||modified"
run "$DEPBR" "$POACT" enqueue 7 --head "$HEAD_A"
check "Dependabot docs-only PR: not class dependency (no auto way), refused" "$out" "ENQUEUE_REFUSED:7:dependabot_pr_not_dependency_class (auto docs/a.md)"
unset CFGMS_TEST_DEPENDABOT_FIXTURE
GH_AUTHOR=jrdnr
rm -rf "$RECORDS"

printf '\n== dequeue ==\n'
run "$SLICE" "$POACT" dequeue 7
check "dequeue disarms auto-merge" "$calls" "pr merge 7 --repo cfg-is/cfgms --disable-auto"
check "dequeue asks GitHub to take it out of the queue" "$calls" "dequeuePullRequest"
check "dequeue of a pull request that is not queued is no error" "$out" "DEQUEUED:7"
check "dequeue exits 0" "$rc" "0"
for st in queued armed unreadable; do
  GH_AFTER_DEQUEUE="$st"
  run "$SLICE" "$POACT" dequeue 7
  check "dequeue that leaves it ${st} says so" "$out" "DEQUEUE_FAILED:7 (still ${st})"
  check "dequeue that leaves it ${st} does not say DEQUEUED" "$out" "DEQUEUED:7" not
  check "dequeue that leaves it ${st} exits 1" "$rc" "1"
done
GH_AFTER_DEQUEUE=none

echo ""
if (( fail > 0 )); then
  printf 'FAILED: %d of %d\n' "$fail" "$ran"
  exit 1
fi
printf 'PASSED: %d checks\n' "$ran"
