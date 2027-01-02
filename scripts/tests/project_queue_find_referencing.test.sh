#!/usr/bin/env bash
# Hermetic tests for `project-queue.sh find-referencing <text>` (Issue #141).
#
# find-referencing returns the project items whose title or body contains
# <text>, reading the board page by page with the cheap list-by-status query
# shape (1 GraphQL point per 100 items) instead of `gh project item-list`
# (about 101 points per 100 items).
#
# No network: the real project-queue.sh runs from a copy at
# <tmp>/.claude/tooling/scripts/ so that <tmp>/.claude/pipeline.yaml is the
# test's, and a stand-in `gh` first on PATH serves a 250-item board over three
# pages and records every GraphQL request it is sent.
#
# Run: bash scripts/tests/project_queue_find_referencing.test.sh
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_SCRIPT="${SCRIPT_DIR}/../project-queue.sh"
[[ -f "$SRC_SCRIPT" ]] || { printf 'FAIL: project-queue.sh not found at %s\n' "$SRC_SCRIPT" >&2; exit 1; }

fail=0; ran=0
ok()  { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad() { ran=$((ran + 1)); printf '  FAIL  %s\n' "$1"; [[ -n "${2:-}" ]] && printf '        %s\n' "$2"; fail=$((fail + 1)); }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# --- The script under test, in a tree whose pipeline.yaml is the test's -------
REPO="$WORK/repo"
mkdir -p "$REPO/.claude/tooling/scripts"
cp "$SRC_SCRIPT" "$REPO/.claude/tooling/scripts/project-queue.sh"
# project-queue.sh loads the private key range rule (fail closed without it)
mkdir -p "$REPO/.claude/tooling/scripts/lib"
cp "$(dirname "$SRC_SCRIPT")/lib/private-range.sh" "$REPO/.claude/tooling/scripts/lib/"
chmod +x "$REPO/.claude/tooling/scripts/project-queue.sh"
cat > "$REPO/.claude/pipeline.yaml" <<'YAML'
project_id: PVT_test_project
status_field_id: PVTSSF_test_status
YAML
PQ="$REPO/.claude/tooling/scripts/project-queue.sh"

# The search text with GraphQL and shell metacharacters (criterion 5).
META='a"b}c$(d)\e'

# --- The board: 250 items, three pages (100, 100, 50) -------------------------
BOARD="$WORK/board.json"
META_TEXT="$META" python3 - "$BOARD" <<'PYEOF'
import json, os, sys
meta = os.environ["META_TEXT"]
types = ["Issue", "PullRequest", "DraftIssue"]
items = []
for i in range(250):
    t = types[i % 3]
    content = {"__typename": t, "title": "Item %d about #649 and #12" % i,
               "body": "Unrelated body %d, see #6491x? no: #649 only." % i}
    if t != "DraftIssue":
        content["number"] = 1000 + i
    status = ["Ready", "Draft", "Done", None][i % 4]
    items.append({"id": "PVTI_%03d" % i, "content": content, "status": status})

def set_item(i, **kw):
    items[i]["content"].update(kw)

# Matches for '#6490'
set_item(0, title="Epic child: wire trigger (#6490)")                # Issue, title, status Ready
set_item(4, body="Part of #6490.\nMore text.")                       # PullRequest, body
set_item(152, title="Draft mentions #6490 in title")                 # DraftIssue, title
set_item(203, body="Follow-up for #6490 found during review.")       # DraftIssue (203%3==2), body only, status None (203%4==3)
items[152]["status"] = None
# Plain substring, no word boundary: '#64901' contains '#6490' and matches
set_item(30, body="Tracked in #64901 as well.")                      # Issue (30%3==0), status Done (30%4==2)
# Case-sensitivity: item 0 holds 'wire trigger' in lower case only; item 40
# holds 'Wire Trigger'. A search for 'Wire Trigger' returns item 40 only.
set_item(40, title="Rotate the Wire Trigger keys")                   # PullRequest (40%3==1), status Ready (40%4==0)
# A near miss that must not match '#6490': '#649' alone and '#6409'
set_item(10, title="Not it: #649 and #6409")
# Metacharacter text (criterion 5): one exact hit, one partial that must not match
set_item(77, body="prefix " + meta + " suffix")
set_item(78, body="prefix " + meta[:-2] + " suffix")
# An item with no content (a redacted item) never matches
items[99]["content"] = None
json.dump(items, open(sys.argv[1], "w"))
PYEOF

# --- Fake gh ------------------------------------------------------------------
FAKE_BIN="$WORK/bin"
mkdir -p "$FAKE_BIN"
cat > "$FAKE_BIN/gh" <<'GH_EOF'
#!/usr/bin/env python3
"""gh stand-in: serves $FAKE_BOARD as ProjectV2 item pages; logs each request."""
import json, os, sys
argv = sys.argv[1:]
if argv[:2] != ["api", "graphql"] or "--input" not in argv:
    print("fake gh: unsupported call: %r" % (argv,), file=sys.stderr)
    sys.exit(1)
payload = json.loads(sys.stdin.read())
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(payload) + "\n")
v = payload.get("variables") or {}
cursor = v.get("cursor")
page = 1 if not cursor else int(cursor[len("cursor-"):]) + 1
if os.environ.get("FAKE_FAIL_PAGE") == str(page):
    print("GraphQL: API rate limit exceeded", file=sys.stderr)
    sys.exit(1)
