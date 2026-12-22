#!/usr/bin/env bash
# Tests: the shell scripts read the cfgms base branch from CFGMS_BASE_BRANCH
# (scripts/lib/base-branch.sh; default main) and refuse a value that is not
# a plain branch name before they act.
#
# Each case runs the real script with CFGMS_BASE_BRANCH=main and checks that
# the main ref is what it used, and runs it with an invalid value and checks
# the refusal (exit 2, nothing called). Stand-ins for gh (and for git where a
# remote would be reached) log their argv; local git repositories are real.
#
#   po-act.sh merge-queue | enqueue | sync
#   rebase-pr.sh
#   pipeline-watch.sh (tip, PR list and merge-queue probes)
#   agent-dispatch.sh sync_to_remote_base, delete_stale_remote_branch
#   pr-review-helper.sh doc-scan
#   cleanup-stale-branch.sh
#   reeve-launch.sh (refusal; the clone steps are in reeve_launch_scratch.test.sh)
#
# The table of accepted and refused values, and the agreement with the Python
# twin, are in test-base-branch.py.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
export CFGMS_NO_TSS_REEXEC=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPTS="$(cd "$SCRIPT_DIR/.." && pwd)"
TOOLING="$(cd "$SCRIPTS/.." && pwd)"
REAL_GIT="$(command -v git)"
command -v jq >/dev/null || { echo "FAIL: jq not installed" >&2; exit 1; }

ran=0; fail=0
check() {  # check <desc> <actual> <expected>
  ran=$((ran + 1))
  if [[ "$2" == "$3" ]]; then printf '  ok    %s\n' "$1"
  else fail=$((fail + 1)); printf '  FAIL  %s\n        want: %q\n        got:  %q\n' "$1" "$3" "$2"; fi
}
has() { if grep -qF -- "$2" "$1" 2>/dev/null; then echo yes; else echo no; fi; }

echo ""
echo "base_branch_knob.test.sh"

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP" /tmp/rebase-424242' EXIT
mkdir -p "$TMP/bin" "$TMP/cache"
export XDG_CACHE_HOME="$TMP/cache" PO_CACHE_DIR="$TMP/cache/po" CFGMS_FSM_RUNS_DIR="$TMP/fsm-runs"
# No suite here may reach a real container program.
export CFGMS_CONTAINER_RUNTIME=podman
printf '#!/usr/bin/env bash\necho "docker $*" >> "%s/docker.log"; exit 1\n' "$TMP" > "$TMP/bin/docker"
cp "$TMP/bin/docker" "$TMP/bin/podman"
chmod +x "$TMP/bin/docker" "$TMP/bin/podman"

g() { "$REAL_GIT" -c user.name=t -c user.email=t@t -c init.defaultBranch=main "$@"; }

# gh stand-in: logs argv; answers from $FAKE_* variables.
cat > "$TMP/bin/gh" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$GH_LOG"
case "$1 $2" in
  "pr view")
    case "$*" in
      *"--json author --jq"*) echo internal-user ;;
      *headRepositoryOwner*)
        printf '{"number":424242,"headRefName":"%s","baseRefName":"%s","state":"OPEN","isDraft":false,"headRepositoryOwner":{"login":"cfg-is"}}\n' \
          "${FAKE_HEAD:-feature/story-1-x}" "${FAKE_BASE:-main}" ;;
      *headRefOid*)  echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;;
      *baseRefName*) echo "${FAKE_BASE:-main}" ;;
      *headRefName*) echo "${FAKE_HEAD:-feature/story-12-agent}" ;;
    esac ;;
  "pr list") echo '[]' ;;
  "api graphql")
    case "$*" in
      *mergeQueueEntry*) jq -r "${@: -1}" <<<'{"data":{"repository":{"pullRequest":{"mergeQueueEntry":{"position":1},"autoMergeRequest":null}}}}' ;;
      *) echo '[]' ;;
    esac ;;
  "auth token") exit 1 ;;
esac
exit 0
EOF
chmod +x "$TMP/bin/gh"
export GH_LOG="$TMP/gh.log"

# The trust gate of enqueue passes; this suite is about the base check.
cat > "$TMP/dispatch.sh" <<'EOF'
#!/usr/bin/env bash
[[ "$1" == "check-pr-author" ]] && { echo "AUTHOR_TRUSTED:$2"; exit 0; }
exit 1
EOF
chmod +x "$TMP/dispatch.sh"

