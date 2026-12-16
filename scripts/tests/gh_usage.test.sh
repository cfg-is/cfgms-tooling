#!/usr/bin/env bash
# Hermetic tests for the host gh usage log (cfgms-tooling #172):
# scripts/lib/gh-usage.sh, scripts/lib/gh-shim/gh and scripts/gh_usage.py.
#
# Every test runs a fake `gh` later on PATH than the shim; the log goes to a
# temp CFGMS_GH_USAGE_DIR and the container check reads temp paths
# (CFGMS_GH_USAGE_CONTAINER_FILES). No network, no real gh.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"

SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIB="${SCRIPTS}/lib/gh-usage.sh"
SHIM_DIR="${SCRIPTS}/lib/gh-shim"

TMP="$(mktemp -d)"; trap 'rm -rf "${TMP}"' EXIT
unset CFGMS_GH_TOOL CFGMS_GH_TOOL_ROOT CFGMS_GH_SHIM_DEPTH
export CFGMS_GH_USAGE_CONTAINER_FILES="${TMP}/absent-dockerenv:${TMP}/absent-containerenv"

# The fake "real gh": prints FAKE_OUT on stdout and FAKE_ERR on stderr
# (printf %b), then exits FAKE_RC. Each call appends one line to FAKE_LOG.
mkdir -p "${TMP}/fakebin"
cat > "${TMP}/fakebin/gh" <<'EOF'
#!/usr/bin/env bash
[[ -n "${FAKE_LOG:-}" ]] && printf 'call\n' >> "${FAKE_LOG}"
if [[ "$1 $2" == "api rate_limit" && -n "${FAKE_RATE_LIMIT:-}" ]]; then
  printf '%s\n' "${FAKE_RATE_LIMIT}"; exit 0
fi
printf '%b' "${FAKE_OUT:-}"
printf '%b' "${FAKE_ERR:-}" >&2
exit "${FAKE_RC:-0}"
EOF
chmod +x "${TMP}/fakebin/gh"
FAKE_PATH="${TMP}/fakebin:${PATH}"

