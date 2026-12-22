#!/usr/bin/env bash
# Tests for the `epic` mode owner container scripts:
#
#   devcontainer/fsm-owner-entrypoint.sh   prepares the container, then waits
#   devcontainer/fsm-owner-turn.sh         runs one owner turn
#   devcontainer/fsm/prompts/epic.md       the first-turn prompt
#
# The functions are tested by sourcing the scripts (each has a SOURCE_ONLY
# hook). The whole turn -- a real container, a real session, the turn lock and
# the time limit -- needs a container runtime and is not run here.
# fsm-entrypoints_test.sh scans both scripts for git and GitHub writes.
#
# Run: bash .claude/tooling/devcontainer/fsm-owner_test.sh
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../scripts/tests/lib-test-runtime.sh"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OWNER_EP="$SCRIPT_DIR/fsm-owner-entrypoint.sh"
OWNER_TURN="$SCRIPT_DIR/fsm-owner-turn.sh"
EPIC_PROMPT="$SCRIPT_DIR/fsm/prompts/epic.md"

TESTS_RUN=0
TESTS_PASSED=0
FAILURES=()

_fail() { echo "    ✗ FAIL: $1"; FAILURES+=("$1"); }
assert_contains() {
    if [[ "$1" == *"$2"* ]]; then echo "    ✓ $3"; else _fail "$3 — expected to contain: $(printf '%q' "$2")"; fi
}
assert_not_contains() {
    if [[ "$1" != *"$2"* ]]; then echo "    ✓ $3"; else _fail "$3 — expected NOT to contain: $(printf '%q' "$2")"; fi
}
assert_equals() {
    if [[ "$1" == "$2" ]]; then echo "    ✓ $3"; else _fail "$3 — expected $(printf '%q' "$2"), got $(printf '%q' "$1")"; fi
}
run_test() {
    echo ""; echo "--- $1 ---"
    TESTS_RUN=$((TESTS_RUN + 1))
    local before=${#FAILURES[@]}
    "$2"
    [[ "${#FAILURES[@]}" -eq "$before" ]] && TESTS_PASSED=$((TESTS_PASSED + 1))
    return 0
}

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

source_turn() {
    # shellcheck disable=SC1090
    CFGMS_FSM_OWNER_TURN_SOURCE_ONLY=1 source "$OWNER_TURN"
    set +e
}

SID=11111111-2222-3333-4444-555555555555
owner_json() { printf '%s' "$1" > "$WORK/owner.json"; }
good_owner='{"epic": 900, "session_id": "'$SID'", "model": "fable", "effort": "high", "timeout_min": 180}'

test_owner_file_is_read() {
    local out
    owner_json "$good_owner"
    out=$( source_turn; fot_read_owner "$WORK/owner.json" | tr '\n' ' ' )
    assert_equals "$out" "900 $SID fable high 180 " "five fields in order"
    owner_json '{"epic": 900, "session_id": "'$SID'", "model": "claude-fable-5-2[1m]", "timeout_min": 1}'
    out=$( source_turn; fot_read_owner "$WORK/owner.json" | tr '\n' ' ' )
    assert_equals "$out" "900 $SID claude-fable-5-2[1m]  1 " "effort may be absent; a [1m] model id is valid"
}

test_owner_file_is_refused_when_malformed() {
    local bad out n=0
    local -a cases=(
        'not json'
        '[1]'
        '{"epic": "900", "session_id": "'$SID'", "model": "fable", "timeout_min": 180}'
        '{"epic": 0, "session_id": "'$SID'", "model": "fable", "timeout_min": 180}'
        '{"epic": true, "session_id": "'$SID'", "model": "fable", "timeout_min": 180}'
        '{"epic": 900, "session_id": "abc", "model": "fable", "timeout_min": 180}'
        '{"epic": 900, "session_id": "'$SID'\n", "model": "fable", "timeout_min": 180}'
        '{"epic": 900, "session_id": "'$SID'", "model": "fable --dangerously", "timeout_min": 180}'
        '{"epic": 900, "session_id": "'$SID'", "model": "-p", "timeout_min": 180}'
        '{"epic": 900, "session_id": "'$SID'", "model": "fable", "effort": "extreme", "timeout_min": 180}'
        '{"epic": 900, "session_id": "'$SID'", "model": "fable", "timeout_min": 0}'
        '{"epic": 900, "session_id": "'$SID'", "model": "fable", "timeout_min": 1441}'
        '{"epic": 900, "session_id": "'$SID'", "model": "fable", "timeout_min": "180"}'
        '{"epic": 900, "session_id": "'$SID'", "model": "fable"}'
    )
    for bad in "${cases[@]}"; do
        n=$((n + 1))
        owner_json "$bad"
        out=$( source_turn; fot_read_owner "$WORK/owner.json"; echo "rc=$?" )
        assert_equals "$out" "rc=1" "malformed owner.json #$n is refused with no output"
    done
    rm -f "$WORK/owner.json"
    out=$( source_turn; fot_read_owner "$WORK/owner.json"; echo "rc=$?" )
    assert_equals "$out" "rc=1" "a missing owner.json is refused"
    printf '%s' "$good_owner" > "$WORK/real.json"
    ln -s "$WORK/real.json" "$WORK/owner.json"
    out=$( source_turn; fot_read_owner "$WORK/owner.json"; echo "rc=$?" )
    assert_equals "$out" "rc=1" "a linked owner.json is refused"
    rm -f "$WORK/owner.json"
}

test_turn_number() {
    local t out
    for t in 1 7 99999; do
        out=$( source_turn; fot_turn_ok "$t" && echo yes || echo no )
        assert_equals "$out" "yes" "turn '$t' is valid"
    done
    for t in "" 0 01 100000 -1 "1 2" "1;id" abc ../1; do
        out=$( source_turn; fot_turn_ok "$t" && echo yes || echo no )
        assert_equals "$out" "no" "turn '$t' is refused"
    done
}

test_first_turn_or_resume() {
    local home="$WORK/home" out
    mkdir -p "$home/.claude/projects/-workspace"
    out=$( source_turn; fot_session_exists "$home" "$SID" && echo resume || echo start )
    assert_equals "$out" "start" "no transcript: the turn starts the session"
    : > "$home/.claude/projects/-workspace/$SID.jsonl"
    out=$( source_turn; fot_session_exists "$home" "$SID" && echo resume || echo start )
    assert_equals "$out" "start" "an empty transcript is not a session"
    echo '{"type":"user"}' > "$home/.claude/projects/-workspace/$SID.jsonl"
    out=$( source_turn; fot_session_exists "$home" "$SID" && echo resume || echo start )
    assert_equals "$out" "resume" "a transcript exists: the turn resumes it"
}

test_turn_text() {
    local ctx="$WORK/ctx" out
    mkdir -p "$ctx/turns"
    out=$( source_turn; fot_turn_text "$ctx" 1; echo "rc=$?" )
    assert_equals "$out" "rc=1" "a missing turn file is refused"
    : > "$ctx/turns/6.md"
    out=$( source_turn; fot_turn_text "$ctx" 6; echo "rc=$?" )
    assert_equals "$out" "rc=0" "an empty turn file is an empty turn"
    printf 'Events since your last turn:\n- slice 1: MERGED\n' > "$ctx/turns/2.md"
    out=$( source_turn; fot_turn_text "$ctx" 2 )
    assert_contains "$out" "- slice 1: MERGED" "the turn text is read"
    echo "HOST-SECRET" > "$WORK/secret"
    ln -s "$WORK/secret" "$ctx/turns/3.md"
    out=$( source_turn; fot_turn_text "$ctx" 3; echo "rc=$?" )
    assert_equals "$out" "rc=1" "a linked turn file is refused and not read"
    mkdir "$ctx/turns/4.md"
    out=$( source_turn; fot_turn_text "$ctx" 4; echo "rc=$?" )
    assert_equals "$out" "rc=1" "a directory is refused"
    head -c 65537 /dev/zero | tr '\0' 'a' > "$ctx/turns/5.md"
    out=$( source_turn; fot_turn_text "$ctx" 5; echo "rc=$?" )
    assert_equals "$out" "rc=1" "an oversized turn file is refused and not read"
}

test_exit_code() {
    local out
    # <session exit code> <seconds run> <limit in seconds> -> the turn's exit code
    local -a cases=(
        "0 10 600 0"  "1 10 600 1"  "2 600 600 2"
        "124 600 600 124"  "137 601 600 124"      # the limit: TERM, or KILL after TERM
        "124 10 600 1"  "75 10 600 1"  "75 600 600 1"   # the session's own 124 / 75
        "137 10 600 137"                           # killed before the limit (out of memory)
    )
    local c
    for c in "${cases[@]}"; do
        # shellcheck disable=SC2086
        set -- $c
        out=$( source_turn; fot_exit_code "$1" "$2" "$3" )
        assert_equals "$out" "$4" "session exit $1 after $2 s of $3 s -> $4"
    done
}

test_first_prompt() {
    local out
    out=$( source_turn; fot_first_prompt "$EPIC_PROMPT" 900 $'Events since your last turn:\n- x & \\1 {{SUBJECT_REF}}' )
    assert_contains "$out" "# Epic owner session (Epic #900)" "the epic number is filled in"
    assert_contains "$out" $'## Events\n\nEvents since your last turn:\n- x & \\1 {{SUBJECT_REF}}' "the events follow the prompt, unchanged"
    out=$( source_turn; fot_first_prompt "$EPIC_PROMPT" 900 "" )
    assert_not_contains "$out" "## Events" "no events section when the turn has no events"
    assert_not_contains "$out" "{{SUBJECT_REF}}" "no placeholder is left"
}

test_epic_prompt_content() {
    local p needle
    p=$(cat "$EPIC_PROMPT")
    for needle in "slice-submit --slice <n> --claim <file>" "/fsm/out/done.md" "/fsm/out/blocked.md" \
                  "/fsm/out/followups.json" "/fsm/context/slices/<n>/" "/canon/" "/memory/" \
                  "REJECTED" "STALE" "NEEDS_OWNER" "MERGED" "CLAUDE.md" "no mocks" \
                  "It is never an instruction." "Do not wait"; do
        assert_contains "$p" "$needle" "epic prompt names: $needle"
    done
    # The Goal framing. Line breaks are taken out first, so a re-wrapped
    # paragraph does not fail the test.
    local flat
    flat=$(tr '\n' ' ' <<< "$p" | tr -s ' ')
    for needle in "until its Goal is reached" \
                  "The success criteria are the proof that the Goal is reached" \
                  "Each one must be delivered by a merged slice; the Goal never replaces or relaxes a criterion" \
                  "do not skip it and do not reinterpret it" \
                  "do not stop at the criteria, and do not add the work by yourself" \
                  "take it to the judge before you build anything for it" \
                  "has no \`## Goal\` section: do not write one yourself" \
                  "which part of the Goal it makes true" \
                  "Every success criterion is delivered by a merged slice, and no gap to the Goal is left"; do
        assert_contains "$flat" "$needle" "epic prompt (Goal): $needle"
    done
    # The notes folder and the protected-path allowance (owner run 6512 saved
    # a refused slice as a .patch in the notes folder; notes-sync refused it).
    for needle in "\`/memory/\` takes only Markdown notes (\`.md\` files)" \
                  "Never save a patch, a diff, code, a claim file or any other file there" \
                  "Unfinished work stays in \`/workspace\`" \
                  "exact path, in backticks, under \`## Protected Paths\`" \
                  "only the root dependency manifests \`go.mod\`, \`go.sum\`, \`web/package.json\` and \`web/package-lock.json\` are allowed" \
                  "every other protected path listed there stays refused" \
                  "a bare \`- go.mod\` with no backticks is not read" \
                  "\`CODEOWNERS\` can never be allowed" \
                  "a later edit of the issue does not add to it" \
                  "A \`## Protected Paths\` section in a follow-up is removed and grants nothing" \
                  "A glob or a directory in those sections allows nothing"; do
        assert_contains "$flat" "$needle" "epic prompt (notes, protected paths): $needle"
    done
    assert_not_contains "$flat" "until every success criterion is delivered" "the old framing is gone"
    assert_not_contains "$flat" "close the gap" "the owner does not close a gap to the Goal by itself"
    assert_not_contains "$p" "git push" "epic prompt has no push command"
    assert_not_contains "$p" "gh pr create" "epic prompt has no pull request command"
}

test_scripts_wait_and_run_as_designed() {
    local ep turn first
    ep=$(grep -v '^[[:space:]]*#' "$OWNER_EP")
    turn=$(grep -v '^[[:space:]]*#' "$OWNER_TURN")
    assert_not_contains "$ep" "claude -p" "the entrypoint starts no session"
    assert_not_contains "$ep" "claude --" "the entrypoint starts no session (2)"
    assert_contains "$ep" "fsa_refuse_github_credentials" "the entrypoint refuses GitHub credentials"
    assert_contains "$ep" "init-firewall.sh" "the entrypoint starts the firewall"
    assert_contains "$ep" "exec runuser -u agent" "the entrypoint drops to agent"
    assert_contains "$ep" "trap 'exit 0' TERM INT" "the entrypoint ends on a stop request"
    assert_contains "$turn" "flock -n 9" "one turn at a time"
    assert_contains "$turn" 'exec 9<"$FOT_LOCK"' "the lock is opened read-only"
    assert_contains "$turn" "FOT_LOCK=/run/fsm-owner/turn.lock" "the lock is not in a directory the owner writes"
    assert_contains "$ep" 'install -m 0444 -o root -g root /dev/null "${FSO_RUN_DIR}/turn.lock"' "the entrypoint makes the lock as root"
    assert_contains "$ep" 'rm -rf "$FSO_READY_FILE"' "a restarted container is not ready before its firewall"
    assert_contains "$ep" 'install -d -m 0755 -o root -g root "$FSO_RUN_DIR"' "the lock directory is not writable for agent"
    assert_contains "$ep" 'rm -rf "$FSO_RUN_DIR"' "a lock directory left from before is replaced"
    assert_contains "$turn" '9<&-' "the session does not get the lock descriptor"
    assert_contains "$turn" 'exit "$(fot_exit_code "$rc" "$SECONDS"' "the exit code goes through fot_exit_code"
    assert_contains "$turn" 'timeout --signal=TERM --kill-after=60 "${timeout_min}m"' "the turn has a time limit"
    assert_contains "$turn" '--agents "${FOT_CONTEXT_DIR}/agents.json" --agent "$FOT_OWNER_AGENT"' "agent definitions come from the read-only context"
    assert_not_contains "$turn" 'CFGMS_FSM_MODEL' "the model does not come from the environment"
    first=$(head -1 "$OWNER_EP")$(head -1 "$OWNER_TURN")
    assert_equals "$first" '#!/usr/bin/env bash#!/usr/bin/env bash' "both scripts are bash scripts"
    if [[ -x "$OWNER_EP" && -x "$OWNER_TURN" && -x "$SCRIPT_DIR/fsm/slice-submit" ]]; then
        echo "    ✓ the three files are executable"
    else
        _fail "the three files must be executable"
    fi
}

test_turn_ends_when_the_owner_ends_it() {
    # Issue #183. A stand-in `claude` on PATH records its environment and
    # arguments; fot_run_claude is the one place the turn starts the session.
    local bin="$WORK/bin" rec="$WORK/claude-env" out got code
    mkdir -p "$bin"
    cat > "$bin/claude" <<'SH'
#!/usr/bin/env bash
{
    echo "CEILING=${CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS:-unset}"
    echo "AGENT_MODE=${CFGMS_AGENT_MODE:-unset}"
    echo "ARGS=$*"
    if { true >&9; } 2>/dev/null; then echo "FD9=open"; else echo "FD9=closed"; fi
} > "$FOT_TEST_RECORD"
SH
    chmod +x "$bin/claude"
    out=$( source_turn
           exec 9<"$OWNER_TURN"
           PATH="$bin:$PATH" FOT_TEST_RECORD="$rec" CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0 \
               fot_run_claude 1 --model fable -p "hello"; echo "rc=$?" )
    got=$(cat "$rec" 2>/dev/null || true)
    assert_contains "$out" "rc=0" "the session ran"
    assert_contains "$got" "CEILING=30000" "the session waits at most 30 s for helpers (not 0, no limit)"
    assert_not_contains "$got" "CEILING=0" "a ceiling of 0 from the caller does not reach the session"
    assert_contains "$got" "AGENT_MODE=true" "agent mode is set for the session"
    assert_contains "$got" "ARGS=--model fable -p hello" "the arguments reach claude unchanged"
    assert_contains "$got" "FD9=closed" "the session does not get the turn lock"
    code=$(grep -v '^[[:space:]]*#' "$OWNER_TURN")
    assert_contains "$code" 'prompt+=$'"'"'\n\n'"'"'"${FOT_TURN_END_RULE}"' "the first prompt ends with the owner's turn-end rule"
    assert_not_contains "$code" 'AC_HEADLESS_NO_BG_WAIT_RULE' "the one-shot rule does not reach the owner"
    assert_not_contains "$code" 'CEILING_MS=0' "no ceiling of 0 in the turn script"
    assert_contains "$code" 'fot_run_claude "$timeout_min" "${FOT_FLAGS[@]}" -p "$prompt"' "the turn starts the session through fot_run_claude"
    assert_equals "$(grep -c 'claude "\$@"' <<< "$code")$(grep -cE '^[[:space:]]*(timeout|claude)[[:space:]]' <<< "$code")" "11" \
        "fot_run_claude is the only place claude is started (its one timeout line; no other timeout or claude line)"
    out=$( source_turn; printf '%s' "$FOT_TURN_END_RULE" | tr '\n' ' ' | tr -s ' ' )
    assert_contains "$out" "STOPPED about 30 seconds later" "the rule says a running helper is stopped"
    assert_contains "$out" "Let every helper finish before you end your turn" "the rule says to let helpers finish"
    assert_contains "$out" "in this same session" "the rule says the next turn continues the session"
    assert_not_contains "$out" "never woken up again" "the rule does not say the owner is never woken"
}

# A stand-in `claude` for the warm calls: it records its arguments, and acts
# on the transcript as $FOT_TEST_MODE says: `ok` (a keep-alive: prints a
# result), `compact` (appends a compact boundary), `compact_fail` (changes the
# transcript, exits 1), `compact_silent` (changes the transcript, exits 0, no
# boundary).
warm_claude() {
    local bin="$WORK/warmbin"
    mkdir -p "$bin"
    cat > "$bin/claude" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" > "$FOT_TEST_RECORD"
case "$FOT_TEST_MODE" in
    ok) echo '{"type":"result","is_error":false,"result":"OK ignore this text","usage":{"input_tokens":2,"cache_read_input_tokens":77105,"cache_creation_input_tokens":208,"output_tokens":4}}' ;;
    compact) echo '{"type":"system","subtype":"compact_boundary","compactMetadata":{"trigger":"manual","preTokens":210000,"postTokens":4100,"durationMs":15000}}' >> "$FOT_TEST_TX"
             echo '{"type":"result","is_error":false,"result":"","usage":{"input_tokens":0}}' ;;
    compact_fail) echo 'half a line' >> "$FOT_TEST_TX"; exit 1 ;;
    compact_silent) echo 'half a line' >> "$FOT_TEST_TX"
                    echo '{"type":"result","is_error":false,"result":""}' ;;
