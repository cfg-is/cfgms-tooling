#!/usr/bin/env bash
# Trust boundary regression test suite (Issue #1481)
#
# Asserts the trust boundaries that live in the pipeline scripts and agent
# specs:
#   - acceptance-reviewer / acceptance-checker / techlead specs read story
#     bodies through `project-queue.sh get-item`, never through the
#     comment-fetching agent-context.sh functions;
#   - ADR-015 birth state: create-story materializes locked `internal` issues
#     through the convert path;
#   - the live Phase 2 project-item lifecycle (opt-in) and its fail-closed
#     privacy and cleanup helpers.
#
# Agent prompt assembly is not tested here. entrypoint.sh no longer composes
# prompts: d54ad8b removed its headless dev-agent mode (compose_*_prompt,
# _zero_work_retry) and every argument shape of that mode exits 2
# (devcontainer/entrypoint_test.sh T25). The FSM supervisor took over. The
# checks removed from this file moved to scripts/tests/test-fsm-trust-boundary.py,
# pointed at the supervisor:
#   - in every mode (issue, branch, fix-pr, resolve-conflict) the agent context
#     carries the project item body and no issue text, issue comment or
#     untrusted PR comment; fix-pr keeps write-access feedback;
#   - an unreadable story item refuses the run before any context is written;
#   - zero-work retries count in the ZeroWorkRetries field (never comments),
#     the cap blocks, and a failed read blocks.
# Related FSM suites: test-fsm-gates.py TestSpecSource, test-fsm-pr-context.py.
#
# Run: bash .claude/tooling/scripts/tests/trust_boundary_test.sh
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
# po-act.sh must not run the real `sg tss` from a suite (po_act_tss_reexec.test.sh)
export CFGMS_NO_TSS_REEXEC=1

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"

TESTS_RUN=0
TESTS_PASSED=0
TESTS_SKIPPED=0
FAILURES=()

# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------

_pass() {
    echo "    ✓ $1"
    TESTS_RUN=$((TESTS_RUN + 1))
    TESTS_PASSED=$((TESTS_PASSED + 1))
}

_fail() {
    echo "    ✗ FAIL: $1"
    TESTS_RUN=$((TESTS_RUN + 1))
    FAILURES+=("$1")
}

assert_eq() {
    local actual="$1" expected="$2" msg="$3"
    if [[ "$actual" == "$expected" ]]; then
        _pass "$msg"
    else
        _fail "$msg — expected $(printf '%q' "$expected"), got $(printf '%q' "$actual")"
    fi
}

# ---------------------------------------------------------------------------
# Live integration test helpers (skip-safe; require gh credentials)
# ---------------------------------------------------------------------------

log_test() {
    echo ""
    echo "--- $1 ---"
}

log_skip() {
    echo "    ~ SKIP: $1"
    TESTS_RUN=$((TESTS_RUN + 1))
    TESTS_SKIPPED=$((TESTS_SKIPPED + 1))
}

# ===========================================================================
# STRUCTURAL: agent spec files use project-queue.sh, not comment fetchers
# Covers the reviewer and checker entry points plus techlead, which shares the same surface.
# ===========================================================================
_check_agent_spec() {
    local spec_path="$1" spec_name="$2"

    if grep -q "project-queue.sh get-item" "$spec_path"; then
        _pass "${spec_name}: references project-queue.sh get-item for body content (AC 2)"
    else
        _fail "${spec_name}: missing project-queue.sh get-item reference"
    fi

    # Spec must not instruct agents to call comment-fetching functions from
    # agent-context.sh — those functions expose public GitHub issue comment content.
    local count
    count=$(grep -cE "ac_fetch_issue_with_comments|ac_render_issue_comments" "$spec_path" 2>/dev/null || true)
    assert_eq "$count" "0" \
        "${spec_name}: no ac_fetch/render_issue_comments calls (AC 2 structural)"
}

