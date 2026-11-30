#!/usr/bin/env bash
# Hermetic tests for the strict filing subcommands of pipeline-helper.sh and
# the `updated_at` field of `project-queue.sh get-item`.
#
# A Claude Code permission rule matches a command line by prefix. A rule for
# `pipeline-helper.sh create-fix-issue` also admits `--defer` and
# `--skip-validation`; a rule for `gh issue create --repo <r>` also admits a
# later `--repo`. `create-tooling-issue` and `file-fix` accept no argument that
# changes what they do. These tests assert that every widening argument is
# refused BEFORE any network call, that the repository is a constant, and that
# file-fix makes exactly the calls create-fix-issue makes.
#
# No network: a fake `gh` and a fake `project-queue.sh` log every call; the
# helper runs from a copy in a temp directory so its sibling project-queue.sh
# is the fake. Nothing is created on GitHub.
#
# Run: bash .claude/tooling/scripts/tests/strict_filing_helpers.test.sh
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC="$(cd "${SCRIPT_DIR}/.." && pwd)"
for f in pipeline-helper.sh project-queue.sh po-cycle-preflight.py lib/container-runtime.sh; do
  [[ -f "${SRC}/${f}" ]] || { printf 'FAIL: not found: %s\n' "${SRC}/${f}" >&2; exit 1; }
done

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

ran=0; fail=0
ok()  { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad() { ran=$((ran + 1)); fail=$((fail + 1)); printf '  FAIL  %s\n' "$1"; [[ -n "${2:-}" ]] && printf '        %s\n' "$2"; return 0; }
check() { # check <desc> <condition-rc> [detail]
  if [[ "$2" -eq 0 ]]; then ok "$1"; else bad "$1" "${3:-}"; fi
}

# ── Fixtures ──────────────────────────────────────────────────────────────
# Helper copy: real pipeline-helper.sh + real validation parser, fake
# project-queue.sh next to it.
H="$TMP/h"; mkdir -p "$H/lib"
cp "$SRC/pipeline-helper.sh" "$SRC/po-cycle-preflight.py" "$H/"
[[ -f "$SRC/no_story_class.py" ]] && cp "$SRC/no_story_class.py" "$H/"
cp "$SRC/lib/"*.sh "$H/lib/"
# Real project-queue.sh copy for the get-item cases.
PQ="$TMP/pq"; mkdir -p "$PQ"
cp "$SRC/project-queue.sh" "$PQ/"

LOG="$TMP/calls.log"
STATE="$TMP/state"; mkdir -p "$STATE"
export FAKE_LOG="$LOG" FAKE_STATE="$STATE"

cat > "$H/project-queue.sh" <<'EOF'
#!/usr/bin/env bash
printf 'project-queue %s\n' "$*" >> "$FAKE_LOG"
case "$1" in
  create-draft) echo '{"item_id":"PVTI_fakeitem0001","story_num":0,"title":"t","status":"Draft"}' ;;
  materialize)  echo '{"issue_num":555}' ;;
  *) echo "fake project-queue: unexpected $1" >&2; exit 1 ;;
esac
EOF

BIN="$TMP/bin"; mkdir -p "$BIN"
cat > "$BIN/gh" <<'EOF'
#!/usr/bin/env python3
"""Fake gh: logs argv (and GH_REPO) and answers the calls under test."""
import json, os, re, sys
from pathlib import Path
argv = sys.argv[1:]
state = Path(os.environ["FAKE_STATE"])
stdin = ""
if "--input" in argv:
    stdin = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write("gh " + json.dumps(argv) + " GH_REPO=" + os.environ.get("GH_REPO", "<unset>") + "\n")

def opt(name):
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None

def counter(name):
    p = state / name
    n = int(p.read_text()) + 1 if p.exists() else 1
    p.write_text(str(n))
    return n

if argv[:2] == ["issue", "create"]:
    if os.environ.get("FAKE_CREATE_OUTPUT"):
        print(os.environ["FAKE_CREATE_OUTPUT"]); sys.exit(0)
    repo = opt("--repo") or opt("-R") or os.environ.get("GH_REPO") or "<none>"
    print(f"https://github.com/{repo}/issues/77"); sys.exit(0)
if argv[:2] == ["issue", "view"]:
    if "id" in (opt("--json") or "").split(","):
        print(f"I_node{argv[2]}"); sys.exit(0)
    print(""); sys.exit(0)
if argv[:2] == ["issue", "edit"]:
    sys.exit(0)