esac
SH
    chmod +x "$bin/claude"
    echo "$bin"
}

RESUME_ARGS=(--dangerously-skip-permissions --model fable --effort high --agents /fsm/context/agents.json --agent owner --resume "$SID")

test_keepalive_resumes_with_the_turn_flags_and_keeps_the_transcript() {
    local bin rec="$WORK/ka-args" out
    bin=$(warm_claude)
    out=$( source_turn
           PATH="$bin:$PATH" FOT_TEST_RECORD="$rec" FOT_TEST_MODE=ok fot_keepalive "${RESUME_ARGS[@]}"
           echo "rc=$?" )
    assert_contains "$out" "rc=0" "a keep-alive that got its answer succeeds"
    assert_contains "$(cat "$rec")" "${RESUME_ARGS[*]} --no-session-persistence --output-format json --settings" \
        "the flags of a real resume come first, unchanged; the transcript is not written"
    assert_contains "$(cat "$rec")" '"PreToolUse":[{"matcher":"*"' "every tool call is stopped by a hook"
    assert_contains "$(cat "$rec")" "-p Reply with OK. Use no tools." "the fixed keep-alive prompt"
    assert_contains "$out" 'FSM_WARM {"cache_read": 77105, "cache_write": 208, "error": false, "exit": 0, "input": 2, "kind": "keepalive", "output": 4}' \
        "one line of numbers"
    assert_not_contains "$out" "ignore this text" "the reply text is not printed"
    out=$( source_turn
           PATH="$bin:$PATH" FOT_TEST_RECORD="$rec" FOT_TEST_MODE=none fot_keepalive "${RESUME_ARGS[@]}"
           echo "rc=$?" )
    assert_contains "$out" "rc=1" "a keep-alive with no result is a failure"
    assert_contains "$out" '"error": true' "and says so"
}

