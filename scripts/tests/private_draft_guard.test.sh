#!/usr/bin/env bash
# Hermetic tests for the private-security-draft guard.
#
# A body that carries `<!-- private-security-draft -->` must never become a
# public issue or public text by mistake, and `file-private-fix` files such a
# body as a private project draft. This suite checks:
#
#   A. project-queue.sh materialize (the one place every draft-to-issue
#      conversion goes through) reads the draft body first and refuses a marked
#      body, a body that cannot be read, and an item that is not a draft. It
#      converts a clean body as before.
#   B. every pipeline-helper.sh verb that makes a public issue or public text
#      refuses a marked body before it creates or writes anything; --defer
#      still takes a marked body; a checker that is missing fails closed.
#   C. file-private-fix: the accept path (a private draft at status Draft, no
#      issue, prints CREATED_DRAFT:<item id>) and each refusal.
#   D. a public comment on a keyed slice pull request (head branch
#      feature/slice-<T>-<n>, a slice of a private run) passes the public-text
#      guard of that run: a hit and a guard that cannot run both refuse, with a
#      reason code and never the text; any other target is posted as before.
#
# No network. A stand-in `gh` first on PATH logs every call and answers the
# GraphQL calls of the real project-queue.sh. The helper and project-queue.sh
# run from a copy at <tmp repo>/.claude/tooling/scripts/ in a fresh `git init`
# repository, so the repo root and scratch folder are the test's. Nothing is
# created on GitHub.
#
# PDG_SRC (test only): the scripts folder to test instead of this checkout's.
# The guard-removed proof runs this suite against a copy with a guard removed.
#
# Run: bash scripts/tests/private_draft_guard.test.sh
set -uo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
unset GIT_DIR GIT_WORK_TREE CFGMS_AUTONOMOUS

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC="${PDG_SRC:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
for f in pipeline-helper.sh project-queue.sh po-cycle-preflight.py lib/container-runtime.sh lib/strict-body-read.py \
         lib/strict-protected-paths.py lib/protected-approval.py lib/private-marker.py fsm/secrets_scan.py \
         fsm/runtime.py fsm/outputs.py fsm/protected_approval.py \
         lib/public-text-check.py private_review.py private_start.py fsm/publicguard.py fsm/workkey.py; do
  [[ -f "${SRC}/${f}" ]] || { printf 'FAIL: not found: %s\n' "${SRC}/${f}" >&2; exit 1; }
done

TMP="$(mktemp -d)"
trap 'chmod -R u+rwX "$TMP" 2>/dev/null; rm -rf "$TMP"' EXIT
TMP="$(cd "$TMP" && pwd -P)"

ran=0; fail=0
ok()  { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad() { ran=$((ran + 1)); fail=$((fail + 1)); printf '  FAIL  %s\n' "$1"; [[ -n "${2:-}" ]] && printf '        %s\n' "$2"; return 0; }
check() { # check <desc> <condition-rc> [detail]
  if [[ "$2" -eq 0 ]]; then ok "$1"; else bad "$1" "${3:-}"; fi
}

# ── Fixtures ──────────────────────────────────────────────────────────────
# make_repo <dir>: a git work tree with the real helper, the real
# project-queue.sh, the parser, the lib files and the FSM credential-name list
# at .claude/tooling/scripts/, a pipeline.yaml, and an empty .pipeline-scratch/.
make_repo() {
  local r="$1" s="$1/.claude/tooling/scripts"
  mkdir -p "$s/lib" "$s/fsm" "$r/.pipeline-scratch"
  git init -q "$r"
  cp "$SRC/pipeline-helper.sh" "$SRC/project-queue.sh" "$SRC/po-cycle-preflight.py" "$s/"
  local extra
  for extra in no_story_class.py review_record.py dependabot_gate.py; do
    [[ -f "$SRC/$extra" ]] && cp "$SRC/$extra" "$s/"
  done
  cp "$SRC/lib/"*.sh "$SRC/lib/strict-body-read.py" "$SRC/lib/strict-protected-paths.py" \
     "$SRC/lib/protected-approval.py" "$SRC/lib/private-marker.py" "$SRC/lib/public-text-check.py" "$s/lib/"
  cp "$SRC/private_review.py" "$SRC/private_start.py" "$SRC/keyed_branch.py" "$s/"
  cp "$SRC/fsm/secrets_scan.py" "$SRC/fsm/runtime.py" "$SRC/fsm/outputs.py" "$SRC/fsm/protected_approval.py" \
     "$SRC/fsm/publicguard.py" "$SRC/fsm/workkey.py" "$s/fsm/"
  cat > "$r/.claude/pipeline.yaml" <<'YAML'
project_id: PVT_test_project
status_field_id: PVTSSF_test_status
status_option_Draft: OPT_draft
status_option_Ready: OPT_ready
YAML
}

export CFGMS_TEST_SEAMS=1 CFGMS_TEST_PROTECTED_APPROVAL_DIR="$TMP/approvals/protected-approvals"
export CFGMS_GH_USAGE_DIR="$TMP/gh-usage"
LOG="$TMP/calls.log"
STATE="$TMP/state"; mkdir -p "$STATE"
export FAKE_LOG="$LOG" FAKE_STATE="$STATE"

BIN="$TMP/bin"; mkdir -p "$BIN"
cat > "$BIN/gh" <<'EOF'
#!/usr/bin/env python3
"""Fake gh: logs one short line per call and answers what project-queue.sh and
pipeline-helper.sh ask. Never reaches GitHub. Never logs a title or a body."""
import json, os, sys
from pathlib import Path
argv = sys.argv[1:]
state = Path(os.environ["FAKE_STATE"])
log = open(os.environ["FAKE_LOG"], "a")
def L(s):
    log.write(s + "\n"); log.flush()
with open(state / "argv.log", "a") as af:
    af.write(" ".join(argv) + "\n")
def data(d):
    print(json.dumps({"data": d})); sys.exit(0)
stdin = sys.stdin.read() if "--input" in argv else ""
if argv[:2] == ["api", "graphql"] and stdin:
    q = json.loads(stdin)
    query, v = q["query"], q.get("variables", {})
    if "addProjectV2DraftIssue" in query:
        L("GQL add-draft")
        if os.environ.get("FAKE_GQL_FAIL") == "add-draft":
            print("graphql failed for the private title and body", file=sys.stderr); sys.exit(1)
        (state / "draft_title").write_text(v["t"]); (state / "draft_body").write_text(v["b"])
        data({"addProjectV2DraftIssue": {"projectItem": {"id": "PVTI_realdraft0001"}}})
    if "updateProjectV2ItemFieldValue" in query:
        L("GQL set-status option=" + v["o"])
        if os.environ.get("FAKE_GQL_FAIL") == "set-status":
            print("status write failed for the private title and body", file=sys.stderr); sys.exit(1)
        data({"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": v["i"]}}})
    if "convertProjectV2DraftIssueItemToIssue" in query:
        L("GQL convert")
        data({"convertProjectV2DraftIssueItemToIssue": {"item": {"content": {"id": "I_node901", "number": 901}}}})
    if "lockLockable" in query:
        L("GQL lock"); data({"lockLockable": {"clientMutationId": None}})
    if "...on DraftIssue{body}" in query:
        L("GQL read-body")
        mode = os.environ.get("FAKE_BODY_MODE", "ok")
        if mode == "error":
            print("graphql read failed", file=sys.stderr); sys.exit(1)
        if mode == "nondraft":
            data({"node": {"content": {}}})
        if mode == "nocontent":
            data({"node": None})
        if mode == "nullbody":
            data({"node": {"content": {"body": None}}})
        data({"node": {"content": {"body": os.environ.get("FAKE_BODY", "clean body")}}})
    L("GQL other"); print("fake gh: unexpected graphql", file=sys.stderr); sys.exit(1)
