#!/usr/bin/env bash
# Tests for the orchestrator pin-refresh gate against the real
# dependency-pin-check.yml issue-creation/comment logic (Issue #4468).
#
# The gate was po.md Step 1.6; cfgms PR 6539 deletes po.md and moves it to the
# "## Weekly pin refresh" section of .claude/commands/orc.md, where the
# last_processed filter also counts only markers from OWNER / MEMBER /
# COLLABORATOR authors (so an outside commenter cannot fake a processed run).
# The test reads po.md when it exists, else orc.md, and holds the expected
# expressions for each file. Drop the po.md branch once PR 6539 is on develop.
#
# Bug: the workflow's create-issue branch put its findings only in the new
# issue's BODY and posted no comment, while the gate's jq filter (po.md Step
# 1.6) only ever scans issue *comments* for a `## Weekly Pin Check` marker —
# so a freshly created `dependency-pins` issue was invisible to the gate
# (#2675, #4457). The fix makes the create-issue branch also post the same
# header+findings as a follow-up comment, so the gate sees one signal shape
# whether the issue already existed or had to be created.
#
# This test extracts the ACTUAL bash tail of the `check-tool-versions` job
# (from the workflow YAML, not a reimplementation) and runs it against a fake
# `gh` that records issue/comment state to disk, so the real fix is what's
# under test — not a copy of it that could silently drift. It then evaluates
# the gate's own jq filter, copied here from the gate file with a drift guard,
# against that recorded state.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../../.." && pwd)"
WORKFLOW="${REPO_ROOT}/.github/workflows/dependency-pin-check.yml"
# Drop the po.md branch once cfgms PR 6539 (which deletes po.md) is on develop.
GATE_FILE="${REPO_ROOT}/.claude/agents/po.md"
GATE_FORM="po"
if [[ ! -f "$GATE_FILE" ]]; then
  GATE_FILE="${REPO_ROOT}/.claude/commands/orc.md"
  GATE_FORM="orc"
fi

[[ -f "$WORKFLOW" ]] || { printf 'FAIL: workflow not found at %s\n' "$WORKFLOW" >&2; exit 1; }
[[ -f "$GATE_FILE" ]] || { printf 'FAIL: gate file not found (neither po.md nor orc.md): %s\n' "$GATE_FILE" >&2; exit 1; }
if [[ "$GATE_FORM" == "orc" ]] && ! grep -qF '## Weekly pin refresh' "$GATE_FILE"; then
  printf 'FAIL: "## Weekly pin refresh" section not found in %s\n' "$GATE_FILE" >&2; exit 1
fi

fail=0; ran=0
check() {  # check <desc> <actual> <expected>
  local desc="$1" actual="$2" expected="$3"; ran=$((ran + 1))
  if [[ "$actual" == "$expected" ]]; then printf '  ok    %s\n' "$desc"
  else printf '  FAIL  %s\n        want: %q\n        got:  %q\n' "$desc" "$expected" "$actual"; fail=$((fail + 1)); fi
}
check_nonempty() {  # check_nonempty <desc> <actual>
  local desc="$1" actual="$2"; ran=$((ran + 1))
  if [[ -n "$actual" ]]; then printf '  ok    %s (%s)\n' "$desc" "$actual"
  else printf '  FAIL  %s: expected non-empty value, got empty\n' "$desc"; fail=$((fail + 1)); fi
}
check_contains() {  # check_contains <desc> <haystack> <needle>
  local desc="$1" hay="$2" needle="$3"; ran=$((ran + 1))
  if [[ "$hay" == *"$needle"* ]]; then printf '  ok    %s\n' "$desc"
  else printf '  FAIL  %s\n        want substr: %q\n        actual:      %q\n' "$desc" "$needle" "$hay"; fail=$((fail + 1)); fi
}

echo ""
echo "pin_refresh_gate.test.sh"

# --- The gate's own jq filter, verbatim from the gate file --------------------
# Guard against silent drift: if the documented filter changes, these literal
# substrings must change too, or this test is no longer testing the real gate.
# A missing expression fails the whole suite: the rest would test nothing.
if [[ "$GATE_FORM" == "po" ]]; then
  LATEST_CHECK_EXPR='[.comments[] | select(.author.login=="github-actions") | select(.body|test("Weekly Pin Check")) | .createdAt] | last // ""'
  LAST_PROCESSED_EXPR='[.comments[] | select(.body|test("po-pin-refresh")) | .createdAt] | last // ""'