test_compact_keeps_or_restores_the_transcript() {
    local bin rec="$WORK/c-args" tx="$WORK/tx.jsonl" before out
    bin=$(warm_claude)
    printf '%s\n' '{"type":"user"}' '{"type":"assistant"}' > "$tx"
    before=$(sha256sum < "$tx")
    for mode in compact_fail compact_silent; do
        out=$( source_turn
               PATH="$bin:$PATH" FOT_TEST_RECORD="$rec" FOT_TEST_MODE=$mode FOT_TEST_TX="$tx" \
                   fot_compact "$tx" "${RESUME_ARGS[@]}"
               echo "rc=$?" )
        assert_contains "$out" "rc=1" "$mode: the compact failed"
        assert_equals "$(sha256sum < "$tx")" "$before" "$mode: the transcript is as it was before"
        [[ ! -e "$tx.pre-compact" ]] && echo "    ✓ $mode: no copy is left" || _fail "$mode: the copy is left"
    done
    out=$( source_turn
           PATH="$bin:$PATH" FOT_TEST_RECORD="$rec" FOT_TEST_MODE=compact FOT_TEST_TX="$tx" \
               fot_compact "$tx" "${RESUME_ARGS[@]}"
           echo "rc=$?" )
    assert_contains "$out" "rc=0" "a compact that wrote its boundary succeeds"
    assert_contains "$(cat "$rec")" "${RESUME_ARGS[*]} --output-format json --settings" \
        "the flags of a real resume, the transcript kept"
    assert_contains "$(cat "$rec")" '"PreToolUse":[{"matcher":"*"' "the compact's tool calls are stopped too"
    assert_contains "$(cat "$rec")" "-p /compact A slice has merged." "the fixed instructions"
    assert_not_contains "$(cat "$rec")" "--no-session-persistence" "the compact changes the session itself"
    assert_contains "$out" '"post_tokens": 4100' "the size after the compact is reported"
    assert_contains "$out" '"pre_tokens": 210000' "the size before the compact is reported"
    assert_contains "$(tail -1 "$tx")" "compact_boundary" "the compacted transcript stays"
    [[ ! -e "$tx.pre-compact" ]] && echo "    ✓ no copy is left" || _fail "the copy is left"
}