test_structural_agent_specs() {
    echo ""
    echo "--- Structural: agent spec files use project-queue.sh, not comment-fetching functions ---"

    _check_agent_spec "$REPO_ROOT/.claude/agents/acceptance-reviewer.md" "acceptance-reviewer.md"
    _check_agent_spec "$REPO_ROOT/.claude/agents/acceptance-checker.md"  "acceptance-checker.md"
    # The techlead agent reads issue bodies through the same surface. cfgms
    # PR 6539 renames tech-lead.md to techlead.md (and deletes ba.md, whose
    # decomposition flow is gone, so it has no check). Accept either name
    # while cfgms develop can be in either state; drop the tech-lead.md
    # fallback once techlead.md is on develop. Neither file present fails.
    if [[ -f "$REPO_ROOT/.claude/agents/techlead.md" ]]; then
        _check_agent_spec "$REPO_ROOT/.claude/agents/techlead.md"        "techlead.md"
    else
        _check_agent_spec "$REPO_ROOT/.claude/agents/tech-lead.md"       "tech-lead.md"
    fi
}

# ===========================================================================
# STRUCTURAL TEST (AC 4): ADR-015 birth state — create-story produces locked
# internal issues via the materialize (convert) path, never a raw issue-create
# call.
# The lock prevents public comment injection; the internal label keeps pipeline
# work private. These controls must both be present at materialization.
# ===========================================================================
test_structural_adr015_birth_state() {
    echo ""
    echo "--- Structural: ADR-015 birth state — create-story produces locked internal issues (AC 4) ---"

    local ph_script="$REPO_ROOT/.claude/tooling/scripts/pipeline-helper.sh"
    if [[ ! -f "$ph_script" ]]; then
        _fail "ADR-015: .claude/tooling/scripts/pipeline-helper.sh not found"
        return
    fi

    # Extract the create-story case arm body up to its CREATED_ISSUE success echo.
    #
    # The line cap is a safety valve for an unterminated awk range (arm renamed, or
    # the end marker removed), NOT a size assumption about the arm. It is applied
    # INSIDE awk rather than by piping to `head`, and that distinction is the whole
    # point: `awk ... | head -N` makes awk race `head`'s early close, so once the arm
    # outgrows N — Issue #3634 grew it past 80 — awk takes SIGPIPE and the command
    # substitution returns 141. Under this script's `set -euo pipefail` that aborts
    # this function before ANY of its three assertions run, silently skipping the
    # convert-path, lock-at-creation and `internal`-label checks while the suite
    # still prints the section header. Measured: 120/200 runs returned 141 with the
    # pipe; 200/200 return 0 without it. No pipe, no SIGPIPE, no silent skip.
    local create_story_body
    create_story_body=$(awk -v cap=400 'n>=cap{exit} /^  create-story\)$/,/CREATED_ISSUE/{print; n++}' "$ph_script")
    if [[ -z "$create_story_body" ]]; then
        _fail "ADR-015: could not extract create-story body — awk range matched nothing (function renamed?)"
        return
    fi

    # Structural check 1: create-story must invoke materialize-issue.
    # The materialize path uses CONVERT so the issue is locked at creation (ADR-015).
    # Positive assertion: if the CONVERT path is present, raw creation is absent.
    local mat_count
    mat_count=$(printf '%s' "$create_story_body" | grep -c "materialize-issue" || true)
    if [[ "$mat_count" -gt 0 ]]; then
        _pass "ADR-015: create-story invokes materialize-issue (stories born via convert path)"
    else
        _fail "ADR-015: create-story does not invoke materialize-issue — birth state controls (locked + internal) not applied"
    fi

    # Extract the materialize-issue case arm body up to its MATERIALIZED success echo.
    # Cap applied inside awk for the same reason as above — piping to `head` would
    # SIGPIPE-abort this function the moment this arm outgrows the cap.
    local mat_body
    mat_body=$(awk -v cap=400 'n>=cap{exit} /^  materialize-issue\)$/,/MATERIALIZED/{print; n++}' "$ph_script")
    if [[ -z "$mat_body" ]]; then
        _fail "ADR-015: could not extract materialize-issue body — awk range matched nothing"
        return
    fi

    # Structural check 2: materialize-issue calls project-queue.sh materialize.
    # project-queue.sh materialize is the CONVERT step that locks the issue at creation.
    local lock_step_count
    lock_step_count=$(printf '%s' "$mat_body" | grep -cE 'PROJECT_QUEUE.*materialize|materialize.*item_id' || true)
    if [[ "$lock_step_count" -gt 0 ]]; then
        _pass "ADR-015: materialize-issue calls project-queue.sh materialize (the lock-at-creation step)"
    else
        _fail "ADR-015: materialize-issue does not call project-queue.sh materialize — locking step may be missing"
    fi

    # Structural check 3: materialize-issue must apply the 'internal' label.
    # All pipeline issues must be born internal regardless of how they were deferred.
    local internal_count
    internal_count=$(printf '%s' "$mat_body" | grep -c '"internal' || true)
    if [[ "$internal_count" -gt 0 ]]; then
        _pass "ADR-015: materialize-issue applies 'internal' label (all pipeline issues born internal)"
    else
        _fail "ADR-015: materialize-issue does not apply 'internal' label — ADR-015 birth state not enforced"
    fi
}

