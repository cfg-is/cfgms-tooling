#!/usr/bin/env bash
# Behavioural test for `po-act.sh dispatch --draft <ITEM_ID>`: an owner start
# for a Ready private draft (ADR-015 `--defer`) with the owner-flow marker
# (EPIC-DESIGN.md §9, "A private draft").
#
#   - the draft becomes an issue (materialize-issue) only at the start: after
#     the host gates (canon/memory, capacity, image, unfinished run), after the
#     draft lease, and after the decision on the item read under that lease;
#   - every refusal before that point makes no materialize-issue call, so the
#     body is not sent to GitHub as an issue;
#   - an item that already has an issue is not converted again (a start that
#     stopped after the conversion goes on as the --epic path);
#   - after the conversion the --epic path starts the owner for the new issue
#     with the same item ID.
#
# Hermetic: lib-fsm-launch.sh provides the fixture checkout, the docker stub
# and the supervisor stand-in; this file adds a project-queue.sh stand-in for
# a draft item and a pipeline-helper.sh stand-in that logs every call and
# answers materialize-issue. gh is a PATH stand-in. No real GitHub call.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
export CFGMS_NO_TSS_REEXEC=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
POACT="$(cd "${SCRIPT_DIR}/.." && pwd)/po-act.sh"
MOCK_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh"
REAL_HELPER="$(cd "${SCRIPT_DIR}/.." && pwd)/pipeline-helper.sh"
# shellcheck source=lib-fsm-launch.sh
source "${SCRIPT_DIR}/lib-fsm-launch.sh"

fail=0; ran=0
ok()   { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad()  { ran=$((ran + 1)); fail=$((fail + 1)); printf '  FAIL  %s\n        %s\n' "$1" "${2:-}"; }
check_eq() {
  if [[ "$2" == "$3" ]]; then ok "$1"; else bad "$1" "want: ${3}  actual: ${2}"; fi
}
check_contains() {
  if [[ "$2" == *"$3"* ]]; then ok "$1"; else bad "$1" "want substring: ${3}  actual: ${2}"; fi
}
check_not_contains() {
  if [[ "$2" != *"$3"* ]]; then ok "$1"; else bad "$1" "must NOT contain: ${3}"; fi
}

echo ""
echo "po_act_dispatch_draft.test.sh"
echo "-----------------------------"

SANDBOX="$(mktemp -d)"
trap 'rm -rf "$SANDBOX"' EXIT
fsm_launch_fakes "$SANDBOX"
export CFGMS_MEMORY_GIT_DIR="${SANDBOX}/notes-git" CFGMS_MEMORY_STATE_DIR="${SANDBOX}/notes-state"
mkdir -p "${SANDBOX}/canon" "${SANDBOX}/memory"

ITEM="PVTI_draftitem01"
# Item leases are hashed (fsm/workkey.py item-lease): a lease is a public ref
# and never names the item.
DLEASE="$(python3 "${SCRIPT_DIR}/../fsm/workkey.py" item-lease draft "$ITEM")"
SLEASE="$(python3 "${SCRIPT_DIR}/../fsm/workkey.py" item-lease story "$ITEM")"
export FAKE_GH_GQL_LOG="${SANDBOX}/gh-gql.log"; : > "$FAKE_GH_GQL_LOG"
export CFGMS_GH_USAGE_DIR="${SANDBOX}/gh-usage"
OWNER_BODY=$'<!-- owner-flow -->\n## Dependencies\nNone\n## Files In Scope\n- `a.go`\n'

# The draft item: no issue number until materialize-issue writes one to
# <sandbox>/draft-issue; status in <sandbox>/board-status.
cat > "${SANDBOX}/draft-pq.sh" <<'EOF'
#!/usr/bin/env bash
d="${FSM_LAUNCH_FAKES_DIR}"
printf 'project-queue %s\n' "$*" >> "$d/pq.log"
status="$(cat "$d/board-status" 2>/dev/null || echo Ready)"
issue="$(cat "$d/draft-issue" 2>/dev/null || true)"
item_json() {
  # FAKE_PQ_BODY2: the body from the 2nd read of the item on (a change
  # between the decision read and the read before the conversion).
  reads=$(( $(cat "$d/item-reads" 2>/dev/null || echo 0) + 1 )); printf '%s\n' "$reads" > "$d/item-reads"
  FAKE_STATUS="$status" FAKE_ISSUE="$issue" FAKE_READS="$reads" python3 -c '
import json, os
n = os.environ.get("FAKE_ISSUE") or None
body = os.environ.get("FAKE_PQ_BODY", "")
if int(os.environ["FAKE_READS"]) >= 2 and "FAKE_PQ_BODY2" in os.environ:
    body = os.environ["FAKE_PQ_BODY2"]
print(json.dumps({"item_id": os.environ["FAKE_DRAFT_ITEM"], "issue_num": int(n) if n else None,
                  "status": os.environ["FAKE_STATUS"], "title": "draft title",
                  "body": body, "fields": {}}))'
}
case "$1" in
  get-item)
    # PVTI_depdraft01: another private draft, not converted (an open draft dependency)
    if [[ "$2" == "PVTI_depdraft01" ]]; then
      echo '{"item_id": "PVTI_depdraft01", "issue_num": null, "status": "Ready", "title": "dep", "body": "", "fields": {}}'
      exit 0
    fi
    [[ "$2" == "$FAKE_DRAFT_ITEM" ]] || exit 1; item_json ;;
  item-for-issue) [[ -n "$issue" && "$2" == "$issue" ]] && { echo "$FAKE_DRAFT_ITEM"; exit 0; }; exit 3 ;;
  update-field) [[ "$3" == "status" ]] && printf '%s\n' "$4" > "$d/board-status"; echo OK ;;
  *) echo OK ;;