else
  # orc.md reads a null comment body as "" (cfg-is/cfgms#6590).
  LATEST_CHECK_EXPR='[.comments[] | select(.author.login=="github-actions") | select((.body // "")|test("Weekly Pin Check")) | .createdAt] | last // ""'
  LAST_PROCESSED_EXPR='[.comments[] | select(.authorAssociation == "OWNER" or .authorAssociation == "MEMBER" or .authorAssociation == "COLLABORATOR") | select((.body // "")|test("po-pin-refresh")) | .createdAt] | last // ""'
fi
GATE_FILTER="{latest_check: (${LATEST_CHECK_EXPR}), last_processed: (${LAST_PROCESSED_EXPR})}"
GATE_NAME="$(basename "$GATE_FILE")"

ran=$((ran + 1))
if grep -qF "$LATEST_CHECK_EXPR" "$GATE_FILE"; then
  printf '  ok    latest_check expression matches %s verbatim\n' "$GATE_NAME"
else
  printf 'FAIL: latest_check expression not found verbatim in %s\n' "$GATE_FILE" >&2; exit 1
fi
ran=$((ran + 1))
if grep -qF "$LAST_PROCESSED_EXPR" "$GATE_FILE"; then
  printf '  ok    last_processed expression matches %s verbatim\n' "$GATE_NAME"
else
  printf 'FAIL: last_processed expression not found verbatim in %s\n' "$GATE_FILE" >&2; exit 1
fi

# --- Extract the real issue-creation/comment bash from the workflow ------------
# Everything from the "any findings?" branch to end-of-step is the logic under
# test, bounded to the end of the run block; this is the actual run-block tail, dedented, not a rewritten copy.
start_line=$(grep -n 'if \[ -z "\$outdated" \] && \[ -z "\$warnings" \]; then' "$WORKFLOW" | head -1 | cut -d: -f1)
[[ -n "$start_line" ]] || { printf 'FAIL: could not locate extraction anchor in %s\n' "$WORKFLOW" >&2; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

SNIPPET="$TMP/snippet.sh"
{
  printf '#!/usr/bin/env bash\n'
  # Stop at the first non-blank line indented less than the run block (the
  # next step or job key), so later jobs are never pulled into the snippet.
  tail -n "+${start_line}" "$WORKFLOW" \
    | awk 'NF && !/^        / { exit } { print }' | sed 's/^        //'
} > "$SNIPPET"
chmod +x "$SNIPPET"

# --- Fake gh: records issue create/comment/list/view calls to $GH_FAKE_STATE ---
FAKE_BIN="$TMP/bin"
mkdir -p "$FAKE_BIN"
cat > "$FAKE_BIN/gh" <<'GH_EOF'
#!/usr/bin/env bash
set -euo pipefail
STATE="${GH_FAKE_STATE:?GH_FAKE_STATE not set}"
mkdir -p "$STATE/issues"

cmd="$1"; sub="$2"; shift 2

declare -A OPTS=()
POSITIONAL=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo|--title|--label|--state|--json|--jq|--body-file)
      OPTS["${1#--}"]="${2:-}"; shift 2 ;;
    *)
      POSITIONAL+=("$1"); shift ;;
  esac
done