if argv[:2] == ["api", "graphql"] and stdin:
    # project-queue.sh get-item: answer like GraphQL — a field is in the
    # response only when the query selects it for that content type.
    q = json.loads(stdin)["query"]
    kind = os.environ.get("FAKE_CONTENT_KIND", "Issue")
    content = None
    if kind != "null":
        m = re.search(r"\.\.\.on " + kind + r"\{([^}]*)\}", q)
        sel = m.group(1).split() if m else []
        full = {"title": f"{kind} title", "body": f"{kind} body",
                "number": None if kind == "DraftIssue" else 42,
                "updatedAt": "2026-11-30T12:34:56Z"}
        content = {k: v for k, v in full.items() if k in sel and v is not None}
    node = {"id": "PVTI_x", "content": content, "fieldValues": {"nodes": [
        {"name": "Ready", "field": {"name": "Status"}},
        {"text": "99", "field": {"name": "PR"}}]}}
    print(json.dumps({"data": {"node": node}})); sys.exit(0)
if argv[:2] == ["api", "graphql"]:
    if any("lockLockable" in a for a in argv):
        n = counter("lock")
        if n <= int(os.environ.get("FAKE_LOCK_FAILS", "0")):
            print("lock failed", file=sys.stderr); sys.exit(1)
    print("{}"); sys.exit(0)
if argv[:1] == ["api"]:
    print("{}"); sys.exit(0)
print("fake gh: unexpected " + " ".join(argv), file=sys.stderr)
sys.exit(1)
EOF
chmod +x "$BIN/gh" "$H/project-queue.sh"
export PATH="$BIN:$PATH"