# ===========================================================================
# INTEGRATION TEST: project_queue_integration — connectivity guard
# Verifies gh credentials and project-queue.sh are reachable before the live
# Phase 2 lifecycle test runs. Establishes the skip guard pattern used below.
# ===========================================================================
test_project_queue_integration() {
    log_test "Integration: project-queue.sh basic connectivity"

    if ! gh auth status >/dev/null 2>&1; then
        log_skip "gh auth status failed — skipping live project queue tests (requires GitHub credentials)"
        return 0
    fi

    local pq_script="$REPO_ROOT/.claude/tooling/scripts/project-queue.sh"
    if [[ ! -f "$pq_script" ]]; then
        _fail "integration: .claude/tooling/scripts/project-queue.sh not found"
        return
    fi
    _pass "integration: .claude/tooling/scripts/project-queue.sh exists and gh credentials are valid"
}

# ===========================================================================
# Helper: privacy boundary check for phase 2 step i.
#
# Calls _pass or _fail based on whether `gh issue list` can be queried and
# whether it finds any matching issues. Keeping this as a named function
# makes it testable in isolation (see test_phase2_step_i_fail_open_regression).
# ===========================================================================
_check_phase2_privacy_boundary() {
    local search_title="$1"
    local issues_out issues_rc=0 issues_count=""
    issues_out=$(gh issue list --repo cfg-is/cfgms --search "$search_title" --state all 2>/dev/null) || issues_rc=$?
    if [[ $issues_rc -ne 0 ]]; then
        _fail "phase2 step i: could not verify privacy boundary — gh issue list failed (rc=${issues_rc})"
        return
    fi
    issues_count=$(printf '%s' "$issues_out" | grep -c "$search_title" 2>/dev/null || true)
    # Numeric guard: [[ "" -eq 0 ]] is true in bash; reject non-numeric counts explicitly
    if ! [[ "$issues_count" =~ ^[0-9]+$ ]]; then
        _fail "phase2 step i: could not verify privacy boundary — non-numeric issues_count: '${issues_count}'"
        return
    fi
    if [[ "$issues_count" -eq 0 ]]; then
        _pass "phase2 step i: privacy boundary — no GitHub issue created for draft item"
    else
        _fail "phase2 step i: privacy boundary violated — found GitHub issue matching ${search_title}"
    fi
}