ran=0; fail=0
ok()  { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad() { ran=$((ran + 1)); fail=$((fail + 1)); printf '  FAIL  %s\n' "$1"; [[ -n "${2:-}" ]] && printf '        %s\n' "$2"; return 0; }
check() { if [[ "$2" -eq 0 ]]; then ok "$1"; else bad "$1" "${3:-}"; fi; }
check_eq() { if [[ "$2" == "$3" ]]; then ok "$1"; else bad "$1" "want $(printf '%q' "$3") got $(printf '%q' "$2")"; fi; }

# calls <dir>: every call line in <dir>, one JSON object per line.
calls() { cat "$1"/calls-*.jsonl 2>/dev/null || true; }
# field <dir> <python expr over list `r`>: evaluate over the parsed call lines.
field() {
  calls "$1" | python3 -c 'import json,sys; r=[json.loads(l) for l in sys.stdin if l.strip()]; print('"$2"')'
}

echo ""
echo "gh_usage.test.sh — host gh usage log"
echo "------------------------------------"

test_counts_one_line_per_command() {
  local d="${TMP}/t-count"
  ( export CFGMS_GH_USAGE_DIR="$d" FAKE_RC=3 PATH="${FAKE_PATH}"
    # shellcheck source=../lib/gh-usage.sh
    source "${LIB}" t1
    gh api graphql -f query=x >/dev/null 2>&1 || true
    gh pr view 1 >/dev/null 2>&1 || true )
  check_eq "test_counts_one_line_per_command: two lines" "$(calls "$d" | wc -l | tr -d ' ')" "2"
  check_eq "test_counts_one_line_per_command: tool t1 on both" "$(field "$d" '[x["tool"] for x in r]')" "['t1', 't1']"
  check_eq "test_counts_one_line_per_command: kinds graphql and cli:pr" "$(field "$d" '[x["kind"] for x in r]')" "['graphql', 'cli:pr']"
  check_eq "test_counts_one_line_per_command: the fake's exit code" "$(field "$d" '[x["exit"] for x in r]')" "[3, 3]"
  check_eq "test_counts_one_line_per_command: root is the first tool" "$(field "$d" '[x["root"] for x in r]')" "['t1', 't1']"
  check_eq "test_counts_one_line_per_command: only the record fields" \
    "$(field "$d" 'sorted(set(k for x in r for k in x))')" "['exit', 'kind', 'root', 'tool', 'ts']"
  # the kind table: rate_limit, rest, local (gh auth token) and other subcommands
  local d2="${TMP}/t-kinds"
  ( export CFGMS_GH_USAGE_DIR="$d2" PATH="${FAKE_PATH}"
    source "${LIB}" t1
    gh api rate_limit >/dev/null; gh api repos/o/r/pulls >/dev/null
    gh auth token >/dev/null; gh issue list >/dev/null; gh --version >/dev/null )
  check_eq "test_counts_one_line_per_command: kinds rate_limit, rest, local, cli:issue, cli:other" \
    "$(field "$d2" '[x["kind"] for x in r]')" "['rate_limit', 'rest', 'local', 'cli:issue', 'cli:other']"
}

test_passthrough_identical() {
  local rc case_rc direct_rc shim_rc big
  big="$(head -c 9000 /dev/zero | tr '\0' 'e')"
  for case_rc in 0 4; do
    export FAKE_OUT='line one\nbin \x01\x7f no newline' FAKE_ERR="warn: x\n${big}\ntail no newline" FAKE_RC="${case_rc}"
    direct_rc=0
    PATH="${FAKE_PATH}" gh pr view 9 >"${TMP}/d.out" 2>"${TMP}/d.err" || direct_rc=$?
    shim_rc=0
    ( export CFGMS_GH_USAGE_DIR="${TMP}/t-pass" PATH="${FAKE_PATH}"
      source "${LIB}" t2
      [[ "$(command -v gh)" == "${SHIM_DIR}/gh" ]] || { echo "shim not first on PATH" >&2; exit 99; }
      gh pr view 9 >"${TMP}/s.out" 2>"${TMP}/s.err" ) || shim_rc=$?
    check_eq "test_passthrough_identical: exit ${case_rc} is passed through" "${shim_rc}" "${direct_rc}"
    cmp -s "${TMP}/d.out" "${TMP}/s.out"; rc=$?
    check "test_passthrough_identical: stdout bytes identical (exit ${case_rc})" "$rc"
    cmp -s "${TMP}/d.err" "${TMP}/s.err"; rc=$?
    check "test_passthrough_identical: stderr bytes identical, over 4 KiB (exit ${case_rc})" "$rc"
  done
  unset FAKE_OUT FAKE_ERR FAKE_RC
  check_eq "test_passthrough_identical: both calls were logged" "$(calls "${TMP}/t-pass" | wc -l | tr -d ' ')" "2"
  # stdin reaches gh untouched
  printf '#!/usr/bin/env bash\ncat\n' > "${TMP}/catbin-gh"
  mkdir -p "${TMP}/catbin"; mv "${TMP}/catbin-gh" "${TMP}/catbin/gh"; chmod +x "${TMP}/catbin/gh"
  local got
  got="$( export CFGMS_GH_USAGE_DIR="${TMP}/t-pass-stdin" PATH="${TMP}/catbin:${PATH}"
          source "${LIB}" t2; printf 'from stdin' | gh api graphql --input - )"
  check_eq "test_passthrough_identical: stdin is passed to gh" "${got}" "from stdin"
}

