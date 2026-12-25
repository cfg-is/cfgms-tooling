#!/usr/bin/env bash
# Hermetic tests for the strict filing subcommands of pipeline-helper.sh and
# the `updated_at` field of `project-queue.sh get-item`.
#
# A Claude Code permission rule matches a command line by prefix. A rule for
# `pipeline-helper.sh create-fix-issue` also admits `--defer` and
# `--skip-validation`; a rule for a raw issue-create call with `--repo <r>`
# also admits a later `--repo`. `create-tooling-issue` and `file-fix` accept no argument that
# widens what they do. `file-fix` refuses a `## Protected Paths` body (every
# heading form the owner run's reader takes); `file-fix-protected` is the
# prompted path for one. These tests assert that every widening argument, every
# body file outside <repo>/.pipeline-scratch/, and every known token shape is
# refused BEFORE any network call, that the repository is a constant, and that
# file-fix makes exactly the calls create-fix-issue makes.
#
# No network: a fake `gh` and a fake `project-queue.sh` log every call. The
# helper runs from a copy at <tmp repo>/.claude/tooling/scripts/ in a fresh
# `git init` repository, so its repo root, scratch folder and sibling
# project-queue.sh are the test's. Nothing is created on GitHub.
#
# Run: bash .claude/tooling/scripts/tests/strict_filing_helpers.test.sh
set -uo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
unset GIT_DIR GIT_WORK_TREE CFGMS_AUTONOMOUS

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC="$(cd "${SCRIPT_DIR}/.." && pwd)"
for f in pipeline-helper.sh project-queue.sh po-cycle-preflight.py lib/container-runtime.sh lib/strict-body-read.py \
         lib/strict-protected-paths.py lib/protected-approval.py fsm/secrets_scan.py fsm/runtime.py \
         fsm/outputs.py fsm/protected_approval.py; do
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
# make_repo <dir>: a git work tree with the real helper, parser and FSM
# credential-name list at .claude/tooling/scripts/, the fake project-queue.sh
# beside them, and an empty .pipeline-scratch/.
make_repo() {
  local r="$1" s="$1/.claude/tooling/scripts"
  mkdir -p "$s/lib" "$s/fsm" "$r/.pipeline-scratch"
  git init -q "$r"
  cp "$SRC/pipeline-helper.sh" "$SRC/po-cycle-preflight.py" "$s/"
  [[ -f "$SRC/no_story_class.py" ]] && cp "$SRC/no_story_class.py" "$s/"
  [[ -f "$SRC/review_record.py" ]] && cp "$SRC/review_record.py" "$s/"
  [[ -f "$SRC/keyed_branch.py" ]] && cp "$SRC/keyed_branch.py" "$s/"
  [[ -f "$SRC/dependabot_gate.py" ]] && cp "$SRC/dependabot_gate.py" "$s/"
  cp "$SRC/lib/"*.sh "$SRC/lib/strict-body-read.py" "$SRC/lib/strict-protected-paths.py" "$SRC/lib/private-marker.py" \
     "$SRC/lib/protected-approval.py" "$s/lib/"
  cp "$SRC/fsm/secrets_scan.py" "$SRC/fsm/runtime.py" "$SRC/fsm/outputs.py" "$SRC/fsm/protected_approval.py" "$s/fsm/"
  cp "$TMP/fake-project-queue.sh" "$s/project-queue.sh"
  chmod +x "$s/project-queue.sh"
}

# The approval records (fsm/protected_approval.py) go to a temp directory
# through the test seam, never to the real ~/.local/state.
APPROVALS="$TMP/approvals/protected-approvals"
export CFGMS_TEST_SEAMS=1 CFGMS_TEST_PROTECTED_APPROVAL_DIR="$APPROVALS"

LOG="$TMP/calls.log"
STATE="$TMP/state"; mkdir -p "$STATE"
export FAKE_LOG="$LOG" FAKE_STATE="$STATE"

cat > "$TMP/fake-project-queue.sh" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  create-draft)
    # The body path differs between callers (scratch file or private copy);
    # log its content hash, and keep the path and content for the asserts.
    if [[ -n "${FAKE_SWAP_FILE:-}" ]]; then printf 'swapped after the checks\n' > "$FAKE_SWAP_FILE"; fi
    printf '%s\n' "$4" > "$FAKE_STATE/pq_body_path"
    cp "$4" "$FAKE_STATE/pq_body_content"
    stat -c '%a' "$4" > "$FAKE_STATE/pq_body_mode"
    printf 'project-queue create-draft %s %s sha256=%s\n' "$2" "$3" "$(sha256sum < "$4" | cut -d' ' -f1)" >> "$FAKE_LOG"
    echo '{"item_id":"PVTI_fakeitem0001","story_num":0,"title":"t","status":"Draft"}' ;;
  materialize)  printf 'project-queue %s\n' "$*" >> "$FAKE_LOG"; echo '{"issue_num":555}' ;;
  *) echo "fake project-queue: unexpected $1" >&2; exit 1 ;;
esac
EOF

BIN="$TMP/bin"; mkdir -p "$BIN"
cat > "$BIN/gh" <<'EOF'
#!/usr/bin/env python3
"""Fake gh: logs argv (and GH_REPO / GH_HOST) and answers the calls under test."""
import json, os, re, sys
from pathlib import Path
argv = sys.argv[1:]
state = Path(os.environ["FAKE_STATE"])
stdin = ""
if "--input" in argv:
    stdin = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write("gh " + json.dumps(argv) + " GH_REPO=" + os.environ.get("GH_REPO", "<unset>")
            + " GH_HOST=" + os.environ.get("GH_HOST", "<unset>")
            + " GH_ENTERPRISE_TOKEN=" + ("<set>" if "GH_ENTERPRISE_TOKEN" in os.environ else "<unset>") + "\n")

def opt(name):
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None

def counter(name):
    p = state / name
    n = int(p.read_text()) + 1 if p.exists() else 1
    p.write_text(str(n))
    return n

VOCAB = {"cms", "twin", "dex", "workflow", "directory", "web", "msp"}

if argv[:2] == ["issue", "create"]:
    if os.environ.get("FAKE_SWAP_FILE"):
        Path(os.environ["FAKE_SWAP_FILE"]).write_text("swapped after the checks\n")
    bf = opt("--body-file")
    if bf:
        (state / "gh_body_path").write_text(bf)
        (state / "gh_body_content").write_bytes(Path(bf).read_bytes())
        (state / "gh_body_mode").write_text(oct(os.stat(bf).st_mode & 0o777))
    if os.environ.get("FAKE_CREATE_OUTPUT"):
        print(os.environ["FAKE_CREATE_OUTPUT"]); sys.exit(0)
    repo = opt("--repo") or opt("-R") or os.environ.get("GH_REPO") or "<none>"
    print(f"https://github.com/{repo}/issues/77"); sys.exit(0)
if argv[:2] == ["issue", "view"]:
    fields = (opt("--json") or "").split(",")
    if "id" in fields:
        print("" if os.environ.get("FAKE_EMPTY_NODE") else f"I_node{argv[2]}"); sys.exit(0)
    if fields == ["title", "body"]:
        print(json.dumps({"title": os.environ.get("FAKE_ISSUE_TITLE", "Fix: p"),
                          "body": os.environ.get("FAKE_ISSUE_BODY", "")})); sys.exit(0)
    if "body" in fields:
        print(os.environ.get("FAKE_ISSUE_BODY", "")); sys.exit(0)
    print(""); sys.exit(0)
if argv[:2] == ["issue", "edit"]:
    labels = (opt("--add-label") or "").split(",")
    bad = [l for l in labels if l.startswith("cap:") and l[4:] not in VOCAB]
    if bad:
        print(f"could not add label: '{bad[0]}' not found", file=sys.stderr); sys.exit(1)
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
        if "l=" in argv:
            print("lockableId is empty", file=sys.stderr); sys.exit(1)
        n = counter("lock")
        if n <= int(os.environ.get("FAKE_LOCK_FAILS", "0")):
            print("lock failed", file=sys.stderr); sys.exit(1)
    print("{}"); sys.exit(0)
if argv[:1] == ["api"]:
    fail = os.environ.get("FAKE_LABEL_FAIL")
    if fail and f"labels[]={fail}" in argv:
        print(f"could not add label: '{fail}'", file=sys.stderr); sys.exit(1)
    print("{}"); sys.exit(0)
print("fake gh: unexpected " + " ".join(argv), file=sys.stderr)
sys.exit(1)
EOF
chmod +x "$BIN/gh"
export PATH="$BIN:$PATH"