# ===========================================================================
# Helper: poll `project-queue.sh list-by-status <status>` until <item_id> is
# visible, or the retry budget is exhausted.
#
# Separates the two failure modes the previous inline loops conflated:
#   - rc != 0 — the GraphQL call itself failed (secondary rate limit, 5xx,
#     expired token). The stderr text IS the diagnosis and must survive into
#     the failure message.
#   - rc == 0 — the board answered and the item is genuinely not there yet.
#     Only this case is eventual consistency.
# The old loops discarded both rc and stderr and slept a flat 1s, so an API
# outage was reported as "item not found" (a misleading diagnosis on a live
# gate) inside a 4s total window that a ~60s secondary-rate-limit penalty
# outlives. `list-by-status` paginates the whole board — 12 GraphQL requests
# over 1124 items at time of writing — so three polls per run put real
# pressure on the shared pipeline token's per-minute point budget.
# Backoff is 1,2,4,8s (15s of sleep across 5 attempts, plus ~16s per list
# call) so the budget spans a rate-limit penalty window.
#
# Args: <status> <item_id> <require_null_issue: true|false>
# Prints a diagnostic to stdout on failure; returns 0 on success, 1 otherwise.
# ===========================================================================
_phase2_poll_for_item() {
    local status="$1" item_id="$2" require_null_issue="$3"
    local pq_script="$REPO_ROOT/.claude/tooling/scripts/project-queue.sh"
    local err_file out attempt rc=0 delay=1 last_rc=0 last_err="" last_count="n/a"

    err_file=$(mktemp)
    for attempt in 1 2 3 4 5; do
        rc=0
        out=$(bash "$pq_script" list-by-status "$status" 2>"$err_file") || rc=$?
        last_rc=$rc
        if [[ $rc -eq 0 ]]; then
            last_err=""
            last_count=$(printf '%s' "$out" | python3 -c \
                'import json,sys; print(len(json.load(sys.stdin)))' 2>/dev/null || printf 'unparseable')
            if printf '%s' "$out" | ITEM_ID="$item_id" REQUIRE_NULL_ISSUE="$require_null_issue" python3 -c '
import json, os, sys
items = json.load(sys.stdin)
target = os.environ["ITEM_ID"]
require_null = os.environ["REQUIRE_NULL_ISSUE"] == "true"
for it in items:
    if it.get("item_id") != target:
        continue
    if require_null and it.get("issue_num") is not None:
        continue
    sys.exit(0)
sys.exit(1)
' 2>/dev/null; then
                rm -f "$err_file"
                return 0
            fi
        else
            last_err=$(tr '\n' ' ' < "$err_file" | cut -c1-200)
        fi
        if [[ $attempt -lt 5 ]]; then
            sleep "$delay"
            delay=$((delay * 2))
        fi
    done

    rm -f "$err_file"
    printf 'last_rc=%s items_listed_in_%s=%s last_stderr=%s' \
        "$last_rc" "$status" "$last_count" "${last_err:-<none>}"
    return 1
}