test_rate_limit_classified() {
  local d="${TMP}/t-rl"
  ( export CFGMS_GH_USAGE_DIR="$d" PATH="${FAKE_PATH}" FAKE_RC=1
    source "${LIB}" t3
    FAKE_ERR='gh: API rate limit already exceeded for user ID 1.\n' gh api graphql -f query=x 2>/dev/null || true
    FAKE_ERR='gh: You have exceeded a secondary rate limit.\n' gh pr list 2>/dev/null || true
    FAKE_ERR='gh: Not Found (HTTP 404)\n' gh pr view 1 2>/dev/null || true )
  check_eq "test_rate_limit_classified: primary, secondary, none" \
    "$(field "$d" '[x.get("rate_limit") for x in r]')" "['primary', 'secondary', None]"
  check_eq "test_rate_limit_classified: each line names the tool" "$(field "$d" '[x["tool"] for x in r]')" "['t3', 't3', 't3']"
  # only a non-zero exit is classified
  local d2="${TMP}/t-rl0"
  ( export CFGMS_GH_USAGE_DIR="$d2" PATH="${FAKE_PATH}" FAKE_RC=0
    source "${LIB}" t3
    FAKE_ERR='note: rate limit is fine\n' gh api graphql -f query=x 2>/dev/null )
  check_eq "test_rate_limit_classified: exit 0 is not classified" "$(field "$d2" '[x.get("rate_limit") for x in r]')" "[None]"
}

test_no_secret_in_log() {
  local d="${TMP}/t-secret" token
  token="ghp_$(printf 'A%.0s' $(seq 1 36))"
  ( export CFGMS_GH_USAGE_DIR="$d" PATH="${FAKE_PATH}" FAKE_OUT="${token}\n" FAKE_ERR="${token} rate limit\n" FAKE_RC=1
    source "${LIB}" t4
    gh api graphql -f body=MARKER123 >/dev/null 2>&1 || true
    gh issue comment 5 --body body=MARKER123 >/dev/null 2>&1 || true )
  check_eq "test_no_secret_in_log: two lines logged" "$(calls "$d" | wc -l | tr -d ' ')" "2"
  local all
  all="$(cat "$d"/* 2>/dev/null)"
  [[ "${all}" != *"${token}"* ]]; check "test_no_secret_in_log: the token-shaped string is not in the log" $?
  [[ "${all}" != *"ghp_"* ]]; check "test_no_secret_in_log: no token prefix in the log" $?
  [[ "${all}" != *"MARKER123"* ]]; check "test_no_secret_in_log: the argument text is not in the log" $?
}

test_inert_in_container() {
  local d="${TMP}/t-inert" before after
  : > "${TMP}/fake-dockerenv"
  before="${FAKE_PATH}"
  after="$( export CFGMS_GH_USAGE_DIR="$d" PATH="${FAKE_PATH}" \
              CFGMS_GH_USAGE_CONTAINER_FILES="${TMP}/absent:${TMP}/fake-dockerenv"
            source "${LIB}" t5
            gh pr view 1 >/dev/null 2>&1
            printf '%s|%s' "${PATH}" "${CFGMS_GH_TOOL:-}" )"
  check_eq "test_inert_in_container: PATH unchanged and no tool set" "${after}" "${before}|"
  [[ ! -e "$d" ]]; check "test_inert_in_container: a gh call writes no log file" $? "$(ls -la "$d" 2>&1)"
  # the Python entry point: activate() changes nothing either
  local py
  py="$(CFGMS_GH_USAGE_CONTAINER_FILES="${TMP}/fake-dockerenv" PATH="${FAKE_PATH}" python3 -c '
import importlib.util, os, sys
s = importlib.util.spec_from_file_location("gh_usage", sys.argv[1])
m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
p = os.environ["PATH"]
print(m.activate("t5"), os.environ["PATH"] == p, "CFGMS_GH_TOOL" in os.environ)' "${SCRIPTS}/gh_usage.py")"
  check_eq "test_inert_in_container: gh_usage.activate does nothing" "${py}" "False True False"
  # on the host, activate() puts the shim first and sets the tool and root
  py="$(PATH="${FAKE_PATH}" CFGMS_GH_TOOL_ROOT=outer python3 -c '