# keyed_comment_guard (pipeline-helper.sh): is the target a pull request, and its
# head branch. FAKE_PR_NUM names the one pull request; FAKE_PR_BRANCH its branch;
# FAKE_READ_FAIL=issue|pull makes that read fail.
if argv[:1] == ["api"] and argv[1:2] and argv[1].startswith("repos/cfg-is/cfgms/") and os.environ.get("FAKE_STDIN_CHECK") \
        and "--input" not in argv:
    # a read that must get no standard input (a real gh api would eat a pipe)
    if sys.stdin.read(1):
        L("gh api STDIN_LEAK"); sys.exit(1)
if argv[:1] == ["api"] and argv[1:2] and argv[1].startswith("repos/cfg-is/cfgms/issues/"):
    L("gh api issue-read")
    if os.environ.get("FAKE_READ_FAIL") == "issue":
        sys.exit(1)
    print("true" if argv[1].rsplit("/", 1)[1] == os.environ.get("FAKE_PR_NUM") else "false"); sys.exit(0)
if argv[:1] == ["api"] and argv[1:2] and argv[1].startswith("repos/cfg-is/cfgms/pulls/"):
    L("gh api pull-read")
    if os.environ.get("FAKE_READ_FAIL") == "pull":
        sys.exit(1)
    print(os.environ.get("FAKE_PR_BRANCH", "")); sys.exit(0)
if argv[:1] == ["api"] and "repos/cfg-is/cfgms" in argv[1:2]:
    L("gh api repo"); print("R_node"); sys.exit(0)
if argv[:2] == ["issue", "create"]:
    L("gh " + " ".join(argv[:2])); print("https://github.com/cfg-is/cfgms/issues/77"); sys.exit(0)
if argv[:2] == ["issue", "view"]:
    L("gh issue view")
    if "id" in (argv[argv.index("--json") + 1].split(",") if "--json" in argv else []):
        print("I_node" + argv[2]); sys.exit(0)
    print(""); sys.exit(0)
L("gh " + " ".join(a for a in argv[:2]))
sys.exit(0)
EOF
chmod +x "$BIN/gh"
export PATH="$BIN:$PATH"

R="$TMP/repo"
make_repo "$R"
HELPER="$R/.claude/tooling/scripts/pipeline-helper.sh"
PQ="$R/.claude/tooling/scripts/project-queue.sh"
SCR="$R/.pipeline-scratch"