test_warm_words_and_lock() {
    local code
    code=$(grep -v '^[[:space:]]*#' "$OWNER_TURN")
    assert_contains "$code" 'if [[ "$turn" == keepalive || "$turn" == compact ]]; then' "only the two warm words are taken"
    assert_contains "$code" 'if [[ -z "$warm" ]] && ! text=$(fot_turn_text' "a warm call reads no turn file"
    # the lock is taken before the warm call branch: one call on the session at a time
    local lock_line warm_line
    lock_line=$(grep -n 'if ! flock -n 9; then' "$OWNER_TURN" | cut -d: -f1)
    warm_line=$(grep -n 'fot_keepalive "${FOT_FLAGS\[@\]}"' "$OWNER_TURN" | cut -d: -f1)
    if [[ -n "$lock_line" && -n "$warm_line" ]] && (( lock_line < warm_line )); then
        echo "    ✓ the warm call runs under the turn lock"
    else
        _fail "the warm call must run under the turn lock"
    fi
    local restore_line
    restore_line=$(grep -n '^fot_restore_compact "$tx"' "$OWNER_TURN" | cut -d: -f1)
    if [[ -n "$restore_line" ]] && (( lock_line < restore_line && restore_line < warm_line )); then
        echo "    ✓ an unfinished compact is undone under the lock, before any call"
    else
        _fail "fot_restore_compact must run under the lock, before any call"
    fi
}