# ===========================================================================
# INTEGRATION TEST: Phase 2 full no-issue project item lifecycle E2E smoke
#
# Agent-container launch is NOT tested here. Docker runtime is unavailable
# in CI and in this harness. Manual verification steps:
#   1. Run po-act.sh dispatch <ITEM_ID> for a Ready item with issue_num == null.
#   2. Verify the container starts, the prompt shows the item body, and the
#      branch name is feature/item-<LAST12>-agent.
#   3. After the agent creates a PR, run project-queue.sh get-item <item_id>
#      and verify .fields.PR == <pr_num>.
#
# This test WRITES to the shared production cfgms-pipeline board: it creates a
# draft item, moves it through Ready/Done, holds a dispatch lease, and deletes
# the fixture. It therefore requires the same explicit opt-in every other live
# project-board mutation test in this repo requires
# (scripts/test-scripts.sh:test_project_queue_integration, whose guard is
# enforced by TestScriptSuiteRequiresOptInForLiveProjectMutations). Running it
# unconditionally from `make test` meant any GitHub Projects transient, a
# concurrent dispatcher cycle, or secondary rate limiting turned an unrelated
# story's local gate red, and an interrupted run stranded fixture items in
# Draft on the live board.
#
# Run it with:  CFGMS_RUN_LIVE_PROJECT_TESTS=1 bash test/security/trust_boundary_test.sh
#
# Also skipped if `gh auth status` fails, matching the guard in
# test_project_queue_integration.
# ===========================================================================
test_phase2_lifecycle() {
    log_test "Integration: Phase 2 full no-issue project item lifecycle (E2E smoke)"

    if [[ "${CFGMS_RUN_LIVE_PROJECT_TESTS:-}" != "1" ]]; then
        log_skip "phase2 lifecycle: set CFGMS_RUN_LIVE_PROJECT_TESTS=1 to allow live project mutations"
        return 0
    fi

    if ! gh auth status >/dev/null 2>&1; then
        log_skip "gh auth status failed — skipping Phase 2 lifecycle test (requires GitHub credentials)"
        return 0
    fi

    local pq_script="$REPO_ROOT/.claude/tooling/scripts/project-queue.sh"
    local ph_script="$REPO_ROOT/.claude/tooling/scripts/pipeline-helper.sh"
    local item_id="" story_lease="" body_file timestamp title
    body_file=$(mktemp)
    timestamp=$(date +%s)
    title="phase2-lifecycle-smoke-${timestamp}"
    printf 'Phase 2 lifecycle smoke test body — %s\n' "$title" > "$body_file"

    # Cleanup: fires on RETURN regardless of pass/fail.
    # Demotes the fixture to a non-dispatchable status (Blocked) BEFORE deleting
    # so a failed deletion cannot strand a Ready fixture on the live board.
    # Releases the dispatch lease after demoting and before deletion, so no
    # dispatcher cycle can claim the item between demote and delete.
    # A failed delete-item is still reported loudly so the leaked item_id can be
    # removed by hand.
    trap '
        [[ -n "${body_file:-}" ]] && rm -f "$body_file" 2>/dev/null || true
        if [[ -n "${item_id:-}" ]]; then
            bash "${pq_script}" update-field "${item_id}" status Blocked >/dev/null 2>&1 || true
            [[ -n "${story_lease:-}" ]] && bash "${ph_script}" lease-release "${story_lease}" >/dev/null 2>&1 || true
            if ! bash "${pq_script}" delete-item "${item_id}" >/dev/null 2>&1; then
                echo "WARNING: fixture item ${item_id} could not be deleted from project board — remove it manually" >&2
                _fail "phase2 cleanup: delete-item ${item_id} failed — fixture may be leaking on live board"
            fi
        fi
    ' RETURN

    # --- Step a: create-draft -----------------------------------------------
    local create_out create_rc=0
    create_out=$(bash "$pq_script" create-draft 0 "$title" "$body_file" 2>&1) || create_rc=$?
    if [[ $create_rc -ne 0 ]]; then
        _fail "phase2 step a: create-draft failed (rc=$create_rc)"
        return
    fi
    item_id=$(printf '%s' "$create_out" | python3 -c \
        'import json,sys; d=json.load(sys.stdin); print(d.get("item_id",""))' 2>/dev/null || true)
    if [[ -z "$item_id" ]]; then
        _fail "phase2 step a: create-draft output missing item_id key"
        return
    fi
    _pass "phase2 step a: create-draft returned non-empty item_id"

    # Acquire the dispatch lease keyed on this item BEFORE setting it Ready.
    # The PO cron dispatcher acquires the item's story lease before claiming
    # any Ready item; holding that lease here prevents a concurrent cron cycle
    # from selecting the fixture as real work for the lifetime of this test
    # run. The key is `story-x<hash of the item ID>` (fsm/workkey.py
    # item-lease): a lease never names the item. TTL of 3600 s covers any
    # realistic test duration; the RETURN trap releases it unconditionally
    # via lease-release (idempotent).
    local lease_out lease_rc=0
    story_lease=$(python3 "$(dirname "$ph_script")/fsm/workkey.py" item-lease story "$item_id" 2>/dev/null || true)
    if [[ -z "$story_lease" ]]; then
        _fail "phase2 step a.1: no lease key for the fixture item"
        return
    fi
    lease_out=$(bash "$ph_script" lease-acquire "${story_lease}" 3600 2>&1) || lease_rc=$?
    case "${lease_out}" in
        ACQUIRED:*|RECLAIMED:*)
            _pass "phase2 step a.1: dispatch lease acquired — cron cannot select this fixture"
            ;;
        HELD:*)
            _fail "phase2 step a.1: dispatch lease already HELD by another process — aborting: ${lease_out}"
            return
            ;;
        *)
            _fail "phase2 step a.1: lease-acquire returned unexpected output (rc=${lease_rc}): ${lease_out}"
            return
            ;;
    esac

    # --- Step b: list-by-status Draft, item_id present with issue_num=null --
    local poll_diag=""
    if poll_diag=$(_phase2_poll_for_item Draft "$item_id" true); then
        _pass "phase2 step b: item in Draft list with issue_num=null"
    else
        _fail "phase2 step b: item not found in Draft list with issue_num=null after 5 attempts — ${poll_diag}"
        return
    fi

    # --- Step c: update-field status Ready ----------------------------------
    local step_rc=0
    bash "$pq_script" update-field "$item_id" status Ready >/dev/null 2>&1 || step_rc=$?
    if [[ $step_rc -eq 0 ]]; then
        _pass "phase2 step c: update-field status Ready exited 0"
    else
        _fail "phase2 step c: update-field status Ready exited $step_rc"
        return
    fi

    # --- Step d: list-by-status Ready, item_id present ----------------------
    if poll_diag=$(_phase2_poll_for_item Ready "$item_id" false); then
        _pass "phase2 step d: item appears in Ready list"
    else
        _fail "phase2 step d: item not found in Ready list after 5 attempts — ${poll_diag}"
        return
    fi

    # --- Step e: set-pr with synthetic PR number 99999 ----------------------
    step_rc=0
    bash "$pq_script" set-pr "$item_id" "99999" >/dev/null 2>&1 || step_rc=$?
    if [[ $step_rc -eq 0 ]]; then
        _pass "phase2 step e: set-pr exited 0"
    else
        _fail "phase2 step e: set-pr exited $step_rc"
        return
    fi

    # --- Step f: get-item, assert .fields.PR == "99999" ---------------------
    local get_out get_rc=0 pr_val
    get_out=$(bash "$pq_script" get-item "$item_id" 2>&1) || get_rc=$?
    if [[ $get_rc -ne 0 ]]; then
        _fail "phase2 step f: get-item exited $get_rc"
        return
    fi
    pr_val=$(printf '%s' "$get_out" | python3 -c \
        'import json,sys; d=json.load(sys.stdin); print(d.get("fields",{}).get("PR",""))' 2>/dev/null || true)
    if [[ "$pr_val" == "99999" ]]; then
        _pass "phase2 step f: get-item .fields.PR == \"99999\""
    else
        _fail "phase2 step f: get-item .fields.PR expected \"99999\", got \"${pr_val}\""
        return
    fi

    # --- Step g: update-field status Done -----------------------------------
    step_rc=0
    bash "$pq_script" update-field "$item_id" status Done >/dev/null 2>&1 || step_rc=$?
    if [[ $step_rc -eq 0 ]]; then
        _pass "phase2 step g: update-field status Done exited 0"
    else
        _fail "phase2 step g: update-field status Done exited $step_rc"
        return
    fi

    # --- Step h: list-by-status Done, item_id present -----------------------
    if poll_diag=$(_phase2_poll_for_item Done "$item_id" false); then
        _pass "phase2 step h: item appears in Done list"
    else
        _fail "phase2 step h: item not found in Done list after 5 attempts — ${poll_diag}"
        return
    fi

    # --- Step i: privacy boundary — no GitHub issue created -----------------
    # Use the exact fixture title (including the per-run timestamp) so that
    # residue left by a prior or concurrent run is not attributed to this one.
    _check_phase2_privacy_boundary "$title"
}