import importlib.util, os, sys
s = importlib.util.spec_from_file_location("gh_usage", sys.argv[1])
m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
print(m.activate("t5"), os.environ["PATH"].split(os.pathsep)[0] == sys.argv[2], os.environ["CFGMS_GH_TOOL"], os.environ["CFGMS_GH_TOOL_ROOT"])' \
    "${SCRIPTS}/gh_usage.py" "${SHIM_DIR}")"
  check_eq "test_inert_in_container: on the host activate() sets PATH, tool, keeps root" "${py}" "True True t5 outer"
}

test_entry_scripts_activate() {
  local d="${TMP}/t-entry"
  CFGMS_GH_USAGE_DIR="$d" PATH="${FAKE_PATH}" FAKE_OUT='{}\n' \
    bash "${SCRIPTS}/pipeline-helper.sh" view 1 >/dev/null 2>&1 || true
  check_eq "test_entry_scripts_activate: pipeline-helper.sh view 1 logs tool pipeline-helper" \
    "$(field "$d" '[(x["tool"], x["root"], x["kind"]) for x in r]')" "[('pipeline-helper', 'pipeline-helper', 'cli:issue')]"
  local entry tool
  for entry in pipeline-helper:pipeline-helper project-queue:project-queue po-act:po-act \
               pipeline-watch:watcher agent-dispatch:agent-dispatch pr-review-helper:pr-review-helper \
               pr-security-findings:pr-security-findings rebase-pr:rebase-pr \
               refresh-pipeline-fields:refresh-pipeline-fields adr-publish:adr-publish; do
    tool="${entry#*:}"; entry="${entry%%:*}"
    grep -q 'lib/gh-usage.sh' "${SCRIPTS}/${entry}.sh" \
      && grep -qE "source \"[^\"]*(lib/gh-usage\.sh|_gh_usage_lib)\" ${tool}(;| |$)" "${SCRIPTS}/${entry}.sh"
    check "test_entry_scripts_activate: ${entry}.sh sources lib/gh-usage.sh as ${tool}" $?
  done
  grep -q 'gh_usage.activate("preflight")' "${SCRIPTS}/po-cycle-preflight.py"
  check "test_entry_scripts_activate: po-cycle-preflight.py calls gh_usage.activate" $?
  grep -q 'gh_usage.activate("fsm-supervisor")' "${SCRIPTS}/fsm/supervisor.py"
  check "test_entry_scripts_activate: fsm/supervisor.py calls gh_usage.activate" $?
  # the innermost helper names the tool; the first keeps the root
  local d2="${TMP}/t-nest"
  ( export CFGMS_GH_USAGE_DIR="$d2" PATH="${FAKE_PATH}"
    source "${LIB}" outer
    bash -c 'source "$1" inner; gh pr list' _ "${LIB}" >/dev/null )
  check_eq "test_entry_scripts_activate: innermost tool, first root" \
    "$(field "$d2" '[(x["tool"], x["root"]) for x in r]')" "[('inner', 'outer')]"
}