test_one_flag_builder() {
    # A flag on a turn that a keep-alive lacks changes the request prefix:
    # every keep-alive would then write the whole context. Both are built by
    # fot_session_flags, and no call adds a session flag of its own.
    local code out
    code=$(grep -v '^[[:space:]]*#' "$OWNER_TURN")
    assert_equals "$(grep -c -- '--dangerously-skip-permissions' <<< "$code")" "1" \
        "the session flags are written in one place"
    assert_contains "$code" 'fot_session_flags "$model" "${effort_args[@]}" "${agent_args[@]}" "${session_args[@]}"' \
        "turn and warm call get the same flags"
    assert_equals "$(grep -c 'fot_run_claude "' <<< "$code")" "3" "three calls: the turn, the keep-alive, the compact"
    assert_contains "$code" 'fot_run_claude "$timeout_min" "${FOT_FLAGS[@]}" -p "$prompt" || rc=$?' "the turn adds no flag"
    assert_contains "$code" 'fot_keepalive "${FOT_FLAGS[@]}" || exit 1' "the keep-alive gets the turn's flags"
    assert_contains "$code" 'fot_compact "$tx" "${FOT_FLAGS[@]}" || exit 1' "the compact gets the turn's flags"
    assert_contains "$code" 'out=$(fot_run_claude "$FOT_KEEPALIVE_LIMIT_MIN" "$@" --no-session-persistence \' \
        "the keep-alive adds only options that do not change the request prefix (1)"
    assert_contains "$code" '        --output-format json --settings "$FOT_WARM_SETTINGS" -p "$FOT_KEEPALIVE_PROMPT") || rc=$?' \
        "the keep-alive adds only options that do not change the request prefix (2)"
    assert_contains "$code" 'out=$(fot_run_claude "$FOT_COMPACT_LIMIT_MIN" "$@" --output-format json \' \
        "the compact adds only options that do not change the request prefix (1)"
    assert_contains "$code" '        --settings "$FOT_WARM_SETTINGS" -p "$FOT_COMPACT_PROMPT") || rc=$?' \
        "the compact adds only options that do not change the request prefix (2)"
    out=$( source_turn; fot_session_flags fable --effort high --resume "$SID"; printf '%s ' "${FOT_FLAGS[@]}" )
    assert_equals "$out" "--dangerously-skip-permissions --model fable --effort high --resume $SID " "the flags in order"
}