# ===========================================================================
# TEST (AC6): RETURN trap demotes fixture to non-dispatchable before deleting.
#
# Simulates a mid-run abort: the fixture has been set to Ready and the function
# returns early.  Verifies that the RETURN trap records a status demote to
# Blocked BEFORE the delete-item call.  No GitHub credentials required —
# uses mock project-queue.sh and pipeline-helper.sh scripts.
# ===========================================================================
test_phase2_trap_demotes_before_delete() {
    echo ""
    echo "--- AC6: RETURN trap demotes fixture to non-dispatchable before deletion on abort ---"

    local stub_dir call_log
    stub_dir=$(mktemp -d)
    call_log="${stub_dir}/calls.log"
    trap 'rm -rf "${stub_dir}" 2>/dev/null || true' RETURN

    # Mock project-queue.sh: append every invocation's args to call_log.
    cat > "${stub_dir}/project-queue.sh" <<PQMOCK
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "${call_log}"
exit 0
PQMOCK
    chmod +x "${stub_dir}/project-queue.sh"

    # Mock pipeline-helper.sh: append every invocation's args to call_log.
    cat > "${stub_dir}/pipeline-helper.sh" <<PHMOCK
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "${call_log}"
echo "RELEASED:mock-story-item"
exit 0
PHMOCK
    chmod +x "${stub_dir}/pipeline-helper.sh"

    # Driver script: mirrors the trap pattern in test_phase2_lifecycle.
    # Sets Ready (mid-run state) then returns — the RETURN trap fires.
    local driver="${stub_dir}/driver.sh"
    cat > "${driver}" <<DRIVER
#!/usr/bin/env bash
set -euo pipefail
PQ="${stub_dir}/project-queue.sh"
PH="${stub_dir}/pipeline-helper.sh"

_simulate_lifecycle_abort() {
    local item_id="MOCK_ITEM_ABORT"
    trap '
        if [[ -n "\${item_id:-}" ]]; then
            bash "\${PQ}" update-field "\${item_id}" status Blocked >/dev/null 2>&1 || true
            bash "\${PH}" lease-release "story-\${item_id}" >/dev/null 2>&1 || true
            bash "\${PQ}" delete-item "\${item_id}" >/dev/null 2>&1 || true
        fi
    ' RETURN
    # Simulate mid-run: fixture set to Ready, then abort before Done/cleanup.
    bash "\${PQ}" update-field "\${item_id}" status Ready >/dev/null 2>&1 || true
    return 0
}
_simulate_lifecycle_abort
DRIVER
    chmod +x "${driver}"
    bash "${driver}" 2>/dev/null || true

    # Verify ordering: demote to Blocked must precede delete-item.
    local ready_line demote_line delete_line
    ready_line=$(grep -n "update-field.*status Ready" "${call_log}" 2>/dev/null \
        | head -1 | cut -d: -f1 || true)
    demote_line=$(grep -n "update-field.*status Blocked" "${call_log}" 2>/dev/null \
        | head -1 | cut -d: -f1 || true)
    delete_line=$(grep -n "delete-item" "${call_log}" 2>/dev/null \
        | head -1 | cut -d: -f1 || true)

    if [[ -n "${ready_line}" ]]; then
        _pass "AC6: fixture was set to Ready before abort (mid-run abort confirmed)"
    else
        _fail "AC6: fixture never set to Ready — mid-run abort scenario not exercised"
        return
    fi

    if [[ -n "${demote_line}" ]]; then
        _pass "AC6: RETURN trap demoted fixture to Blocked (non-dispatchable)"
    else
        _fail "AC6: RETURN trap did not record demote-to-Blocked — fixture would be stranded dispatchable"
        return
    fi

    if [[ -z "${delete_line}" ]]; then
        _fail "AC6: delete-item not called in RETURN trap — fixture would not be cleaned up"
        return
    fi

    if [[ "${demote_line}" -lt "${delete_line}" ]]; then
        _pass "AC6: demote (call ${demote_line}) precedes delete (call ${delete_line}) — non-dispatchable before cleanup"
    else
        _fail "AC6: delete (call ${delete_line}) precedes demote (call ${demote_line}) — wrong order, fixture stranded if delete fails"
    fi
}