if os.environ.get("FAKE_ERRORS_PAGE") == str(page):
    print(json.dumps({"data": None, "errors": [{"type": "RATE_LIMITED",
                      "message": "API rate limit exceeded for user ID 1."}]}))
    sys.exit(0)
board = json.load(open(os.environ["FAKE_BOARD"]))
start = (page - 1) * 100
chunk = board[start:start + 100]
nodes = []
for it in chunk:
    fvs = [{}, {"name": "2026-12-06", "field": {"name": "Date"}}]
    if it["status"] is not None:
        fvs.append({"name": it["status"], "field": {"name": "Status"}})
    nodes.append({"id": it["id"], "content": it["content"], "fieldValues": {"nodes": fvs}})
has_next = start + 100 < len(board)
print(json.dumps({"data": {"node": {"items": {
    "pageInfo": {"hasNextPage": has_next, "endCursor": "cursor-%d" % page},
    "nodes": nodes}}}}))
GH_EOF
chmod +x "$FAKE_BIN/gh"

run_pq() {  # run_pq <log> <out> <err> args... ; sets RC
    local log="$1" out="$2" err="$3"; shift 3
    : > "$log"
    set +e
    PATH="$FAKE_BIN:$PATH" FAKE_BOARD="$BOARD" FAKE_LOG="$log" \
        "$PQ" "$@" > "$out" 2> "$err"
    RC=$?
    set -e
}

# --- 1. Matches for '#6490' ---------------------------------------------------
echo "1. find-referencing '#6490' returns exactly the matching items"
L1="$WORK/log1"; O1="$WORK/out1"; E1="$WORK/err1"
run_pq "$L1" "$O1" "$E1" find-referencing '#6490'
if [[ $RC -eq 0 ]]; then ok "exit 0"; else bad "exit 0" "rc=$RC stderr=$(cat "$E1")"; fi
if python3 - "$O1" <<'PYEOF'
import json, sys
try:
    got = json.load(open(sys.argv[1]))
except Exception as e:
    print("        stdout is not JSON: %s" % e); sys.exit(1)
want = [
    {"item_id": "PVTI_000", "issue_num": 1000, "type": "Issue", "status": "Ready",
     "title": "Epic child: wire trigger (#6490)"},
    {"item_id": "PVTI_004", "issue_num": 1004, "type": "PullRequest", "status": "Ready",
     "title": "Item 4 about #649 and #12"},
    {"item_id": "PVTI_030", "issue_num": 1030, "type": "Issue", "status": "Done",
     "title": "Item 30 about #649 and #12"},
    {"item_id": "PVTI_152", "issue_num": None, "type": "DraftIssue", "status": None,
     "title": "Draft mentions #6490 in title"},
    {"item_id": "PVTI_203", "issue_num": None, "type": "DraftIssue", "status": None,
     "title": "Item 203 about #649 and #12"},
]
if got != want:
    print("        got:  %s" % json.dumps(got))
    print("        want: %s" % json.dumps(want))
    sys.exit(1)