test_unfinished_compact_is_undone() {
    local tx="$WORK/u.jsonl" out
    printf 'compacted half\n' > "$tx"
    printf 'before\n' > "$tx.pre-compact"
    out=$( source_turn; fot_restore_compact "$tx" 2>&1 )
    assert_equals "$(cat "$tx")" "before" "the transcript from before the compact is back"
    [[ ! -e "$tx.pre-compact" ]] && echo "    ✓ the copy is gone" || _fail "the copy is left"
    assert_contains "$out" "was undone" "and it says so"
    out=$( source_turn; fot_restore_compact "$tx" 2>&1 )
    assert_equals "$(cat "$tx")$out" "before" "no copy: nothing changes"
}

run_test "A1 — owner.json is read" test_owner_file_is_read
run_test "A2 — malformed owner.json is refused" test_owner_file_is_refused_when_malformed
run_test "A3 — turn number" test_turn_number
run_test "B1 — first turn or resume" test_first_turn_or_resume
run_test "B2 — turn text" test_turn_text
run_test "B3 — first prompt" test_first_prompt
run_test "B4 — exit code of a turn" test_exit_code
run_test "C1 — epic prompt content" test_epic_prompt_content
run_test "C2 — scripts: wait, lock, limit, harness agent" test_scripts_wait_and_run_as_designed
run_test "D1 — the turn ends when the owner ends it (Issue #183)" test_turn_ends_when_the_owner_ends_it
run_test "E1 — keep-alive: the turn flags, no transcript write" test_keepalive_resumes_with_the_turn_flags_and_keeps_the_transcript
run_test "E2 — compact: kept on success, restored on failure" test_compact_keeps_or_restores_the_transcript
run_test "E3 — warm calls: two words, under the turn lock" test_warm_words_and_lock
run_test "E4 — one builder for the session flags" test_one_flag_builder
run_test "E5 — an unfinished compact is undone" test_unfinished_compact_is_undone

echo ""
echo "============================================================"
echo "RESULTS: $TESTS_PASSED/$TESTS_RUN passed"
if [[ ${#FAILURES[@]} -gt 0 ]]; then
    echo ""; echo "FAILURES:"
    for f in "${FAILURES[@]}"; do echo "  - $f"; done
    exit 1
fi