R="$TMP/repo"
make_repo "$R"
HELPER="$R/.claude/tooling/scripts/pipeline-helper.sh"
SCR="$R/.pipeline-scratch"
# Real project-queue.sh copy for the get-item cases.
PQ="$TMP/pq"; mkdir -p "$PQ/lib"
cp "$SRC/project-queue.sh" "$PQ/"
cp "$SRC/lib/private-range.sh" "$PQ/lib/"

reset() { : > "$LOG"; rm -f "$STATE"/*; unset FAKE_LOCK_FAILS FAKE_CREATE_OUTPUT FAKE_CONTENT_KIND FAKE_EMPTY_NODE FAKE_ISSUE_BODY FAKE_ISSUE_TITLE FAKE_SWAP_FILE FAKE_LABEL_FAIL; }
calls() { cat "$LOG"; }
no_calls() { [[ ! -s "$LOG" ]]; }

write_body() { # write_body <path> — a body that passes validation
  cat > "$1" <<'EOF'
## Goal
A fix.

## Dependencies
None

## Files In Scope
- `scripts/pipeline-helper.sh`
EOF
}
BODY="$SCR/body.md"
write_body "$BODY"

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
ln -s "$BODY" "$SCR/link.md"
refuse_tooling "symlink body file" "title" "$SCR/link.md"
refuse_tooling "missing body file" "title" "$SCR/nope.md"
mkdir -p "$SCR/dir.md"
refuse_tooling "directory as body file" "title" "$SCR/dir.md"
: > "$SCR/empty.md"
refuse_tooling "empty body file" "title" "$SCR/empty.md"
head -c 65537 /dev/zero | tr '\0' 'a' > "$SCR/big.md"
refuse_tooling "body file over 65536 bytes" "title" "$SCR/big.md"
refuse_tooling "title with a newline" $'two\nlines' "$BODY"
refuse_tooling "title with a trailing newline" $'title\n' "$BODY"
refuse_tooling "title with a tab" $'a\tb' "$BODY"
refuse_tooling "title with an escape" $'a\033[31mb' "$BODY"
refuse_tooling "title with U+202E (bidi override)" "a$(printf '\xe2\x80\xae')b" "$BODY"
refuse_tooling "title with U+202A (bidi embedding)" "a$(printf '\xe2\x80\xaa')b" "$BODY"
refuse_tooling "title with U+2066 (bidi isolate)" "a$(printf '\xe2\x81\xa6')b" "$BODY"
refuse_tooling "title with U+2069 (pop isolate)" "a$(printf '\xe2\x81\xa9')b" "$BODY"
refuse_tooling "title with U+2028 (line separator)" "a$(printf '\xe2\x80\xa8')b" "$BODY"
refuse_tooling "title with U+2029 (paragraph separator)" "a$(printf '\xe2\x80\xa9')b" "$BODY"
refuse_tooling "empty title" "" "$BODY"
refuse_tooling "title over 256 characters" "$(printf 'x%.0s' {1..257})" "$BODY"
# A real file whose relative name starts with '-' is still refused: a flag
# can never be passed in the body_file position.
cp "$BODY" "$SCR/-R.md"
reset; rc=0; out=$(cd "$SCR" && bash "$HELPER" create-tooling-issue "title" "-R.md" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"body_file starts with '-'"* ]]
check "body file named with a leading '-' (file exists)" $? "rc=$rc calls=$(calls) out=$out"
cp "$BODY" "$SCR/unreadable.md"; chmod 000 "$SCR/unreadable.md"
if [[ -r "$SCR/unreadable.md" ]]; then
  ok "unreadable body file (SKIPPED: running as a user who can read mode 000 files)"
else
  refuse_tooling "unreadable body file" "title" "$SCR/unreadable.md"
fi

echo "== body path: only <repo>/.pipeline-scratch/*.md =="
mkdir -p "$TMP/outside"; write_body "$TMP/outside/b.md"
refuse_tooling "body outside the repo" "title" "$TMP/outside/b.md"
write_body "$R/b.md"
refuse_tooling "body at the repo root (not scratch)" "title" "$R/b.md"
refuse_tooling "../ out of scratch" "title" "$SCR/../../b.md"
# The old folder under .claude/ is not accepted any more (no dual acceptance).
mkdir -p "$R/.claude/scratch"; write_body "$R/.claude/scratch/b.md"
refuse_tooling ".claude/scratch/ (the old folder) is refused" "title" "$R/.claude/scratch/b.md"
reset; rc=0; out=$(run file-fix "title" "$R/.claude/scratch/b.md") || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"must be under $SCR/"* ]]
check "file-fix: .claude/scratch/ (the old folder) is refused" $? "rc=$rc calls=$(calls) out=$out"
ln -s "$TMP/outside" "$SCR/sub"
refuse_tooling "parent folder is a symlink out of scratch" "title" "$SCR/sub/b.md"
write_body "$SCR/body.txt"
refuse_tooling "name not ending in .md" "title" "$SCR/body.txt"
write_body "$SCR/id_rsa.md"
refuse_tooling "credential-name denylist (id_rsa*)" "title" "$SCR/id_rsa.md"
reset; rc=0; out=$(cd "$SCR" && bash "$HELPER" create-tooling-issue "title" "body.md" 2>&1) || rc=$?
check "relative path inside scratch is accepted" "$rc" "rc=$rc out=$out"
# scratch itself a symlink: refused even though the file resolves there.
R2="$TMP/repo2"; make_repo "$R2"; rmdir "$R2/.pipeline-scratch"
ln -s "$TMP/outside" "$R2/.pipeline-scratch"
reset; rc=0; out=$(bash "$R2/.claude/tooling/scripts/pipeline-helper.sh" create-tooling-issue "title" "$R2/.pipeline-scratch/b.md" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"real directory"* ]]
check ".pipeline-scratch is a symlink: refused" $? "rc=$rc calls=$(calls) out=$out"
# helper not inside a git work tree at <repo>/.claude/tooling/scripts: refused.
R3="$TMP/notgit"; make_repo "$R3"; rm -rf "$R3/.git"; write_body "$R3/.pipeline-scratch/b.md"
reset; rc=0; out=$(bash "$R3/.claude/tooling/scripts/pipeline-helper.sh" create-tooling-issue "title" "$R3/.pipeline-scratch/b.md" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"cannot determine the repository"* ]]
check "repo root cannot be determined (no git work tree): refused" $? "rc=$rc calls=$(calls) out=$out"
# the git top level is a parent of <repo>: refused (the helper is not at
# <toplevel>/.claude/tooling/scripts).
R4="$TMP/nested"; mkdir -p "$R4"; git init -q "$R4"; make_repo "$R4/inner"; rm -rf "$R4/inner/.git"
write_body "$R4/inner/.pipeline-scratch/b.md"
reset; rc=0; out=$(bash "$R4/inner/.claude/tooling/scripts/pipeline-helper.sh" create-tooling-issue "title" "$R4/inner/.pipeline-scratch/b.md" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"cannot determine the repository"* ]]
check "git top level is not <repo>: refused" $? "rc=$rc calls=$(calls) out=$out"

echo "== body content: known token shapes =="
secret_case() { # <rule> <text>
  local f="$SCR/secret.md"
  { write_body /dev/stdout; printf '\nnote: %s\n' "$2"; } > "$f"
  reset; local rc=0 out
  out=$(run create-tooling-issue "title" "$f") || rc=$?
  if [[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"secret rule '$1'"* ]] && [[ "$out" != *"$2"* ]]; then
    ok "refuses $1 and does not print the match"
  else bad "refuses $1 and does not print the match" "rc=$rc calls=$(calls) out=$out"; fi
  reset; rc=0
  out=$(run file-fix "title" "$f") || rc=$?
  if [[ $rc -ne 0 ]] && no_calls; then ok "file-fix refuses $1"
  else bad "file-fix refuses $1" "rc=$rc calls=$(calls) out=$out"; fi
}
# Built from pieces so this file itself holds no complete token shape.
secret_case private-key "-----BEGIN ""RSA PRIVATE KEY-----"
secret_case private-key "-----BEGIN ""OPENSSH PRIVATE KEY-----"
secret_case private-key "-----BEGIN ""PGP PRIVATE KEY BLOCK-----"
secret_case private-key "-----begin ""rsa private key-----"
secret_case openai-project-key "sk-""proj-$(printf 'P%.0s' {1..22})"
secret_case google-api-key "AI""za$(printf 'g%.0s' {1..35})"
secret_case gitlab-pat "glp""at-$(printf 'L%.0s' {1..20})"
secret_case stripe-live-key "sk_""live_$(printf 's%.0s' {1..24})"
secret_case npm-token "np""m_$(printf 'n%.0s' {1..36})"
secret_case github-token "gh""p_$(printf 'A%.0s' {1..36})"
secret_case github-token "gh""s_$(printf 'b%.0s' {1..40})"
secret_case github-fine-grained-pat "github""_pat_$(printf 'C%.0s' {1..22})"
secret_case aws-access-key-id "AK""IA$(printf 'Z%.0s' {1..16})"
secret_case slack-token "xo""xb-$(printf '1%.0s' {1..12})"
secret_case anthropic-api-key "sk-""ant-$(printf 'q%.0s' {1..12})"
secret_case jwt "ey""J$(printf 'a%.0s' {1..22}).$(printf 'b%.0s' {1..22}).sig"
{ write_body /dev/stdout; printf '\nghp_short ghp_ AKIA123 sk-ant- eyJhbGciOi sk-proj-x AIzaShort glpat-x sk_live_x npm_x\n'; } > "$SCR/near.md"
reset; rc=0; out=$(run create-tooling-issue "title" "$SCR/near.md") || rc=$?
check "near-miss text (too short for any rule) is accepted" "$rc" "rc=$rc out=$out"

# A grep that fails (exit 2) is no "no match": the body is not known clean.
BADGREP="$TMP/badgrep"; mkdir -p "$BADGREP"
printf '#!/bin/sh\nexit 2\n' > "$BADGREP/grep"; chmod +x "$BADGREP/grep"
reset; rc=0; out=$(PATH="$BADGREP:$PATH" bash "$HELPER" create-tooling-issue "title" "$BODY" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"secret check could not run"* ]]
check "a failing grep refuses the body (strict_stage_body fails closed)" $? "rc=$rc calls=$(calls) out=$out"
reset; rc=0; out=$(printf 'gh''p_%s\n' "$(printf 'A%.0s' {1..36})" | PATH="$BADGREP:$PATH" bash "$HELPER" secret-check 2>&1) || rc=$?
[[ $rc -eq 2 ]] && [[ "$out" == "SECRET_CHECK_FAILED:grep" ]]
check "secret-check: a failing grep gives SECRET_CHECK_FAILED:grep (rc 2)" $? "rc=$rc out=$out"
reset; rc=0; out=$(printf 'plain text\n' | PATH="$BADGREP:$PATH" bash "$HELPER" secret-check 2>&1) || rc=$?
[[ $rc -eq 2 ]] && [[ "$out" == "SECRET_CHECK_FAILED:grep" ]]
check "secret-check: a failing grep never says SECRET_CLEAN" $? "rc=$rc out=$out"

head -c 65536 /dev/zero | tr '\0' 'a' > "$SCR/max.md"
reset; rc=0; out=$(run create-tooling-issue "title" "$SCR/max.md") || rc=$?
check "body file of exactly 65536 bytes is accepted" "$rc" "rc=$rc out=$out"

echo "== create-tooling-issue: fixed repository, create then lock =="
reset; rc=0
out=$(GH_REPO=cfg-is/cfgms GH_HOST=ghe.example.test GH_ENTERPRISE_TOKEN=x bash "$HELPER" create-tooling-issue "Tooling bug: x" "$BODY" 2>&1) || rc=$?
check "succeeds with GH_REPO / GH_HOST / GH_ENTERPRISE_TOKEN set" "$rc" "rc=$rc out=$out"
[[ "$out" == "CREATED_TOOLING_ISSUE:77:https://github.com/cfg-is/cfgms-tooling/issues/77" ]]
check "prints one CREATED_TOOLING_ISSUE line" $? "out=$out"
create_line=$(grep -n '"issue", "create"' "$LOG" | head -1)
[[ "$create_line" == *'"--repo", "cfg-is/cfgms-tooling"'* ]]
check "the issue-create call targets --repo cfg-is/cfgms-tooling" $? "$create_line"
[[ "$create_line" == *"GH_REPO=<unset>"* ]]
check "GH_REPO is unset for the gh calls" $? "$create_line"
! grep -q 'GH_REPO=cfg-is' "$LOG"
check "no gh call sees the caller's GH_REPO" $? "$(calls)"
! grep -q 'GH_HOST=ghe' "$LOG" && ! grep -q 'GH_ENTERPRISE_TOKEN=<set>' "$LOG"
check "no gh call sees GH_HOST or GH_ENTERPRISE_TOKEN" $? "$(calls)"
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

echo "== reader: one read, no symbolic link on the way =="
READER="$R/.claude/tooling/scripts/lib/strict-body-read.py"
RS="$TMP/rscratch"; mkdir -p "$RS/sub" "$TMP/rout"; write_body "$RS/sub/b.md"; write_body "$TMP/rout/b.md"
ln -s "$TMP/rout" "$RS/link"; ln -s "$TMP/rout/b.md" "$RS/flink.md"; mkfifo "$RS/fifo.md"
reader() { : > "$TMP/rdst"; python3 -I "$READER" t "$RS" "$1" "$TMP/rdst" 65536 "$1" 2>&1; }
rc=0; out=$(reader sub/b.md) || rc=$?
cmp -s "$TMP/rdst" "$RS/sub/b.md"
check "reader copies a file in a real sub folder byte for byte" $? "rc=$rc out=$out"
rc=0; out=$(reader link/b.md) || rc=$?
[[ $rc -ne 0 && "$out" == *"symbolic link"* && ! -s "$TMP/rdst" ]]
check "reader refuses a folder on the way that is a symlink (swap after resolve)" $? "rc=$rc out=$out"
rc=0; out=$(reader flink.md) || rc=$?
[[ $rc -ne 0 && "$out" == *"symbolic link"* && ! -s "$TMP/rdst" ]]
check "reader refuses a final symlink (swap after resolve)" $? "rc=$rc out=$out"
rc=0; out=$(reader sub/../sub/b.md) || rc=$?
[[ $rc -ne 0 && "$out" == *"unexpected path"* ]]
check "reader refuses '..' in the relative path" $? "rc=$rc out=$out"
rc=0; out=$(reader "$RS/sub/b.md") || rc=$?
[[ $rc -ne 0 && "$out" == *"unexpected path"* ]]
check "reader refuses an absolute path (outside the scratch walk)" $? "rc=$rc out=$out"
rc=0; out=$(timeout 10 python3 -I "$READER" t "$RS" fifo.md "$TMP/rdst" 65536 fifo.md 2>&1) || rc=$?
[[ $rc -eq 1 && "$out" == *"not a regular file"* ]]
check "reader refuses a FIFO without waiting on it" $? "rc=$rc out=$out"
# The walk needs truthy O_DIRECTORY and O_NOFOLLOW (and dir_fd opens). Run the reader
# with each flag removed or set to 0, as a host without it would have it: it must
# refuse plainly and copy nothing, never fall back to a following open.
cat > "$TMP/noflag.py" <<'EOF'
import os, runpy, sys
flag, how, reader = sys.argv[1], sys.argv[2], sys.argv[3]
if how == "zero":
    setattr(os, flag, 0)
else:
    delattr(os, flag)
sys.argv = [reader] + sys.argv[4:]
runpy.run_path(reader, run_name="__main__")
EOF
for flag in O_DIRECTORY O_NOFOLLOW; do
  for how in zero missing; do
    : > "$TMP/rdst"; rc=0
    out=$(python3 -I "$TMP/noflag.py" "$flag" "$how" "$READER" t "$RS" sub/b.md "$TMP/rdst" 65536 sub/b.md 2>&1) || rc=$?
    [[ $rc -eq 1 && "$out" == *"cannot open files without following symbolic links"* && ! -s "$TMP/rdst" ]]
    check "reader refuses when $flag is $how" $? "rc=$rc out=$out"
  done
done

echo "== private copy: what is checked is what is published =="
orig_sum=$(sha256sum < "$BODY" | cut -d' ' -f1)
cp "$BODY" "$SCR/swap.md"
reset; export FAKE_SWAP_FILE="$SCR/swap.md"; rc=0
out=$(run create-tooling-issue "title" "$SCR/swap.md") || rc=$?
check "create-tooling-issue with a swap after the checks succeeds" "$rc" "rc=$rc out=$out"
gp=$(cat "$STATE/gh_body_path" 2>/dev/null)
[[ -n "$gp" && "$gp" != "$SCR"* && "$gp" != "$R"* ]]
check "gh gets a body path outside the repo (the private copy)" $? "path=$gp"
[[ "$(cat "$STATE/gh_body_mode" 2>/dev/null)" == "0o600" ]]
check "the private copy has mode 600" $? "mode=$(cat "$STATE/gh_body_mode" 2>/dev/null)"
[[ "$(sha256sum < "$STATE/gh_body_content" | cut -d' ' -f1)" == "$orig_sum" ]]
check "published content is the checked content, not the swapped file" $? "$(cat "$STATE/gh_body_content")"
grep -q 'swapped after the checks' "$SCR/swap.md"
check "(the scratch file really was swapped)" $? ""
[[ -n "$gp" && ! -e "$gp" ]]
check "the private copy is removed on exit" $? "path=$gp"
cp "$BODY" "$SCR/swap.md"
reset; export FAKE_SWAP_FILE="$SCR/swap.md"; rc=0
out=$(run file-fix "Fix: s" "$SCR/swap.md") || rc=$?
check "file-fix with a swap after the checks succeeds" "$rc" "rc=$rc out=$out"
pp=$(cat "$STATE/pq_body_path" 2>/dev/null)
[[ -n "$pp" && "$pp" != "$SCR"* && "$pp" != "$R"* ]]
check "file-fix hands create-fix-issue the private copy" $? "path=$pp"
[[ "$(cat "$STATE/pq_body_mode" 2>/dev/null)" == "600" ]]
check "file-fix private copy has mode 600" $? "mode=$(cat "$STATE/pq_body_mode" 2>/dev/null)"
[[ "$(sha256sum < "$STATE/pq_body_content" | cut -d' ' -f1)" == "$orig_sum" ]]
check "file-fix publishes the checked content, not the swapped file" $? "$(cat "$STATE/pq_body_content")"
[[ -n "$pp" && ! -e "$pp" ]]
check "file-fix removes the private copy on exit" $? "path=$pp"
{ write_body /dev/stdout; printf '\nnote: %s\n' "AK""IA$(printf 'Z%.0s' {1..16})"; } > "$SCR/secret2.md"
for case_ in "big.md:create-tooling-issue" "secret2.md:create-tooling-issue" "body.md:create-tooling-issue" \
             "secret2.md:file-fix" "body.md:file-fix"; do
  f="${case_%%:*}"; verb="${case_#*:}"
  rm -rf "$TMP/tmpd"; mkdir -p "$TMP/tmpd"
  reset; rc=0; out=$(TMPDIR="$TMP/tmpd" bash "$HELPER" "$verb" "title" "$SCR/$f" 2>&1) || rc=$?
  [[ -z "$(ls -A "$TMP/tmpd")" ]]
  check "no private copy left in the temp dir ($verb $f, rc=$rc)" $? "$(ls -A "$TMP/tmpd")"
done

echo "== CFGMS_AUTONOMOUS=true =="
reset; rc=0; out=$(CFGMS_AUTONOMOUS=true bash "$HELPER" create-tooling-issue "title" "$BODY" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"CFGMS_AUTONOMOUS"* ]]
check "create-tooling-issue refused when CFGMS_AUTONOMOUS=true" $? "rc=$rc calls=$(calls) out=$out"
reset; rc=0; out=$(CFGMS_AUTONOMOUS=true bash "$HELPER" file-fix "title" "$BODY" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"CFGMS_AUTONOMOUS"* ]]
check "file-fix refused when CFGMS_AUTONOMOUS=true" $? "rc=$rc calls=$(calls) out=$out"
for v in true TRUE 1 yes YES on x; do
  reset; rc=0; out=$(CFGMS_AUTONOMOUS="$v" bash "$HELPER" create-tooling-issue "title" "$BODY" 2>&1) || rc=$?
  [[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"CFGMS_AUTONOMOUS"* ]]
  check "CFGMS_AUTONOMOUS=$v: refused" $? "rc=$rc calls=$(calls) out=$out"
done
for v in "" 0 false FALSE no No; do
  reset; rc=0; out=$(CFGMS_AUTONOMOUS="$v" bash "$HELPER" create-tooling-issue "title" "$BODY" 2>&1) || rc=$?
  check "CFGMS_AUTONOMOUS='$v': runs" "$rc" "rc=$rc out=$out"
done

echo "== create-tooling-issue: lock failure =="
reset; export FAKE_LOCK_FAILS=1; rc=0
t0=$(date +%s); out=$(run create-tooling-issue "title" "$BODY") || rc=$?; t1=$(date +%s)
check "one lock failure: retried and succeeds" "$rc" "rc=$rc out=$out"
[[ "$(grep -c lockLockable "$LOG")" -eq 2 ]]
check "one lock failure: exactly two lock calls" $? "$(calls)"
[[ $((t1 - t0)) -ge 2 ]]
check "one lock failure: waits at least 2 s before the retry" $? "elapsed=$((t1 - t0))s"
reset; export FAKE_LOCK_FAILS=5; rc=0
out=$(run create-tooling-issue "title" "$BODY") || rc=$?
[[ $rc -ne 0 ]]; check "two lock failures: exits non-zero" $? "rc=$rc"
[[ "$out" == *"cfg-is/cfgms-tooling#77"* && "$out" == *"UNLOCKED"* ]]
check "two lock failures: names issue 77 and says it is UNLOCKED" $? "$out"
[[ "$out" != *"CREATED_TOOLING_ISSUE"* ]]
check "two lock failures: no CREATED_TOOLING_ISSUE line" $? "$out"
[[ "$(grep -c lockLockable "$LOG")" -eq 2 ]]
check "two lock failures: retried once, not more" $? "$(calls)"
reset; export FAKE_EMPTY_NODE=1; rc=0
out=$(run create-tooling-issue "title" "$BODY") || rc=$?
[[ $rc -ne 0 && "$out" == *"UNLOCKED"* ]] && ! grep -q lockLockable "$LOG"
check "empty node id: no lock call with an empty id; reported UNLOCKED" $? "rc=$rc calls=$(calls) out=$out"

url_refused() { # <desc> <gh create output>
  reset; export FAKE_CREATE_OUTPUT="$2"; local rc=0 out
  out=$(run create-tooling-issue "title" "$BODY") || rc=$?
  if [[ $rc -ne 0 && "$out" != *"CREATED_TOOLING_ISSUE"* ]] && ! grep -q lockLockable "$LOG"; then ok "$1"
  else bad "$1" "rc=$rc out=$out"; fi
}
url_refused "a created URL of another repo is refused, nothing locked" "https://github.com/cfg-is/cfgms/issues/77"
url_refused "URL with a prefix before https:// is refused (anchored ^)" "x https://github.com/cfg-is/cfgms-tooling/issues/77"
url_refused "URL with a suffix after the number is refused (anchored \$)" "https://github.com/cfg-is/cfgms-tooling/issues/77x"
url_refused "URL of a look-alike repo is refused" "https://github.com/cfg-is/cfgms-tooling-x/issues/77"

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
refuse_fix "symlink body file" "title" "$SCR/link.md"
refuse_fix "body outside scratch" "title" "$TMP/outside/b.md"
refuse_fix "title with a newline" $'a\nb' "$BODY"
refuse_fix "title with U+202E" "a$(printf '\xe2\x80\xae')b" "$BODY"
for marker in '<!-- cap: cms -->' '<!--cap:bogus-->' '<!--  CAP : x -->'; do
  { write_body /dev/stdout; printf '\n%s\n' "$marker"; } > "$SCR/marker.md"
  refuse_fix "body with cap marker: $marker" "title" "$SCR/marker.md"
done

echo "== file-fix: validation always runs =="
cat > "$SCR/bad.md" <<'EOF'
## Goal
A fix.

## Dependencies
Story A must merge first.

## Files In Scope
- `scripts/pipeline-helper.sh`
EOF
reset; rc=0; out=$(run file-fix "title" "$SCR/bad.md") || rc=$?
[[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"dependency gate would be DROPPED"* ]]
check "invalid body: refused, no issue, no board item" $? "rc=$rc calls=$(calls) out=$out"
[[ "$out" != *"--skip-validation"* ]]
check "invalid body: no '--skip-validation' override hint" $? "$out"
out=$(bash "$HELPER" validate-story-body "$SCR/bad.md" 2>&1)
[[ "$out" == *"(re-run with --skip-validation to override)"* ]]
check "validate-story-body alone still prints its hint" $? "$out"

R5="$TMP/repo5"; make_repo "$R5"; rm -f "$R5/.claude/tooling/scripts/po-cycle-preflight.py"
write_body "$R5/.pipeline-scratch/b.md"
reset; rc=0; out=$(bash "$R5/.claude/tooling/scripts/pipeline-helper.sh" file-fix "title" "$R5/.pipeline-scratch/b.md" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls
check "parser missing: refused (no silent skip of validation)" $? "rc=$rc calls=$(calls) out=$out"

echo "== file-fix: same calls as create-fix-issue =="
reset; rc=0; ref_out=$(run create-fix-issue "Fix: x" "$BODY" --cap cms,twin) || rc=$?
check "reference create-fix-issue run succeeds" "$rc" "rc=$rc out=$ref_out"
ref_calls=$(calls)
reset; rc=0; out=$(GH_HOST=ghe.example.test run file-fix "Fix: x" "$BODY" --cap cms --cap twin) || rc=$?
check "file-fix succeeds" "$rc" "rc=$rc out=$out"
ff_calls=$(calls)
[[ "$ff_calls" == "$ref_calls" ]]
check "file-fix makes exactly the calls create-fix-issue makes" $? "$(diff <(echo "$ref_calls") <(echo "$ff_calls"))"
[[ "$(printf '%s\n' "$out" | grep '^CREATED_ISSUE:')" == "CREATED_ISSUE:PVTI_fakeitem0001:#555" ]]
check "prints CREATED_ISSUE:<item>:#N" $? "$out"
grep -q "^project-queue create-draft 0 Fix: x " "$LOG"
check "board item created by create-draft (Status=Draft), epic 0" $? "$ff_calls"
grep -q '^project-queue materialize PVTI_fakeitem0001$' "$LOG"
check "draft materialized (convert + lock in project-queue materialize)" $? "$ff_calls"
grep -q '"--add-label", "internal,story,cap:cms,cap:twin"' "$LOG"
check "labels internal,story + cap tags" $? "$ff_calls"
grep -q '"repos/cfg-is/cfgms/issues/555/labels", "-f", "labels\[\]=bug"' "$LOG"
check "bug label applied" $? "$ff_calls"

reset; rc=0; out=$(run file-fix "Fix: y" "$BODY") || rc=$?
check "file-fix with no --cap succeeds" "$rc" "rc=$rc out=$out"

echo "== shared path: label failure after materialize names the issue =="
# create-fix-issue (no --cap) on a body whose marker names an unknown tag:
# materialize-issue reads the marker back from the issue body, the label
# call is rejected, and the error must name the issue that now exists.
{ write_body /dev/stdout; printf '\n<!-- cap: bogus -->\n'; } > "$SCR/marker.md"
reset; export FAKE_ISSUE_BODY="$(cat "$SCR/marker.md")"; rc=0
out=$(run create-fix-issue "Fix: z" "$SCR/marker.md") || rc=$?
[[ $rc -ne 0 && "$out" == *"issue #555 exists"* ]]
check "label failure: exits non-zero and names issue #555" $? "rc=$rc out=$out"
grep -q '"--add-label", "internal,story,cap:bogus"' "$LOG"
check "label failure: the rejected label call happened after materialize" $? "$(calls)"

echo "== file-fix: a '## Protected Paths' section is refused =="
# The section lets an owner run change protected paths; file-fix is allowed
# without a prompt, so it must refuse every heading form the owner run reads.
pp_body() { # pp_body <path> <section text, printf format>
  # Not `{ write_body /dev/stdout; ...; } > file`: cat > /dev/stdout reopens
  # the file at offset 0, so the later text would overwrite the body.
  write_body "$TMP/pp-base.md"
  { cat "$TMP/pp-base.md"; printf '\n'; printf "$2"; } > "$1"
}
PP_VARIANTS=(
  'plain|## Protected Paths\n- `.claude/agents/techlead.md`\n'
  'lower case|## protected paths\n- `.claude/agents/techlead.md`\n'
  'upper case + colon|## PROTECTED PATHS:\n- `.claude/agents/techlead.md`\n'
  'extra spaces|##    Protected Paths   \n- `.claude/agents/techlead.md`\n'
  'tab after ##|##\tProtected Paths\n- `.claude/agents/techlead.md`\n'
  'decorated (2)|## Protected Paths (2)\n- `.claude/agents/techlead.md`\n'
  'decorated dash|## Protected Paths — founder release\n- `.claude/agents/techlead.md`\n'
  'empty section|## Protected Paths\n'
  'inside a code fence|```\n## Protected Paths\n- `.claude/agents/techlead.md`\n```\n'
  'CRLF line ends|## Protected Paths\r\n- `.claude/agents/techlead.md`\r\n'
  'CR only line ends|\r## Protected Paths\r- `.claude/agents/techlead.md`\r'
  'first section|'
)
i=0
for v in "${PP_VARIANTS[@]}"; do
  i=$((i + 1)); desc="${v%%|*}"; sec="${v#*|}"
  f="$SCR/pp$i.md"
  if [[ "$desc" == "first section" ]]; then
    write_body "$TMP/rest.md"
    { printf '## Protected Paths\n- `.claude/agents/techlead.md`\n\n'; cat "$TMP/rest.md"; } > "$f"
  else
    pp_body "$f" "$sec"
  fi
  reset; rc=0; out=$(run file-fix "Fix: pp" "$f") || rc=$?
  if [[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"Protected Paths"* && "$out" == *"file-fix-protected"* ]]; then
    ok "file-fix refuses Protected Paths ($desc), names file-fix-protected"
  else
    bad "file-fix refuses Protected Paths ($desc), names file-fix-protected" "rc=$rc calls=$(calls | tr '\n' ' ') out=$out"
  fi
  # The owner run's reader must find the section too: a refusal here is not
  # a stricter rule than the owner run, it is the same one.
  PF="$SRC/po-cycle-preflight.py" python3 -I - "$f" <<'EOF'
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("pf", os.environ["PF"])
pf = importlib.util.module_from_spec(spec); spec.loader.exec_module(pf)
body = open(sys.argv[1], encoding="utf-8").read().replace("\r\n", "\n")
sys.exit(0 if pf.extract_section(body, "Protected Paths") is not None else 1)
EOF
  check "owner-run reader (extract_section) also reads it ($desc)" $? "$f"
done

# Headings the owner run does NOT read are not refused.
for v in '### heading|### Protected Paths\n- `.claude/agents/techlead.md`\n' \
         'other section name|## Protected Paths Notes\nsome notes\n' \
         'words in prose|The protected paths are unchanged.\n'; do
  desc="${v%%|*}"; pp_body "$SCR/ppok.md" "${v#*|}"
  reset; rc=0; out=$(run file-fix "Fix: ok" "$SCR/ppok.md") || rc=$?
  check "file-fix files a body the owner run reads no section in ($desc)" "$rc" "rc=$rc out=$out"
  PF="$SRC/po-cycle-preflight.py" python3 -I - "$SCR/ppok.md" <<'EOF'
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("pf", os.environ["PF"])
pf = importlib.util.module_from_spec(spec); spec.loader.exec_module(pf)
sys.exit(0 if pf.extract_section(open(sys.argv[1]).read(), "Protected Paths") is None else 1)
EOF
  check "owner-run reader finds no section either ($desc)" $? ""
done

# A heading hidden by a character that a later layer can drop or fold.
for v in 'zero-width space in the name|## Prot\xe2\x80\x8bected Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'BOM before the heading|\xef\xbb\xbf## Protected Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'soft hyphen in the name|## Pro\xc2\xadtected Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'fullwidth letter (NFKC)|## \xef\xbc\xb0rotected Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'fullwidth number signs (NFKC)|\xef\xbc\x83\xef\xbc\x83 Protected Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'zero-width space + fullwidth letter|## \xef\xbc\xb0rot\xe2\x80\x8bected Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'left-to-right mark in the name|## Prote\xe2\x80\x8ected Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'invisible times (U+2062) in the name|## Prote\xe2\x81\xa2cted Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'C1 control (U+0085) in the name|## Prote\xc2\x85cted Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'C1 control (U+009F) in the name|## Prote\xc2\x9fcted Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'variation selector in the name|## Prote\xef\xb8\x8fcted Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'combining grapheme joiner in the name|## Prote\xcd\x8fcted Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'hangul filler in the name|## Prote\xe3\x85\xa4cted Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'U+2028 as the line end before the heading|x\xe2\x80\xa8## Protected Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'U+0085 as the line end before the heading|x\xc2\x85## Protected Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'left-to-right mark + fullwidth letter|## \xef\xbc\xb0rote\xe2\x80\x8ected Paths\n- `.claude/agents/techlead.md`\n|file-fix-protected' \
         'NUL in the name|## Prot\x00ected Paths\n- `.claude/agents/techlead.md`\n|control character' \
         'NUL before the heading|\x00## Protected Paths\n- `.claude/agents/techlead.md`\n|control character' \
         'NUL with no heading|some\x00text\n|control character' \
         'escape character|some\x1btext\n|control character' \
         'DEL character|some\x7ftext\n|control character'; do
  desc="${v%%|*}"; rest="${v#*|}"; want="${rest##*|}"; sec="${rest%|*}"
  pp_body "$SCR/pphid.md" "$sec"
  reset; rc=0; out=$(run file-fix "Fix: pp" "$SCR/pphid.md") || rc=$?
  if [[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"$want"* ]]; then ok "file-fix refuses a hidden heading or control character ($desc)"
  else bad "file-fix refuses a hidden heading or control character ($desc)" "rc=$rc calls=$(calls | tr '\n' ' ') out=$out"; fi
done
pp_body "$SCR/ppemoji.md" '## Notes\nA flag \xf0\x9f\x8f\xb3\xef\xb8\x8f\xe2\x80\x8d\xf0\x9f\x8c\x88 and a mark \xe2\x80\x8e here.\n'
reset; rc=0; out=$(run file-fix "Fix: ok" "$SCR/ppemoji.md") || rc=$?
check "file-fix files a body with emoji joiners and a direction mark (no section)" "$rc" "rc=$rc out=$out"
pp_body "$SCR/pptab.md" '## Notes\n\tindented with a tab\r\n'
reset; rc=0; out=$(run file-fix "Fix: ok" "$SCR/pptab.md") || rc=$?
check "file-fix files a body with a tab and a CRLF (not control characters here)" "$rc" "rc=$rc out=$out"

R6="$TMP/repo6"; make_repo "$R6"; rm -f "$R6/.claude/tooling/scripts/lib/strict-protected-paths.py"
pp_body "$R6/.pipeline-scratch/b.md" '## Goal2\nnone\n'
reset; rc=0; out=$(bash "$R6/.claude/tooling/scripts/pipeline-helper.sh" file-fix "Fix: x" "$R6/.pipeline-scratch/b.md" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls
check "file-fix: section check cannot run -> refused (fails closed)" $? "rc=$rc calls=$(calls) out=$out"

echo "== file-fix-protected: the explicit path for a Protected Paths body =="
pp_body "$SCR/ppgood.md" '## Protected Paths\n- `.claude/agents/techlead.md` — the founder released it\n- `go.mod`\n'
reset; rc=0; ref_out=$(run create-fix-issue "Fix: p" "$SCR/ppgood.md" --cap cms) || rc=$?
ref_calls=$(calls)
reset; rc=0; out=$(run file-fix-protected "Fix: p" "$SCR/ppgood.md" --cap cms) || rc=$?
check "file-fix-protected files a body with the section" "$rc" "rc=$rc out=$out"
[[ "$(calls)" == "$ref_calls" ]]
check "file-fix-protected makes exactly the calls create-fix-issue makes" $? "$(diff <(echo "$ref_calls") <(calls))"
[[ "$(printf '%s\n' "$out" | grep '^PROTECTED_PATHS:')" == $'PROTECTED_PATHS:#555:.claude/agents/techlead.md\nPROTECTED_PATHS:#555:go.mod' ]]
check "file-fix-protected prints PROTECTED_PATHS:#N:<path> per path" $? "$out"
grep -q '## Protected Paths' "$STATE/pq_body_content"
check "file-fix-protected publishes the section unchanged" $? "$(cat "$STATE/pq_body_content")"

refuse_ffp() { # <desc> <expected text> args...
  local desc="$1" want="$2"; shift 2
  reset
  local out rc=0
  out=$(run file-fix-protected "$@") || rc=$?
  if [[ $rc -ne 0 ]] && no_calls && [[ "$out" == *"$want"* ]]; then ok "$desc"
  else bad "$desc" "rc=$rc calls=$(calls | tr '\n' ' ') out=$out"; fi
}
refuse_ffp "file-fix-protected: body without the section is refused" "no \`## Protected Paths\` section" "Fix: p" "$BODY"
pp_body "$SCR/ppglob.md" '## Protected Paths\n- `.claude/agents/*.md`\n'
refuse_ffp "file-fix-protected: a glob is refused" "is a glob" "Fix: p" "$SCR/ppglob.md"
pp_body "$SCR/ppdir.md" '## Protected Paths\n- `.claude/agents/`\n'
refuse_ffp "file-fix-protected: a directory is refused" "is a directory" "Fix: p" "$SCR/ppdir.md"
pp_body "$SCR/ppdot.md" '## Protected Paths\n- `scripts/../.claude/settings.json`\n'
refuse_ffp "file-fix-protected: a '..' component is refused" "'..' component" "Fix: p" "$SCR/ppdot.md"
pp_body "$SCR/ppabs.md" '## Protected Paths\n- `/etc/passwd.md`\n'
refuse_ffp "file-fix-protected: an absolute path is refused" "not a plain repository-relative path" "Fix: p" "$SCR/ppabs.md"
pp_body "$SCR/ppbs.md" '## Protected Paths\n- `.claude\\agents\\techlead.md`\n'
refuse_ffp "file-fix-protected: a backslash path is refused" "not a plain repository-relative path" "Fix: p" "$SCR/ppbs.md"
pp_body "$SCR/ppnoext.md" '## Protected Paths\n- `some/unknownname`\n'
refuse_ffp "file-fix-protected: a path the section parser does not read is refused" "is not read by the section parser" "Fix: p" "$SCR/ppnoext.md"
pp_body "$SCR/ppnul.md" '## Protected Paths\n- `go.mod`\n\x00\n'
refuse_ffp "file-fix-protected: a NUL is refused" "control character" "Fix: p" "$SCR/ppnul.md"
pp_body "$SCR/ppprose.md" '## Protected Paths\nall of .claude\n'
refuse_ffp "file-fix-protected: prose in the section is refused" "not one list item" "Fix: p" "$SCR/ppprose.md"
pp_body "$SCR/pptwo.md" '## Protected Paths\n- `go.mod`\n\n```\n## Protected Paths\n- `go.sum`\n```\n'
refuse_ffp "file-fix-protected: two section headings are refused" "headings" "Fix: p" "$SCR/pptwo.md"
refuse_ffp "file-fix-protected: --pin is refused" "argument not allowed: --pin" "deps: p" "$SCR/ppgood.md" --pin
refuse_ffp "file-fix-protected: --defer is refused" "argument not allowed: --defer" "Fix: p" "$SCR/ppgood.md" --defer
refuse_ffp "file-fix-protected: --skip-validation is refused" "argument not allowed" "Fix: p" "$SCR/ppgood.md" --skip-validation
refuse_ffp "file-fix-protected: body outside scratch is refused" "refused" "Fix: p" "$TMP/outside/b.md"
{ cat "$SCR/ppgood.md"; printf '\n<!-- cap: cms -->\n'; } > "$SCR/ppcap.md"
refuse_ffp "file-fix-protected: cap marker is refused" "cap: -->" "Fix: p" "$SCR/ppcap.md"
{ cat "$SCR/ppgood.md"; printf '\nghp_%s\n' "$(printf 'a%.0s' {1..36})"; } > "$SCR/ppsecret.md"
refuse_ffp "file-fix-protected: token shape is refused" "secret rule" "Fix: p" "$SCR/ppsecret.md"
reset; rc=0; out=$(CFGMS_AUTONOMOUS=true bash "$HELPER" file-fix-protected "Fix: p" "$SCR/ppgood.md" 2>&1) || rc=$?
[[ $rc -ne 0 ]] && no_calls
check "file-fix-protected refused when CFGMS_AUTONOMOUS=true" $? "rc=$rc calls=$(calls) out=$out"
cat > "$SCR/ppbad.md" <<'EOF'
## Goal
A fix.

## Dependencies
Story A must merge first.

## Files In Scope
- `scripts/pipeline-helper.sh`

## Protected Paths
- `go.mod`
EOF
refuse_ffp "file-fix-protected: validation always runs" "dependency gate would be DROPPED" "Fix: p" "$SCR/ppbad.md"

echo "== Protected Paths approval records (file-fix-protected, approve-protected, protected-status) =="
# sec_hash <body file> [title]: the hash the owner start compares, from the
# module the reader uses (the fake gh title is "Fix: p").
sec_hash() {
  FSM="$SRC/fsm" python3 -I - "$1" "${2-Fix: p}" <<'EOF'
import os, sys
sys.dont_write_bytecode = True
sys.path.insert(0, os.environ["FSM"])
import outputs, protected_approval as PA
print(PA.approval_hash(sys.argv[2], open(sys.argv[1], encoding="utf-8").read(), outputs._preflight()))
EOF
}
# issue_json <body file> <out file>: what `gh issue view --json title,body` prints
issue_json() {
  python3 -I -c 'import json, sys; json.dump({"title": "Fix: p", "body": open(sys.argv[1]).read()}, open(sys.argv[2], "w"))' "$1" "$2"
}
rec_field() { # rec_field <record file> <key | __keys__>: the value as JSON
  python3 -I -c '
import json, sys
r = json.load(open(sys.argv[1]))
print(json.dumps(sorted(r) if sys.argv[2] == "__keys__" else r[sys.argv[2]]))' "$1" "$2"
}
rm -rf "$TMP/approvals"
reset; rc=0; out=$(run file-fix-protected "Fix: p" "$SCR/ppgood.md") || rc=$?
REC="$APPROVALS/555.json"
[[ $rc -eq 0 && ! -e "$REC" && ! -e "$APPROVALS" && "$out" != *"APPROVAL_RECORD:"* ]]
check "file-fix-protected writes no approval record (#555): protected-judge writes it" $? "rc=$rc out=$out"
[[ "$(printf '%s\n' "$out" | grep '^PROTECTED_APPROVAL:')" == "PROTECTED_APPROVAL:#555:pending: run pipeline-helper.sh protected-judge 555" ]]
check "file-fix-protected prints PROTECTED_APPROVAL:#555:pending and names protected-judge" $? "$out"
rm -rf "$TMP/approvals"
reset; rc=0; out=$(run file-fix "Fix: plain" "$BODY") || rc=$?
[[ $rc -eq 0 && ! -e "$APPROVALS" && "$out" != *"PROTECTED_APPROVAL:"* ]]
check "file-fix writes no approval record and prints no PROTECTED_APPROVAL line" $? "rc=$rc out=$out"
reset; rc=0; out=$(run file-fix-protected "Fix: p" "$SCR/ppglob.md") || rc=$?
[[ $rc -ne 0 && ! -e "$APPROVALS" && "$out" != *"PROTECTED_APPROVAL:"* ]]
check "file-fix-protected that refuses writes no record and prints no pending line" $? "rc=$rc"
rm -rf "$TMP/approvals"

# approve-protected: the live body comes from gh issue view (FAKE_ISSUE_BODY)
approve() { # approve <body file> [args...]: sets out and rc
  reset; export FAKE_ISSUE_BODY="$(cat "$1")"; shift; rc=0
  out=$(run approve-protected "$@") || rc=$?
}
H="$(sec_hash "$SCR/ppgood.md")"
approve "$SCR/ppgood.md" 42 "$H"
REC="$APPROVALS/42.json"
[[ $rc -eq 0 && -f "$REC" && "$out" == *$'APPROVED:#42:.claude/agents/techlead.md\nAPPROVED:#42:go.mod'* ]]
check "approve-protected prints the paths and writes the record" $? "rc=$rc out=$out"
grep -q '"issue", "view", "42", "--repo", "cfg-is/cfgms", "--json", "title,body"' "$LOG"
check "approve-protected reads the live title and body of cfg-is/cfgms#42 in one call" $? "$(calls)"
[[ "$(rec_field "$REC" sha256)" == "\"$(sec_hash "$SCR/ppgood.md")\"" && "$(stat -c '%a' "$REC")" == 600 ]]
check "approve-protected: record hash is the section's, mode 600" $? "$(cat "$REC")"
[[ "$(stat -c '%a' "$APPROVALS")" == 700 && -z "$(find "$APPROVALS" -name '.*.tmp' 2>/dev/null)" ]]
check "approval directory mode 700, no temp file left" $? "$(ls -la "$APPROVALS" 2>&1)"
refuse_ap() { # <desc> <expected text> <body file> [args...]
  local desc="$1" want="$2"; shift 2
  rm -rf "$TMP/approvals"
  approve "$@"
  if [[ $rc -ne 0 && ! -e "$APPROVALS" && "$out" == *"$want"* ]]; then ok "$desc"
  else bad "$desc" "rc=$rc out=$out"; fi
}
refuse_ap "approve-protected refuses a glob (no record)" "is a glob" "$SCR/ppglob.md" 42 "$H"
refuse_ap "approve-protected refuses a directory (no record)" "is a directory" "$SCR/ppdir.md" 42 "$H"
pp_body "$SCR/ppesc.md" '## Protected Paths\n- `go.mod`\n\x1b[2K\n'
refuse_ap "approve-protected refuses a control character (no record)" "control character" "$SCR/ppesc.md" 42 "$H"
refuse_ap "approve-protected refuses a body without the section (no record)" "no \`## Protected Paths\` section" "$BODY" 42 "$H"
refuse_ap "approve-protected refuses two section headings (no record)" "headings" "$SCR/pptwo.md" 42 "$H"
AP_ARGS="needs one issue number and the full body hash (64 lowercase hex characters)"
refuse_ap "approve-protected refuses a missing issue number" "$AP_ARGS" "$SCR/ppgood.md"
refuse_ap "approve-protected refuses a missing hash" "$AP_ARGS" "$SCR/ppgood.md" 42
refuse_ap "approve-protected refuses a non-number" "$AP_ARGS" "$SCR/ppgood.md" "42;x" "$H"
refuse_ap "approve-protected refuses a third argument" "$AP_ARGS" "$SCR/ppgood.md" 42 "$H" 43
refuse_ap "approve-protected refuses issue 0" "$AP_ARGS" "$SCR/ppgood.md" 0 "$H"
refuse_ap "approve-protected refuses a short hash" "$AP_ARGS" "$SCR/ppgood.md" 42 "${H:0:63}"
refuse_ap "approve-protected refuses the 12-character prefix (no record)" "$AP_ARGS" "$SCR/ppgood.md" 42 "${H:0:12}"
refuse_ap "approve-protected refuses a long hash" "$AP_ARGS" "$SCR/ppgood.md" 42 "${H}0"
refuse_ap "approve-protected refuses an upper-case hash" "$AP_ARGS" "$SCR/ppgood.md" 42 "$(printf '%s' "$H" | tr a-f A-F)"
# hash binding: the hash of another section text is refused, nothing written
sed 's/`go.mod`/`go.sum`/' "$SCR/ppgood.md" > "$SCR/ppother.md"
H_OTHER="$(sec_hash "$SCR/ppother.md")"
refuse_ap "approve-protected refuses the hash of another section (no record)" "does not match hash ${H_OTHER}" \
  "$SCR/ppgood.md" 42 "$H_OTHER"
refuse_ap "approve-protected refuses a made-up hash (no record)" "hash_mismatch" "$SCR/ppgood.md" 42 "$(printf '0%.0s' {1..64})"
# paths are ASCII only; refusals print escaped text, never a raw character
pp_body "$SCR/ppuni.md" '## Protected Paths\n- `go.mod`\n- `docs/a\xe2\x80\xaeb.md`\n'
refuse_ap "approve-protected refuses a path that is not ASCII (no record)" "not printable ASCII" "$SCR/ppuni.md" 42 "$H"
[[ "$out" == *"docs/a"'\'"u202eb.md"* && "$out" != *$'\xe2\x80\xae'* ]]
check "approve-protected prints the non-ASCII path escaped" $? "out=$out"
pp_body "$SCR/ppnbsp.md" '## Protected Paths\n- `go\xc2\xa0mod.md`\n'
refuse_ap "approve-protected refuses a no-break space in a path (no record)" "not printable ASCII" "$SCR/ppnbsp.md" 42 "$H"
rm -rf "$TMP/approvals"
reset; export FAKE_ISSUE_BODY="$(cat "$SCR/ppgood.md")"; rc=0
out=$(CFGMS_AUTONOMOUS=true bash "$HELPER" approve-protected 42 "$H" 2>&1) || rc=$?
[[ $rc -ne 0 && ! -e "$APPROVALS" && "$out" == *"CFGMS_AUTONOMOUS"* ]] && no_calls
check "approve-protected refused when CFGMS_AUTONOMOUS=true (no gh call, no record)" $? "rc=$rc calls=$(calls) out=$out"
# the Python write entry itself: refuses under CFGMS_AUTONOMOUS and needs the hash
PA_LIB="$SRC/lib/protected-approval.py"
issue_json "$SCR/ppgood.md" "$SCR/ppgood.json"
rc=0; out=$(CFGMS_AUTONOMOUS=true python3 -I "$PA_LIB" write cfg-is/cfgms 42 "$SCR/ppgood.json" "$H" 2>&1) || rc=$?
[[ $rc -eq 6 && ! -e "$APPROVALS" && "$out" == *"CFGMS_AUTONOMOUS"* ]]
check "protected-approval.py write refuses when CFGMS_AUTONOMOUS=true (no record)" $? "rc=$rc out=$out"
rc=0; out=$(CFGMS_AUTONOMOUS=1 python3 -I "$PA_LIB" write cfg-is/cfgms 42 "$SCR/ppgood.json" "$H" 2>&1) || rc=$?
[[ $rc -eq 6 && ! -e "$APPROVALS" ]]
check "protected-approval.py write refuses when CFGMS_AUTONOMOUS=1 (no record)" $? "rc=$rc out=$out"
rc=0; out=$(python3 -I "$PA_LIB" write cfg-is/cfgms 42 "$SCR/ppgood.json" 2>&1) || rc=$?
[[ $rc -ne 0 && ! -e "$APPROVALS" && "$out" == *"usage"* ]]
check "protected-approval.py write without the hash argument is refused (no record)" $? "rc=$rc out=$out"
rc=0; out=$(CFGMS_AUTONOMOUS=false python3 -I "$PA_LIB" write cfg-is/cfgms 42 "$SCR/ppgood.json" "$H" 2>&1) || rc=$?
[[ $rc -eq 0 && -f "$APPROVALS/42.json" ]]
check "protected-approval.py write with the hash and CFGMS_AUTONOMOUS=false writes the record" $? "rc=$rc out=$out"
rm -rf "$TMP/approvals"
for bad in "${H:0:12}" "${H}0" "$(printf '%s' "$H" | tr a-f A-F)"; do
  rc=0; out=$(python3 -I "$PA_LIB" write cfg-is/cfgms 42 "$SCR/ppgood.json" "$bad" 2>&1) || rc=$?
  [[ $rc -eq 1 && ! -e "$APPROVALS" && "$out" == *"64 lowercase hex characters"* ]]
  check "protected-approval.py write refuses a hash that is not 64 lowercase hex (${#bad} chars, no record)" $? "rc=$rc out=$out"
done
rm -rf "$TMP/approvals"

# protected-status: read-only
status() { # status <body file> <issue>: sets out, first and rc
  reset; export FAKE_ISSUE_BODY="$(cat "$1")"; rc=0
  out=$(run protected-status "$2") || rc=$?
  first="${out%%$'\n'*}"
}
rm -rf "$TMP/approvals"
status "$SCR/ppgood.md" 42
[[ $rc -ne 0 && "$first" == "PROTECTED_STATUS:#42:not_approved" && ! -e "$APPROVALS" ]]
check "protected-status: no record -> not_approved (writes nothing)" $? "rc=$rc out=$out"
[[ "$out" == "PROTECTED_STATUS:#42:not_approved"$'\n'"PROTECTED_HASH:#42:${H}"$'\n'"PROTECTED_PATH:#42:.claude/agents/techlead.md"$'\n'"PROTECTED_PATH:#42:go.mod" ]]
check "protected-status prints the full 64-character hash and the paths that approve-protected takes" $? "out=$out H=$H"
approve "$SCR/ppgood.md" 42 "$H"
status "$SCR/ppgood.md" 42
[[ $rc -eq 0 && "$first" == "PROTECTED_STATUS:#42:approved" ]]
check "protected-status: approved" $? "rc=$rc out=$out"
{ printf 'A new line above the section.\n\n'; cat "$SCR/ppgood.md"; } > "$SCR/ppelse.md"
status "$SCR/ppelse.md" 42
[[ $rc -ne 0 && "$first" == "PROTECTED_STATUS:#42:changed" ]]
check "protected-status: an edit outside the section after approval -> changed" $? "rc=$rc out=$out"
{ cat "$SCR/ppgood.md"; printf '\n## Founder Notes\nkeep it small\n'; } > "$SCR/ppnotes.md"
status "$SCR/ppnotes.md" 42
[[ $rc -ne 0 && "$first" == "PROTECTED_STATUS:#42:changed" ]]
check "protected-status: an edit only in Founder Notes -> changed" $? "rc=$rc out=$out"
reset; export FAKE_ISSUE_BODY="$(cat "$SCR/ppgood.md")" FAKE_ISSUE_TITLE="Fix: another title"; rc=0
out=$(run protected-status 42) || rc=$?; first="${out%%$'\n'*}"
[[ $rc -ne 0 && "$first" == "PROTECTED_STATUS:#42:changed" ]]
check "protected-status: a title edit after approval -> changed" $? "rc=$rc out=$out"
sed 's/`go.mod`/`go.sum`/' "$SCR/ppgood.md" > "$SCR/ppchg.md"
status "$SCR/ppchg.md" 42
[[ $rc -ne 0 && "$first" == "PROTECTED_STATUS:#42:changed" && "$out" == *"PROTECTED_HASH:#42:${H_OTHER}"* ]]
check "protected-status: a path changed after approval -> changed, with the new hash" $? "rc=$rc out=$out"
status "$SCR/ppgood.md" 43
[[ $rc -ne 0 && "$first" == "PROTECTED_STATUS:#43:not_approved" ]]
check "protected-status: the record of #42 does not approve #43" $? "rc=$rc out=$out"
status "$BODY" 42
[[ $rc -eq 0 && "$out" == "PROTECTED_STATUS:#42:no_section" ]]
check "protected-status: a body without the section -> no_section" $? "rc=$rc out=$out"
CFGMS_AUTONOMOUS=true status "$SCR/ppgood.md" 42
[[ $rc -eq 0 && "$first" == "PROTECTED_STATUS:#42:approved" ]]
check "protected-status runs under CFGMS_AUTONOMOUS (read-only)" $? "rc=$rc out=$out"
# a record of another repository approves nothing
python3 -I - "$APPROVALS/42.json" <<'EOF'
import json, os, sys
p = sys.argv[1]
r = json.load(open(p))
r["repo"] = "acme-corp/other"
os.unlink(p)
fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
os.write(fd, json.dumps(r).encode())
os.close(fd)
EOF
status "$SCR/ppgood.md" 42
[[ $rc -ne 0 && "$first" == "PROTECTED_STATUS:#42:invalid (record names another repository)" ]]
check "protected-status: a record of another repository -> invalid" $? "rc=$rc out=$out"
# an old section-hash record (no "format") needs a new judgement
python3 -I - "$APPROVALS/42.json" <<'EOF'
import json, os, sys
p = sys.argv[1]
r = json.load(open(p))
r["repo"] = "cfg-is/cfgms"
del r["format"]
os.unlink(p)
fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
os.write(fd, json.dumps(r).encode())
os.close(fd)
EOF
status "$SCR/ppgood.md" 42
[[ $rc -ne 0 && "$first" == "PROTECTED_STATUS:#42:needs_new_judgement" ]]
check "protected-status: an old-format record -> needs_new_judgement" $? "rc=$rc out=$out"
# terminal-safe output: control and non-ASCII characters print escaped
pp_body "$SCR/ppstatesc.md" '## Protected Paths\n- `go.mod`\n- `docs/a\xe2\x80\xaeb.md`\n\x1b]0;x\x07\n'
status "$SCR/ppstatesc.md" 42
[[ "$out" != *$'\x1b'* && "$out" != *$'\x07'* && "$out" != *$'\xe2\x80\xae'* \
   && "$out" == *"PROTECTED_REFUSED:#42:"* ]]
check "protected-status prints no raw control or non-ASCII character" $? "$(printf '%q' "$out")"
rm -rf "$TMP/approvals"

echo "== file-fix --pin: a dependency pin bump =="
refuse_fix "--pin with a title that does not start with deps:" "Fix: bump x" "$BODY" --pin
refuse_fix "--pin with a title 'Deps:' (case matters)" "Deps: bump x" "$BODY" --pin
refuse_fix "--pin with a Protected Paths body" "deps: bump x" "$SCR/pp1.md" --pin
refuse_fix "--pin=1 form" "deps: bump x" "$BODY" --pin=1
refuse_fix "--pin with an empty subject ('deps:')" "deps:" "$BODY" --pin
refuse_fix "--pin with an empty subject ('deps: ')" "deps: " "$BODY" --pin
refuse_fix "--pin with no space after the colon" "deps:bump x" "$BODY" --pin
reset; rc=0; out=$(run file-fix "deps: bump x" "$BODY" --pin) || rc=$?
check "file-fix --pin succeeds with a deps: title" "$rc" "rc=$rc out=$out"
grep -q '"repos/cfg-is/cfgms/issues/555/labels", "-f", "labels\[\]=dependencies"' "$LOG"
check "file-fix --pin applies the dependencies label" $? "$(calls)"
grep -q '"repos/cfg-is/cfgms/issues/555/labels", "-f", "labels\[\]=bug"' "$LOG"
check "file-fix --pin still applies the bug label" $? "$(calls)"
reset; rc=0; out=$(run file-fix "deps: bump x" "$BODY" --cap cms --pin) || rc=$?
grep -q '"--add-label", "internal,story,cap:cms"' "$LOG" && grep -q 'labels\[\]=dependencies' "$LOG"
check "file-fix --cap cms --pin: cap and dependencies labels" $? "rc=$rc $(calls)"
reset; rc=0; out=$(run file-fix "deps: bump x" "$BODY") || rc=$?
! grep -q 'labels\[\]=dependencies' "$LOG"
check "file-fix without --pin adds no dependencies label" $? "$(calls)"
reset; export FAKE_LABEL_FAIL=dependencies; rc=0; out=$(run file-fix "deps: bump x" "$BODY" --pin) || rc=$?
[[ $rc -ne 0 && "$out" == *"issue #555 exists"*"dependencies"* ]]
check "file-fix --pin: label failure exits non-zero and names issue #555" $? "rc=$rc out=$out"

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