PYEOF
then ok "stdout is the JSON array of the 5 matching items with item_id, issue_num, type, status, title"
else bad "stdout is the JSON array of the 5 matching items"; fi
if python3 -c 'import json,sys; sys.exit(0 if "PVTI_030" in [g.get("item_id") for g in json.load(open(sys.argv[1]))] else 1)' "$O1" 2>/dev/null
then ok "plain substring: the item holding only '#64901' is returned for '#6490' (no word boundary)"
else bad "plain substring: the item holding only '#64901' is returned for '#6490' (no word boundary)"; fi

# --- 1b. Case-sensitive match -------------------------------------------------
echo "1b. find-referencing 'Wire Trigger' is case-sensitive"
L1b="$WORK/log1b"; O1b="$WORK/out1b"; E1b="$WORK/err1b"
run_pq "$L1b" "$O1b" "$E1b" find-referencing 'Wire Trigger'
if [[ $RC -eq 0 ]]; then ok "exit 0"; else bad "exit 0" "rc=$RC stderr=$(cat "$E1b")"; fi
if python3 - "$O1b" <<'PYEOF'
import json, sys
try:
    ids = [g.get("item_id") for g in json.load(open(sys.argv[1]))]
except Exception as e:
    print("        stdout is not JSON: %s" % e); sys.exit(1)
if ids != ["PVTI_040"]:
    print("        got item ids %r, want ['PVTI_040'] (PVTI_000 holds only 'wire trigger')" % ids)
    sys.exit(1)
PYEOF
then ok "the item holding only 'wire trigger' (other case) is not returned; 'Wire Trigger' is"
else bad "the item holding only 'wire trigger' (other case) is not returned"; fi

# --- 2. Three paged requests, cursor passed as a variable ---------------------
echo "2. one request per 100-item page, cursor chained through variables"
if python3 - "$L1" <<'PYEOF'
import json, sys
reqs = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
errs = []
if len(reqs) != 3:
    errs.append("want 3 gh api graphql calls, got %d" % len(reqs))
for i, r in enumerate(reqs):
    if "items(first:100" not in r["query"]:
        errs.append("request %d query lacks items(first:100" % (i + 1))
if reqs:
    if (reqs[0].get("variables") or {}).get("cursor"):
        errs.append("first request carries a cursor")
for i in range(1, len(reqs)):
    want = "cursor-%d" % i
    got = (reqs[i].get("variables") or {}).get("cursor")
    if got != want:
        errs.append("request %d cursor: want %r got %r" % (i + 1, want, got))
    if want in reqs[i]["query"]:
        errs.append("request %d writes the cursor into the query text" % (i + 1))
for e in errs:
    print("        " + e)
sys.exit(1 if errs else 0)
PYEOF
then ok "exactly 3 calls; first has no cursor; each later call passes the previous endCursor as \$cursor"
else bad "exactly 3 calls with chained cursor variables"; fi

# --- 3. Cheap query shape -----------------------------------------------------
echo "3. every query is the cheap shape (fieldValues(first:<=20) is the only nested connection)"
if python3 - "$L1" <<'PYEOF'
import json, re, sys
reqs = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
errs = []
if not reqs:
    errs.append("no query was recorded")
for i, r in enumerate(reqs):
    q = r["query"]
    for bad in ("labels(", "users(", "reviewers(", "pullRequests(", "assignees("):
        if bad in q:
            errs.append("request %d contains %s" % (i + 1, bad))
    m = re.findall(r"fieldValues\(first:\s*(\d+)", q)
    if len(m) != 1 or int(m[0]) > 20:
        errs.append("request %d: want one fieldValues(first:<=20), got %r" % (i + 1, m))
    # Every field taking arguments: only the operation, node, items, fieldValues.
    called = re.findall(r"(\w+)\s*\(", q)
    extra = [c for c in called if c not in ("query", "node", "items", "fieldValues")]
    if extra:
        errs.append("request %d has other argument-taking fields: %r" % (i + 1, extra))
for e in errs:
    print("        " + e)
sys.exit(1 if errs else 0)
PYEOF
then ok "no labels/users/reviewers/pullRequests/assignees connections; fieldValues(first:<=20) only"
else bad "cheap query shape"; fi