test_snapshot_and_report() {
  local d="${TMP}/t-snap"
  local answer='{"resources":{"core":{"limit":5000,"used":22,"remaining":4978,"reset":1797442528},"graphql":{"limit":5000,"used":468,"remaining":4532,"reset":1797440666},"search":{"limit":30,"used":0,"remaining":30,"reset":1}}}'
  local out rc=0
  out="$(CFGMS_GH_USAGE_DIR="$d" PATH="${FAKE_PATH}" FAKE_RATE_LIMIT="${answer}" \
         bash "${SCRIPTS}/pipeline-helper.sh" gh-usage snapshot 2>&1)" || rc=$?
  check_eq "test_snapshot_and_report: snapshot exits 0" "${rc}" "0"
  check_eq "test_snapshot_and_report: snapshot prints nothing" "${out}" ""
  check_eq "test_snapshot_and_report: one snapshot line" "$(cat "$d"/snapshots-*.jsonl | wc -l | tr -d ' ')" "1"
  check_eq "test_snapshot_and_report: core and graphql limit/used/remaining/reset" \
    "$(python3 -c 'import json,sys; r=json.loads(open(sys.argv[1]).read()); print(sorted(r), r["core"], r["graphql"])' "$(ls "$d"/snapshots-*.jsonl)")" \
    "['core', 'graphql', 'ts'] {'limit': 5000, 'remaining': 4978, 'reset': 1797442528, 'used': 22} {'limit': 5000, 'remaining': 4532, 'reset': 1797440666, 'used': 468}"
  local mode
  mode="$(stat -c '%a' "$d" 2>/dev/null || stat -f '%Lp' "$d")"
  check_eq "test_snapshot_and_report: log directory is mode 700" "${mode}" "700"
  mode="$(stat -c '%a' "$d"/snapshots-*.jsonl 2>/dev/null || stat -f '%Lp' "$d"/snapshots-*.jsonl)"
  check_eq "test_snapshot_and_report: snapshot file is mode 600" "${mode}" "600"
  # retention: files older than 14 days are deleted, newer ones kept
  : > "$d/calls-2000-01-01.jsonl"; : > "$d/snapshots-2000-01-01.jsonl"
  CFGMS_GH_USAGE_DIR="$d" PATH="${FAKE_PATH}" FAKE_RATE_LIMIT="${answer}" \
    bash "${SCRIPTS}/pipeline-helper.sh" gh-usage snapshot >/dev/null 2>&1
  [[ ! -e "$d/calls-2000-01-01.jsonl" && ! -e "$d/snapshots-2000-01-01.jsonl" ]]
  check "test_snapshot_and_report: snapshot deletes files older than 14 days" $?
  check_eq "test_snapshot_and_report: the current snapshot file is kept" "$(cat "$d"/snapshots-*.jsonl | wc -l | tr -d ' ')" "2"

  # Fixture: calls and snapshots inside the last hour, one call outside it.
  local f="${TMP}/t-report" f2="${TMP}/t-report-noreset"
  python3 - "$f" "$f2" <<'PY'
import json, os, sys
from datetime import datetime, timedelta, timezone
now = datetime.now(timezone.utc)
def put(d, prefix, ago_min, rec):
    os.makedirs(d, exist_ok=True)
    ts = now - timedelta(minutes=ago_min)
    rec = dict(rec, ts=ts.strftime("%Y-%m-%dT%H:%M:%SZ"))
    with open(os.path.join(d, f"{prefix}-{ts.strftime('%Y-%m-%d')}.jsonl"), "a") as fh:
        fh.write(json.dumps(rec) + "\n")
d, d2 = sys.argv[1], sys.argv[2]
C = lambda tool, kind, ex=0, rl=None: dict({"tool": tool, "root": "po-act", "kind": kind, "exit": ex}, **({"rate_limit": rl} if rl else {}))
put(d, "calls", 180, C("old-tool", "graphql"))            # outside the window
put(d, "calls", 50, C("alpha", "graphql"))
put(d, "calls", 40, C("alpha", "rate_limit"))             # not a host-logged command
put(d, "calls", 30, C("alpha", "local"))                  # not a host-logged command
put(d, "calls", 20, C("beta", "cli:pr", 1, "primary"))
put(d, "calls", 10, C("beta", "rest", 1, "secondary"))
S = lambda cu, cr, gu, gr: {"core": {"limit": 5000, "used": cu, "remaining": 5000 - cu, "reset": cr},
                            "graphql": {"limit": 5000, "used": gu, "remaining": 5000 - gu, "reset": gr}}
put(d, "snapshots", 120, S(1, 100, 1, 200))               # outside the window
put(d, "snapshots", 55, S(10, 100, 100, 200))
put(d, "snapshots", 35, S(15, 100, 130, 200))
put(d, "snapshots", 5, S(4, 101, 150, 200))               # core reset: lower bound
put(d2, "calls", 20, C("alpha", "graphql"))
put(d2, "snapshots", 50, S(10, 100, 100, 200))
put(d2, "snapshots", 5, S(12, 100, 103, 200))
PY
  out="$(CFGMS_GH_USAGE_DIR="$f" PATH="${FAKE_PATH}" bash "${SCRIPTS}/pipeline-helper.sh" gh-usage report --since 1h 2>&1)"
  [[ "${out}" == *"  alpha: 3"* && "${out}" == *"  beta: 2"* ]]
  check "test_snapshot_and_report: count per tool" $? "${out}"
  [[ "${out}" != *"old-tool"* ]]; check "test_snapshot_and_report: a call outside the window is not counted" $? "${out}"
  [[ "${out}" == *"  po-act: 5"* ]]; check "test_snapshot_and_report: count per root" $? "${out}"
  [[ "${out}" == *"beta: primary=1 secondary=1"* && "${out}" != *"alpha: primary"* ]]
  check "test_snapshot_and_report: rate-limit failures per tool" $? "${out}"
  [[ "${out}" == *"host-logged commands (excluding rate_limit and local): 3"* ]]
  check "test_snapshot_and_report: host-logged commands leave out rate_limit and local" $? "${out}"
  [[ "${out}" == *"  core: 9 (lower bound"* && "${out}" == *"  graphql: 50"$'\n'* ]]
  check "test_snapshot_and_report: budget used per resource, a reset marked lower bound" $? "${out}"
  [[ "${out}" == *"other callers (estimate): 56 (lower bound"* ]]
  check "test_snapshot_and_report: other callers (estimate) = 59 used - 3 host commands" $? "${out}"
  out="$(CFGMS_GH_USAGE_DIR="$f2" PATH="${FAKE_PATH}" bash "${SCRIPTS}/pipeline-helper.sh" gh-usage report --since 1h 2>&1)"
  [[ "${out}" == *"other callers (estimate): 4 = "* && "${out}" != *"lower bound"* ]]
  check "test_snapshot_and_report: a window with no reset is exact (5 used - 1)" $? "${out}"
  out="$(CFGMS_GH_USAGE_DIR="${TMP}/t-empty" PATH="${FAKE_PATH}" bash "${SCRIPTS}/pipeline-helper.sh" gh-usage report 2>&1)"
  [[ "${out}" == *"no snapshots in window"* ]]; check "test_snapshot_and_report: no snapshots in window" $? "${out}"
  rc=0; CFGMS_GH_USAGE_DIR="$f" bash "${SCRIPTS}/pipeline-helper.sh" gh-usage report --since 5d >/dev/null 2>&1 || rc=$?
  check_eq "test_snapshot_and_report: a bad --since is a usage error" "${rc}" "2"
  out="$(bash "${SCRIPTS}/pipeline-helper.sh" 2>&1)"
  [[ "${out}" == *"gh-usage snapshot"* && "${out}" == *"gh-usage report [--since <N>m|<N>h]"* ]]
  check "test_snapshot_and_report: the usage text lists gh-usage" $?
}