# ===========================================================================
# REGRESSION TEST: phase2 step i fails open — failing gh must yield FAIL
#
# This test is the regression guard for Issue #2867. It proves that when the
# `gh issue list` query itself fails (e.g. rate limit, network error, revoked
# token), the privacy boundary check reports a FAIL rather than a spurious PASS.
#
# The defect: 2>&1 folded stderr into issues_out, and || true discarded the
# exit status, so a failing gh with no stdout would produce issues_count=0 and
# _pass the check — a false green on a security gate.
# ===========================================================================
test_phase2_step_i_fail_open_regression() {
    log_test "Regression: phase2 step i — failing gh query yields FAIL, not PASS (Issue #2867)"

    local stub_dir
    stub_dir=$(mktemp -d)
    trap 'rm -rf "$stub_dir"' RETURN

    # Stub gh that exits non-zero and writes only to stderr (no stdout).
    # Models API rate limit / network failure / revoked token scenarios.
    cat > "$stub_dir/gh" <<'GHSTUB'
#!/usr/bin/env bash
echo "gh: error: HTTP 401: Unauthorized (Bad credentials)" >&2
exit 1
GHSTUB
    chmod +x "$stub_dir/gh"

    # Run the privacy boundary helper in a subshell so it cannot mutate the
    # outer FAILURES/TESTS_RUN globals. Redefine _pass/_fail to emit tagged
    # lines that the outer test can inspect.
    local subshell_out subshell_rc=0
    subshell_out=$(
        _pass() { printf 'VERDICT:PASS:%s\n' "$1"; }
        _fail() { printf 'VERDICT:FAIL:%s\n' "$1"; }
        PATH="$stub_dir:$PATH" _check_phase2_privacy_boundary "phase2-lifecycle-smoke-regression-stub"
    ) || subshell_rc=$?

    if [[ $subshell_rc -ne 0 ]]; then
        _fail "regression: step i subshell exited non-zero ($subshell_rc) — output: $subshell_out"
        return
    fi

    if printf '%s' "$subshell_out" | grep -q "^VERDICT:FAIL:"; then
        _pass "regression: failing gh query yields FAIL verdict (not PASS) — defect from issue #2867 fixed"
    else
        _fail "regression: failing gh query should have produced FAIL verdict but got: $subshell_out"
    fi

    if printf '%s' "$subshell_out" | grep -q "^VERDICT:PASS:"; then
        _fail "regression: spurious PASS emitted when gh query failed — defect from issue #2867 still present"
    else
        _pass "regression: no spurious PASS on failing gh query"
    fi
}