run() {  # run <base|-> <cmd...>: RC, OUT (stdout+stderr); fresh gh log
  local base="$1"; shift
  : > "$GH_LOG"
  RC=0
  if [[ "$base" == "-" ]]; then
    OUT="$(env -u CFGMS_BASE_BRANCH PATH="$TMP/bin:$PATH" "$@" 2>&1)" || RC=$?
  else
    OUT="$(CFGMS_BASE_BRANCH="$base" PATH="$TMP/bin:$PATH" "$@" 2>&1)" || RC=$?
  fi
}

BAD='main;touch /tmp/pwned-base'

# ── po-act.sh merge-queue ─────────────────────────────────────────────────
run main bash "$SCRIPTS/po-act.sh" merge-queue
check "merge-queue: exit 0" "$RC" "0"
check "merge-queue: the branch is a GraphQL variable (main)" "$(has "$GH_LOG" "-f branch=main")" "yes"
check "merge-queue: the query names the variable" "$(has "$GH_LOG" 'mergeQueue(branch: $branch)')" "yes"
check "merge-queue: no literal develop in the query" "$(has "$GH_LOG" 'develop')" "no"
run - bash "$SCRIPTS/po-act.sh" merge-queue
check "merge-queue: default branch main" "$(has "$GH_LOG" "-f branch=main")" "yes"
run develop bash "$SCRIPTS/po-act.sh" merge-queue
check "merge-queue: explicit develop is taken" "$(has "$GH_LOG" "-f branch=develop")" "yes"
run "$BAD" bash "$SCRIPTS/po-act.sh" merge-queue
check "merge-queue: invalid value exits 2" "$RC" "2"
check "merge-queue: invalid value says why" "$(grep -c 'not a plain branch name' <<<"$OUT" || true)" "1"
check "merge-queue: invalid value calls no gh" "$(wc -l < "$GH_LOG" | tr -d ' ')" "0"

# ── po-act.sh enqueue: the base check ─────────────────────────────────────
enq() { run "$1" env FAKE_BASE="$2" CFGMS_TEST_DISPATCH="$TMP/dispatch.sh" bash "$SCRIPTS/po-act.sh" enqueue 9999; }
enq main develop
check "enqueue (base main): a PR to develop is refused" "$(grep -c '^ENQUEUE_REFUSED:9999:base_not_main_develop$' <<<"$OUT" || true)" "1"
check "enqueue (base main): refused with exit 3" "$RC" "3"
enq main main
check "enqueue (base main): a PR to main is enqueued" "$(grep -c '^ENQUEUED:9999$' <<<"$OUT" || true)" "1"
enq - develop
check "enqueue (default): a PR to develop is refused" "$(grep -c '^ENQUEUE_REFUSED:9999:base_not_main_develop$' <<<"$OUT" || true)" "1"
enq develop main
check "enqueue (base develop): a PR to main is refused" "$(grep -c '^ENQUEUE_REFUSED:9999:base_not_develop_main$' <<<"$OUT" || true)" "1"
# a protected head passes no base check: base main, head release/* or develop
for h in release/v9.9.9 develop main; do
  run main env FAKE_BASE=main FAKE_HEAD="$h" CFGMS_TEST_DISPATCH="$TMP/dispatch.sh" bash "$SCRIPTS/po-act.sh" enqueue 9999 12
  check "enqueue (base main): head $h is refused" "$(grep -c "^ENQUEUE_REFUSED:9999:protected_head_${h}\$" <<<"$OUT" || true)" "1"
  check "enqueue (base main): head $h is not enqueued" "$(grep -c '^ENQUEUED:' <<<"$OUT" || true)" "0"
done