# --- 4. An unreadable page fails closed ---------------------------------------
echo "4. a rate-limited second page exits non-zero with GitHub's error and no partial array"
L4="$WORK/log4"; O4="$WORK/out4"; E4="$WORK/err4"
export FAKE_FAIL_PAGE=2
run_pq "$L4" "$O4" "$E4" find-referencing '#6490'
unset FAKE_FAIL_PAGE
if [[ $RC -ne 0 ]]; then ok "exit non-zero (rc=$RC)"; else bad "exit non-zero" "rc=0 stdout=$(cat "$O4")"; fi
if grep -qF 'GraphQL: API rate limit exceeded' "$E4"; then ok "stderr carries 'GraphQL: API rate limit exceeded'"
else bad "stderr carries the rate-limit message" "stderr=$(cat "$E4")"; fi
if [[ ! -s "$O4" ]]; then ok "stdout is empty (no [] and no partial array)"
else bad "stdout is empty" "stdout=$(cat "$O4")"; fi
n4=$(grep -c . "$L4" || true)
if [[ "$n4" == "2" ]]; then ok "stopped at the failing page (2 requests)"
else bad "stopped at the failing page" "requests=$n4"; fi
L4b="$WORK/log4b"; O4b="$WORK/out4b"; E4b="$WORK/err4b"
export FAKE_ERRORS_PAGE=3
run_pq "$L4b" "$O4b" "$E4b" find-referencing '#6490'
unset FAKE_ERRORS_PAGE
if [[ $RC -ne 0 ]] && [[ ! -s "$O4b" ]] && grep -qF 'API rate limit exceeded for user ID 1.' "$E4b"; then
    ok "a page answered with exit 0 and an errors array also exits non-zero, error on stderr, empty stdout"
else
    bad "a page answered with an errors array fails closed" "rc=$RC stdout=$(cat "$O4b") stderr=$(cat "$E4b")"
fi

# --- 5. Metacharacters match as a plain substring, never enter the query ------
echo "5. a search text with \" } \$( \\ matches by plain substring and stays out of the query"
L5="$WORK/log5"; O5="$WORK/out5"; E5="$WORK/err5"
run_pq "$L5" "$O5" "$E5" find-referencing "$META"
if [[ $RC -eq 0 ]]; then ok "exit 0"; else bad "exit 0" "rc=$RC stderr=$(cat "$E5")"; fi
if python3 - "$O5" <<'PYEOF'
import json, sys
try:
    got = json.load(open(sys.argv[1]))
except Exception as e:
    print("        stdout is not JSON: %s" % e); sys.exit(1)
ids = [g.get("item_id") for g in got]
if ids != ["PVTI_077"]:
    print("        got item ids %r, want ['PVTI_077']" % ids); sys.exit(1)
PYEOF
then ok "only the item whose body holds the exact text is returned"
else bad "only the item whose body holds the exact text is returned"; fi
if META_TEXT="$META" python3 - "$L5" <<'PYEOF'
import json, os, sys
meta = os.environ["META_TEXT"]
reqs = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
if not reqs:
    print("        no query was recorded"); sys.exit(1)
for i, r in enumerate(reqs):
    if meta in r["query"] or meta in json.dumps(r.get("variables") or {}):
        print("        request %d carries the search text" % (i + 1)); sys.exit(1)
PYEOF
then ok "the search text appears in no recorded query or variables"
else bad "the search text appears in no recorded query"; fi

# --- 6. Usage text ------------------------------------------------------------
echo "6. usage lists find-referencing <text> with its cost and as the replacement for gh project item-list"
for mode in help noargs; do
    LU="$WORK/logu"; OU="$WORK/outu"; EU="$WORK/erru"
    if [[ $mode == help ]]; then run_pq "$LU" "$OU" "$EU" --help; else run_pq "$LU" "$OU" "$EU"; fi
    line=$(grep -F 'find-referencing <text>' "$EU" || true)
    if [[ -n "$line" ]] \
        && grep -qF '1 GraphQL point per 100 items' <<<"$line" \
        && grep -qF 'gh project item-list' <<<"$line"; then
        ok "$mode: stderr usage has the find-referencing <text> line with cost and gh project item-list"
    else
        bad "$mode: stderr usage has the find-referencing <text> line" "line=${line:-<absent>}"
    fi
done

echo
printf '%d checks, %d failed\n' "$ran" "$fail"
[[ $fail -eq 0 ]]