case "$cmd $sub" in
  "issue list")
    [[ -f "$STATE/open_issue" ]] && cat "$STATE/open_issue"
    ;;
  "issue create")
    body=$(cat)
    next=1
    [[ -f "$STATE/next_id" ]] && next=$(cat "$STATE/next_id")
    echo $((next + 1)) > "$STATE/next_id"
    mkdir -p "$STATE/issues/$next"
    printf '%s' "$body" > "$STATE/issues/$next/body"
    : > "$STATE/issues/$next/comments.jsonl"
    # A created issue is open, so it becomes the one a later `gh issue list`
    # in the same state finds (mirrors the real API: the issue persists).
    echo "$next" > "$STATE/open_issue"
    echo "https://github.com/cfg-is/cfgms/issues/$next"
    ;;
  "issue comment")
    num="${POSITIONAL[0]}"
    body=$(cat)
    n=$(wc -l < "$STATE/issues/$num/comments.jsonl" 2>/dev/null || echo 0)
    ts=$(printf '2026-10-%02dT00:00:00Z' "$((n + 1))")
    jq -nc --arg body "$body" --arg ts "$ts" \
      --arg login "${GH_FAKE_LOGIN:-github-actions}" --arg assoc "${GH_FAKE_ASSOC:-NONE}" \
      '{author:{login:$login}, authorAssociation:$assoc, body:$body, createdAt:$ts}' \
      >> "$STATE/issues/$num/comments.jsonl"
    ;;
  "issue view")
    num="${POSITIONAL[0]}"
    # `gh issue view --json comments` wraps the array as {"comments": [...]},
    # matching the real API shape the gate's jq filter expects.
    jq -s '{comments: .}' "$STATE/issues/$num/comments.jsonl" | jq "${OPTS[jq]:-.}"
    ;;
  *)
    echo "fake gh: unsupported invocation: $cmd $sub ${POSITIONAL[*]:-}" >&2
    exit 1
    ;;
esac
GH_EOF
chmod +x "$FAKE_BIN/gh"

run_snippet() {  # run_snippet <outdated> <state_dir>
  GH_FAKE_STATE="$2" PATH="$FAKE_BIN:$PATH" GITHUB_REPOSITORY="cfg-is/cfgms" \
    outdated="$1" warnings="" \
    bash -eo pipefail "$SNIPPET"
}

gate_view() {  # gate_view <state_dir> <issue_num>
  GH_FAKE_STATE="$1" PATH="$FAKE_BIN:$PATH" \
    gh issue view "$2" --repo cfg-is/cfgms --json comments --jq "$GATE_FILTER"
}

post_marker_comment() {  # post_marker_comment <state_dir> <issue_num> [<authorAssociation>]
  # A maintainer posts the marker after processing a run (MEMBER by default).
  GH_FAKE_STATE="$1" PATH="$FAKE_BIN:$PATH" GH_FAKE_LOGIN="maintainer" GH_FAKE_ASSOC="${3:-MEMBER}" \
    bash -c 'printf "%s" "$1" | gh issue comment "$2" --repo cfg-is/cfgms --body-file -' \
    _ "<!-- po-pin-refresh -->
Processed weekly pin check." "$2"
}

# === Scenario 1: issue already exists — the previously-working comment shape ===
STATE1="$TMP/state1"
mkdir -p "$STATE1"
echo "1" > "$STATE1/open_issue"
mkdir -p "$STATE1/issues/1"
: > "$STATE1/issues/1/comments.jsonl"

run_snippet "- **foo**: pinned \`v1\`, latest \`v2\`\n" "$STATE1" >/dev/null

result1=$(gate_view "$STATE1" 1)
latest1=$(printf '%s' "$result1" | jq -r '.latest_check')
last1=$(printf '%s' "$result1" | jq -r '.last_processed')
check_nonempty "existing-issue shape: latest_check is non-empty" "$latest1"
check "existing-issue shape: last_processed is empty (never swept)" "$last1" ""

# === Scenario 2: no open issue — the bug's exact repro (#4457) =================
# No open_issue file: `gh issue list` returns empty, forcing the create branch.
STATE2="$TMP/state2"
mkdir -p "$STATE2"

run_snippet "- **trufflehog**: pinned \`v3.97.0\`, latest \`v3.97.4\`\n" "$STATE2" >/dev/null

new_issue_body=$(cat "$STATE2/issues/1/body" 2>/dev/null || echo "")
check_contains "freshly created issue: body carries the Weekly Pin Check header too" \
  "$new_issue_body" "## Weekly Pin Check"

result2=$(gate_view "$STATE2" 1)
latest2=$(printf '%s' "$result2" | jq -r '.latest_check')
last2=$(printf '%s' "$result2" | jq -r '.last_processed')
check_nonempty "freshly created issue (Issue #4468 bug): latest_check is non-empty" "$latest2"
check "freshly created issue: last_processed is empty (never swept)" "$last2" ""