test_failed_log_write_changes_nothing() {
  # A log directory that cannot be created: the command's output and exit
  # status are unchanged.
  : > "${TMP}/not-a-dir"
  local out rc=0
  out="$( export CFGMS_GH_USAGE_DIR="${TMP}/not-a-dir/sub" PATH="${FAKE_PATH}" FAKE_OUT='out\n' FAKE_RC=5
          source "${LIB}" t6; gh pr view 1 2>&1 )" || rc=$?
  check_eq "test_failed_log_write_changes_nothing: exit status" "${rc}" "5"
  check_eq "test_failed_log_write_changes_nothing: output" "${out}" "out"
}

test_second_shim_copy_is_skipped() {
  # An FSM run's tooling snapshot activates its own shim copy in front of the
  # first: the real gh is still found, and the command is logged once.
  mkdir -p "${TMP}/snapcopy/lib"
  cp -p "${SCRIPTS}/gh_usage.py" "${TMP}/snapcopy/"
  cp -pR "${SHIM_DIR}" "${TMP}/snapcopy/lib/gh-shim"
  local d="${TMP}/t-two" out rc=0
  : > "${TMP}/two.log"
  out="$( export CFGMS_GH_USAGE_DIR="$d" FAKE_LOG="${TMP}/two.log" FAKE_OUT='real\n' \
            PATH="${TMP}/snapcopy/lib/gh-shim:${SHIM_DIR}:${FAKE_PATH}" CFGMS_GH_TOOL=t7
          gh pr view 1 )" || rc=$?
  check_eq "test_second_shim_copy_is_skipped: the real gh answers" "${rc}:${out}" "0:real"
  check_eq "test_second_shim_copy_is_skipped: the real gh ran once" "$(wc -l < "${TMP}/two.log" | tr -d ' ')" "1"
  check_eq "test_second_shim_copy_is_skipped: one log line" "$(calls "$d" | wc -l | tr -d ' ')" "1"
}