reset() { : > "$LOG"; rm -f "$STATE"/*; unset FAKE_STDIN_CHECK FAKE_GQL_FAIL FAKE_BODY FAKE_BODY_MODE FAKE_PR_NUM FAKE_PR_BRANCH FAKE_READ_FAIL; }
calls() { cat "$LOG"; }
no_calls() { [[ ! -s "$LOG" ]]; }
run() { bash "$HELPER" "$@" 2>&1; }

MARK='<!-- private-security-draft -->'
write_body() { # write_body <path> — a body that passes validation
  cat > "$1" <<'EOF'
## Goal
A fix. SECRETBODYTEXT

## Dependencies
None

## Files In Scope
- `scripts/pipeline-helper.sh`
EOF
}
marked_body() { # marked_body <path> [marker text] — a valid body that holds the marker, first line
  { printf '%s\n' "${2:-$MARK}"; cat <<'EOF'
## Goal
A fix. SECRETBODYTEXT

## Dependencies
None

## Files In Scope
- `scripts/pipeline-helper.sh`
EOF
  } > "$1"
}
CLEAN="$SCR/clean.md"; write_body "$CLEAN"
MARKED="$SCR/marked.md"; marked_body "$MARKED"

echo ""
echo "private_draft_guard.test.sh"
echo "---------------------------"

# ── A. project-queue.sh materialize ────────────────────────────────────────
echo "== A. materialize: reads the draft body first and refuses a marked one =="
mat() { reset; export FAKE_BODY="$1"; shift; [[ $# -gt 0 ]] && export FAKE_BODY_MODE="$1"; MAT_RC=0; MAT_OUT=$(bash "$PQ" materialize PVTI_x 2>&1) || MAT_RC=$?; }
# A clean body is converted and locked, after the body was read.
mat "A clean body. SECRETBODYTEXT"
[[ $MAT_RC -eq 0 && "$MAT_OUT" == *'"issue_num": 901'* ]] && [[ "$(calls | grep -c 'GQL convert')" == 1 ]]
check "a clean body is converted and locked as before" $? "rc=$MAT_RC out=$MAT_OUT calls=$(calls | tr '\n' ' ')"
[[ "$(calls | sed -n '2p')" == "GQL read-body" ]] && [[ "$(calls | sed -n '3p')" == "GQL convert" ]]
check "the body is read before the conversion" $? "$(calls | tr '\n' ' ')"
mat ""
[[ $MAT_RC -eq 0 ]] && grep -q 'GQL convert' "$LOG"
check "an empty body is converted (empty is readable, not unreadable)" $? "rc=$MAT_RC calls=$(calls | tr '\n' ' ')"
mat "" nullbody
[[ $MAT_RC -eq 0 ]] && grep -q 'GQL convert' "$LOG"
check "a null body is an empty body: converted" $? "rc=$MAT_RC calls=$(calls | tr '\n' ' ')"

refuse_mat() { # <desc> <body text> [mode]
  local desc="$1"; shift
  mat "$@"
  if [[ $MAT_RC -ne 0 ]] && ! grep -q 'GQL convert\|GQL lock' "$LOG" \
     && [[ "$MAT_OUT" == *"refused"* && "$MAT_OUT" == *"Nothing was converted"* && "$MAT_OUT" != *SECRETBODYTEXT* ]]; then
    ok "$desc"
  else bad "$desc" "rc=$MAT_RC out=$MAT_OUT calls=$(calls | tr '\n' ' ')"; fi
}
mat $'<!-- private-security-draft -->\nSECRETBODYTEXT'
[[ "$MAT_OUT" == *"write private-security-draft without the comment signs"* ]]
check "materialize refusal says how to name the marker" $? "$MAT_OUT"
refuse_mat "marker as the first line: refused, nothing converted, body not printed" $'<!-- private-security-draft -->\nSECRETBODYTEXT'
refuse_mat "marker in the middle of the body" $'text\nSECRETBODYTEXT\n<!-- private-security-draft -->\nmore'
refuse_mat "marker in upper case, no spaces" '<!--PRIVATE-SECURITY-DRAFT--> SECRETBODYTEXT'
refuse_mat "marker with a tab and a mixed case" $'<!--\tPrivate-Security-Draft  --> SECRETBODYTEXT'
refuse_mat "marker split over lines" $'<!--\n  private-security-draft\n--> SECRETBODYTEXT'
refuse_mat "marker together with owner-flow" $'<!-- owner-flow -->\n<!-- private-security-draft -->\nSECRETBODYTEXT'
refuse_mat "the body cannot be read (graphql error): fail closed" "SECRETBODYTEXT" error
[[ "$MAT_OUT" == *"could not be read"* || "$MAT_OUT" == *"could not be checked"* ]]
check "unreadable: the message says the body could not be read" $? "$MAT_OUT"
refuse_mat "the item is not a draft (no body in the answer): fail closed" "SECRETBODYTEXT" nondraft
refuse_mat "the item has no content: fail closed" "SECRETBODYTEXT" nocontent
# The checker file is missing: fail closed.
R_NOCHK="$TMP/repo-nochk"; make_repo "$R_NOCHK"; rm -f "$R_NOCHK/.claude/tooling/scripts/lib/private-marker.py"
reset; export FAKE_BODY="clean"; rc=0; out=$(bash "$R_NOCHK/.claude/tooling/scripts/project-queue.sh" materialize PVTI_x 2>&1) || rc=$?
[[ $rc -ne 0 ]] && ! grep -q 'GQL convert' "$LOG" && [[ "$out" == *"could not be checked"* ]]
check "the checker file is missing: refused, nothing converted" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
# The helper verb that calls it, and the story flow (create-story without --defer).
reset; export FAKE_BODY=$'<!-- private-security-draft -->\nSECRETBODYTEXT'; rc=0; out=$(run materialize-issue PVTI_x) || rc=$?
[[ $rc -ne 0 ]] && ! grep -q 'GQL convert\|gh issue' "$LOG" && [[ "$out" != *SECRETBODYTEXT* ]]
check "materialize-issue on a marked draft: refused, no conversion, no label call" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; export FAKE_BODY="clean"; rc=0; out=$(run materialize-issue PVTI_x) || rc=$?
[[ $rc -eq 0 && "$out" == "MATERIALIZED:PVTI_x:#901" ]]
check "materialize-issue on a clean draft still works" $? "rc=$rc out=$out"

# ── B. pipeline-helper.sh: every public verb refuses a marked body ─────────
echo "== B. public verbs refuse a marked body before anything is created or written =="
pm_refuse() { # <desc> verb args...
  local desc="$1"; shift
  reset; local rc=0 out
  out=$(run "$@") || rc=$?
  if [[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"private-security-draft marker"* ]] \
     && [[ "$out" != *SECRETBODYTEXT* && "$out" != *"scripts/pipeline-helper.sh"* ]]; then
    ok "$desc"
  else bad "$desc" "rc=$rc calls=$(calls | tr '\n' ' ') out=$out"; fi
}
reset; out=$(run create-story 0 "title" "$MARKED") || true
[[ "$out" == *"write private-security-draft without the comment signs"* ]]
check "helper refusal says how to name the marker" $? "$out"
pm_refuse "create-story (no --defer)" create-story 0 "title" "$MARKED"
pm_refuse "create-story with an epic and --cap (no --defer)" create-story 7 "title" "$MARKED" --cap cms
pm_refuse "create-story --skip-validation (no --defer)" create-story 0 "title" "$MARKED" --skip-validation
pm_refuse "create-fix-issue (no --defer)" create-fix-issue "title" "$MARKED"
pm_refuse "create-fix-issue --cap (no --defer)" create-fix-issue "title" "$MARKED" --cap cms
pm_refuse "create-fix-issue --skip-validation (no --defer)" create-fix-issue "title" "$MARKED" --skip-validation
pm_refuse "file-fix" file-fix "title" "$MARKED"
pm_refuse "file-fix --cap" file-fix "title" "$MARKED" --cap cms
pm_refuse "file-fix --pin" file-fix "deps: bump x" "$MARKED" --pin
pm_refuse "file-fix-protected" file-fix-protected "title" "$MARKED"
pm_refuse "create-epic" create-epic "title" "$MARKED"
pm_refuse "create-epic --cap" create-epic "title" "$MARKED" --cap cms
pm_refuse "create-community-issue" create-community-issue "title" "$MARKED"
pm_refuse "create-tooling-issue" create-tooling-issue "title" "$MARKED"
pm_refuse "file-adr" file-adr "title" "$MARKED"
pm_refuse "edit-body" edit-body 5 "$MARKED" 2026-12-23T00:00:00Z
pm_refuse "append-section" append-section 5 "Goal" "$MARKED"
pm_refuse "comment" comment 5 "$MARKED"
pm_refuse "comment-inline (the text itself)" comment-inline 5 "note $MARK SECRETBODYTEXT"
pm_refuse "comment-inline, text in several arguments" comment-inline 5 "note" "<!--" "private-security-draft" "-->"

echo "== B. every spelling of the marker, on one scratch verb and one non-scratch verb =="
spell() { # <desc> <marker text>
  marked_body "$SCR/spell.md" "$2"
  pm_refuse "file-fix: $1" file-fix "title" "$SCR/spell.md"
  pm_refuse "create-story: $1" create-story 0 "title" "$SCR/spell.md"
  pm_refuse "comment: $1" comment 5 "$SCR/spell.md"
}
spell "upper case, no spaces" '<!--PRIVATE-SECURITY-DRAFT-->'
spell "mixed case, many spaces" '<!--    Private-Security-Draft     -->'
spell "tab inside" $'<!--\tprivate-security-draft\t-->'
spell "split over three lines" $'<!--\nprivate-security-draft\n-->'
{ printf '## Goal\nSECRETBODYTEXT\n\n## Dependencies\nNone\n\n## Files In Scope\n- `scripts/pipeline-helper.sh`\n\nlast line %s\n' "$MARK"; } > "$SCR/last.md"
pm_refuse "file-fix: marker on the last line" file-fix "title" "$SCR/last.md"
pm_refuse "create-story: marker on the last line" create-story 0 "title" "$SCR/last.md"

echo "== B. a clean body is not blocked (the guard does not refuse everything) =="
reset; rc=0; out=$(run create-story 0 "title" "$CLEAN") || rc=$?
[[ $rc -eq 0 && "$out" == *"CREATED_ISSUE:PVTI_realdraft0001:#901"* ]] && grep -q 'GQL add-draft' "$LOG"
check "create-story, clean body: creates the issue" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; rc=0; out=$(run file-fix "title" "$CLEAN") || rc=$?
[[ $rc -eq 0 && "$out" == *"CREATED_ISSUE:PVTI_realdraft0001:#901"* ]]
check "file-fix, clean body: creates the issue" $? "rc=$rc out=$out"
reset; rc=0; out=$(run create-community-issue "title" "$CLEAN") || rc=$?
[[ $rc -eq 0 && "$out" == "CREATED_COMMUNITY:77:"* ]]
check "create-community-issue, clean body: creates the issue" $? "rc=$rc out=$out"
reset; rc=0; out=$(run comment-inline 5 "a clean note") || rc=$?
check "comment-inline, clean text: runs" "$rc" "rc=$rc out=$out"
grep -q '^gh issue comment' "$LOG"
check "comment-inline, clean text: reaches gh" $? "$(calls)"

echo "== B. --defer keeps working for a marked body =="
reset; rc=0; out=$(run create-story 0 "title" "$MARKED" --defer) || rc=$?
[[ $rc -eq 0 && "$out" == *"CREATED_DRAFT:PVTI_realdraft0001"* ]] \
  && [[ "$(calls | tr '\n' '|')" == "GQL add-draft|GQL set-status option=OPT_draft|" ]] \
  && [[ "$(head -1 "$STATE/draft_body")" == "$MARK" ]]
check "create-story --defer: private draft, no issue, no conversion" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; rc=0; out=$(run create-fix-issue "title" "$MARKED" --defer) || rc=$?
[[ $rc -eq 0 && "$out" == *"CREATED_DRAFT:PVTI_realdraft0001"* ]] \
  && [[ "$(calls | tr '\n' '|')" == "GQL add-draft|GQL set-status option=OPT_draft|" ]]
check "create-fix-issue --defer: private draft, no issue, no conversion" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; rc=0; out=$(run create-fix-issue "title" "$MARKED" --defer --cap cms) || rc=$?
[[ $rc -eq 0 ]] && [[ "$(tail -1 "$STATE/draft_body")" == "<!-- cap: cms -->" ]]
check "create-fix-issue --defer --cap: the cap marker is added to the draft" $? "rc=$rc out=$out"

echo "== B. the checker file is missing: every checked verb fails closed =="
R_NOCHK2="$TMP/repo-nochk2"; make_repo "$R_NOCHK2"; rm -f "$R_NOCHK2/.claude/tooling/scripts/lib/private-marker.py"
write_body "$R_NOCHK2/.pipeline-scratch/c.md"
nochk() { # <desc> verb args...
  local desc="$1"; shift
  reset; local rc=0 out
  out=$(bash "$R_NOCHK2/.claude/tooling/scripts/pipeline-helper.sh" "$@" 2>&1) || rc=$?
  if [[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"could not be checked"* ]]; then ok "$desc"
  else bad "$desc" "rc=$rc calls=$(calls | tr '\n' ' ') out=$out"; fi
}
NC="$R_NOCHK2/.pipeline-scratch/c.md"
nochk "create-story, clean body" create-story 0 "title" "$NC"
nochk "file-fix, clean body" file-fix "title" "$NC"
nochk "comment, clean body" comment 5 "$NC"
nochk "comment-inline" comment-inline 5 "text"
nochk "file-private-fix" file-private-fix "title" "$NC"
reset; rc=0; out=$(bash "$R_NOCHK2/.claude/tooling/scripts/pipeline-helper.sh" create-story 0 "title" "$NC" --defer 2>&1) || rc=$?
[[ $rc -eq 0 ]]
check "create-story --defer needs no checker (a deferred draft stays private)" $? "rc=$rc out=$out"

echo "== B. no bypass flag and no variable =="
reset; rc=0; out=$(run create-story 0 "title" "$MARKED" --allow-private) || rc=$?
[[ $rc -ne 0 ]] && no_calls
check "a made-up bypass flag does nothing" $? "rc=$rc out=$out"
reset; rc=0; out=$(CFGMS_ALLOW_PRIVATE=1 PRIVATE_SECURITY_OK=1 CFGMS_TEST_SEAMS=1 run file-fix "title" "$MARKED") || rc=$?
[[ $rc -ne 0 ]] && no_calls
check "no environment variable lifts the refusal" $? "rc=$rc out=$out"
! grep -rqiE 'allow[-_]private|private[-_]ok|ALLOW_MARKED' "$SRC/pipeline-helper.sh" "$SRC/project-queue.sh" "$SRC/lib/private-marker.py"
check "the code holds no bypass name" $? ""

# ── C. file-private-fix ────────────────────────────────────────────────────
echo "== C. file-private-fix: the accept path =="
PTITLE="PRIVATETITLE rotate the thing"
reset; rc=0; out=$(run file-private-fix "$PTITLE" "$MARKED") || rc=$?
[[ $rc -eq 0 && "$(printf "%s\n" "$out" | tail -1)" == "CREATED_DRAFT:PVTI_realdraft0001" && "$(printf "%s\n" "$out" | grep -c "^CREATED_DRAFT:")" == 1 ]]
check "prints exactly CREATED_DRAFT:<item id>" $? "rc=$rc out=$out"
[[ "$(calls | tr '\n' '|')" == "GQL add-draft|GQL set-status option=OPT_draft|" ]]
check "makes a project draft and sets its status; nothing else (no issue, no conversion, no lock, no label)" $? "$(calls | tr '\n' ' ')"
grep -q 'option=OPT_draft' "$LOG" && ! grep -q 'OPT_ready' "$LOG"
check "the status is Draft (the create-draft option), never Ready" $? "$(calls | tr '\n' ' ')"
[[ "$(head -1 "$STATE/draft_body")" == "$MARK" && "$(cat "$STATE/draft_title")" == "$PTITLE" ]]
check "the draft keeps the marker first line and the title" $? "$(head -3 "$STATE/draft_body")"
[[ "$out" != *PRIVATETITLE* && "$out" != *SECRETBODYTEXT* ]]
check "the output holds neither the title nor the body" $? "$out"
[[ -s "$STATE/argv.log" ]] && ! grep -q 'PRIVATETITLE\|SECRETBODYTEXT' "$STATE/argv.log"
check "no gh argument holds the title or the body (the argv of every gh call is recorded)" $? "$(cat "$STATE/argv.log" 2>/dev/null)"
reset; rc=0; out=$(run file-private-fix "$PTITLE" "$MARKED" --cap cms --cap twin) || rc=$?
[[ $rc -eq 0 && "$(printf "%s\n" "$out" | tail -1)" == "CREATED_DRAFT:PVTI_realdraft0001" && "$(tail -1 "$STATE/draft_body")" == "<!-- cap: cms,twin -->" ]]
check "--cap tags ride in the draft body as the cap marker" $? "rc=$rc out=$out"
# The same body is refused by every public verb (the private draft cannot leak through them).
pm_refuse "the filed body is refused by file-fix" file-fix "title" "$MARKED"

echo "== C. file-private-fix: refusals (nothing is created, nothing private is printed) =="
pf_refuse() { # <desc> <expected text> args...
  local desc="$1" want="$2"; shift 2
  reset; local rc=0 out
  out=$(run file-private-fix "$@") || rc=$?
  if [[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"$want"* ]] \
     && [[ "$out" != *SECRETBODYTEXT* && "$out" != *PRIVATETITLE* ]]; then ok "$desc"
  else bad "$desc" "rc=$rc calls=$(calls | tr '\n' ' ') out=$out"; fi
}
body_with() { # body_with <path> <first line> [extra block]
  { printf '%s\n' "$2"; cat <<'EOF'
## Goal
A fix. SECRETBODYTEXT

## Dependencies
None

## Files In Scope
- `scripts/pipeline-helper.sh`
EOF
    [[ -n "${3:-}" ]] && printf '\n%s\n' "$3"
    true
  } > "$1"
}
pf_refuse "no arguments" "needs <title> <body_file>"
pf_refuse "one argument" "needs <title> <body_file>" "$PTITLE"
CLEAN2="$SCR/noMarker.md"; write_body "$CLEAN2"
pf_refuse "a body without the marker" "first line of the body must be exactly" "$PTITLE" "$CLEAN2"
body_with "$SCR/second.md" ""
pf_refuse "a blank first line, marker later" "first line of the body must be exactly" "$PTITLE" "$SCR/second.md"
{ printf 'intro\n%s\n' "$MARK"; tail -n +1 "$CLEAN"; } > "$SCR/later.md"
pf_refuse "the marker is not on the first line" "first line of the body must be exactly" "$PTITLE" "$SCR/later.md"
body_with "$SCR/upper.md" '<!--PRIVATE-SECURITY-DRAFT-->'
pf_refuse "the first line is the marker in another spelling (must be exact)" "first line of the body must be exactly" "$PTITLE" "$SCR/upper.md"
body_with "$SCR/trail.md" "$MARK "
pf_refuse "the first line has a trailing space" "first line of the body must be exactly" "$PTITLE" "$SCR/trail.md"
body_with "$SCR/crlf.md" "$MARK"$'\r'
pf_refuse "the first line ends in a carriage return" "first line of the body must be exactly" "$PTITLE" "$SCR/crlf.md"
body_with "$SCR/flow.md" "$MARK" '<!-- owner-flow -->'
pf_refuse "an owner-flow marker" "owner-flow or owner-followup marker" "$PTITLE" "$SCR/flow.md"
body_with "$SCR/flow2.md" "$MARK" '<!--   OWNER-FLOW   -->'
pf_refuse "an owner-flow marker, other case and spacing" "owner-flow or owner-followup marker" "$PTITLE" "$SCR/flow2.md"
body_with "$SCR/follow.md" "$MARK" '<!-- owner-followup -->'
pf_refuse "an owner-followup marker" "owner-flow or owner-followup marker" "$PTITLE" "$SCR/follow.md"
body_with "$SCR/follow2.md" "$MARK" $'<!--\nOwner-Followup\n-->'
pf_refuse "an owner-followup marker split over lines" "owner-flow or owner-followup marker" "$PTITLE" "$SCR/follow2.md"
body_with "$SCR/pp.md" "$MARK" $'## Protected Paths\n- `.claude/settings.json`'
pf_refuse "a '## Protected Paths' section" "Protected Paths" "$PTITLE" "$SCR/pp.md"
body_with "$SCR/capm.md" "$MARK" '<!-- cap: cms -->'
pf_refuse "a '<!-- cap: -->' marker in the body" "cap: -->' marker" "$PTITLE" "$SCR/capm.md"
{ printf '%s\n## Goal\nSECRETBODYTEXT\n\n## Dependencies\n- see the ticket\n\n## Files In Scope\n- the module\n' "$MARK"; } > "$SCR/invalid.md"
pf_refuse "a body that fails validation (no override)" "failed validation" "$PTITLE" "$SCR/invalid.md"
pf_refuse "an unknown cap tag" "unknown cap tag" "$PTITLE" "$MARKED" --cap nonsense
pf_refuse "--cap without a value" "--cap needs one tag" "$PTITLE" "$MARKED" --cap
pf_refuse "--defer is not an argument" "argument not allowed: --defer" "$PTITLE" "$MARKED" --defer
pf_refuse "--skip-validation is not an argument" "argument not allowed: --skip-validation" "$PTITLE" "$MARKED" --skip-validation
pf_refuse "--pin is not an argument" "argument not allowed: --pin" "$PTITLE" "$MARKED" --pin
pf_refuse "--dep-draft is not an argument" "argument not allowed: --dep-draft" "$PTITLE" "$MARKED" --dep-draft PVTI_abcdefgh12
pf_refuse "a title that starts with '-'" "title starts with '-'" "-PRIVATETITLE" "$MARKED"
pf_refuse "a title with a newline" "control character" $'PRIVATETITLE\nline two' "$MARKED"
pf_refuse "an empty title" "title is empty" "" "$MARKED"
mkdir -p "$TMP/outside"; marked_body "$TMP/outside/m.md"
pf_refuse "a body outside .pipeline-scratch" "must be under" "$PTITLE" "$TMP/outside/m.md"
pf_refuse "a missing body file" "refused" "$PTITLE" "$SCR/nope.md"
{ cat "$MARKED"; printf 'note: gh%s\n' "p_$(printf 'A%.0s' {1..36})"; } > "$SCR/secret.md"
pf_refuse "a body with a token shape" "secret rule" "$PTITLE" "$SCR/secret.md"
reset; rc=0; out=$(CFGMS_AUTONOMOUS=true run file-private-fix "$PTITLE" "$MARKED") || rc=$?
[[ $rc -ne 0 && "$out" == *"CFGMS_AUTONOMOUS is set"* ]] && no_calls && [[ "$out" != *PRIVATETITLE* ]]
check "CFGMS_AUTONOMOUS=true is refused" $? "rc=$rc out=$out"
reset; export FAKE_GQL_FAIL=add-draft; rc=0; out=$(run file-private-fix "$PTITLE" "$MARKED") || rc=$?
[[ $rc -ne 0 && "$out" == *"could not be created"* && "$out" != *PRIVATETITLE* && "$out" != *SECRETBODYTEXT* && "$out" != *"graphql failed"* ]]
check "the create call fails: refused, and the failure text (it can hold private text) is not shown" $? "rc=$rc out=$out"
! grep -q 'GQL convert\|gh issue' "$LOG"
check "the create call fails: no issue either" $? "$(calls | tr '\n' ' ')"


echo "== B. one private copy is checked and sent; temp files are removed =="
sent_path() { # the path after --body-file in the argv log
  grep -oE -- '--body-file [^ ]+' "$STATE/argv.log" | head -1 | cut -d' ' -f2
}
reset; rc=0; out=$(run comment 5 "$CLEAN") || rc=$?
sp=$(sent_path)
[[ $rc -eq 0 && -n "$sp" && "$sp" != "$CLEAN" && "$sp" != "$SCR"/* ]]
check "comment: gh gets the private copy, not the file that was checked" $? "rc=$rc sent=$sp"
reset; rc=0; out=$(run create-community-issue "title" "$CLEAN") || rc=$?
sp=$(sent_path)
[[ $rc -eq 0 && -n "$sp" && "$sp" != "$CLEAN" ]]
check "create-community-issue: gh gets the private copy" $? "rc=$rc sent=$sp"
reset; rc=0; out=$(run create-epic "title" "$CLEAN") || rc=$?
sp=$(sent_path)
[[ $rc -eq 0 && -n "$sp" && "$sp" != "$CLEAN" ]]
check "create-epic: gh gets the private copy" $? "rc=$rc sent=$sp"
[[ ! -e "$sp" ]]
check "create-epic: the private copy is gone after the run" $? "$sp"

TD="$TMP/tmpdir"; mkdir -p "$TD"
tmp_left() { ls -A "$TD" | wc -l; }
reset; rm -rf "$TD"/*; rc=0; out=$(TMPDIR="$TD" run file-private-fix "$PTITLE" "$MARKED" --cap cms) || rc=$?
[[ $rc -eq 0 && "$(tmp_left)" == 0 ]]
check "file-private-fix --cap: no temp file is left" $? "rc=$rc left=$(ls -A "$TD")"
reset; rm -rf "$TD"/*; rc=0; out=$(TMPDIR="$TD" run create-story 0 "title" "$MARKED" --defer --cap cms) || rc=$?
[[ $rc -eq 0 && "$(tmp_left)" == 0 ]]
check "create-story --defer --cap: the cap copy and the body copy are removed" $? "rc=$rc left=$(ls -A "$TD")"
reset; rm -rf "$TD"/*; rc=0; out=$(TMPDIR="$TD" run create-story 0 "title" "$MARKED" --defer --cap cms --dep-draft PVTI_abcdefgh12) || rc=$?
[[ "$(tmp_left)" == 0 ]]
check "create-story --defer --cap --dep-draft: no temp file is left" $? "rc=$rc left=$(ls -A "$TD")"
reset; rm -rf "$TD"/*; rc=0; out=$(TMPDIR="$TD" run create-story 0 "title" "$MARKED") || rc=$?
[[ $rc -ne 0 && "$(tmp_left)" == 0 ]]
check "a refused marked body leaves no temp file" $? "rc=$rc left=$(ls -A "$TD")"
reset; rm -rf "$TD"/*; rc=0; out=$(TMPDIR="$TD" run create-story 0 "title" "$CLEAN" --cap cms) || rc=$?
[[ "$(tmp_left)" == 0 ]]
check "create-story --cap (public path): no temp file is left" $? "rc=$rc left=$(ls -A "$TD")"

echo "== C. a draft that exists without a status is named (id only) =="
reset; export FAKE_GQL_FAIL=set-status; rc=0; out=$(run file-private-fix "$PTITLE" "$MARKED") || rc=$?
[[ $rc -ne 0 && "$out" == *"draft PVTI_realdraft0001 exists without a status"* \
   && "$out" != *PRIVATETITLE* && "$out" != *SECRETBODYTEXT* && "$out" != *"status write failed"* ]]
check "file-private-fix passes the line on: id only, no title, no body, no gh text" $? "rc=$rc out=$out"
! grep -q 'GQL convert\|gh issue' "$LOG"
check "the half-made draft is not converted" $? "$(calls | tr '\n' ' ')"
reset; export FAKE_GQL_FAIL=set-status; rc=0; out=$(bash "$PQ" create-draft 0 "$PTITLE" "$MARKED" 2>&1) || rc=$?
[[ $rc -ne 0 && "$out" == "draft PVTI_realdraft0001 exists without a status" ]]
check "project-queue create-draft says only that line" $? "rc=$rc out=$out"


echo "== D. a public comment on a keyed slice passes the public-text guard of its run =="
KT=k7m2q5xa
KBRANCH="feature/slice-${KT}-2"
KRUNS="$TMP/fsm-runs"
mkdir -p "$KRUNS/run-a"
cat > "$KRUNS/run-a/run.json" <<EOF
{"public_token": "$KT", "item_id": "PVTI_invented0001", "private": true}
EOF
(cd "$SRC/fsm" && python3 -c '
import sys, workkey, publicguard
t = "k7m2q5xa"
d = publicguard.Guard.build("PVTI_invented0001", workkey.number_of(t),
    "Rotate the widget signing keys every night",
    "Goal: the widget service rotates its signing keys on a schedule and never reuses an old key.\n## Do not publish\n- gadget handshake\n")
publicguard.Guard.write(sys.argv[1], d)' "$KRUNS/run-a") || { printf 'FAIL: cannot build the guard data\n' >&2; exit 1; }
export CFGMS_FSM_RUNS_DIR="$KRUNS"
HIT_TEXT="This closes an exploit path in the new loop."
CLEAN_TEXT="The new test covers the schedule loop and the error path."
posted() { grep -q '^gh issue comment' "$LOG"; }
KMSG="not on a pull request of a private run"

reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0; out=$(run comment-inline 5 "$CLEAN_TEXT") || rc=$?
[[ $rc -ne 0 && "$out" == *"$KMSG"* ]] && ! posted
check "keyed slice, comment-inline (free text, even clean): refused, nothing posted" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0; out=$(run comment-inline 5 "$HIT_TEXT") || rc=$?
[[ $rc -ne 0 && "$out" == *"$KMSG"* && "$out" != *exploit* && "$out" != *"closes an"* ]] && ! posted
check "keyed slice, comment-inline with a deny word: refused, never the word, nothing posted" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
# the comment of a review of a keyed slice has two fixed forms (--shape review)
printf '<!-- cfgms-acceptance-review -->\n## Acceptance Review \xe2\x80\x94 PASS\nReviewed head: %s\nNo findings.\n' \
  "$(printf '%040d' 5)" > "$SCR/kclean.md"
printf '%s\n' "$HIT_TEXT" > "$SCR/khit.md"
printf '%s\n' "$CLEAN_TEXT" > "$SCR/kplain.md"
printf 'The review waits for the checks to finish.\n' > "$SCR/kwait.md"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0; out=$(run comment 5 "$SCR/kclean.md") || rc=$?
[[ $rc -eq 0 ]] && posted
check "keyed slice, clean comment: posted" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0; out=$(run comment 5 "$SCR/kplain.md") || rc=$?
[[ $rc -ne 0 && "$out" == *"PUBLIC_TEXT_SHAPE_REFUSED"* ]] && ! posted
check "keyed slice, a plain clean comment is not one of the two forms: refused, nothing posted" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0; out=$(run comment 5 "$SCR/kwait.md") || rc=$?
[[ $rc -eq 0 ]] && posted
check "keyed slice, the WAIT line: posted" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0; out=$(run comment-inline 5 "$CLEAN_TEXT") || rc=$?
[[ $rc -ne 0 && "$out" == *"$KMSG"* ]] && ! posted
check "keyed slice, comment-inline is refused again (no shape form for it)" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0; out=$(run comment 5 "$SCR/khit.md") || rc=$?
[[ $rc -ne 0 && "$out" == *"PUBLIC_TEXT_REFUSED:deny_word"* && "$out" != *exploit* ]] && ! posted
check "keyed slice, comment with a deny word: refused with the code, nothing posted" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
printf 'Changed the gadget handshake test.\n' > "$SCR/kterm.md"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0; out=$(run comment 5 "$SCR/kterm.md") || rc=$?
[[ $rc -ne 0 && "$out" == *"PUBLIC_TEXT_REFUSED:item_term"* && "$out" != *gadget* ]] && ! posted
check "keyed slice, a term the item marks: refused, the term is not shown" $? "rc=$rc out=$out"

# the guard cannot run
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0
out=$(CFGMS_FSM_RUNS_DIR="$TMP/no-runs" run comment 5 "$SCR/kclean.md") || rc=$?
[[ $rc -ne 0 && "$out" == *"PUBLIC_TEXT_GUARD_UNAVAILABLE"* ]] && ! posted
check "keyed slice, no guard data of its run: refused (fail closed), nothing posted" $? "rc=$rc out=$out"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0
out=$(CFGMS_FSM_RUNS_DIR="$TMP/no-runs" run comment-inline 5 "$CLEAN_TEXT") || rc=$?
[[ $rc -ne 0 && "$out" == *"$KMSG"* ]] && ! posted
check "keyed slice, comment-inline, no guard data: refused" $? "rc=$rc out=$out"
R_NOCHK3="$TMP/repo-nochk3"; make_repo "$R_NOCHK3"; rm -f "$R_NOCHK3/.claude/tooling/scripts/lib/public-text-check.py"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0
out=$(bash "$R_NOCHK3/.claude/tooling/scripts/pipeline-helper.sh" comment-inline 5 "$CLEAN_TEXT" 2>&1) || rc=$?
[[ $rc -ne 0 && "$out" == *"PUBLIC_TEXT_GUARD_UNAVAILABLE"* ]] && ! posted
check "keyed slice, the checker file is missing: refused (fail closed)" $? "rc=$rc out=$out"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH" FAKE_READ_FAIL=issue; rc=0; out=$(run comment-inline 5 "$CLEAN_TEXT") || rc=$?
[[ $rc -ne 0 && "$out" == *"could not be read"* ]] && ! posted
check "the target cannot be read: refused (fail closed), nothing posted" $? "rc=$rc out=$out"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH" FAKE_READ_FAIL=pull; rc=0; out=$(run comment-inline 5 "$CLEAN_TEXT") || rc=$?
[[ $rc -ne 0 && "$out" == *"could not be read"* ]] && ! posted
check "the pull request branch cannot be read: refused (fail closed), nothing posted" $? "rc=$rc out=$out"
reset; rc=0; out=$(run comment-inline "abc" "$CLEAN_TEXT") || rc=$?
[[ $rc -ne 0 && "$out" == *"not a plain number"* ]] && ! posted
check "a target that is not a plain number: refused (the check cannot name the pull request)" $? "rc=$rc out=$out"

# every other target is posted as before, even with a deny word and no guard data
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="feature/epic-77-slice-2"; rc=0
out=$(CFGMS_FSM_RUNS_DIR="$TMP/no-runs" run comment-inline 5 "$HIT_TEXT") || rc=$?
[[ $rc -eq 0 ]] && posted
check "a public slice (feature/epic-N-slice-n): posted as before" $? "rc=$rc out=$out"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="feature/story-5-agent"; rc=0
out=$(CFGMS_FSM_RUNS_DIR="$TMP/no-runs" run comment 5 "$SCR/khit.md") || rc=$?
[[ $rc -eq 0 ]] && posted
check "a story pull request: posted as before" $? "rc=$rc out=$out"
reset; rc=0; out=$(CFGMS_FSM_RUNS_DIR="$TMP/no-runs" run comment-inline 6 "$HIT_TEXT") || rc=$?
[[ $rc -eq 0 ]] && posted && ! grep -q 'pull-read' "$LOG"
check "an issue: posted as before, the pull request is not read" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="feature/slice-K7m2q5xa-2"; rc=0
out=$(CFGMS_FSM_RUNS_DIR="$TMP/no-runs" run comment-inline 5 "$HIT_TEXT") || rc=$?
[[ $rc -ne 0 && "$out" == *"$KMSG"* ]] && ! posted
check "a near-miss keyed branch (upper case token): refused, fail closed, nothing posted" $? "rc=$rc out=$out"

# F1: the other verbs that put free text on an issue or a pull request take the
# same check. A refused text means no `gh issue edit` at all.
edited() { grep -q '^gh issue edit' "$LOG"; }
printf '%s\n' "$HIT_TEXT" > "$SCR/ebody-hit.md"; printf '%s\n' "$CLEAN_TEXT" > "$SCR/ebody-clean.md"
for verb in edit-body append-section; do
  if [[ "$verb" == edit-body ]]; then
    args_hit=(edit-body 5 "$SCR/ebody-hit.md" 2026-12-23T00:00:00Z); args_clean=(edit-body 5 "$SCR/ebody-clean.md" 2026-12-23T00:00:00Z)
  else
    args_hit=(append-section 5 "Goal" "$SCR/ebody-hit.md"); args_clean=(append-section 5 "Goal" "$SCR/ebody-clean.md")
  fi
  reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0; out=$(run "${args_hit[@]}") || rc=$?
  [[ $rc -ne 0 && "$out" == *"$KMSG"* && "$out" != *exploit* ]] && ! edited
  check "keyed slice, $verb with a deny word: refused, nothing edited" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
  reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0
  out=$(CFGMS_FSM_RUNS_DIR="$TMP/no-runs" run "${args_clean[@]}") || rc=$?
  [[ $rc -ne 0 && "$out" == *"$KMSG"* ]] && ! edited
  check "keyed slice, $verb, no guard data: refused, nothing edited" $? "rc=$rc out=$out"
  reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH"; rc=0; out=$(run "${args_clean[@]}") || rc=$?
  [[ $rc -ne 0 && "$out" == *"$KMSG"* ]] && ! edited
  check "keyed slice, $verb with a clean text: refused too, nothing edited" $? "rc=$rc out=$out"
  reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH" FAKE_READ_FAIL=issue; rc=0; out=$(run "${args_clean[@]}") || rc=$?
  [[ $rc -ne 0 && "$out" == *"could not be read"* ]] && ! edited
  check "$verb, the target cannot be read: refused (fail closed), nothing edited" $? "rc=$rc out=$out"
  reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="feature/story-5-agent"; rc=0
  out=$(CFGMS_FSM_RUNS_DIR="$TMP/no-runs" run "${args_hit[@]}") || rc=$?
  [[ "$out" != *PUBLIC_TEXT* && "$out" != *"could not be read"* ]]
  check "$verb on a story pull request: the public-text guard does not refuse it" $? "rc=$rc out=$out"
done

# F7: gh gets no standard input from the guard, so a piped text is not eaten by
# the target read, and what is checked is what is posted
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH" FAKE_STDIN_CHECK=1; rc=0
out=$(printf '%s\n' "$HIT_TEXT" | bash "$HELPER" comment 5 "$SCR/kclean.md" 2>&1) || rc=$?
[[ $rc -eq 0 ]] && posted && ! grep -q STDIN_LEAK "$LOG"
check "keyed slice, a pipe on standard input: the reads get no input, the clean text is posted" $? "rc=$rc out=$out calls=$(calls | tr '\n' ' ')"
reset; export FAKE_PR_NUM=5 FAKE_PR_BRANCH="$KBRANCH" FAKE_STDIN_CHECK=1; rc=0
out=$(printf '%s\n' "$CLEAN_TEXT" | bash "$HELPER" comment 5 "$SCR/khit.md" 2>&1) || rc=$?
[[ $rc -ne 0 && "$out" == *"PUBLIC_TEXT_REFUSED:deny_word"* ]] && ! posted && ! grep -q STDIN_LEAK "$LOG"
check "keyed slice, a pipe on standard input does not stand in for the file: the file text is checked" $? "rc=$rc out=$out"
unset FAKE_STDIN_CHECK
unset CFGMS_FSM_RUNS_DIR

echo "---------------------------"
printf 'ran %d, failed %d\n' "$ran" "$fail"
[[ "$fail" -eq 0 ]] || exit 1