# === Idempotency: a processed run must not be swept again ======================
# Post the po-pin-refresh marker AFTER the Weekly Pin Check comment (simulating
# this step having already processed it this cycle).
post_marker_comment "$STATE2" 1 >/dev/null
result3=$(gate_view "$STATE2" 1)
latest3=$(printf '%s' "$result3" | jq -r '.latest_check')
last3=$(printf '%s' "$result3" | jq -r '.last_processed')
check_nonempty "after marker posted: latest_check still non-empty" "$latest3"
check_nonempty "after marker posted: last_processed now non-empty" "$last3"

ran=$((ran + 1))
if [[ ! ( -n "$latest3" && ( -z "$last3" || "$latest3" > "$last3" ) ) ]]; then
  printf '  ok    gate correctly skips: run already processed (latest_check <= last_processed)\n'
else
  printf '  FAIL  gate would re-sweep an already-processed run (latest_check=%s last_processed=%s)\n' "$latest3" "$last3"
  fail=$((fail + 1))
fi

# A second, later pin-check run (workflow fires again, issue already open this
# time) must produce a newer latest_check than the stale last_processed marker,
# so the gate decides to run again.
run_snippet "- **golangci-lint**: pinned \`v2.13.0\`, latest \`v2.13.2\`\n" "$STATE2" >/dev/null
result4=$(gate_view "$STATE2" 1)
latest4=$(printf '%s' "$result4" | jq -r '.latest_check')
last4=$(printf '%s' "$result4" | jq -r '.last_processed')

ran=$((ran + 1))
if [[ -n "$latest4" && ( -z "$last4" || "$latest4" > "$last4" ) ]]; then
  printf '  ok    gate correctly re-runs: a newer weekly check follows the last processed marker\n'
else
  printf '  FAIL  gate would miss a newer weekly check (latest_check=%s last_processed=%s)\n' "$latest4" "$last4"
  fail=$((fail + 1))
fi

# === orc.md form: a marker counts only from a maintainer (anti-spoof) =========
if [[ "$GATE_FORM" == "orc" ]]; then
  STATE5="$TMP/state5"
  mkdir -p "$STATE5"
  run_snippet "- **foo**: pinned \`v1\`, latest \`v2\`\n" "$STATE5" >/dev/null
  for assoc in CONTRIBUTOR NONE FIRST_TIME_CONTRIBUTOR; do
    post_marker_comment "$STATE5" 1 "$assoc" >/dev/null
  done
  result5=$(gate_view "$STATE5" 1)
  last5=$(printf '%s' "$result5" | jq -r '.last_processed')
  check "orc form: markers from non-member authors do not count as processed" "$last5" ""
  latest5=$(printf '%s' "$result5" | jq -r '.latest_check')
  ran=$((ran + 1))
  if [[ -n "$latest5" && ( -z "$last5" || "$latest5" > "$last5" ) ]]; then
    printf '  ok    orc form: gate still runs after only non-member markers\n'
  else
    printf '  FAIL  orc form: a non-member marker suppressed the gate (latest_check=%s last_processed=%s)\n' "$latest5" "$last5"
    fail=$((fail + 1))
  fi
  post_marker_comment "$STATE5" 1 MEMBER >/dev/null
  last6=$(gate_view "$STATE5" 1 | jq -r '.last_processed')
  check_nonempty "orc form: a MEMBER marker counts as processed" "$last6"
  STATE6="$TMP/state6"
  mkdir -p "$STATE6"
  run_snippet "- **foo**: pinned \`v1\`, latest \`v2\`\n" "$STATE6" >/dev/null
  for assoc in OWNER COLLABORATOR; do
    post_marker_comment "$STATE6" 1 "$assoc" >/dev/null
  done
  last7=$(gate_view "$STATE6" 1 | jq -r '.last_processed')
  check_nonempty "orc form: OWNER and COLLABORATOR markers count as processed" "$last7"
fi

echo ""
if [[ "$fail" -eq 0 ]]; then printf 'pin_refresh_gate.test.sh: PASS (%d checks)\n' "$ran"; exit 0
else printf 'pin_refresh_gate.test.sh: FAIL (%d/%d failed)\n' "$fail" "$ran"; exit 1; fi