# ── po-act.sh sync: real repositories ─────────────────────────────────────
g init -q --bare -b main "$TMP/origin.git"
g clone -q "$TMP/origin.git" "$TMP/seed" 2>/dev/null
g -C "$TMP/seed" commit -q --allow-empty -m one
g -C "$TMP/seed" push -q origin HEAD:main HEAD:develop
g clone -q -b main "$TMP/origin.git" "$TMP/host"
mkdir -p "$TMP/host/.claude/tooling"
cp -R "$SCRIPTS" "$TMP/host/.claude/tooling/scripts"
[[ -d "$TOOLING/devcontainer" ]] && cp -R "$TOOLING/devcontainer" "$TMP/host/.claude/tooling/devcontainer"
printf '.claude/\n' >> "$TMP/host/.git/info/exclude"
g -C "$TMP/seed" commit -q --allow-empty -m two
g -C "$TMP/seed" push -q origin HEAD:main
want="$(g -C "$TMP/seed" rev-parse HEAD)"
run main bash "$TMP/host/.claude/tooling/scripts/po-act.sh" sync
check "sync (base main, on main): SYNC_OK" "$(grep -c '^SYNC_OK$' <<<"$OUT" || true)" "1"
check "sync (base main): fast-forwarded to origin main" "$(g -C "$TMP/host" rev-parse HEAD)" "$want"
run - bash "$TMP/host/.claude/tooling/scripts/po-act.sh" sync
check "sync (default main, on main): SYNC_OK" "$(grep -c '^SYNC_OK$' <<<"$OUT" || true)" "1"
run develop bash "$TMP/host/.claude/tooling/scripts/po-act.sh" sync
check "sync (base develop, on main): skipped" "$(grep -c '^SYNC_SKIP:on branch main (not develop)$' <<<"$OUT" || true)" "1"

# ── rebase-pr.sh ──────────────────────────────────────────────────────────
cat > "$TMP/bin/git" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$TMP/git.log"
exit 0
EOF
chmod +x "$TMP/bin/git"
: > "$TMP/git.log"
run main env FAKE_BASE=develop bash "$SCRIPTS/rebase-pr.sh" 424242
check "rebase-pr (base main): a PR to develop is refused" "$(grep -c '^REBASE_REFUSED:424242:base_not_main_develop$' <<<"$OUT" || true)" "1"
check "rebase-pr (base main): refused before any git" "$(wc -l < "$TMP/git.log" | tr -d ' ')" "0"
run main env FAKE_BASE=main FAKE_HEAD=release/v9.9.9 bash "$SCRIPTS/rebase-pr.sh" 424242
check "rebase-pr (base main): a release head is refused" "$(grep -c '^REBASE_REFUSED:424242:protected_head_release/v9.9.9$' <<<"$OUT" || true)" "1"
run main env FAKE_BASE=main bash "$SCRIPTS/rebase-pr.sh" 424242
check "rebase-pr (base main): up to date with main" "$(grep -c '^REBASE_NOOP:424242$' <<<"$OUT" || true)" "1"
check "rebase-pr (base main): fetches main" "$(has "$TMP/git.log" "fetch --quiet origin main")" "yes"
check "rebase-pr (base main): compares with origin/main" "$(has "$TMP/git.log" "merge-base --is-ancestor origin/main HEAD")" "yes"
check "rebase-pr (base main): never names develop" "$(has "$TMP/git.log" "develop")" "no"
: > "$TMP/git.log"
run "$BAD" env FAKE_BASE=main bash "$SCRIPTS/rebase-pr.sh" 424242
check "rebase-pr: invalid value exits 2" "$RC" "2"
check "rebase-pr: invalid value calls no gh" "$(wc -l < "$GH_LOG" | tr -d ' ')" "0"
rm -f "$TMP/bin/git"
rm -rf /tmp/rebase-424242

# ── pipeline-watch.sh probes ──────────────────────────────────────────────
cat > "$TMP/bin/git" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$TMP/git.log"
exit 0
EOF
chmod +x "$TMP/bin/git"
: > "$TMP/git.log"
for t in tick-fast tick-slow; do
  run main env PIPELINE_WATCH_CONTAINERS_CMD=true PIPELINE_WATCH_FSM_CMD=true \
    PIPELINE_WATCH_BOARD_CMD=true PIPELINE_WATCH_REASON_CMD=true PIPELINE_WATCH_PRSTATE_CMD=true PIPELINE_WATCH_VALIDATORS_CMD=true \
    bash "$SCRIPTS/pipeline-watch.sh" "$t"
  cat "$GH_LOG" >> "$TMP/gh-watch.log"
done
check "pipeline-watch (base main): tip read from refs/heads/main" "$(has "$TMP/git.log" "ls-remote origin refs/heads/main")" "yes"
check "pipeline-watch (base main): PR list of base main" "$(has "$TMP/gh-watch.log" "--base main")" "yes"
check "pipeline-watch (base main): queue query takes the branch variable" "$(has "$TMP/gh-watch.log" "-f branch=main")" "yes"
check "pipeline-watch (base main): no develop in any call" \
  "$(cat "$TMP/git.log" "$TMP/gh-watch.log" | grep -c 'develop' || true)" "0"