esac
EOF
chmod +x "${SANDBOX}/draft-pq.sh"

# Every helper call is logged; materialize-issue converts the stand-in draft.
cat > "${SANDBOX}/draft-helper.sh" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "${SANDBOX}/helper.log"
if [[ "\${1:-}" == "lease-status" && "\${2:-}" == story-x* && "\${FAKE_STORY_LEASE:-free}" == "held" ]]; then
  echo "HELD:\${2}:other-host:exp=9999999999"
  exit 0
fi
if [[ "\${1:-}" == "lease-status" && "\${2:-}" == story-PVTI_* && "\${FAKE_LEGACY_LEASE:-free}" == "story_held" ]]; then
  echo "HELD:\${2}:old-host:exp=9999999999"
  exit 0
fi
if [[ "\${1:-}" == "lease-status" && "\${2:-}" == *-PVTI_* && "\${FAKE_LEGACY_LEASE:-free}" == "held" ]]; then
  echo "HELD:\${2}:old-host:exp=9999999999"
  exit 0
fi
if [[ "\${1:-}" == "lease-status" && "\${2:-}" == *-PVTI_* && "\${FAKE_LEGACY_LEASE:-free}" == "error" ]]; then
  echo "ERROR:\${2}:gh failed"
  exit 1
fi
if [[ "\${1:-}" == "materialize-issue" && "\${FAKE_MAT_MODE:-ok}" == "real" ]]; then
  # The real helper and the real project-queue.sh (the guard), the stand-in gh.
  exec bash "${REAL_HELPER}" "\$@"
fi
if [[ "\${1:-}" == "materialize-issue" ]]; then
  [[ "\${FAKE_MAT_MODE:-ok}" == "fail" ]] && { echo "ERROR: convert failed"; exit 1; }
  printf '812\n' > "${SANDBOX}/draft-issue"
  echo "MATERIALIZED:\${2}:#812"
  exit 0
fi
exec bash "${MOCK_PIPELINE_HELPER}" "\$@"
EOF
chmod +x "${SANDBOX}/draft-helper.sh"

# gh: the issue batch of the dependency rule (gh api graphql -f query=...):
# #77 is open, #78 is closed, any other number is not found.
cat > "${SANDBOX}/bin/gh" <<'GH_EOF'
#!/usr/bin/env python3
import json, re, sys
argv = sys.argv[1:]
if argv[:2] == ["auth", "token"]:
    print("mock-gh-token"); sys.exit(0)
