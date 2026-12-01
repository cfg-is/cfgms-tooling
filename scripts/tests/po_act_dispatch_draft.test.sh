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
export CFGMS_NO_TSS_REEXEC=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
POACT="$(cd "${SCRIPT_DIR}/.." && pwd)/po-act.sh"
MOCK_PIPELINE_HELPER="${SCRIPT_DIR}/mock-pipeline-helper.sh"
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
  FAKE_STATUS="$status" FAKE_ISSUE="$issue" python3 -c '
import json, os
n = os.environ.get("FAKE_ISSUE") or None
print(json.dumps({"item_id": os.environ["FAKE_DRAFT_ITEM"], "issue_num": int(n) if n else None,
                  "status": os.environ["FAKE_STATUS"], "title": "draft title",
                  "body": os.environ.get("FAKE_PQ_BODY", ""), "fields": {}}))'
}
case "$1" in
  get-item) [[ "$2" == "$FAKE_DRAFT_ITEM" ]] || exit 1; item_json ;;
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
if [[ "\${1:-}" == "materialize-issue" ]]; then
  [[ "\${FAKE_MAT_MODE:-ok}" == "fail" ]] && { echo "ERROR: convert failed"; exit 1; }
  printf '812\n' > "${SANDBOX}/draft-issue"
  echo "MATERIALIZED:\${2}:#812"
  exit 0
fi
exec bash "${MOCK_PIPELINE_HELPER}" "\$@"
EOF
chmod +x "${SANDBOX}/draft-helper.sh"

cat > "${SANDBOX}/bin/gh" <<'GH_EOF'
#!/usr/bin/env bash
case "$1 ${2:-}" in
  "auth token") echo "mock-gh-token" ;;
  "api repos/cfg-is/cfgms/issues/"*)
    case "$2" in */77) echo "open" ;; */78) echo "closed" ;; *) exit 1 ;; esac ;;
  *) echo "MOCK_GH_UNEXPECTED:$*" >&2; exit 1 ;;
esac
GH_EOF
chmod +x "${SANDBOX}/bin/gh"

run_draft() {  # run_draft <item id>: one start from a clean board
  rm -rf "${SANDBOX}/runs"; mkdir -p "${SANDBOX}/runs"
  : > "${SANDBOX}/supervisor.log"; : > "${SANDBOX}/helper.log"
  PATH="${SANDBOX}/bin:${PATH}" \
  CFGMS_TEST_PIPELINE_HELPER="${SANDBOX}/draft-helper.sh" \
  CFGMS_TEST_PROJECT_QUEUE="${SANDBOX}/draft-pq.sh" \
  CFGMS_TEST_WORKTREE_BASE="${SANDBOX}/worktrees" \
  CFGMS_AGENT_CAPACITY_GATE="${CAPACITY_GATE:-off}" \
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
check_contains "D1: the draft lease is taken" "$helper_log" "lease-acquire draft-${ITEM}"
check_contains "D1: the draft lease is given back" "$helper_log" "lease-release draft-${ITEM}"
# Order: the lease before the conversion, the conversion before the epic lease.
order="$(grep -nE "^(lease-acquire draft-|materialize-issue|lease-acquire epic-812)" "${SANDBOX}/helper.log" | cut -d: -f2- | cut -d' ' -f1-2 | tr '\n' '|')"
check_eq "D1: lease, conversion, epic lease in that order" "$order" \
  "lease-acquire draft-${ITEM}|materialize-issue ${ITEM}|lease-acquire epic-812|"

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
d3 "open dependency" "DISPATCH_REFUSED:draft-${ITEM}:dependency_open #77(open)" 3 \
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
check_contains "D4: released" "$(cat "${SANDBOX}/helper.log")" "lease-release draft-${ITEM}"

printf '\n== D5: a conversion that fails starts nothing ==\n'
fresh_draft
rc=0; out=$(FAKE_MAT_MODE=fail FAKE_PQ_BODY="$OWNER_BODY" run_draft "$ITEM") || rc=$?
check_eq "D5: exits 1" "$rc" "1"
check_contains "D5: refusal line" "$out" "DISPATCH_REFUSED:draft-${ITEM}:materialize_failed"
check_eq "D5: no supervisor" "$(cat "${SANDBOX}/supervisor.log")" ""
check_contains "D5: lease given back" "$(cat "${SANDBOX}/helper.log")" "lease-release draft-${ITEM}"

printf '\n== D6: usage ==\n'
rc=0; run_draft "not-an-item" >/dev/null || rc=$?
check_eq "D6: a value that is no item id exits 2" "$rc" "2"
check_eq "D6: no helper call" "$(cat "${SANDBOX}/helper.log")" ""

printf '\n%d checks, %d failed\n' "$ran" "$fail"
[[ "$fail" -eq 0 ]]