reset() { : > "$LOG"; rm -f "$STATE"/*; unset FAKE_LOCK_FAILS FAKE_CREATE_OUTPUT FAKE_CONTENT_KIND; }
calls() { cat "$LOG"; }
no_calls() { [[ ! -s "$LOG" ]]; }

BODY="$TMP/body.md"
cat > "$BODY" <<'EOF'
## Goal
A fix.

## Dependencies
None

## Files In Scope
- `scripts/pipeline-helper.sh`
EOF

HELPER="$H/pipeline-helper.sh"
run() { bash "$HELPER" "$@" 2>&1; }

echo ""
echo "strict_filing_helpers.test.sh"
echo "-----------------------------"

# ── 1. create-tooling-issue: argument surface ─────────────────────────────
echo "== create-tooling-issue: refused before any network call =="
refuse_tooling() { # <desc> args...
  local desc="$1"; shift
  reset
  local out rc=0
  out=$(run create-tooling-issue "$@") || rc=$?
  if [[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"refused"* ]]; then ok "$desc"
  else bad "$desc" "rc=$rc calls=$(calls | tr '\n' ' ') out=$out"; fi
}
refuse_tooling "no arguments"
refuse_tooling "one argument" "title"
refuse_tooling "three arguments" "title" "$BODY" "extra"
refuse_tooling "trailing --repo x" "title" "$BODY" --repo cfg-is/cfgms
refuse_tooling "trailing -R x" "title" "$BODY" -R cfg-is/cfgms
refuse_tooling "--repo x as the two arguments" --repo cfg-is/cfgms
refuse_tooling "-R x as the two arguments" -R cfg-is/cfgms
refuse_tooling "a flag as the title" "--repo=cfg-is/cfgms" "$BODY"
ln -s "$BODY" "$TMP/link.md"
refuse_tooling "symlink body file" "title" "$TMP/link.md"
refuse_tooling "missing body file" "title" "$TMP/nope.md"
refuse_tooling "directory as body file" "title" "$TMP"
: > "$TMP/empty.md"
refuse_tooling "empty body file" "title" "$TMP/empty.md"
head -c 65537 /dev/zero | tr '\0' 'a' > "$TMP/big.md"
refuse_tooling "body file over 65536 bytes" "title" "$TMP/big.md"
refuse_tooling "title with a newline" $'two\nlines' "$BODY"
refuse_tooling "title with a trailing newline" $'title\n' "$BODY"
refuse_tooling "title with a tab" $'a\tb' "$BODY"
refuse_tooling "title with an escape" $'a\033[31mb' "$BODY"
refuse_tooling "empty title" "" "$BODY"
# A real file whose relative name starts with '-' is still refused: a flag
# can never be passed in the body_file position.
mkdir -p "$TMP/cwd"; cp "$BODY" "$TMP/cwd/-R"
reset; rc=0; out=$(cd "$TMP/cwd" && bash "$HELPER" create-tooling-issue "title" "-R" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"body_file starts with '-'"* ]]
check "body file named with a leading '-' (file exists)" $? "rc=$rc calls=$(calls) out=$out"
refuse_tooling "title over 256 characters" "$(printf 'x%.0s' {1..257})" "$BODY"

head -c 65536 /dev/zero | tr '\0' 'a' > "$TMP/max.md"
reset; rc=0; out=$(run create-tooling-issue "title" "$TMP/max.md") || rc=$?
check "body file of exactly 65536 bytes is accepted" "$rc" "rc=$rc out=$out"

echo "== create-tooling-issue: fixed repository, create then lock =="
reset; rc=0
out=$(GH_REPO=cfg-is/cfgms bash "$HELPER" create-tooling-issue "Tooling bug: x" "$BODY" 2>&1) || rc=$?
check "succeeds with GH_REPO=cfg-is/cfgms set" "$rc" "rc=$rc out=$out"
[[ "$out" == "CREATED_TOOLING_ISSUE:77:https://github.com/cfg-is/cfgms-tooling/issues/77" ]]
check "prints one CREATED_TOOLING_ISSUE line" $? "out=$out"
create_line=$(grep -n '"issue", "create"' "$LOG" | head -1)
[[ "$create_line" == *'"--repo", "cfg-is/cfgms-tooling"'* ]]
check "gh issue create targets --repo cfg-is/cfgms-tooling" $? "$create_line"
[[ "$create_line" == *"GH_REPO=<unset>"* ]]
check "GH_REPO is unset for the gh calls" $? "$create_line"
! grep -q 'GH_REPO=cfg-is' "$LOG"
check "no gh call sees the caller's GH_REPO" $? "$(calls)"
[[ "$create_line" == *'"--title", "Tooling bug: x"'* && "$create_line" == *'"--body-file"'* ]]
check "title and body file are passed" $? "$create_line"
cn=$(grep -n '"issue", "create"' "$LOG" | cut -d: -f1 | head -1)
vn=$(grep -n '"issue", "view", "77"' "$LOG" | cut -d: -f1 | head -1)
ln_=$(grep -n 'lockLockable' "$LOG" | cut -d: -f1 | head -1)
[[ -n "$cn" && -n "$vn" && -n "$ln_" && "$cn" -lt "$vn" && "$vn" -lt "$ln_" ]]
check "lock runs after create (create < view 77 < lockLockable)" $? "$(calls)"
grep 'lockLockable' "$LOG" | grep -q '"l=I_node77"'
check "lock targets the created issue's node id" $? "$(calls)"
view_line=$(grep '"issue", "view", "77"' "$LOG" | head -1)
[[ "$view_line" == *'"--repo", "cfg-is/cfgms-tooling"'* ]]
check "node id is read from cfg-is/cfgms-tooling" $? "$view_line"

echo "== create-tooling-issue: lock failure =="
reset; export FAKE_LOCK_FAILS=1; rc=0
out=$(run create-tooling-issue "title" "$BODY") || rc=$?
check "one lock failure: retried and succeeds" "$rc" "rc=$rc out=$out"
[[ "$(grep -c lockLockable "$LOG")" -eq 2 ]]
check "one lock failure: exactly two lock calls" $? "$(calls)"
reset; export FAKE_LOCK_FAILS=5; rc=0
out=$(run create-tooling-issue "title" "$BODY") || rc=$?
[[ $rc -ne 0 ]]; check "two lock failures: exits non-zero" $? "rc=$rc"
[[ "$out" == *"cfg-is/cfgms-tooling#77"* && "$out" == *"UNLOCKED"* ]]
check "two lock failures: names issue 77 and says it is UNLOCKED" $? "$out"
[[ "$out" != *"CREATED_TOOLING_ISSUE"* ]]
check "two lock failures: no CREATED_TOOLING_ISSUE line" $? "$out"
[[ "$(grep -c lockLockable "$LOG")" -eq 2 ]]
check "two lock failures: retried once, not more" $? "$(calls)"

reset; export FAKE_CREATE_OUTPUT="https://github.com/cfg-is/cfgms/issues/77"; rc=0
out=$(run create-tooling-issue "title" "$BODY") || rc=$?
[[ $rc -ne 0 && "$out" != *"CREATED_TOOLING_ISSUE"* ]] && ! grep -q lockLockable "$LOG"
check "a created URL outside cfg-is/cfgms-tooling is refused, nothing locked" $? "rc=$rc out=$out"

# ── 2. file-fix ────────────────────────────────────────────────────────────
echo "== file-fix: refused before any network call =="
refuse_fix() { # <desc> args...
  local desc="$1"; shift
  reset
  local out rc=0
  out=$(run file-fix "$@") || rc=$?
  if [[ $rc -ne 0 ]] && no_calls; then ok "$desc"
  else bad "$desc" "rc=$rc calls=$(calls | tr '\n' ' ') out=$out"; fi
}
refuse_fix "no arguments"
refuse_fix "one argument" "title"
refuse_fix "--defer" "title" "$BODY" --defer
refuse_fix "--skip-validation" "title" "$BODY" --skip-validation
refuse_fix "--dep-draft" "title" "$BODY" --dep-draft PVTI_lADOCrV4cc4BX5ezzg2MYzs
refuse_fix "--cap cms then --defer" "title" "$BODY" --cap cms --defer
refuse_fix "--repo" "title" "$BODY" --repo cfg-is/cfgms-tooling
refuse_fix "a bare third argument" "title" "$BODY" extra
refuse_fix "--cap with no tag" "title" "$BODY" --cap
refuse_fix "--cap unknown tag" "title" "$BODY" --cap nope
refuse_fix "--cap comma list" "title" "$BODY" --cap cms,twin
refuse_fix "--cap tag with a space" "title" "$BODY" --cap "cms twin"
refuse_fix "--cap cap:cms prefix form" "title" "$BODY" --cap cap:cms
refuse_fix "--cap --defer (flag as tag)" "title" "$BODY" --cap --defer
refuse_fix "a flag as the title" --defer "$BODY"
refuse_fix "symlink body file" "title" "$TMP/link.md"
refuse_fix "title with a newline" $'a\nb' "$BODY"

echo "== file-fix: validation always runs =="
BADBODY="$TMP/bad.md"
cat > "$BADBODY" <<'EOF'
## Goal
A fix.

## Dependencies
Story A must merge first.

## Files In Scope
- `scripts/pipeline-helper.sh`
EOF
reset; rc=0; out=$(run file-fix "title" "$BADBODY") || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"dependency gate would be DROPPED"* ]]
check "invalid body: refused, no issue, no board item" $? "rc=$rc calls=$(calls) out=$out"

H2="$TMP/h2"; cp -r "$H" "$H2"; rm -f "$H2/po-cycle-preflight.py"
reset; rc=0; out=$(bash "$H2/pipeline-helper.sh" file-fix "title" "$BODY" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls
check "parser missing: refused (no silent skip of validation)" $? "rc=$rc calls=$(calls) out=$out"

echo "== file-fix: same calls as create-fix-issue =="
reset; rc=0; ref_out=$(run create-fix-issue "Fix: x" "$BODY" --cap cms,twin) || rc=$?
check "reference create-fix-issue run succeeds" "$rc" "rc=$rc out=$ref_out"
ref_calls=$(calls)
reset; rc=0; out=$(run file-fix "Fix: x" "$BODY" --cap cms --cap twin) || rc=$?
check "file-fix succeeds" "$rc" "rc=$rc out=$out"
ff_calls=$(calls)
[[ "$ff_calls" == "$ref_calls" ]]
check "file-fix makes exactly the calls create-fix-issue makes" $? "$(diff <(echo "$ref_calls") <(echo "$ff_calls"))"
[[ "$(printf '%s\n' "$out" | grep '^CREATED_ISSUE:')" == "CREATED_ISSUE:PVTI_fakeitem0001:#555" ]]
check "prints CREATED_ISSUE:<item>:#N" $? "$out"
grep -q '^project-queue create-draft 0 Fix: x ' "$LOG"
check "board item created by create-draft (Status=Draft), epic 0" $? "$ff_calls"
grep -q '^project-queue materialize PVTI_fakeitem0001$' "$LOG"
check "draft materialized (convert + lock in project-queue materialize)" $? "$ff_calls"
grep -q '"--add-label", "internal,story,cap:cms,cap:twin"' "$LOG"
check "labels internal,story + cap tags" $? "$ff_calls"
grep -q '"repos/cfg-is/cfgms/issues/555/labels", "-f", "labels\[\]=bug"' "$LOG"
check "bug label applied" $? "$ff_calls"

reset; rc=0; out=$(run file-fix "Fix: y" "$BODY") || rc=$?
check "file-fix with no --cap succeeds" "$rc" "rc=$rc out=$out"

# ── 3. get-item updated_at ─────────────────────────────────────────────────
echo "== project-queue.sh get-item: updated_at =="
getitem() { reset; export FAKE_CONTENT_KIND="$1"; bash "$PQ/project-queue.sh" get-item PVTI_x 2>&1; }
for kind in Issue PullRequest DraftIssue; do
  out=$(getitem "$kind")
  printf '%s' "$out" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["updated_at"] == "2026-11-30T12:34:56Z", d
' 2>/dev/null
  check "$kind content: updated_at is its updatedAt" $? "$out"
done
out=$(getitem Issue)
printf '%s' "$out" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["item_id"] == "PVTI_x" and d["title"] == "Issue title" and d["body"] == "Issue body"
assert d["status"] == "Ready" and d["issue_num"] == 42 and d["fields"] == {"PR": "99"}
assert set(d) == {"item_id", "title", "body", "status", "issue_num", "fields", "updated_at"}, sorted(d)
' 2>/dev/null
check "existing fields unchanged; only updated_at added" $? "$out"
out=$(getitem null)
printf '%s' "$out" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert "updated_at" in d and d["updated_at"] is None, d
' 2>/dev/null
check "no content: updated_at is null" $? "$out"

echo "-----------------------------"
printf 'ran %d, failed %d\n' "$ran" "$fail"
[[ "$fail" -eq 0 ]] || exit 1