run "$BAD" bash "$SCRIPTS/pipeline-watch.sh" tick-fast
check "pipeline-watch: invalid value exits 2" "$RC" "2"
rm -f "$TMP/bin/git"

# ── agent-dispatch.sh: sync_to_remote_base, delete_stale_remote_branch ────
g clone -q "$TMP/origin.git" "$TMP/agent-clone"
g -C "$TMP/agent-clone" checkout -q -b scratch
g -C "$TMP/agent-clone" commit -q --allow-empty -m local-only
RC=0
OUT="$(cd "$TMP/agent-clone" && CFGMS_BASE_BRANCH=main CFGMS_TEST_REPO_ROOT="$TMP/agent-clone" \
  PATH="$TMP/bin:$PATH" bash -c 'source "$1" && sync_to_remote_base >/dev/null 2>&1 && git rev-parse HEAD' \
  _ "$SCRIPTS/agent-dispatch.sh" 2>&1)" || RC=$?
check "agent-dispatch sync_to_remote_base (base main): HEAD is origin main" "$OUT" "$want"
# a remote branch with one commit not on main is kept; one at main is deleted
g -C "$TMP/seed" checkout -q -b feature/story-77-agent
g -C "$TMP/seed" commit -q --allow-empty -m work
g -C "$TMP/seed" push -q origin feature/story-77-agent
g -C "$TMP/seed" push -q origin "$want:refs/heads/feature/story-78-agent"
stale() {  # stale <base> <branch>
  RC=0
  OUT="$(CFGMS_BASE_BRANCH="$1" CFGMS_TEST_REPO_ROOT="$TMP/agent-clone" PATH="$TMP/bin:$PATH" \
    bash -c 'source "$1" && delete_stale_remote_branch "$2"' _ "$SCRIPTS/agent-dispatch.sh" "$2" 2>&1)" || RC=$?
}
stale main feature/story-77-agent
check "delete_stale_remote_branch (base main): work ahead of main is kept" "$(tail -1 <<<"$OUT")" "STALE_BRANCH_HAS_WORK:feature/story-77-agent:1"
stale main feature/story-78-agent
check "delete_stale_remote_branch (base main): a branch at main is deleted" "$RC" "0"
check "delete_stale_remote_branch (base main): gone from the remote" \
  "$(g -C "$TMP/agent-clone" ls-remote --heads origin feature/story-78-agent | wc -l | tr -d ' ')" "0"
RC=0
CFGMS_BASE_BRANCH="$BAD" bash -c 'source "$1"' _ "$SCRIPTS/agent-dispatch.sh" >/dev/null 2>&1 || RC=$?
check "agent-dispatch: invalid value stops the source (exit 2)" "$RC" "2"

# ── pr-review-helper.sh doc-scan ──────────────────────────────────────────
g init -q -b main "$TMP/docs"
g -C "$TMP/docs" commit -q --allow-empty -m base
g -C "$TMP/docs" checkout -q -b feature/x
mkdir -p "$TMP/docs/docs"
echo x > "$TMP/docs/docs/sprint-status.md"
g -C "$TMP/docs" add docs/sprint-status.md
g -C "$TMP/docs" commit -q -m doc
RC=0
OUT="$(cd "$TMP/docs" && CFGMS_BASE_BRANCH=main bash "$SCRIPTS/pr-review-helper.sh" doc-scan 2>&1)" || RC=$?
check "pr-review-helper doc-scan (base main): diffs against main" "$(grep -c '^docs/sprint-status.md$' <<<"$OUT" || true)" "1"
RC=0
OUT="$(cd "$TMP/docs" && CFGMS_BASE_BRANCH="$BAD" bash "$SCRIPTS/pr-review-helper.sh" doc-scan 2>&1)" || RC=$?
check "pr-review-helper: invalid value exits 2" "$RC" "2"

# ── cleanup-stale-branch.sh ───────────────────────────────────────────────
g -C "$TMP/docs" checkout -q main
g -C "$TMP/docs" branch -q merged-one
RC=0
OUT="$(cd "$TMP/docs" && CFGMS_BASE_BRANCH=main PATH="$TMP/bin:$PATH" \
  bash "$TOOLING/cleanup-stale-branch/cleanup-stale-branch.sh" merged-one --dry-run 2>&1)" || RC=$?