test_shim_finds_real_gh_and_forwards_signals() {
  # No real gh after the shim: exit 127 with one line.
  local out rc=0
  mkdir -p "${TMP}/emptybin"
  local py
  py="$(command -v python3)"
  out="$(PATH="${SHIM_DIR}:${TMP}/emptybin" CFGMS_GH_USAGE_DIR="${TMP}/t-none" \
         "${py}" "${SHIM_DIR}/gh" pr view 1 2>&1)" || rc=$?
  check_eq "test_shim_finds_real_gh_and_forwards_signals: no real gh exits 127" "${rc}" "127"
  check_eq "test_shim_finds_real_gh_and_forwards_signals: with one line" "$(printf '%s\n' "${out}" | wc -l | tr -d ' ')" "1"
  # SIGTERM to the shim reaches gh; the shim exits as gh did.
  cat > "${TMP}/sigbin-gh" <<EOF
#!/usr/bin/env bash
trap 'printf term > "${TMP}/sig.got"; exit 143' TERM
printf ready > "${TMP}/sig.ready"
while :; do sleep 0.1; done
EOF
  mkdir -p "${TMP}/sigbin"; mv "${TMP}/sigbin-gh" "${TMP}/sigbin/gh"; chmod +x "${TMP}/sigbin/gh"
  PATH="${SHIM_DIR}:${TMP}/sigbin:${PATH}" CFGMS_GH_USAGE_DIR="${TMP}/t-sig" "${SHIM_DIR}/gh" pr view 1 &
  local pid=$! i
  for i in $(seq 1 100); do [[ -f "${TMP}/sig.ready" ]] && break; sleep 0.05; done
  kill -TERM "${pid}"
  rc=0; wait "${pid}" || rc=$?
  [[ "$(cat "${TMP}/sig.got" 2>/dev/null)" == "term" ]]
  check "test_shim_finds_real_gh_and_forwards_signals: SIGTERM is forwarded to gh" $?
  check_eq "test_shim_finds_real_gh_and_forwards_signals: the shim exits with gh's status" "${rc}" "143"
}

# A failed check must not stop the suite: each check records its own result.
set +e
test_counts_one_line_per_command
test_passthrough_identical
test_rate_limit_classified
test_no_secret_in_log
test_inert_in_container
test_entry_scripts_activate
test_snapshot_and_report
test_failed_log_write_changes_nothing
test_second_shim_copy_is_skipped
test_shim_finds_real_gh_and_forwards_signals

echo "------------------------------------"
printf 'ran %d, failed %d\n' "${ran}" "${fail}"
[[ "${fail}" -eq 0 ]] || exit 1