if argv[:2] == ["api", "repos/cfg-is/cfgms"]:
    print("R_node"); sys.exit(0)
if argv[:2] == ["api", "graphql"] and "--input" in argv:
    import os
    q = json.loads(sys.stdin.read())["query"]
    kind = ("convert" if "convertProjectV2DraftIssueItemToIssue" in q else
            "read-body" if "...on DraftIssue{body}" in q else
            "lock" if "lockLockable" in q else "other")
    with open(os.environ["FAKE_GH_GQL_LOG"], "a") as f:
        f.write(kind + "\n")
    if kind == "read-body":
        print(json.dumps({"data": {"node": {"content": {"body": os.environ.get("FAKE_PQ_BODY", "")}}}})); sys.exit(0)
    if kind == "convert":
        print(json.dumps({"data": {"convertProjectV2DraftIssueItemToIssue": {"item": {"content": {"id": "I_n", "number": 901}}}}})); sys.exit(0)
    print(json.dumps({"data": {}})); sys.exit(0)
if argv[:2] == ["api", "graphql"]:
    query = next((a[6:] for a in argv if a.startswith("query=")), "")
    states = {"77": "OPEN", "78": "CLOSED"}
    repo = {}
    for kind, num in re.findall(r"\b([ip])(\d+): (?:issue|pullRequest)\(number", query):
        st = states.get(num)
        repo[kind + num] = ({"number": int(num), "title": "", "body": "", "state": st,
                             "labels": {"nodes": []}} if st and kind == "i" else None)
    print(json.dumps({"data": {"repository": repo}})); sys.exit(0)
print("MOCK_GH_UNEXPECTED:" + " ".join(argv), file=sys.stderr)
sys.exit(1)
GH_EOF
chmod +x "${SANDBOX}/bin/gh"

run_draft() {  # run_draft <item id>: one start from a clean board
  rm -rf "${SANDBOX}/runs"; mkdir -p "${SANDBOX}/runs"
  : > "${SANDBOX}/supervisor.log"; : > "${SANDBOX}/helper.log"; rm -f "${SANDBOX}/item-reads"
  PATH="${SANDBOX}/bin:${PATH}" \
  CFGMS_TEST_PIPELINE_HELPER="${SANDBOX}/draft-helper.sh" \
  CFGMS_TEST_PROJECT_QUEUE="${SANDBOX}/draft-pq.sh" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" \
  CFGMS_AGENT_CAPACITY_GATE="${CAPACITY_GATE:-off}" \
  CFGMS_TEST_DISPATCH="${TEST_DISPATCH:-}" \
  CFGMS_PO_HOST_CAPS=linux \
  CFGMS_CANON_DIR="${CANON_DIR:-${SANDBOX}/canon}" CFGMS_MEMORY_DIR="${SANDBOX}/memory" \
  FAKE_DRAFT_ITEM="${ITEM_ON_BOARD:-$ITEM}" \
  PO_CACHE_DIR="${SANDBOX}/po-cache" \
  bash "$POACT" dispatch --draft "$1" 2>&1
}
fresh_draft() {  # fresh_draft [status]: an unconverted draft at that status
  rm -f "${SANDBOX}/draft-issue"
  printf '%s\n' "${1:-Ready}" > "${SANDBOX}/board-status"
}
mat_calls() { grep -c '^materialize-issue' "${SANDBOX}/helper.log" || true; }

printf '\n== D1: a marked Ready draft is converted at the start, then its owner starts ==\n'
fresh_draft
rc=0; out=$(FAKE_PQ_BODY="$OWNER_BODY" run_draft "$ITEM") || rc=$?
check_eq "D1: exits 0" "$rc" "0"
check_contains "D1: converted at the start" "$out" "MATERIALIZED_AT_START:${ITEM}:#812"
check_contains "D1: the owner of the new issue runs" "$out" "DISPATCHED_EPIC:812"
check_eq "D1: one conversion" "$(mat_calls)" "1"
check_eq "D1: no epic argument to materialize-issue" "$(grep '^materialize-issue' "${SANDBOX}/helper.log")" \
  "materialize-issue ${ITEM}"