check "cleanup-stale-branch (base main): stale against main" "$(grep -c "^STALE: 'merged-one' — ancestor of main$" <<<"$OUT" || true)" "1"
RC=0
OUT="$(cd "$TMP/docs" && env -u CFGMS_BASE_BRANCH PATH="$TMP/bin:$PATH" \
  bash "$TOOLING/cleanup-stale-branch/cleanup-stale-branch.sh" merged-one --dry-run 2>&1)" || RC=$?
check "cleanup-stale-branch (default): stale against main" "$(grep -c "^STALE: 'merged-one' — ancestor of main$" <<<"$OUT" || true)" "1"
RC=0
OUT="$(cd "$TMP/docs" && CFGMS_BASE_BRANCH=develop PATH="$TMP/bin:$PATH" \
  bash "$TOOLING/cleanup-stale-branch/cleanup-stale-branch.sh" merged-one --dry-run 2>&1)" || RC=$?
check "cleanup-stale-branch (base develop): absent here" "$(grep -c "base branch 'develop' not found" <<<"$OUT" || true)" "1"
RC=0
OUT="$(cd "$TMP/docs" && CFGMS_BASE_BRANCH="$BAD" bash "$TOOLING/cleanup-stale-branch/cleanup-stale-branch.sh" merged-one --dry-run 2>&1)" || RC=$?
check "cleanup-stale-branch: invalid value exits 2" "$RC" "2"

# ── reeve-launch.sh: refusal before anything runs ─────────────────────────
mkdir -p "$TMP/run"
RC=0
OUT="$(CFGMS_BASE_BRANCH="$BAD" XDG_RUNTIME_DIR="$TMP/run" XDG_STATE_HOME="$TMP/state" HOME="$TMP" \
  PATH="$TMP/bin:$PATH" bash "$SCRIPTS/reeve-launch.sh" status 2>&1)" || RC=$?
check "reeve-launch: invalid value exits 2" "$RC" "2"
check "reeve-launch: invalid value says why" "$(grep -c 'not a plain branch name' <<<"$OUT" || true)" "1"

# ── agent-dispatch.sh live / launch-interactive: the container gets the base ─
# A fake runtime records the run arguments (review-pr is checked in
# trusted_gate_path.test.sh).
mkdir -p "$TMP/lbin" "$TMP/lhome" "$TMP/lwt/feature--story-1-x" "$TMP/lclone"
cat > "$TMP/lbin/podman" <<EOF
#!/usr/bin/env bash
[[ "\$1" == run ]] && { printf '%s\n' "\$@" > "$TMP/run-args"; echo cid; }
exit 0
EOF
cat > "$TMP/lbin/gh" <<'EOF'
#!/usr/bin/env bash
[[ "$1 $2" == "auth token" ]] && { echo ghs_test_only; exit 0; }
exit 0
EOF
chmod +x "$TMP/lbin/podman" "$TMP/lbin/gh"
for sub in live launch-interactive; do
  for b in main develop; do
    rm -f "$TMP/run-args"
    args=(feature/story-1-x)
    [[ "$sub" == launch-interactive ]] && args+=("$TMP/lclone")
    (cd "$TMP/lclone" && PATH="$TMP/lbin:$PATH" HOME="$TMP/lhome" CFGMS_BASE_BRANCH="$b" \
      CFGMS_TEST_REPO_ROOT="$TMP/agent-clone" CFGMS_TEST_WORKTREE_BASE="$TMP/lwt" \
      CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" CFGMS_AGENT_CAPACITY_GATE=off \
      bash "$SCRIPTS/agent-dispatch.sh" "$sub" "${args[@]}" >/dev/null 2>&1) || true
    check "agent-dispatch $sub (base $b): the container gets CFGMS_BASE_BRANCH=$b" \
      "$(grep -cxF "CFGMS_BASE_BRANCH=$b" "$TMP/run-args" 2>/dev/null || true)" "1"
  done
done

check "no real container program was called" "$( [[ -s "$TMP/docker.log" ]] && cat "$TMP/docker.log" || echo none)" "none"
[[ ! -e /tmp/pwned-base ]] && check "the invalid value ran nothing" "absent" "absent"

echo ""
echo "base_branch_knob: $((ran - fail))/$ran passed"
[[ $fail -eq 0 ]]