# ===========================================================================
# REGRESSION TEST (AC7): log_skip must not count as passed; an all-skipped run
# must not print "All trust boundary tests passed".
# ===========================================================================
test_skip_tracking_and_verdict_regression() {
    log_test "Regression: skip counter tracking and unauthenticated-run verdict (AC7)"

    # Part 1: log_skip must increment TESTS_SKIPPED, not TESTS_PASSED
    local counter_out
    counter_out=$(
        TESTS_RUN=0
        TESTS_PASSED=0
        TESTS_SKIPPED=0
        FAILURES=()
        log_skip "gh auth status failed — skipping integration test"
        printf 'RUN=%s PASSED=%s SKIPPED=%s\n' "$TESTS_RUN" "$TESTS_PASSED" "$TESTS_SKIPPED"
    )

    if printf '%s' "$counter_out" | grep -q "PASSED=0" && printf '%s' "$counter_out" | grep -q "SKIPPED=1"; then
        _pass "regression AC7: log_skip increments TESTS_SKIPPED only (TESTS_PASSED unchanged)"
    else
        _fail "regression AC7: log_skip counter tracking wrong — got: $counter_out"
    fi

    # Part 2: an all-skipped run must not emit "All trust boundary tests passed"
    local verdict_out
    verdict_out=$(
        TESTS_PASSED=0
        TESTS_SKIPPED=2
        FAILURES=()

        # Replicate the summary verdict logic from the main section below
        if [[ ${#FAILURES[@]} -gt 0 ]]; then
            echo "FAIL_PATH"
        elif [[ $TESTS_SKIPPED -gt 0 ]]; then
            echo "⚠️  $TESTS_SKIPPED trust boundary assertion(s) skipped — requires GitHub credentials (gh auth status)"
        else
            echo "✅ All trust boundary tests passed"
        fi
    )

    if ! printf '%s' "$verdict_out" | grep -q "All trust boundary tests passed"; then
        _pass "regression AC7: all-skipped run does not print 'All trust boundary tests passed'"
    else
        _fail "regression AC7: all-skipped run incorrectly prints 'All trust boundary tests passed'"
    fi

    if printf '%s' "$verdict_out" | grep -q "skipped"; then
        _pass "regression AC7: all-skipped run reports skips distinctly"
    else
        _fail "regression AC7: all-skipped run did not report skips distinctly — got: $verdict_out"
    fi
}

# ===========================================================================
# Main
# ===========================================================================
echo "🔐 Trust Boundary Regression Test Suite"
echo "========================================="
echo "Repo: $REPO_ROOT"

test_structural_agent_specs
test_structural_adr015_birth_state
test_project_queue_integration
test_phase2_lifecycle
test_phase2_trap_demotes_before_delete
test_phase2_step_i_fail_open_regression
test_skip_tracking_and_verdict_regression

echo ""
echo "📊 Results: $TESTS_PASSED/$TESTS_RUN passed, $TESTS_SKIPPED skipped"
echo ""

if [[ ${#FAILURES[@]} -gt 0 ]]; then
    echo "❌ ${#FAILURES[@]} test(s) failed:"
    for f in "${FAILURES[@]}"; do
        echo "  - $f"
    done
    exit 1
elif [[ $TESTS_SKIPPED -gt 0 ]]; then
    echo "⚠️  $TESTS_SKIPPED trust boundary assertion(s) skipped — requires GitHub credentials (gh auth status)"
    exit 0
else
    echo "✅ All trust boundary tests passed"
    exit 0
fi