check_eq "D1: the supervisor runs the --epic path with the same item" "$(cat "${SANDBOX}/supervisor.log")" \
  "run epic 812 --lease-key epic-812 --lease-handoff --detach --item-id ${ITEM} --canon-dir ${SANDBOX}/canon --memory-dir ${SANDBOX}/memory"
helper_log="$(cat "${SANDBOX}/helper.log")"
check_contains "D1: the draft lease is taken" "$helper_log" "lease-acquire ${DLEASE}"
check_contains "D1: the draft lease is given back" "$helper_log" "lease-release ${DLEASE}"
# Order: the lease before the conversion, the conversion before the epic lease.
order="$(grep -nE "^(lease-acquire ${DLEASE}|materialize-issue|lease-acquire epic-812)" "${SANDBOX}/helper.log" | cut -d: -f2- | cut -d' ' -f1-2 | tr '\n' '|')"
check_eq "D1: lease, conversion, epic lease in that order" "$order" \
  "lease-acquire ${DLEASE}|materialize-issue ${ITEM}|lease-acquire epic-812|"

printf '\n== D2: an item that already has an issue is not converted again ==\n'
fresh_draft; printf '812\n' > "${SANDBOX}/draft-issue"
rc=0; out=$(FAKE_PQ_BODY="$OWNER_BODY" run_draft "$ITEM") || rc=$?
check_eq "D2: exits 0" "$rc" "0"
check_contains "D2: names the issue" "$out" "DRAFT_ALREADY_MATERIALIZED:${ITEM}:#812"
check_eq "D2: no conversion" "$(mat_calls)" "0"
check_contains "D2: the owner of the issue runs" "$out" "DISPATCHED_EPIC:812"
# A second start right after D1 (the item converted, the run in flight).
rc=0; out=$(PATH="${SANDBOX}/bin:${PATH}" CFGMS_TEST_PIPELINE_HELPER="${SANDBOX}/draft-helper.sh" \
  CFGMS_TEST_PROJECT_QUEUE="${SANDBOX}/draft-pq.sh" CFGMS_AGENT_CAPACITY_GATE=off CFGMS_PO_HOST_CAPS=linux \
  CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" FAKE_DRAFT_ITEM="$ITEM" \
  PO_CACHE_DIR="${SANDBOX}/po-cache" FAKE_PQ_BODY="$OWNER_BODY" bash "$POACT" dispatch --draft "$ITEM" 2>&1) || rc=$?
check_contains "D2: a second start while the run is in flight is skipped" "$out" "DISPATCH_SKIPPED:"
check_eq "D2: still no conversion" "$(grep -c '^materialize-issue' "${SANDBOX}/helper.log" || true)" "0"

printf '\n== D3: refusals before the conversion send no body to GitHub ==\n'
d3() {  # d3 <desc> <want line> <want rc> [env assignments...]
  local desc="$1" want="$2" want_rc="$3"; shift 3
  rc=0; out=$(export "$@"; run_draft "$ITEM") || rc=$?
  check_eq "D3 ${desc}: exit" "$rc" "$want_rc"
  check_contains "D3 ${desc}: line" "$out" "$want"
  check_eq "D3 ${desc}: no conversion" "$(mat_calls)" "0"
  check_eq "D3 ${desc}: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""
}
fresh_draft
d3 "no marker" "DISPATCH_REFUSED:draft-${ITEM}:not_owner_flow" 3 FAKE_PQ_BODY=$'## Dependencies\nNone\n'
d3 "private security draft" "DISPATCH_REFUSED:draft-${ITEM}:private_security_draft" 3 \
  FAKE_PQ_BODY=$'<!-- owner-flow -->\n<!-- private-security-draft -->\n## Dependencies\nNone\n'
d3 "parent epic" "DISPATCH_REFUSED:draft-${ITEM}:draft_has_parent_epic" 3 \
  FAKE_PQ_BODY=$'<!-- owner-flow -->\nParent epic: #9\n## Dependencies\nNone\n'
d3 "open dependency" "DISPATCH_REFUSED:draft-${ITEM}:dependency_open #77(OPEN)" 3 \
  FAKE_PQ_BODY=$'<!-- owner-flow -->\n## Dependencies\n- #77\n'
d3 "stale image" "DISPATCH_REFUSED:draft-${ITEM}:image_stale" 3 FAKE_PQ_BODY="$OWNER_BODY" FAKE_IMAGE_LABEL=old
d3 "no canon folder" "DISPATCH_REFUSED:draft-${ITEM}:no_canon_or_memory_dir" 3 FAKE_PQ_BODY="$OWNER_BODY" \
  CANON_DIR="${SANDBOX}/no-such-canon"
d3 "lease held" "DISPATCH_SKIPPED:draft-${ITEM}:lease_held" 0 FAKE_PQ_BODY="$OWNER_BODY" MOCK_LEASE=held
d3 "unknown item" "DISPATCH_REFUSED:draft-${ITEM}:item_unreadable" 3 FAKE_PQ_BODY="$OWNER_BODY" \
  ITEM_ON_BOARD=PVTI_otheritem1
fresh_draft Draft
d3 "not Ready" "DISPATCH_REFUSED:draft-${ITEM}:not_ready" 3 FAKE_PQ_BODY="$OWNER_BODY"
fresh_draft
check_eq "D3: the board item stays a draft" "$(cat "${SANDBOX}/draft-issue" 2>/dev/null || echo none)" "none"

printf '\n== D4: a refusal after the lease gives the lease back ==\n'
fresh_draft
FAKE_PQ_BODY=$'## Dependencies\nNone\n' run_draft "$ITEM" >/dev/null || true
check_contains "D4: released" "$(cat "${SANDBOX}/helper.log")" "lease-release ${DLEASE}"

printf '\n== D5: a conversion that fails starts nothing ==\n'
fresh_draft
rc=0; out=$(FAKE_MAT_MODE=fail FAKE_PQ_BODY="$OWNER_BODY" run_draft "$ITEM") || rc=$?
check_eq "D5: exits 1" "$rc" "1"
check_contains "D5: refusal line" "$out" "DISPATCH_REFUSED:draft-${ITEM}:materialize_failed"
check_eq "D5: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""
check_contains "D5: lease given back" "$(cat "${SANDBOX}/helper.log")" "lease-release ${DLEASE}"

printf '\n== D6: usage ==\n'
rc=0; run_draft "not-an-item" >/dev/null || rc=$?
check_eq "D6: a value that is no item id exits 2" "$rc" "2"
check_eq "D6: no helper call" "$(cat "${SANDBOX}/helper.log")" ""

printf '\n== D7: an item that is already an issue gets the same rules (M3) ==\n'
fresh_draft "In Progress"; printf '812\n' > "${SANDBOX}/draft-issue"
d3 "converted, In Progress, story lease" "DISPATCH_REFUSED:draft-${ITEM}:story_work_in_flight" 3 \
  FAKE_PQ_BODY="$OWNER_BODY" FAKE_STORY_LEASE=held
d3 "converted, In Progress" "DISPATCH_REFUSED:draft-${ITEM}:not_ready" 3 FAKE_PQ_BODY="$OWNER_BODY"
fresh_draft; printf '812\n' > "${SANDBOX}/draft-issue"
d3 "converted, Ready, story lease" "DISPATCH_REFUSED:draft-${ITEM}:story_work_in_flight" 3 \
  FAKE_PQ_BODY="$OWNER_BODY" FAKE_STORY_LEASE=held
d3 "converted, no marker" "DISPATCH_REFUSED:draft-${ITEM}:not_owner_flow" 3 FAKE_PQ_BODY=$'## Dependencies\nNone\n'
d3 "converted, private security" "DISPATCH_REFUSED:draft-${ITEM}:private_security_draft" 3 \
  FAKE_PQ_BODY=$'<!-- owner-flow -->\n<!--PRIVATE-SECURITY-DRAFT-->\n'
fresh_draft
d3 "draft, story lease" "DISPATCH_REFUSED:draft-${ITEM}:story_work_in_flight" 3 \
  FAKE_PQ_BODY="$OWNER_BODY" FAKE_STORY_LEASE=held
# A lease of the old form (`story-<ITEM_ID>`, `draft-<ITEM_ID>`), made before
# item leases were hashed and still live, is read and respected.
d3 "draft, old-form lease held by another host" "DISPATCH_SKIPPED:draft-${ITEM}:lease_held (old-form draft lease)" 0 \
  FAKE_PQ_BODY="$OWNER_BODY" FAKE_LEGACY_LEASE=held
check_eq "D7: the old name is read before any lease is taken" \
  "$(grep -c '^lease-acquire' "${SANDBOX}/helper.log" || true)" "0"
d3 "draft, old-form lease unreadable" "DISPATCH_REFUSED:draft-${ITEM}:lease_unreadable (old-form draft lease)" 3 \
  FAKE_PQ_BODY="$OWNER_BODY" FAKE_LEGACY_LEASE=error
# only the old story name is held (an older host's story start on the item)
d3 "draft, old-form story lease held" "DISPATCH_REFUSED:draft-${ITEM}:lease_held (old-form story lease)" 3 \
  FAKE_PQ_BODY="$OWNER_BODY" FAKE_LEGACY_LEASE=story_held
check_eq "D7: the old story name is read before any lease is taken" \
  "$(grep -c '^lease-acquire' "${SANDBOX}/helper.log" || true)" "0"
check_eq "D7: the hashed keys name no item" "$(printf '%s %s' "$DLEASE" "$SLEASE" | grep -c PVTI || true)" "0"
check_eq "D7: the hashed key form" "$(printf '%s\n' "$DLEASE" | grep -cE '^draft-x[a-z2-7]{16}$' || true)" "1"

printf '\n== D8: the owner dependency rule (M2) ==\n'
fresh_draft
rc=0; out=$(FAKE_PQ_BODY=$'<!-- owner-flow -->\n## Dependencies\n- #77 \xe2\x80\x94 file-conflict: both edit a.go\n' \
  run_draft "$ITEM") || rc=$?
check_eq "D8: an open file-conflict dependency does not hold: exit" "$rc" "0"
check_contains "D8: converted and started" "$out" "DISPATCHED_EPIC:812"
fresh_draft
d3 "open draft dependency" "DISPATCH_REFUSED:draft-${ITEM}:dependency_open PVTI_depdraft01" 3 \
  FAKE_PQ_BODY=$'<!-- owner-flow -->\n## Dependencies\n- PVTI_depdraft01\n'
d3 "unresolvable draft dependency" "DISPATCH_REFUSED:draft-${ITEM}:dependency_unknown PVTI_nosuchdraft" 3 \
  FAKE_PQ_BODY=$'<!-- owner-flow -->\n## Dependencies\n- PVTI_nosuchdraft\n'
d3 "closed dependency and an open one" "DISPATCH_REFUSED:draft-${ITEM}:dependency_open #77(OPEN)" 3 \
  FAKE_PQ_BODY=$'<!-- owner-flow -->\n## Dependencies\n- #78\n- #77\n'
rc=0; out=$(FAKE_PQ_BODY=$'<!-- owner-flow -->\n## Dependencies\n- #78\n' run_draft "$ITEM") || rc=$?
check_contains "D8: a closed dependency does not hold" "${rc}:${out}" "DISPATCHED_EPIC:812"

printf '\n== D9: the private-security marker in any case and spacing (m7) ==\n'
fresh_draft
for m in '<!--PRIVATE-SECURITY-DRAFT-->' '<!--   Private-Security-Draft	-->'; do
  d3 "marker ${m}" "DISPATCH_REFUSED:draft-${ITEM}:private_security_draft" 3 \
    FAKE_PQ_BODY="<!-- owner-flow -->"$'\n'"${m}"$'\n## Dependencies\nNone\n'
done

printf '\n== D10: a capacity deferral converts nothing (m7) ==\n'
printf '#!/usr/bin/env bash\n[[ "$1" == capacity ]] && { echo "{\\"raw_free_slots\\": 1, \\"review_reserve\\": 1}"; exit 1; }\nexit 0\n' \
  > "${SANDBOX}/dispatch-full.sh"
chmod +x "${SANDBOX}/dispatch-full.sh"
fresh_draft
d3 "full host" "DISPATCH_DEFERRED:draft-${ITEM}:resources (raw_free_slots=1 need=2 (owner 1 + review reserve 1)" 0 \
  FAKE_PQ_BODY="$OWNER_BODY" CAPACITY_GATE=on TEST_DISPATCH="${SANDBOX}/dispatch-full.sh"
check_eq "D10: no lease taken" "$(grep -c '^lease-acquire' "${SANDBOX}/helper.log" || true)" "0"

printf '\n== D11: a draft that changes before the conversion is refused (m6) ==\n'
fresh_draft
d3 "body changed" "DISPATCH_REFUSED:draft-${ITEM}:draft_changed" 3 \
  FAKE_PQ_BODY="$OWNER_BODY" FAKE_PQ_BODY2="$OWNER_BODY"$'\nmore text\n'
check_eq "D11: the item was read twice" "$(cat "${SANDBOX}/item-reads")" "2"

printf '\n== D12: a story dispatch of a marked draft is refused by the conversion guard, and gives the lease back ==\n'
run_story() {  # run_story <item id>: `dispatch <item>` (the story flow), with the REAL materialize-issue
  rm -rf "${SANDBOX}/runs"; mkdir -p "${SANDBOX}/runs"
  : > "${SANDBOX}/supervisor.log"; : > "${SANDBOX}/helper.log"; rm -f "${SANDBOX}/item-reads"; : > "$FAKE_GH_GQL_LOG"
  PATH="${SANDBOX}/bin:${PATH}" \
  CFGMS_TEST_PIPELINE_HELPER="${SANDBOX}/draft-helper.sh" \
  CFGMS_TEST_PROJECT_QUEUE="${SANDBOX}/draft-pq.sh" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" \
  CFGMS_AGENT_CAPACITY_GATE=off \
  CFGMS_PO_HOST_CAPS=linux \
  CFGMS_CANON_DIR="${SANDBOX}/canon" CFGMS_MEMORY_DIR="${SANDBOX}/memory" \
  FAKE_DRAFT_ITEM="$ITEM" FAKE_MAT_MODE=real \
  PO_CACHE_DIR="${SANDBOX}/po-cache" \
  bash "$POACT" dispatch "$1" 2>&1
}
STORY_BODY=$'## Dependencies\nNone\n## Files In Scope\n- `a.go`\n'
for m in '<!-- private-security-draft -->' '<!--PRIVATE-SECURITY-DRAFT-->'; do
  fresh_draft
  rc=0; out=$(FAKE_PQ_BODY="${m}"$'\nSECRETBODYTEXT\n'"${STORY_BODY}" run_story "$ITEM") || rc=$?
  check_eq "D12 ${m}: exits 1" "$rc" "1"
  check_contains "D12 ${m}: names the refusal" "$out" "private-security-draft marker"
  check_contains "D12 ${m}: says what failed" "$out" "materialize-issue failed for ${ITEM}"
  check_not_contains "D12 ${m}: the body is not printed" "$out" "SECRETBODYTEXT"
  check_eq "D12 ${m}: the body was read, nothing converted" "$(tr '\n' ' ' < "$FAKE_GH_GQL_LOG")" "read-body "
  check_contains "D12 ${m}: the story lease was taken" "$(cat "${SANDBOX}/helper.log")" "lease-acquire ${SLEASE}"
  check_contains "D12 ${m}: the story lease is given back" "$(cat "${SANDBOX}/helper.log")" "lease-release ${SLEASE}"
  check_eq "D12 ${m}: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""
  check_eq "D12 ${m}: the board item stays at Ready" "$(cat "${SANDBOX}/board-status")" "Ready"
  check_eq "D12 ${m}: still a draft" "$(cat "${SANDBOX}/draft-issue" 2>/dev/null || echo none)" "none"
done
fresh_draft
rc=0; out=$(FAKE_PQ_BODY="$STORY_BODY" run_story "$ITEM") || rc=$?
check_contains "D12 control: a clean body is converted by the real guard path" "$(tr '\n' ' ' < "$FAKE_GH_GQL_LOG")" "read-body convert lock"

printf '\n%d checks, %d failed\n' "$ran" "$fail"
[[ "$fail" -eq 0 ]]
