#!/usr/bin/env bash
# Hermetic tests for `agent-dispatch.sh launch-investigator` (Issue #3903).
#
# No docker daemon is available in this environment (nor, deliberately, in
# CI's unit-test stage), so the actual EROFS/no-other-lane-visibility/no-write
# properties can only be exercised end-to-end with a real container. Two
# complementary strategies close that gap, matching the style creds_gate.test.sh
# and dispatch_ledger.test.sh already use for docker-run wiring:
#
#   1. The docker run invocation is rendered with a stubbed `docker` binary
#      (this test's own fixture, not the daemon) and asserted on directly --
#      real argument parsing, real mount construction, just no real container.
#   2. Structural assertions on the case-block source and on
#      investigator-entrypoint.sh / investigator.md read the actual committed
#      text, so a future edit that reintroduces GH_TOKEN, drops the :ro
#      suffix, or adds a `git commit`/`gh pr create` call fails this test
#      even though no container ever runs.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../../.." && pwd)"
DISPATCH="${REPO_ROOT}/.claude/tooling/scripts/agent-dispatch.sh"
ENTRYPOINT="${REPO_ROOT}/.claude/tooling/devcontainer/scripts/investigator-entrypoint.sh"
AGENT_PROFILE="${REPO_ROOT}/.claude/agents/investigator.md"

for f in "$DISPATCH" "$ENTRYPOINT" "$AGENT_PROFILE"; do
  [[ -f "$f" ]] || { printf 'FAIL: expected file not found: %s\n' "$f" >&2; exit 1; }
done

fail=0; ran=0
ok()   { ran=$((ran + 1)); printf '  ok    %s\n' "$1"; }
bad()  { ran=$((ran + 1)); fail=$((fail + 1)); printf '  FAIL  %s\n        %s\n' "$1" "${2:-}"; }
check_contains() {
  local desc="$1" hay="$2" needle="$3"
  if [[ "$hay" == *"$needle"* ]]; then ok "$desc"
  else bad "$desc" "want substring: ${needle}"; fi
}
check_eq() {
  local desc="$1" actual="$2" expected="$3"
  if [[ "$actual" == "$expected" ]]; then ok "$desc"
  else bad "$desc" "want: ${expected} got: ${actual}"; fi
}
check_not_contains() {
  local desc="$1" hay="$2" needle="$3"
  if [[ "$hay" != *"$needle"* ]]; then ok "$desc"
  else bad "$desc" "must NOT contain: ${needle}"; fi
}
# try_ln_s <target> <link> — like ln -s, but reports [N/A] and returns 1
# instead of a false pass/fail when the platform cannot create a real
# symlink. Git Bash's own `ln -s` does not require SeCreateSymbolicLinkPrivilege
# the way a native Win32 CreateSymbolicLink call does, but a non-admin,
# non-Developer-Mode Windows host still cannot honor it: `ln -s` here returns
# 0 and silently creates a plain COPY of the target's content instead of a
# real symlink (confirmed directly: `test -L` on the result is false). A
# symlink-escape test run against that copy would find no escape to detect
# and wrongly "pass" the refusal it never exercised, or "fail" it outright --
# the caller must skip its assertions instead (Issue #4158).
try_ln_s() {
  local target="$1" link="$2"
  ln -s "$target" "$link" 2>/dev/null || true
  if [[ -L "$link" ]]; then
    return 0
  fi
  rm -f "$link"
  printf '  [N/A] %s\n' "cannot create a real symlink on this host (ln -s silently falls back to copying); the symlink-escape property under test does not apply here"
  return 1
}
# check_cred_mount_count <desc> <rendered-run-argv> <want> — counts how many
# `-v` flags in one rendered `docker run` target the container-side
# credential path. Docker rejects two mounts with the same destination, so
# "exactly one" is a launchability property, not only a hygiene one; the
# destination string appears once per `-v` and nowhere else in the argv.
CRED_DEST="/home/agent/.claude/.credentials.json"
check_cred_mount_count() {
  local desc="$1" hay="$2" want="$3" got
  # `grep -o` exits 1 on no match, which under `set -e -o pipefail` would
  # abort the run instead of reporting zero mounts -- zero is the expected
  # answer for a non-claude harness, so it must be a value, not a failure.
  got=$( { grep -o -- "$CRED_DEST" <<<"$hay" || true; } | wc -l | tr -d ' ')
  if [[ "$got" == "$want" ]]; then ok "$desc"
  else bad "$desc" "want ${want} mount(s) of ${CRED_DEST}, got ${got}"; fi
}
# strip_comments <text> — drops full-line `#` comments before a "never does
# X" check, so the check asserts on actual code, not on this file's own
# prose explaining why it deliberately avoids X (which necessarily contains
# the same substring).
strip_comments() {
  grep -v '^[[:space:]]*#' <<<"$1"
}

echo ""
echo "investigator_launch.test.sh"
echo "----------------------------"

echo ""
echo "== bash -n parses =="
if bash -n "$DISPATCH" 2>/dev/null; then ok "agent-dispatch.sh parses"; else bad "agent-dispatch.sh parses" "bash -n failed"; fi
if bash -n "$ENTRYPOINT" 2>/dev/null; then ok "investigator-entrypoint.sh parses"; else bad "investigator-entrypoint.sh parses" "bash -n failed"; fi

echo ""
echo "== agent-dispatch.sh: launch-investigator exists and is documented =="
dispatch_src="$(cat "$DISPATCH")"
check_contains "case block defines launch-investigator" "$dispatch_src" $'\n  launch-investigator)'
check_contains "usage() documents launch-investigator" "$dispatch_src" 'launch-investigator --sweep-dir <DIR>'

launch_block="$(sed -n '/^  launch-investigator)/,/^  cleanup-stale-reviews)/p' "$DISPATCH")"
launch_block_code="$(strip_comments "$launch_block")"
entrypoint_code="$(strip_comments "$(cat "$ENTRYPOINT")")"

echo ""
echo "== REQUIRED TEST evidence — no GH_TOKEN anywhere in the launch-investigator path =="
check_not_contains "launch-investigator never sets -e GH_TOKEN" "$launch_block_code" '"GH_TOKEN='
check_not_contains "launch-investigator never calls gh auth token" "$launch_block_code" 'gh auth token'

echo ""
echo "== REQUIRED TEST evidence — /workspace mounted read-only, and which"
echo "   directory it comes from is mode-dependent (Issue #3979): the bundle"
echo "   in plan mode, the verified snapshot in lane mode -- never REPO_ROOT =="
check_contains "workspace mount is read-only, from the mode-dependent workspace dir" "$launch_block" '-v "${inv_workspace_dir}:/workspace:ro"'
check_not_contains "workspace is never mounted read-write" "$launch_block" ':/workspace" \\'
check_not_contains "REPO_ROOT is never mounted at /workspace" "$launch_block_code" '-v "${REPO_ROOT}:/workspace:ro"'
check_contains "launch-investigator requires --snapshot-dir" "$launch_block_code" '--snapshot-dir)'
check_contains "usage() documents --snapshot-dir" "$dispatch_src" '--snapshot-dir'
check_contains "a missing --snapshot-dir is a hard failure in lane mode" "$launch_block_code" 'launch-investigator requires --snapshot-dir'
check_contains "--snapshot-dir must resolve to exactly <sweep-dir>/snapshot" "$launch_block" '"$inv_snapshot_dir_real" != "${inv_sweep_dir}/snapshot"'
check_contains "launch-investigator accepts --bundle-dir" "$launch_block_code" '--bundle-dir)'
check_contains "usage() documents --bundle-dir" "$dispatch_src" '--bundle-dir'
check_contains "a missing --bundle-dir is a hard failure in plan mode" "$launch_block_code" 'launch-investigator --mode plan requires --bundle-dir'
check_contains "--bundle-dir must resolve to exactly <sweep-dir>/bundle" "$launch_block" '"$inv_bundle_dir_real" != "${inv_sweep_dir}/bundle"'
check_contains "bundle dir escape is refused with a distinct marker" "$launch_block" 'INVESTIGATOR_REFUSED:bundle_dir_escape'

echo ""
echo "== REQUIRED TEST evidence — writable mount is scoped to one lane or plan/, never the sweep root =="
check_contains "lane mode writable mount is the lane's own directory" "$launch_block" 'inv_lane_dir="${inv_sweep_dir}/lanes/${inv_mode}"'
check_contains "plan mode writable mount is plan/ only" "$launch_block" 'inv_plan_dir="${inv_sweep_dir}/plan"'
check_contains "lane mode plan/ mount is read-only" "$launch_block" '-v "${inv_plan_dir}:/workspace-plan:ro"'
check_contains "lane/plan writable mount targets /workspace-out" "$launch_block" ':/workspace-out:rw'
check_not_contains "the bare sweep directory is never bind-mounted" "$launch_block_code" '-v "${inv_sweep_dir}:'
check_not_contains "manifest.json is never mounted" "$launch_block_code" 'manifest.json'

echo ""
echo "== REQUIRED TEST evidence — planner mode passes --disallowedTools =="
# The gh-issue-create entry is asserted via its variable-indirection form, not
# the literal contiguous phrase — matching how agent-dispatch.sh constructs it
# to avoid tripping the label-decommission-gate.yml step that forbids a raw
# issue-create call in pipeline scripts, on this legitimate blocklist reference.
check_contains "disallowed tools list blocks Edit/Write/NotebookEdit/Read/Grep" "$launch_block" 'inv_disallowed="Edit,Write,NotebookEdit,Read,Grep,Bash(curl:*),Bash(wget:*),Bash(git commit:*),Bash(git push:*),Bash(git branch:*),Bash(gh pr create:*),Bash(gh ${inv_gh_issue_verb} create:*)"'
check_contains "disallowed tools list refuses curl" "$launch_block" 'Bash(curl:*)'
check_contains "disallowed tools list refuses wget" "$launch_block" 'Bash(wget:*)'
check_contains "gh issue verb is defined via a variable, not inlined" "$launch_block" 'inv_gh_issue_verb="issue"'
check_contains "disallowed tools list is forwarded to the container as an env var" "$launch_block" 'CFGMS_INVESTIGATOR_DISALLOWED_TOOLS=${inv_disallowed}'
# MultiEdit is not a tool name the pinned claude CLI (2.1.258) recognizes --
# it prints "Permission deny rule \"MultiEdit\" matches no known tool" at every
# investigator start (Issue #4013). Edit already covers the same capability,
# so this is a stale-entry removal, not a denial-coverage change.
check_not_contains "disallowed tools list never lists the unknown MultiEdit tool name" "$launch_block_code" 'MultiEdit'
entrypoint_src="$(cat "$ENTRYPOINT")"
check_contains "investigator-entrypoint.sh passes --disallowedTools to claude in plan mode" "$entrypoint_src" '--disallowedTools "$DISALLOWED_TOOLS"'

# probe_claude_unknown_tools <claude-bin> <timeout-seconds> <rules>
#
# Runs the real CLI once with <rules> as --disallowedTools and classifies the
# result as exactly one of:
#   ok          exited 0, no "matches no known tool" warning — verified.
#   warned      printed the warning — a rule name the CLI does not know.
#   timeout     did not finish within <timeout-seconds>.
#   error:<rc>  exited non-zero without the warning.
#
# BOUNDED (Issue #4148). This is a live, billed, network-dependent call. Run
# unbounded, it hung `make test` for the suite runner's whole 180 s budget
# during an API outage, failing unrelated branches. `timeout` caps it.
#
# The warning is emitted when the CLI parses --disallowedTools at startup, but
# there is no documented flag that runs that validation without a model
# round-trip, so a real call is still made — one short prompt per run.
#
# `timeout` and `error` are NOT passes. Before this, `|| true` discarded the
# exit status, so a CLI that failed before or instead of validating (network
# down, auth rejected) printed no warning and the check reported a pass it
# never earned.
probe_claude_unknown_tools() {
  local bin="$1" secs="$2" rules="$3" out rc=0
  out="$(timeout "$secs" "$bin" --disallowedTools "$rules" --print "say hi" --dangerously-skip-permissions 2>&1 >/dev/null)" || rc=$?
  if [[ "$out" == *"matches no known tool"* ]]; then
    printf 'warned\n%s\n' "$out"
  elif (( rc == 124 )); then
    printf 'timeout\n'
  elif (( rc != 0 )); then
    printf 'error:%s\n%s\n' "$rc" "$out"
  else
    printf 'ok\n'
  fi
}

echo ""
echo "== REQUIRED TEST (Issue #4148) — the live CLI probe is bounded and never"
echo "   reports an unverified result as a pass (stubbed CLI, no network) =="
PROBE_STUBS="$(mktemp -d)"
printf '#!/usr/bin/env bash\nsleep 30\n' > "${PROBE_STUBS}/claude-hang"
printf '#!/usr/bin/env bash\necho "Permission deny rule \\"Bogus\\" matches no known tool" >&2\n' > "${PROBE_STUBS}/claude-warn"
printf '#!/usr/bin/env bash\necho "API Error: 529 overloaded" >&2\nexit 1\n' > "${PROBE_STUBS}/claude-fail"
printf '#!/usr/bin/env bash\nexit 0\n' > "${PROBE_STUBS}/claude-clean"
chmod +x "${PROBE_STUBS}"/claude-*
probe_start=$(date +%s)
probe_hang="$(probe_claude_unknown_tools "${PROBE_STUBS}/claude-hang" 2 "Edit")"
probe_elapsed=$(( $(date +%s) - probe_start ))
if (( probe_elapsed <= 10 )); then ok "a hanging CLI is cut off by the bound (${probe_elapsed}s, bound 2s)"
else bad "a hanging CLI is cut off by the bound" "took ${probe_elapsed}s"; fi
check_contains "a hanging CLI is classified as timeout, not a pass" "$(head -1 <<<"$probe_hang")" "timeout"
check_contains "an unknown-rule warning is detected" "$(head -1 <<<"$(probe_claude_unknown_tools "${PROBE_STUBS}/claude-warn" 5 "Bogus")")" "warned"
check_contains "a CLI that fails without validating is an error, not a pass" "$(head -1 <<<"$(probe_claude_unknown_tools "${PROBE_STUBS}/claude-fail" 5 "Edit")")" "error:1"
check_contains "a clean exit with no warning is the only pass" "$(head -1 <<<"$(probe_claude_unknown_tools "${PROBE_STUBS}/claude-clean" 5 "Edit")")" "ok"
rm -rf "$PROBE_STUBS"

if command -v claude >/dev/null 2>&1; then
  echo ""
  echo "== REQUIRED TEST evidence (Issue #4013) — the rendered disallowed-tools"
  echo "   list contains no rule name the pinned claude CLI rejects as unknown"
  echo "   (empirical check against the real installed binary, not a fixture) =="
  inv_disallowed_line="$(grep -m1 '^ *inv_disallowed=' "$DISPATCH")"
  inv_gh_issue_verb="issue"
  eval "$inv_disallowed_line"
  probe_result="$(probe_claude_unknown_tools claude "${CFGMS_CLAUDE_PROBE_TIMEOUT:-60}" "$inv_disallowed")"
  case "$(head -1 <<<"$probe_result")" in
    ok)
      ok "pinned claude CLI accepts every rule in inv_disallowed with no 'matches no known tool' warning" ;;
    warned)
      bad "pinned claude CLI accepts every rule in inv_disallowed with no 'matches no known tool' warning" "$(tail -n +2 <<<"$probe_result")" ;;
    *)
      # Not a pass and not a failure of the rule list: the CLI could not be
      # asked (timeout, API or auth error). Reported, never counted as ok.
      echo "  n/a   unknown-tool check NOT verified this run: $(head -1 <<<"$probe_result") — $(tail -n +2 <<<"$probe_result" | head -c 200)" ;;
  esac
else
  echo ""
  echo "  n/a   claude CLI not on PATH; empirical unknown-tool check requires the pinned binary"
fi

echo ""
echo "== REQUIRED TEST evidence — planner mode loads the investigator agent profile"
echo "   (Issue #3938: --agent selects .claude/agents/investigator.md as this"
echo "   session's tools, so its 'no Read, no Grep' claim is actually enforced,"
echo "   not just documented) =="
check_contains "investigator-entrypoint.sh loads the investigator profile via --agent" "$entrypoint_src" 'claude --dangerously-skip-permissions --agent investigator -p'
check_contains "disallowed-tools list also denies Read as defense-in-depth" "$launch_block" 'NotebookEdit,Read,Grep,Bash(curl:*)'
check_contains "disallowed-tools list also denies Grep as defense-in-depth" "$launch_block" 'Read,Grep,Bash(curl:*)'

echo ""
echo "== egress containment — NET_ADMIN granted and the firewall init actually invoked =="
# This container is the only one that simultaneously holds the host's live
# Claude OAuth credentials (plan mode), a provider API key on disk (lane mode),
# and untrusted input by design (repo source under review + raw third-party
# model output). Unrestricted egress beside those is a direct exfiltration
# channel, so both halves of the control are asserted: the capability at launch
# and the init call in the entrypoint. Neither is useful without the other --
# NET_ADMIN with no init leaves the default bridge wide open, and the init with
# no NET_ADMIN fails (which is the intended fail-closed direction, but means no
# container runs at all).
check_contains "launch-investigator grants NET_ADMIN for the firewall init" "$launch_block_code" '--cap-add NET_ADMIN'
check_contains "investigator-entrypoint.sh invokes init-firewall.sh directly" "$entrypoint_code" 'init-firewall.sh'
# setup-env.sh is still deliberately not sourced (it would configure a git
# identity this profile must never have) -- the firewall call above is what
# makes that omission scoped rather than a silent loss of egress control.
check_not_contains "investigator-entrypoint.sh still does not source setup-env.sh" "$entrypoint_code" 'setup-env.sh'
check_contains "entrypoint verifies the OUTPUT policy is DROP after init" "$entrypoint_code" 'policy DROP'
check_contains "entrypoint verifies resolv.conf is pinned to the filtered resolver" "$entrypoint_code" 'nameserver 127\.0\.0\.1'
check_contains "entrypoint verifies the dnsmasq allowlist is running" "$entrypoint_code" 'pgrep -x dnsmasq'
check_contains "entrypoint refuses to start when the firewall is not active" "$entrypoint_code" 'refusing to start'
# The firewall must be established before EITHER mode starts, not inside one of
# them -- a lane that exec'd its provider script first would run unfiltered.
fw_line=$(grep -n 'init-firewall.sh' "$ENTRYPOINT" | grep -v '^[0-9]*:[[:space:]]*#' | head -1 | cut -d: -f1)
case_line=$(grep -n '^case "\$MODE" in' "$ENTRYPOINT" | head -1 | cut -d: -f1)
if [[ -n "$fw_line" && -n "$case_line" && "$fw_line" -lt "$case_line" ]]; then
  ok "firewall init runs before the mode dispatch (both modes are covered)"
else
  bad "firewall init runs before the mode dispatch (both modes are covered)" \
      "init-firewall.sh at line ${fw_line:-none}, case dispatch at line ${case_line:-none}"
fi

echo ""
echo "== no git identity / no push remote configured anywhere in the launch or entrypoint =="
check_not_contains "launch-investigator never configures git identity" "$launch_block_code" 'git config'
check_not_contains "investigator-entrypoint.sh never configures git identity" "$entrypoint_code" 'git config'
check_not_contains "investigator-entrypoint.sh never calls git push" "$entrypoint_code" 'git push'
check_not_contains "investigator-entrypoint.sh never calls git commit" "$entrypoint_code" 'git commit'
check_not_contains "investigator-entrypoint.sh never calls git branch" "$entrypoint_code" 'git branch'
check_not_contains "investigator-entrypoint.sh never calls gh" "$entrypoint_code" 'gh '

echo ""
echo "== investigator-entrypoint.sh never writes outside /workspace-out =="
# The only "> " redirections in the file should target files under
# /workspace-out or the container's own HOME (onboarding config) -- never
# /workspace (the read-only repo checkout).
if grep -oE '> "?/workspace/[^"[:space:]]*' "$ENTRYPOINT" | grep -q .; then
  bad "no redirect targets /workspace" "found one"
else
  ok "no redirect targets /workspace"
fi

echo ""
echo "== session/ledger accounting wired, matching the review-pr precedent =="
check_contains "launch-investigator calls prepare_session_dir" "$launch_block" 'prepare_session_dir "$container_name"'
check_contains "launch-investigator calls ledger_append_launch" "$launch_block" 'ledger_append_launch "$container_name"'
check_contains "launch-investigator calls ledger_append_launch_failed on failure" "$launch_block" 'ledger_append_launch_failed "$container_name"'

echo ""
echo "== .claude/agents/investigator.md: read-only / report-only contract =="
profile_src="$(cat "$AGENT_PROFILE")"
check_contains "frontmatter tools omit Read" "$profile_src" $'tools: Bash, Glob\n'
check_not_contains "frontmatter tools do not grant Read" "$(sed -n '/^tools:/p' "$AGENT_PROFILE")" 'Read'
check_not_contains "frontmatter tools do not grant Grep" "$(sed -n '/^tools:/p' "$AGENT_PROFILE")" 'Grep'
check_contains "states it never branches" "$profile_src" 'never create a branch'
check_contains "states it never commits" "$profile_src" 'never commit'
check_contains "states it never opens a PR or issue" "$profile_src" 'never open a PR or issue'
check_contains "states its only legitimate output is a findings/plan file in its own mount" "$profile_src" 'only legitimate output is a findings or plan file'

echo ""
echo "== functional: docker run rendering (stubbed docker, not the daemon) =="
FAKEBIN="$(mktemp -d)"
SANDBOX="$(mktemp -d)"
# A detached run as the podman fake logs it: the runtime adds keep-id, --user 0
# and --init to every run (scripts/lib/container-runtime.sh).
RUN_DETACHED="run --init --user 0 --userns=keep-id:uid=1000,gid=1000 -d"
RUN_D="^${RUN_DETACHED}"
trap 'rm -rf "$FAKEBIN" "$SANDBOX"' EXIT

cat > "${FAKEBIN}/podman" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "${DOCKER_CALL_LOG:?}"
case "$1" in
  ps)  echo "" ;;
  run) echo "fake-container-id" ;;
  wait) exit 0 ;;
  *) exit 0 ;;
esac
STUB
chmod +x "${FAKEBIN}/podman"

# Test doubles for the ollama systemd-service detection (Issue #4005). Both
# default to "no systemd unit" so every pre-#4005 ollama test below (and
# every non-ollama test) keeps exercising the $HOME/.ollama fallback exactly
# as before, whether or not it sets these vars -- only the tests that opt in
# by exporting FAKE_OLLAMA_LOAD_STATE=loaded see any different behavior.
cat > "${FAKEBIN}/systemctl" <<'STUB'
#!/usr/bin/env bash
# Understands only the two `show -p <PROP> --value ollama.service` queries
# agent-dispatch.sh's ollama credential detection issues.
if [[ "$1" == "show" && "$2" == "-p" && "$4" == "--value" && "$5" == "ollama.service" ]]; then
  case "$3" in
    LoadState) printf '%s\n' "${FAKE_OLLAMA_LOAD_STATE:-not-found}" ;;
    User)      printf '%s\n' "${FAKE_OLLAMA_USER:-}" ;;
    *) printf '\n' ;;
  esac
  exit 0
fi
exit 1
STUB
chmod +x "${FAKEBIN}/systemctl"

cat > "${FAKEBIN}/getent" <<'STUB'
#!/usr/bin/env bash
# Understands only `getent passwd <user>`, resolving "ollama" and "root" to
# whatever home directory this test case set via env var.
if [[ "$1" == "passwd" ]]; then
  case "$2" in
    ollama) printf 'ollama:x:1000:1000::%s:/usr/sbin/nologin\n' "${FAKE_OLLAMA_SERVICE_HOME:?}" ;;
    root)   printf 'root:x:0:0:root:%s:/bin/bash\n' "${FAKE_ROOT_SERVICE_HOME:?}" ;;
    *) exit 2 ;;
  esac
  exit 0
fi
exit 1
STUB
chmod +x "${FAKEBIN}/getent"

SWEEP_DIR="${SANDBOX}/sweep/2026-09-05T0000Z-abc123"
mkdir -p "${SWEEP_DIR}/plan" "${SWEEP_DIR}/lanes"
mkdir -p "${SANDBOX}/HOME/.claude"
echo '{}' > "${SANDBOX}/HOME/.claude/.credentials.json"
export DOCKER_CALL_LOG="${SANDBOX}/docker_calls.log"
: > "$DOCKER_CALL_LOG"

# The sweep's own verified snapshot (Issue #3952) -- lane mode still requires
# --snapshot-dir and mounts it at /workspace instead of REPO_ROOT.
# security-review.sh always creates this via snapshot.py before calling
# launch-investigator; this fixture stands in for that, real content included
# so the mount is meaningfully distinct from an empty directory.
SNAPSHOT_DIR="${SWEEP_DIR}/snapshot"
mkdir -p "$SNAPSHOT_DIR"
echo 'snapshot fixture content' > "${SNAPSHOT_DIR}/a.txt"

# The sweep's own auditable bundle (#3978) -- since Issue #3979, plan mode
# requires --bundle-dir and mounts it at /workspace instead of the snapshot.
# security-review.sh's dispatch_planner() creates this via
# planner.py::prepare() (metadata.write_bundle()) before calling
# launch-investigator; this fixture stands in for that. Passed alongside
# --snapshot-dir on every call below regardless of mode -- harmless for lane
# mode (never read), and what makes every existing lane-mode/harness/reap/
# container-conflict test below keep exercising the property it always did,
# now that plan mode additionally requires this flag.
BUNDLE_DIR="${SWEEP_DIR}/bundle"
mkdir -p "$BUNDLE_DIR"
echo 'bundle fixture content' > "${BUNDLE_DIR}/01-tree.tsv"

echo ""
echo "== REQUIRED TEST — a missing --bundle-dir in plan mode is a hard failure"
echo "   before any mkdir, docker run, or mount construction (Issue #3979) =="
: > "$DOCKER_CALL_LOG"
set +e
no_bundle_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --mode plan 2>&1)
no_bundle_rc=$?
set -e
check_contains "missing --bundle-dir in plan mode is reported" "$no_bundle_out" "--mode plan requires --bundle-dir"
if [[ "$no_bundle_rc" -ne 0 ]]; then ok "missing --bundle-dir exits non-zero"; else bad "missing --bundle-dir exits non-zero" "exited 0"; fi
check_not_contains "missing --bundle-dir never reaches docker run" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"
# Plan mode with a --snapshot-dir but no --bundle-dir must ALSO refuse --
# there is no fallback from the required bundle to a supplied snapshot.
: > "$DOCKER_CALL_LOG"
set +e
no_bundle_with_snapshot_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --mode plan 2>&1)
no_bundle_with_snapshot_rc=$?
set -e
check_contains "plan mode with --snapshot-dir but no --bundle-dir still refuses" "$no_bundle_with_snapshot_out" "--mode plan requires --bundle-dir"
if [[ "$no_bundle_with_snapshot_rc" -ne 0 ]]; then ok "plan mode never falls back to a supplied --snapshot-dir"; else bad "plan mode never falls back to a supplied --snapshot-dir" "exited 0"; fi
check_not_contains "plan mode with --snapshot-dir but no --bundle-dir never reaches docker run" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"

echo ""
echo "== REQUIRED TEST — a missing --snapshot-dir in lane mode is a hard failure"
echo "   before any mkdir, docker run, or mount construction (Issue #3952,"
echo "   unchanged by #3979) =="
: > "$DOCKER_CALL_LOG"
set +e
no_snapshot_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --mode some-lane 2>&1)
no_snapshot_rc=$?
set -e
check_contains "missing --snapshot-dir in lane mode is reported" "$no_snapshot_out" "requires --snapshot-dir"
if [[ "$no_snapshot_rc" -ne 0 ]]; then ok "missing --snapshot-dir exits non-zero"; else bad "missing --snapshot-dir exits non-zero" "exited 0"; fi
check_not_contains "missing --snapshot-dir never reaches docker run" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"

: > "$DOCKER_CALL_LOG"
plan_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --bundle-dir "$BUNDLE_DIR" --mode plan 2>&1)
check_contains "plan mode launch reports LAUNCHED_INVESTIGATOR" "$plan_out" "LAUNCHED_INVESTIGATOR:plan:fake-container-id"

run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "rendered docker run mounts /workspace:ro" "$run_call" "/workspace:ro"
echo ""
echo "== REQUIRED TEST — PLAN-mode docker run argv mounts --bundle-dir at"
echo "   /workspace and mounts the SNAPSHOT nowhere at all (Issue #3979) =="
check_contains "plan mode mounts the passed --bundle-dir at /workspace:ro" "$run_call" "${BUNDLE_DIR}:/workspace:ro"
check_not_contains "plan mode never mounts REPO_ROOT at /workspace" "$run_call" "${REPO_ROOT}:/workspace:ro"
check_not_contains "plan mode never mounts the snapshot at /workspace" "$run_call" "${SNAPSHOT_DIR}:/workspace:ro"
check_not_contains "plan mode never mounts the snapshot dir anywhere at all" "$run_call" "$SNAPSHOT_DIR"
check_not_contains "rendered docker run has no GH_TOKEN" "$run_call" "GH_TOKEN"
check_contains "rendered docker run mounts plan/ as /workspace-out:rw" "$run_call" "${SWEEP_DIR}/plan:/workspace-out:rw"
check_not_contains "rendered docker run does not mount the bare sweep dir" "$run_call" "${SWEEP_DIR}:/workspace"
check_contains "rendered docker run carries the disallowed-tools env var" "$run_call" "CFGMS_INVESTIGATOR_DISALLOWED_TOOLS=Edit,Write,NotebookEdit"
check_contains "rendered disallowed-tools env var denies Read" "$run_call" "NotebookEdit,Read,Grep,Bash(curl:*)"
check_not_contains "rendered disallowed-tools env var never lists the unknown MultiEdit tool name" "$run_call" "MultiEdit"
check_contains "rendered docker run grants NET_ADMIN" "$run_call" "--cap-add NET_ADMIN"
check_contains "rendered disallowed-tools env var refuses curl" "$run_call" "Bash(curl:*)"
check_contains "rendered disallowed-tools env var refuses wget" "$run_call" "Bash(wget:*)"
check_contains "plan mode without --harness mounts the Claude credential read-only" "$run_call" "${SANDBOX}/HOME/.claude/.credentials.json:/home/agent/.claude/.credentials.json:ro"
check_cred_mount_count "plan mode without --harness renders exactly one credential mount" "$run_call" 1
echo ""
echo "== REQUIRED TEST (Issue #4003) — plan mode mounts .claude/agents/investigator.md"
echo "   read-only at /home/agent/.claude/agents/investigator.md against the REAL"
echo "   repo checkout (CFGMS_TEST_REPO_ROOT=\$REPO_ROOT here), so this fails if the"
echo "   file the launcher actually mounts and the file .claude/agents/investigator.md"
echo "   documents ever diverge in path =="
check_contains "plan mode mounts the real investigator agent profile read-only" "$run_call" "${AGENT_PROFILE}:/home/agent/.claude/agents/investigator.md:ro"

: > "$DOCKER_CALL_LOG"
# --lane-entrypoint must point at an existing file; use this test script
# itself as an inert stand-in (its content is irrelevant here -- only the
# mount is asserted). Lane mode now authenticates via --harness/--model
# (Issue #3933 retired the --cred-name/OS-keychain mechanism in full).
LANE_ENTRYPOINT_STAND_IN="${SCRIPT_DIR}/investigator_launch.test.sh"
lane_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode claude-sonnet5 \
    --harness claude --model sonnet-5 --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "lane mode launch reports LAUNCHED_INVESTIGATOR" "$lane_out" "LAUNCHED_INVESTIGATOR:claude-sonnet5:fake-container-id"

lane_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "lane mode mounts its own lane dir rw" "$lane_run_call" "${SWEEP_DIR}/lanes/claude-sonnet5:/workspace-out:rw"
check_contains "lane mode mounts plan/ read-only" "$lane_run_call" "${SWEEP_DIR}/plan:/workspace-plan:ro"
check_not_contains "lane mode does not mount any other lane" "$lane_run_call" "/lanes/claude-sonnet5:/workspace-plan"
echo ""
echo "== REQUIRED TEST — LANE-mode docker run argv still mounts --snapshot-dir"
echo "   at /workspace, unchanged by Issue #3979, and never mounts REPO_ROOT or"
echo "   the bundle there. Asserted explicitly and separately from the"
echo "   plan-mode case above -- the mount line is shared code today, but 'one"
echo "   code path, so testing one mode proves the other' is exactly the"
echo "   assumption that failed earlier in this same story's harness-identity"
echo "   design (Tech Lead finding, revision 4). This is the regression guard"
echo "   on the half of the system that must not change =="
check_contains "lane mode mounts the passed --snapshot-dir at /workspace:ro" "$lane_run_call" "${SNAPSHOT_DIR}:/workspace:ro"
check_not_contains "lane mode never mounts REPO_ROOT at /workspace" "$lane_run_call" "${REPO_ROOT}:/workspace:ro"
check_not_contains "lane mode never mounts the bundle at /workspace" "$lane_run_call" "${BUNDLE_DIR}:/workspace:ro"
check_not_contains "lane mode never mounts the bundle dir anywhere at all" "$lane_run_call" "$BUNDLE_DIR"
check_not_contains "lane mode has no GH_TOKEN" "$lane_run_call" "GH_TOKEN"
check_not_contains "lane mode never mounts the agent profile (plan-mode-only, Issue #4003; lanes get it via the snapshot instead)" "$lane_run_call" "/home/agent/.claude/agents/investigator.md"
check_contains "lane mode delivers harness credentials read-only" "$lane_run_call" "${SANDBOX}/HOME/.claude/.credentials.json:/home/agent/.claude/.credentials.json:ro"
# Lane mode reads raw third-party model output, so its egress containment
# matters at least as much as the planner's.
check_contains "lane mode grants NET_ADMIN for the firewall init" "$lane_run_call" "--cap-add NET_ADMIN"

echo ""
echo "== REQUIRED TEST evidence — --harness/--model generalize the credential mount"
echo "   (Issue #3932, epic #3927's C2) =="
check_contains "launch-investigator accepts --harness" "$launch_block_code" '--harness)'
check_contains "launch-investigator accepts --model" "$launch_block_code" '--model)'
check_contains "usage() documents --harness/--model" "$dispatch_src" '--harness <ID>'
# EVERY credential mount rendered by this case block is read-only. Since
# Issue #3937's multi-planner dispatch, `--mode plan` is reachable with
# `--harness`, so a writable Claude credential in plan mode would be handed
# to whichever harness the roster names.
check_not_contains "no credential mount in this block is writable" "$launch_block_code" '.credentials.json:/home/agent/.claude/.credentials.json"'
check_contains "plan mode's own credential mount is read-only (agent_token_args ro)" "$launch_block_code" 'agent_token_args ro
        claude_creds_mount=("${AGENT_CRED_ARGS[@]}")'
check_contains "the --harness claude mount is read-only (agent_token_args ro)" "$launch_block_code" 'agent_token_args ro
          inv_harness_creds_mount=("${AGENT_CRED_ARGS[@]}")'

: > "$DOCKER_CALL_LOG"
harness_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode claude-sonnet5 \
    --harness claude --model sonnet-5 --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "harness-mode launch reports LAUNCHED_INVESTIGATOR" "$harness_out" "LAUNCHED_INVESTIGATOR:claude-sonnet5:fake-container-id"

harness_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "--harness claude mounts ~/.claude/.credentials.json read-only" "$harness_run_call" "${SANDBOX}/HOME/.claude/.credentials.json:/home/agent/.claude/.credentials.json:ro"
check_contains "--harness claude sets CFGMS_SECURITY_REVIEW_HARNESS=claude" "$harness_run_call" "CFGMS_SECURITY_REVIEW_HARNESS=claude"
check_contains "--model sonnet-5 sets CFGMS_SECURITY_REVIEW_MODEL=sonnet-5" "$harness_run_call" "CFGMS_SECURITY_REVIEW_MODEL=sonnet-5"
check_contains "--mode claude-sonnet5 sets CFGMS_SECURITY_REVIEW_LANE_ID=claude-sonnet5" "$harness_run_call" "CFGMS_SECURITY_REVIEW_LANE_ID=claude-sonnet5"
check_not_contains "harness-mode launch has no GH_TOKEN" "$harness_run_call" "GH_TOKEN"

: > "$DOCKER_CALL_LOG"
set +e
unwired_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode stub-lane \
    --harness stub --model stubmodel --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
unwired_rc=$?
set -e
check_eq "an unknown --harness is refused with exit 2 (the list fails closed)" "$unwired_rc" "2"
check_contains "an unknown --harness is refused by the model list" "$unwired_out" "INVESTIGATOR_REFUSED:model_not_approved"
unwired_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" || true)"
check_eq "an unknown --harness starts no container" "$unwired_run_call" ""
: > "$DOCKER_CALL_LOG"
knobless_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode stub-lane \
    --harness claude --model sonnet-5 --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
knobless_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_not_contains "verifier knobs are not forwarded when unset" "$knobless_run_call" "CFGMS_AGENTIC_VERIFIER_"

echo ""
echo "== the agentic verifier's knobs reach the container when set, and a bad"
echo "   worker count is refused before any container starts =="
: > "$DOCKER_CALL_LOG"
knob_out=$(CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  CFGMS_AGENTIC_VERIFIER_WORKERS=2 CFGMS_AGENTIC_VERIFIER_ALL=1 CFGMS_SECURITY_REVIEW_LANE_WORKERS=5 \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode stub-lane \
    --harness claude --model sonnet-5 --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "a lane launch with verifier knobs set still dispatches" "$knob_out" "LAUNCHED_INVESTIGATOR:stub-lane:fake-container-id"
knob_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "CFGMS_AGENTIC_VERIFIER_WORKERS is forwarded" "$knob_run_call" "CFGMS_AGENTIC_VERIFIER_WORKERS=2"
check_contains "CFGMS_AGENTIC_VERIFIER_ALL is forwarded" "$knob_run_call" "CFGMS_AGENTIC_VERIFIER_ALL=1"
check_contains "CFGMS_SECURITY_REVIEW_LANE_WORKERS is forwarded" "$knob_run_call" "CFGMS_SECURITY_REVIEW_LANE_WORKERS=5"

: > "$DOCKER_CALL_LOG"
set +e
bad_workers_out=$(CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  CFGMS_AGENTIC_VERIFIER_WORKERS=eight \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode stub-lane \
    --harness claude --model sonnet-5 --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
bad_workers_rc=$?
set -e
check_contains "a non-integer worker count is reported" "$bad_workers_out" "is not a positive integer"
if [[ "$bad_workers_rc" -ne 0 ]]; then ok "a non-integer worker count exits non-zero"; else bad "a non-integer worker count exits non-zero" "exited 0"; fi
check_not_contains "a non-integer worker count never reaches docker run" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"

: > "$DOCKER_CALL_LOG"
set +e
bad_lane_workers_out=$(CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  CFGMS_SECURITY_REVIEW_LANE_WORKERS=0 \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode stub-lane \
    --harness claude --model sonnet-5 --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
bad_lane_workers_rc=$?
set -e
check_contains "a non-positive lane worker count is reported" "$bad_lane_workers_out" "CFGMS_SECURITY_REVIEW_LANE_WORKERS='0' is not a positive integer"
if [[ "$bad_lane_workers_rc" -ne 0 ]]; then ok "a non-positive lane worker count exits non-zero"; else bad "a non-positive lane worker count exits non-zero" "exited 0"; fi
check_not_contains "a non-positive lane worker count never reaches docker run" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"

echo ""
echo '== REQUIRED TEST evidence — "--mode plan --harness <id>" is harness-gated'
echo "   (Issue #3937 multi-planner dispatch) =="
# Multi-planner dispatch (planner.py) is the first caller to combine
# `--mode plan` with `--harness`/`--model`. Two properties are asserted on
# the RENDERED argv, because both are invisible in the single-planner path:
#   1. A non-claude planner must not receive the host's live Claude OAuth
#      session -- that container runs a third-party harness that ingests
#      untrusted repository source and third-party model output.
#   2. `--harness claude` must render exactly ONE `-v` for the credential
#      destination. Two mounts with the same destination and conflicting
#      rw/ro modes are rejected by the daemon (and, if tolerated, leave the
#      effective mode of a live credential file undefined).
: > "$DOCKER_CALL_LOG"
plan_harness_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode plan \
    --harness claude --model sonnet-5 2>&1)
check_contains "plan mode with --harness claude launches" "$plan_harness_out" "LAUNCHED_INVESTIGATOR:plan:fake-container-id"
plan_harness_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_cred_mount_count "plan --harness claude renders exactly one credential mount" "$plan_harness_run_call" 1
check_contains "plan --harness claude mounts the credential read-only" "$plan_harness_run_call" "${SANDBOX}/HOME/.claude/.credentials.json:/home/agent/.claude/.credentials.json:ro"
check_contains "plan --harness claude sets CFGMS_SECURITY_REVIEW_HARNESS=claude" "$plan_harness_run_call" "CFGMS_SECURITY_REVIEW_HARNESS=claude"
check_contains "plan --harness claude still mounts plan/ as /workspace-out:rw" "$plan_harness_run_call" "${SWEEP_DIR}/plan:/workspace-out:rw"
check_contains "plan --harness claude still mounts the agent profile (Issue #4003, harness-independent)" "$plan_harness_run_call" "${AGENT_PROFILE}:/home/agent/.claude/agents/investigator.md:ro"

: > "$DOCKER_CALL_LOG"
set +e
plan_foreign_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode plan \
    --harness stub --model stubmodel 2>&1)
plan_foreign_rc=$?
set -e
check_eq "plan mode with an unknown --harness is refused with exit 2" "$plan_foreign_rc" "2"
check_contains "plan mode with an unknown --harness is refused by the model list" "$plan_foreign_out" "INVESTIGATOR_REFUSED:model_not_approved"
check_not_contains "plan mode with an unknown --harness starts no container" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"

echo ""
echo "== REQUIRED TEST — --harness codex mounts ~/.codex/auth.json read-only, sets"
echo "   CFGMS_SECURITY_REVIEW_HARNESS=codex/_MODEL, and never mounts the Claude"
echo "   credential file (Issue #3935) =="
mkdir -p "${SANDBOX}/HOME/.codex"
echo '{"tokens":{}}' > "${SANDBOX}/HOME/.codex/auth.json"

: > "$DOCKER_CALL_LOG"
codex_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode codex-gpt5codex \
    --harness codex --model gpt-5-codex --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "--harness codex launch reports LAUNCHED_INVESTIGATOR" "$codex_out" "LAUNCHED_INVESTIGATOR:codex-gpt5codex:fake-container-id"

codex_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "--harness codex mounts ~/.codex/auth.json read-only" "$codex_run_call" "${SANDBOX}/HOME/.codex/auth.json:/home/agent/.codex/auth.json:ro"
check_contains "--harness codex sets CFGMS_SECURITY_REVIEW_HARNESS=codex" "$codex_run_call" "CFGMS_SECURITY_REVIEW_HARNESS=codex"
check_contains "--model gpt-5-codex sets CFGMS_SECURITY_REVIEW_MODEL=gpt-5-codex" "$codex_run_call" "CFGMS_SECURITY_REVIEW_MODEL=gpt-5-codex"
check_contains "--mode codex-gpt5codex sets CFGMS_SECURITY_REVIEW_LANE_ID=codex-gpt5codex" "$codex_run_call" "CFGMS_SECURITY_REVIEW_LANE_ID=codex-gpt5codex"
check_not_contains "--harness codex never mounts the Claude credential file" "$codex_run_call" ".claude/.credentials.json"
check_not_contains "--harness codex launch has no GH_TOKEN" "$codex_run_call" "GH_TOKEN"

echo ""
echo "== REQUIRED TEST — the image pre-creates /home/agent/.codex as agent-owned,"
echo "   mirroring .claude/.ollama, so the auth.json bind mount above lands in an"
echo "   already-writable directory instead of a root:root one Docker would"
echo "   create on demand (Issue #4004) =="
dockerfile_src="$(cat "${REPO_ROOT}/.claude/tooling/devcontainer/Dockerfile")"
check_contains "Dockerfile creates /home/agent/.codex" "$dockerfile_src" \
  "mkdir -p /home/agent/.codex"
check_contains "Dockerfile chowns /home/agent/.codex to agent:agent" "$dockerfile_src" \
  "chown agent:agent /home/agent/.codex"

echo ""
echo "== REQUIRED TEST — a codex lane with no ~/.codex/auth.json on the host fails"
echo "   closed as a recorded, skippable credential_unavailable, and never mounts"
echo "   a broken/nonexistent path (Issue #3935) =="
NO_CODEX_HOME="${SANDBOX}/HOME-no-codex"
mkdir -p "${NO_CODEX_HOME}/.claude"
echo '{}' > "${NO_CODEX_HOME}/.claude/.credentials.json"
: > "$DOCKER_CALL_LOG"
set +e
codex_missing_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="$NO_CODEX_HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode codex-missing-creds \
    --harness codex --model gpt-5-codex --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
codex_missing_rc=$?
set -e
if [[ "$codex_missing_rc" -ne 0 ]]; then
  ok "a codex lane with no host credential exits non-zero"
else
  bad "a codex lane with no host credential exits non-zero" "exited 0"
fi
check_contains "the failure is reported as credential_unavailable (matches security-review.sh's intentional-skip pattern)" "$codex_missing_out" "credential_unavailable"
check_not_contains "no container is ever dispatched for the missing-credential codex lane" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"

echo ""
echo "== REQUIRED TEST — a claude lane still dispatches normally even though this"
echo "   file's codex harness has no credential on the host (Issue #3935's"
echo "   'never silently substituted' property: one harness's missing credential"
echo "   must not affect another harness's lane) =="
: > "$DOCKER_CALL_LOG"
claude_still_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="$NO_CODEX_HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode claude-still-fine \
    --harness claude --model sonnet-5 --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "a claude lane on the same (codex-credential-less) host still dispatches" "$claude_still_out" "LAUNCHED_INVESTIGATOR:claude-still-fine:fake-container-id"
claude_still_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "the claude lane still mounts its own credential read-only" "$claude_still_run_call" "${NO_CODEX_HOME}/.claude/.credentials.json:/home/agent/.claude/.credentials.json:ro"

echo ""
echo "== REQUIRED TEST — --harness opencode (OpenCode Zen) is refused: no OpenCode"
echo "   Zen model is approved at present (empty list in approved_models.py), so no"
echo "   container starts and no credential is read, whatever the model name =="
mkdir -p "${SANDBOX}/HOME/.local/share/opencode"
echo '{"opencode":{}}' > "${SANDBOX}/HOME/.local/share/opencode/auth.json"
NO_OPENCODE_HOME="${SANDBOX}/HOME-no-opencode"
mkdir -p "${NO_OPENCODE_HOME}/.claude"
echo '{}' > "${NO_OPENCODE_HOME}/.claude/.credentials.json"
: > "$DOCKER_CALL_LOG"
set +e
opencode_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode opencode-bigpickle \
    --harness opencode --model big-pickle --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
opencode_rc=$?
set -e
check_eq "--harness opencode launch exits 2" "$opencode_rc" "2"
check_contains "--harness opencode launch is refused by the model list" "$opencode_out" "INVESTIGATOR_REFUSED:model_not_approved"
check_not_contains "no container is dispatched for an opencode lane" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"

echo ""
echo "== REQUIRED TEST — a claude lane still dispatches normally even though this"
echo "   file's opencode harness has no credential on the host (C5's 'never"
echo "   silently substituted' property, extended to a third harness) =="
: > "$DOCKER_CALL_LOG"
claude_still_out2=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="$NO_OPENCODE_HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode claude-still-fine-2 \
    --harness claude --model sonnet-5 --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "a claude lane on the same (opencode-credential-less) host still dispatches" "$claude_still_out2" "LAUNCHED_INVESTIGATOR:claude-still-fine-2:fake-container-id"
claude_still_run_call2="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "the claude lane still mounts its own credential read-only" "$claude_still_run_call2" "${NO_OPENCODE_HOME}/.claude/.credentials.json:/home/agent/.claude/.credentials.json:ro"

echo ""
echo "== REQUIRED TEST — --harness ollama mounts ~/.ollama/id_ed25519 and"
echo "   id_ed25519.pub read-only as two individual files (never the directory),"
echo "   sets CFGMS_SECURITY_REVIEW_HARNESS=ollama/_MODEL, and never mounts any"
echo "   other harness's credential (Issue #3976) =="
mkdir -p "${SANDBOX}/HOME/.ollama"
echo 'fake-ed25519-private-key' > "${SANDBOX}/HOME/.ollama/id_ed25519"
echo 'fake-ed25519-public-key' > "${SANDBOX}/HOME/.ollama/id_ed25519.pub"

: > "$DOCKER_CALL_LOG"
ollama_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode ollama-glm-5.3-flash-cloud \
    --harness ollama --model glm-5.3-flash:cloud --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "--harness ollama launch reports LAUNCHED_INVESTIGATOR" "$ollama_out" "LAUNCHED_INVESTIGATOR:ollama-glm-5.3-flash-cloud:fake-container-id"

ollama_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "--harness ollama mounts id_ed25519 read-only at /home/agent/.ollama/" "$ollama_run_call" "${SANDBOX}/HOME/.ollama/id_ed25519:/home/agent/.ollama/id_ed25519:ro"
check_contains "--harness ollama mounts id_ed25519.pub read-only at /home/agent/.ollama/" "$ollama_run_call" "${SANDBOX}/HOME/.ollama/id_ed25519.pub:/home/agent/.ollama/id_ed25519.pub:ro"
check_not_contains "--harness ollama never mounts the ~/.ollama directory itself" "$ollama_run_call" "${SANDBOX}/HOME/.ollama:/home/agent/.ollama:ro"
check_contains "--harness ollama sets CFGMS_SECURITY_REVIEW_HARNESS=ollama" "$ollama_run_call" "CFGMS_SECURITY_REVIEW_HARNESS=ollama"
check_contains "--model glm-5.3-flash:cloud sets CFGMS_SECURITY_REVIEW_MODEL" "$ollama_run_call" "CFGMS_SECURITY_REVIEW_MODEL=glm-5.3-flash:cloud"
check_contains "--mode ollama-glm-5.3-flash-cloud sets CFGMS_SECURITY_REVIEW_LANE_ID=ollama-glm-5.3-flash-cloud" "$ollama_run_call" "CFGMS_SECURITY_REVIEW_LANE_ID=ollama-glm-5.3-flash-cloud"
check_not_contains "--harness ollama never mounts the Claude credential file" "$ollama_run_call" ".claude/.credentials.json"
check_not_contains "--harness ollama never mounts the Codex credential file" "$ollama_run_call" ".codex/auth.json"
check_not_contains "--harness ollama never mounts the OpenCode credential file" "$ollama_run_call" "opencode/auth.json"
check_not_contains "--harness ollama launch has no GH_TOKEN" "$ollama_run_call" "GH_TOKEN"

echo ""
echo "== --harness opencode_agent (Issue #4293) gets the ollama keypair, because"
echo "   OpenCode drives the in-container ollama daemon; it never gets an OpenCode"
echo "   Zen credential =="
: > "$DOCKER_CALL_LOG"
agent_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode opencode_agent-glm-5.3-flash-cloud \
    --harness opencode_agent --model glm-5.3-flash:cloud --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "--harness opencode_agent launch reports LAUNCHED_INVESTIGATOR" "$agent_out" "LAUNCHED_INVESTIGATOR:opencode_agent-glm-5.3-flash-cloud:fake-container-id"
agent_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "--harness opencode_agent mounts id_ed25519 read-only" "$agent_run_call" "${SANDBOX}/HOME/.ollama/id_ed25519:/home/agent/.ollama/id_ed25519:ro"
check_contains "--harness opencode_agent sets CFGMS_SECURITY_REVIEW_HARNESS=opencode_agent" "$agent_run_call" "CFGMS_SECURITY_REVIEW_HARNESS=opencode_agent"
check_not_contains "--harness opencode_agent never mounts the OpenCode Zen credential" "$agent_run_call" "opencode/auth.json"
check_not_contains "--harness opencode_agent never mounts the Claude credential" "$agent_run_call" ":/home/agent/.claude/.credentials.json"

echo ""
echo "== REQUIRED TEST — the model list (security-review/approved_models.py): a"
echo "   model that is not on it is refused with exit 2 before any container, for"
echo "   the ollama, opencode_agent and opencode harnesses; the list matches the"
echo "   whole name, so near misses are refused too =="
for refused_pair in "ollama glm-5.3:cloud" "ollama glm-5.3-flash" "ollama GLM-5.3-FLASH:cloud" \
    "opencode_agent glm-5.3-flash:cloud2" "opencode_agent deepseek-v4.1-flash:cloud-x" \
    "Ollama glm-5.3-flash:cloud" "OLLAMA glm-5.3-flash:cloud" "Opencode_Agent glm-5.3-flash:cloud" "agy glm-5.3-flash:cloud" "unknown-harness x" "ollama GLM-5.3-flash:cloud" "ollama glm-5.3-flash:cloud,glm-5.3:cloud" "opencode_agent glm-5.3-flash:cloud,glm-5.3:cloud" "opencode_agent model-y:cloud" "opencode qwen3-coder" "opencode glm-5.3-flash:cloud"; do
  read -r refused_harness refused_model <<< "$refused_pair"
  : > "$DOCKER_CALL_LOG"
  set +e
  refused_out=$(PATH="${FAKEBIN}:${PATH}" \
    CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
    CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
    HOME="${SANDBOX}/HOME" \
    bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode refused-lane \
      --harness "$refused_harness" --model "$refused_model" --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
  refused_rc=$?
  set -e
  check_eq "${refused_harness}:${refused_model} is refused with exit 2" "$refused_rc" "2"
  check_contains "${refused_harness}:${refused_model} refusal names the list" "$refused_out" "INVESTIGATOR_REFUSED:model_not_approved"
  check_contains "${refused_harness}:${refused_model} refusal says only the project owner widens it" "$refused_out" "project owner"
  check_eq "${refused_harness}:${refused_model} started no container" "$(grep -c "$RUN_D" "$DOCKER_CALL_LOG" || true)" "0"
done
for allowed_pair in "ollama glm-5.3-flash:cloud" "ollama deepseek-v4.1-flash:cloud" "opencode_agent glm-5.3-flash:cloud" "opencode_agent deepseek-v4.1-flash:cloud"; do
  read -r allowed_harness allowed_model <<< "$allowed_pair"
  : > "$DOCKER_CALL_LOG"
  allowed_out=$(PATH="${FAKEBIN}:${PATH}" \
    CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
    CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
    HOME="${SANDBOX}/HOME" \
    bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode allowed-lane \
      --harness "$allowed_harness" --model "$allowed_model" --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
  check_contains "${allowed_harness}:${allowed_model} starts" "$allowed_out" "LAUNCHED_INVESTIGATOR:allowed-lane:fake-container-id"
done

echo ""
echo "== REQUIRED TEST — an ollama lane with no ~/.ollama/id_ed25519 on the host"
echo "   fails closed as a recorded, skippable credential_unavailable, and never"
echo "   mounts a broken/nonexistent path (Issue #3976) =="
NO_OLLAMA_HOME="${SANDBOX}/HOME-no-ollama"
mkdir -p "${NO_OLLAMA_HOME}/.claude"
echo '{}' > "${NO_OLLAMA_HOME}/.claude/.credentials.json"
: > "$DOCKER_CALL_LOG"
set +e
ollama_missing_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="$NO_OLLAMA_HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode ollama-missing-creds \
    --harness ollama --model glm-5.3-flash:cloud --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
ollama_missing_rc=$?
set -e
if [[ "$ollama_missing_rc" -ne 0 ]]; then
  ok "an ollama lane with no host credential exits non-zero"
else
  bad "an ollama lane with no host credential exits non-zero" "exited 0"
fi
check_contains "the failure is reported as credential_unavailable (matches security-review.sh's intentional-skip pattern)" "$ollama_missing_out" "credential_unavailable"
check_not_contains "no container is ever dispatched for the missing-credential ollama lane" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"

echo ""
echo "== REQUIRED TEST — an ollama lane with id_ed25519 present but"
echo "   id_ed25519.pub absent also fails closed as credential_unavailable"
echo "   (jrdnr's PR review, finding 3 -- 'docker run -v' would otherwise"
echo "   create an empty directory at the missing host path rather than"
echo "   failing) (Issue #3976) =="
NO_OLLAMA_PUB_HOME="${SANDBOX}/HOME-no-ollama-pub"
mkdir -p "${NO_OLLAMA_PUB_HOME}/.claude" "${NO_OLLAMA_PUB_HOME}/.ollama"
echo '{}' > "${NO_OLLAMA_PUB_HOME}/.claude/.credentials.json"
echo 'fake-ed25519-private-key' > "${NO_OLLAMA_PUB_HOME}/.ollama/id_ed25519"
: > "$DOCKER_CALL_LOG"
set +e
ollama_missing_pub_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="$NO_OLLAMA_PUB_HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode ollama-missing-pub-creds \
    --harness ollama --model glm-5.3-flash:cloud --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
ollama_missing_pub_rc=$?
set -e
if [[ "$ollama_missing_pub_rc" -ne 0 ]]; then
  ok "an ollama lane with id_ed25519.pub missing exits non-zero"
else
  bad "an ollama lane with id_ed25519.pub missing exits non-zero" "exited 0"
fi
check_contains "the pub-key-missing failure is reported as credential_unavailable" "$ollama_missing_pub_out" "credential_unavailable"
check_not_contains "no container is ever dispatched when only id_ed25519.pub is missing" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"

echo ""
echo "== REQUIRED TEST — a claude lane still dispatches normally even though this"
echo "   file's ollama harness has no credential on the host (C5's 'never"
echo "   silently substituted' property, extended to a fourth harness) =="
: > "$DOCKER_CALL_LOG"
claude_still_out3=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="$NO_OLLAMA_HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode claude-still-fine-3 \
    --harness claude --model sonnet-5 --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "a claude lane on the same (ollama-credential-less) host still dispatches" "$claude_still_out3" "LAUNCHED_INVESTIGATOR:claude-still-fine-3:fake-container-id"
claude_still_run_call3="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "the claude lane still mounts its own credential read-only" "$claude_still_run_call3" "${NO_OLLAMA_HOME}/.claude/.credentials.json:/home/agent/.claude/.credentials.json:ro"

echo ""
echo "== REQUIRED TEST (Issue #4005) — on a systemd-service-managed ollama host,"
echo "   --harness ollama mounts the SERVICE ACCOUNT's keypair, never the"
echo "   invoking user's \$HOME/.ollama, even when the latter also has a"
echo "   (wrong, never-signed-in-by-the-daemon) key present =="
OLLAMA_SERVICE_HOME="${SANDBOX}/ollama-service-home"
mkdir -p "${OLLAMA_SERVICE_HOME}/.ollama"
echo 'service-account-private-key' > "${OLLAMA_SERVICE_HOME}/.ollama/id_ed25519"
echo 'service-account-public-key' > "${OLLAMA_SERVICE_HOME}/.ollama/id_ed25519.pub"
: > "$DOCKER_CALL_LOG"
ollama_svc_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  FAKE_OLLAMA_LOAD_STATE="loaded" \
  FAKE_OLLAMA_USER="ollama" \
  FAKE_OLLAMA_SERVICE_HOME="$OLLAMA_SERVICE_HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode ollama-service-managed \
    --harness ollama --model glm-5.3-flash:cloud --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "service-managed ollama launch reports LAUNCHED_INVESTIGATOR" "$ollama_svc_out" "LAUNCHED_INVESTIGATOR:ollama-service-managed:fake-container-id"
ollama_svc_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "mounts the service account's id_ed25519" "$ollama_svc_run_call" "${OLLAMA_SERVICE_HOME}/.ollama/id_ed25519:/home/agent/.ollama/id_ed25519:ro"
check_contains "mounts the service account's id_ed25519.pub" "$ollama_svc_run_call" "${OLLAMA_SERVICE_HOME}/.ollama/id_ed25519.pub:/home/agent/.ollama/id_ed25519.pub:ro"
check_not_contains "never falls back to mounting the invoking user's \$HOME/.ollama key" "$ollama_svc_run_call" "${SANDBOX}/HOME/.ollama/id_ed25519:/home/agent/.ollama/id_ed25519:ro"

echo ""
echo "== REQUIRED TEST (Issue #4005) — a loaded ollama.service unit with no"
echo "   explicit User= is treated as root (systemd's real default), never"
echo "   misread as 'not service-managed' and silently falling back to"
echo "   \$HOME (the gap left open by PR #4024, closed here with a test"
echo "   double for exactly this unit shape) =="
ROOT_SERVICE_HOME="${SANDBOX}/root-service-home"
mkdir -p "${ROOT_SERVICE_HOME}/.ollama"
echo 'root-account-private-key' > "${ROOT_SERVICE_HOME}/.ollama/id_ed25519"
echo 'root-account-public-key' > "${ROOT_SERVICE_HOME}/.ollama/id_ed25519.pub"
: > "$DOCKER_CALL_LOG"
ollama_root_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  FAKE_OLLAMA_LOAD_STATE="loaded" \
  FAKE_OLLAMA_USER="" \
  FAKE_ROOT_SERVICE_HOME="$ROOT_SERVICE_HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode ollama-service-root \
    --harness ollama --model glm-5.3-flash:cloud --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "empty-User= (root) service launch reports LAUNCHED_INVESTIGATOR" "$ollama_root_out" "LAUNCHED_INVESTIGATOR:ollama-service-root:fake-container-id"
ollama_root_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "empty User= resolves to root's home, not \$HOME" "$ollama_root_run_call" "${ROOT_SERVICE_HOME}/.ollama/id_ed25519:/home/agent/.ollama/id_ed25519:ro"
check_not_contains "empty User= never falls through to \$HOME/.ollama" "$ollama_root_run_call" "${SANDBOX}/HOME/.ollama/id_ed25519:/home/agent/.ollama/id_ed25519:ro"

echo ""
echo "== REQUIRED TEST (Issue #4005) — no ollama.service unit at all falls back"
echo "   to the invoking user's \$HOME/.ollama, exactly as a non-systemd host =="
: > "$DOCKER_CALL_LOG"
ollama_nounit_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  FAKE_OLLAMA_LOAD_STATE="not-found" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode ollama-no-unit \
    --harness ollama --model glm-5.3-flash:cloud --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
check_contains "no-unit launch reports LAUNCHED_INVESTIGATOR" "$ollama_nounit_out" "LAUNCHED_INVESTIGATOR:ollama-no-unit:fake-container-id"
ollama_nounit_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "no unit found: mounts \$HOME/.ollama as before" "$ollama_nounit_run_call" "${SANDBOX}/HOME/.ollama/id_ed25519:/home/agent/.ollama/id_ed25519:ro"

echo ""
echo "== REQUIRED TEST (Issue #4005) — a service-managed host with no signed-in"
echo "   key at the SERVICE account's directory fails closed with a message"
echo "   that says 'key not signed in' and names the account checked, not a"
echo "   generic auth error =="
EMPTY_OLLAMA_SERVICE_HOME="${SANDBOX}/ollama-service-home-empty"
mkdir -p "$EMPTY_OLLAMA_SERVICE_HOME"
: > "$DOCKER_CALL_LOG"
set +e
ollama_svc_missing_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  FAKE_OLLAMA_LOAD_STATE="loaded" \
  FAKE_OLLAMA_USER="ollama" \
  FAKE_OLLAMA_SERVICE_HOME="$EMPTY_OLLAMA_SERVICE_HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode ollama-service-missing-key \
    --harness ollama --model glm-5.3-flash:cloud --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" 2>&1)
ollama_svc_missing_rc=$?
set -e
if [[ "$ollama_svc_missing_rc" -ne 0 ]]; then
  ok "service-managed host with no signed-in key exits non-zero"
else
  bad "service-managed host with no signed-in key exits non-zero" "exited 0"
fi
check_contains "the failure is reported as credential_unavailable" "$ollama_svc_missing_out" "credential_unavailable"
check_contains "the failure message says 'key not signed in', not a generic auth error" "$ollama_svc_missing_out" "key not signed in"
check_contains "the failure message names the service account it checked" "$ollama_svc_missing_out" "ollama.service systemd unit's account (ollama)"
check_not_contains "no container is ever dispatched" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"

echo ""
echo "== REQUIRED TEST (Issue #4005) — --ollama-key-dir bypasses systemd"
echo "   detection entirely, even when a service unit IS present, so an"
echo "   operator can point at the correct directory on a host shape"
echo "   detection cannot cover =="
EXPLICIT_KEY_DIR="${SANDBOX}/explicit-ollama-key-dir"
mkdir -p "$EXPLICIT_KEY_DIR"
echo 'explicit-private-key' > "${EXPLICIT_KEY_DIR}/id_ed25519"
echo 'explicit-public-key' > "${EXPLICIT_KEY_DIR}/id_ed25519.pub"
: > "$DOCKER_CALL_LOG"
ollama_explicit_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  FAKE_OLLAMA_LOAD_STATE="loaded" \
  FAKE_OLLAMA_USER="ollama" \
  FAKE_OLLAMA_SERVICE_HOME="$OLLAMA_SERVICE_HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode ollama-explicit-key-dir \
    --harness ollama --model glm-5.3-flash:cloud --lane-entrypoint "$LANE_ENTRYPOINT_STAND_IN" --ollama-key-dir "$EXPLICIT_KEY_DIR" 2>&1)
check_contains "--ollama-key-dir launch reports LAUNCHED_INVESTIGATOR" "$ollama_explicit_out" "LAUNCHED_INVESTIGATOR:ollama-explicit-key-dir:fake-container-id"
ollama_explicit_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "mounts the --ollama-key-dir path, not the detected service home" "$ollama_explicit_run_call" "${EXPLICIT_KEY_DIR}/id_ed25519:/home/agent/.ollama/id_ed25519:ro"
check_not_contains "never mounts the systemd-detected service home despite the unit being present" "$ollama_explicit_run_call" "${OLLAMA_SERVICE_HOME}/.ollama/id_ed25519:/home/agent/.ollama/id_ed25519:ro"

echo ""
echo "== REQUIRED TEST evidence — --mode path traversal cannot widen the writable mount =="
# The writable mount path is built from the RAW --mode value, so --mode is
# validated as a lane id. The `tr`-sanitized $inv_mode_safe is for the
# container name/ledger only and does NOT sanitize a path: `tr -c
# 'a-zA-Z0-9._-' '-'` passes `..` through untouched, so the container-name
# collision guard cannot catch a traversal. Each payload below is refused
# before any mount is rendered and before any host directory is created.
check_contains "launch validates --mode against a strict lane-id pattern" "$launch_block" '[[ "$inv_mode" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]'
check_contains "launch explicitly rejects a mode containing .." "$launch_block" '[[ "$inv_mode" == *".."* ]]'
check_contains "launch asserts the lane dir resolves under lanes/ before mounting" "$launch_block" 'inv_lane_dir_real'

TRAVERSAL_TARGET="${SANDBOX}/traversal-target"
mkdir -p "$TRAVERSAL_TARGET"
: > "$DOCKER_CALL_LOG"

# Relative traversal from <sweep>/lanes/ back up to the sandbox and into a
# directory that stands in for an arbitrary host path (a real $HOME, say).
rel_escape="../../../../$(basename "$SANDBOX")/traversal-target"
for bad_mode in ".." "." "../.." "lanes/../../../.." "a/b" "/etc" "$rel_escape" ".hidden"; do
  : > "$DOCKER_CALL_LOG"
  set +e
  trav_out=$(PATH="${FAKEBIN}:${PATH}" \
    CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
    CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
    HOME="${SANDBOX}/HOME" \
    bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode "$bad_mode" 2>&1)
  trav_rc=$?
  set -e
  check_contains "refuses --mode '${bad_mode}'" "$trav_out" "INVESTIGATOR_REFUSED:invalid_mode"
  if [[ "$trav_rc" -ne 0 ]]; then ok "--mode '${bad_mode}' exits non-zero"; else bad "--mode '${bad_mode}' exits non-zero" "exited 0"; fi
  if grep -q "$RUN_D" "$DOCKER_CALL_LOG"; then
    bad "--mode '${bad_mode}' never reaches docker run" "a container was launched"
  else
    ok "--mode '${bad_mode}' never reaches docker run"
  fi
  check_not_contains "--mode '${bad_mode}' never renders a rw mount" "$(cat "$DOCKER_CALL_LOG")" "/workspace-out:rw"
done

# The sweep root itself must never become the writable mount, and no host
# directory outside the sweep tree may be created as a mkdir -p side effect.
if find "$TRAVERSAL_TARGET" -mindepth 1 2>/dev/null | grep -q .; then
  bad "traversal target directory is untouched" "something was created under it"
else
  ok "traversal target directory is untouched"
fi
if [[ -e "${SWEEP_DIR}/lanes/.." && -e "${SANDBOX}/HOME/.claude/.credentials.json" ]]; then
  ok "sweep tree and fake HOME intact after traversal attempts"
fi

echo ""
echo "== REQUIRED TEST evidence — a symlinked <sweep>/plan cannot redirect a bind mount =="
# mkdir -p succeeds silently on an existing symlink-to-directory and docker
# resolves the host side of a bind mount, so a plan/ symlink planted before
# launch would redirect /workspace-out (plan mode, WRITABLE, in a container
# running `claude --dangerously-skip-permissions`) or /workspace-plan (lane
# mode, readable) to any host path -- `ln -s /workspace <sweep>/plan` would
# hand out a writable repo checkout, defeating the :ro containment asserted in
# investigator.md. Same guard as the lanes/ one above; both modes must refuse.
check_contains "launch asserts plan/ resolves inside the sweep dir before mounting" "$launch_block" 'inv_plan_dir_real'
check_contains "plan/ escape is refused explicitly" "$launch_block" 'INVESTIGATOR_REFUSED:plan_dir_escape'

PLAN_ESCAPE_TARGET="${SANDBOX}/plan-escape-target"
mkdir -p "$PLAN_ESCAPE_TARGET"
SWEEP_PLANLINK="${SANDBOX}/sweep-planlink/2026-09-05T0000Z-planlink"
mkdir -p "${SWEEP_PLANLINK}/lanes"
SWEEP_PLANLINK_SNAPSHOT="${SWEEP_PLANLINK}/snapshot"
mkdir -p "$SWEEP_PLANLINK_SNAPSHOT"
SWEEP_PLANLINK_BUNDLE="${SWEEP_PLANLINK}/bundle"
mkdir -p "$SWEEP_PLANLINK_BUNDLE"

if try_ln_s "$PLAN_ESCAPE_TARGET" "${SWEEP_PLANLINK}/plan"; then
for escape_mode in plan escapelane; do
  : > "$DOCKER_CALL_LOG"
  set +e
  plan_escape_out=$(PATH="${FAKEBIN}:${PATH}" \
    CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
    CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
    CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
    HOME="${SANDBOX}/HOME" \
    bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_PLANLINK" --snapshot-dir "$SWEEP_PLANLINK_SNAPSHOT" --bundle-dir "$SWEEP_PLANLINK_BUNDLE" --mode "$escape_mode" 2>&1)
  plan_escape_rc=$?
  set -e
  check_contains "--mode '${escape_mode}' refuses a symlinked plan/" "$plan_escape_out" "INVESTIGATOR_REFUSED:plan_dir_escape"
  if [[ "$plan_escape_rc" -eq 2 ]]; then
    ok "--mode '${escape_mode}' plan/ escape exits 2"
  else
    bad "--mode '${escape_mode}' plan/ escape exits 2" "actual rc: ${plan_escape_rc}"
  fi
  if grep -q "$RUN_D" "$DOCKER_CALL_LOG"; then
    bad "--mode '${escape_mode}' never reaches docker run with a symlinked plan/" "a container was launched"
  else
    ok "--mode '${escape_mode}' never reaches docker run with a symlinked plan/"
  fi
  check_not_contains "--mode '${escape_mode}' never renders a mount of the symlink target" \
    "$(cat "$DOCKER_CALL_LOG")" "$PLAN_ESCAPE_TARGET"
done

if find "$PLAN_ESCAPE_TARGET" -mindepth 1 2>/dev/null | grep -q .; then
  bad "symlink target directory is untouched" "something was created under it"
else
  ok "symlink target directory is untouched"
fi
fi

echo ""
echo "== REQUIRED TEST evidence — a symlinked --snapshot-dir cannot redirect the"
echo "   /workspace bind mount in LANE mode (Issue #3952). Plan mode no longer"
echo "   resolves --snapshot-dir at all as of Issue #3979 (it mounts the"
echo "   bundle instead -- see the --bundle-dir symlink-escape test below), so"
echo "   this loop covers lane mode only now =="
# Same class of attack as the plan/ escape above, against the --snapshot-dir
# guard added at agent-dispatch.sh:2792-2798: mkdir -p is never called on
# this path (create_sweep_tree() creates it via snapshot.create_snapshot()
# before launch-investigator ever runs), but `realpath` on an
# attacker-planted symlink still resolves off-tree, and docker still
# resolves the host side of a bind mount at mount time -- a symlinked
# --snapshot-dir would redirect /workspace to an arbitrary host path,
# including back to the live, mutable checkout this story exists to stop
# mounting.
check_contains "launch asserts --snapshot-dir resolves inside the sweep dir before mounting" "$launch_block" 'inv_snapshot_dir_real'
check_contains "snapshot dir escape is refused explicitly" "$launch_block" 'INVESTIGATOR_REFUSED:snapshot_dir_escape'

SNAPSHOT_ESCAPE_TARGET="${SANDBOX}/snapshot-escape-target"
mkdir -p "$SNAPSHOT_ESCAPE_TARGET"
SWEEP_SNAPLINK="${SANDBOX}/sweep-snaplink/2026-09-05T0000Z-snaplink"
mkdir -p "${SWEEP_SNAPLINK}/lanes" "${SWEEP_SNAPLINK}/plan"

if try_ln_s "$SNAPSHOT_ESCAPE_TARGET" "${SWEEP_SNAPLINK}/snapshot"; then
for escape_mode in escapelane; do
  : > "$DOCKER_CALL_LOG"
  set +e
  snapshot_escape_out=$(PATH="${FAKEBIN}:${PATH}" \
    CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
    CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
    CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
    HOME="${SANDBOX}/HOME" \
    bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_SNAPLINK" --snapshot-dir "${SWEEP_SNAPLINK}/snapshot" --mode "$escape_mode" 2>&1)
  snapshot_escape_rc=$?
  set -e
  check_contains "--mode '${escape_mode}' refuses a symlinked --snapshot-dir" "$snapshot_escape_out" "INVESTIGATOR_REFUSED:snapshot_dir_escape"
  if [[ "$snapshot_escape_rc" -eq 2 ]]; then
    ok "--mode '${escape_mode}' snapshot dir escape exits 2"
  else
    bad "--mode '${escape_mode}' snapshot dir escape exits 2" "actual rc: ${snapshot_escape_rc}"
  fi
  if grep -q "$RUN_D" "$DOCKER_CALL_LOG"; then
    bad "--mode '${escape_mode}' never reaches docker run with a symlinked --snapshot-dir" "a container was launched"
  else
    ok "--mode '${escape_mode}' never reaches docker run with a symlinked --snapshot-dir"
  fi
  check_not_contains "--mode '${escape_mode}' never renders a mount of the snapshot symlink target" \
    "$(cat "$DOCKER_CALL_LOG")" "$SNAPSHOT_ESCAPE_TARGET"
done

if find "$SNAPSHOT_ESCAPE_TARGET" -mindepth 1 2>/dev/null | grep -q .; then
  bad "snapshot symlink target directory is untouched" "something was created under it"
else
  ok "snapshot symlink target directory is untouched"
fi
fi

echo ""
echo "== REQUIRED TEST evidence — a symlinked --bundle-dir cannot redirect the"
echo "   /workspace bind mount in PLAN mode (Issue #3979) =="
# Bundle-dir mirror of the snapshot-dir symlink-escape test above: mkdir -p
# is never called on this path (security-review.sh's dispatch_planner()
# creates <sweep>/bundle via planner.py::prepare() before launch-investigator
# ever runs), but `realpath` on an attacker-planted symlink still resolves
# off-tree, and docker still resolves the host side of a bind mount at mount
# time -- a symlinked --bundle-dir would redirect /workspace to an arbitrary
# host path.
check_contains "launch asserts --bundle-dir resolves inside the sweep dir before mounting" "$launch_block" 'inv_bundle_dir_real'

BUNDLE_ESCAPE_TARGET="${SANDBOX}/bundle-escape-target"
mkdir -p "$BUNDLE_ESCAPE_TARGET"
SWEEP_BUNDLELINK="${SANDBOX}/sweep-bundlelink/2026-09-05T0000Z-bundlelink"
mkdir -p "${SWEEP_BUNDLELINK}/lanes" "${SWEEP_BUNDLELINK}/plan"

if try_ln_s "$BUNDLE_ESCAPE_TARGET" "${SWEEP_BUNDLELINK}/bundle"; then
: > "$DOCKER_CALL_LOG"
set +e
bundle_escape_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_BUNDLELINK" --bundle-dir "${SWEEP_BUNDLELINK}/bundle" --mode plan 2>&1)
bundle_escape_rc=$?
set -e
check_contains "plan mode refuses a symlinked --bundle-dir" "$bundle_escape_out" "INVESTIGATOR_REFUSED:bundle_dir_escape"
if [[ "$bundle_escape_rc" -eq 2 ]]; then
  ok "plan mode bundle dir escape exits 2"
else
  bad "plan mode bundle dir escape exits 2" "actual rc: ${bundle_escape_rc}"
fi
if grep -q "$RUN_D" "$DOCKER_CALL_LOG"; then
  bad "plan mode never reaches docker run with a symlinked --bundle-dir" "a container was launched"
else
  ok "plan mode never reaches docker run with a symlinked --bundle-dir"
fi
check_not_contains "plan mode never renders a mount of the bundle symlink target" \
  "$(cat "$DOCKER_CALL_LOG")" "$BUNDLE_ESCAPE_TARGET"

if find "$BUNDLE_ESCAPE_TARGET" -mindepth 1 2>/dev/null | grep -q .; then
  bad "bundle symlink target directory is untouched" "something was created under it"
else
  ok "bundle symlink target directory is untouched"
fi
fi

echo ""
echo "== REQUIRED TEST evidence — a --snapshot-dir pointed entirely outside the"
echo "   sweep tree (no symlink involved) is refused the same way, in LANE mode =="
OUTSIDE_SNAPSHOT_DIR="${SANDBOX}/outside-snapshot-dir"
mkdir -p "$OUTSIDE_SNAPSHOT_DIR"
: > "$DOCKER_CALL_LOG"
set +e
outside_snapshot_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$OUTSIDE_SNAPSHOT_DIR" --mode escapelane2 2>&1)
outside_snapshot_rc=$?
set -e
check_contains "a --snapshot-dir outside the sweep tree is refused" "$outside_snapshot_out" "INVESTIGATOR_REFUSED:snapshot_dir_escape"
if [[ "$outside_snapshot_rc" -eq 2 ]]; then
  ok "--snapshot-dir outside the sweep tree exits 2"
else
  bad "--snapshot-dir outside the sweep tree exits 2" "actual rc: ${outside_snapshot_rc}"
fi
check_not_contains "--snapshot-dir outside the sweep tree never reaches docker run" \
  "$(cat "$DOCKER_CALL_LOG")" "$RUN_DETACHED"

echo ""
echo "== REQUIRED TEST — a --bundle-dir pointed entirely outside the sweep tree"
echo "   (no symlink involved), in PLAN mode, exits non-zero and dispatches"
echo "   nothing (Issue #3979) =="
OUTSIDE_BUNDLE_DIR="${SANDBOX}/outside-bundle-dir"
mkdir -p "$OUTSIDE_BUNDLE_DIR"
: > "$DOCKER_CALL_LOG"
set +e
outside_bundle_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --bundle-dir "$OUTSIDE_BUNDLE_DIR" --mode plan 2>&1)
outside_bundle_rc=$?
set -e
check_contains "a --bundle-dir outside the sweep tree is refused" "$outside_bundle_out" "INVESTIGATOR_REFUSED:bundle_dir_escape"
if [[ "$outside_bundle_rc" -ne 0 ]]; then
  ok "--bundle-dir outside the sweep tree exits non-zero"
else
  bad "--bundle-dir outside the sweep tree exits non-zero" "exited 0"
fi
check_not_contains "--bundle-dir outside the sweep tree never reaches docker run" \
  "$(cat "$DOCKER_CALL_LOG")" "$RUN_DETACHED"

echo ""
echo "== REQUIRED TEST evidence — the API-key credential mechanism is retired in"
echo "   full (Issue #3933): --cred-name no longer exists anywhere in launch-investigator =="
check_not_contains "no --cred-name flag parsing remains" "$launch_block_code" '--cred-name'
check_not_contains "_investigator_prepare_cred_dir no longer defined" "$dispatch_src" '_investigator_prepare_cred_dir'
check_not_contains "_investigator_cred_cleanup_watcher no longer defined" "$dispatch_src" '_investigator_cred_cleanup_watcher'

echo ""
echo "== functional: container-exists guard refuses a duplicate launch =="
cat > "${FAKEBIN}/podman" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "${DOCKER_CALL_LOG:?}"
case "$1" in
  ps)  echo "cfg-agent-investigator-existing" ;;
  *) exit 0 ;;
esac
STUB
chmod +x "${FAKEBIN}/podman"
set +e
dup_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode plan 2>&1)
dup_rc=$?
set -e
check_contains "refuses when a container by that name already exists" "$dup_out" "INVESTIGATOR_REFUSED:plan:container_exists"
if [[ "$dup_rc" -eq 3 ]]; then ok "container-exists refusal exits 3"; else bad "container-exists refusal exits 3" "actual rc: ${dup_rc}"; fi

echo ""
echo "== REQUIRED TEST evidence — an exited container is reaped and the relaunch succeeds (Issue #3930) =="
# No --rm is passed to `docker run` for investigators, so a finished
# container's name stays taken until something removes it. Before the fix,
# `docker ps -a --filter name=...` matched ANY state and refused
# unconditionally -- resuming a sweep whose investigator container had
# already exited was a silent, permanent no-op. Reverting the reap logic
# (restoring the unconditional refusal) makes this test fail with
# INVESTIGATOR_REFUSED:...:container_exists instead of relaunching.
: > "$DOCKER_CALL_LOG"
CONTAINER_NAME="cfg-agent-investigator-$(basename "$SWEEP_DIR")-plan"
cat > "${FAKEBIN}/podman" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "${DOCKER_CALL_LOG:?}"
case "$1" in
  ps)  echo "exited" ;;
  run) echo "fake-container-id-reaped" ;;
  rm)  exit 0 ;;
  *) exit 0 ;;
esac
STUB
chmod +x "${FAKEBIN}/podman"
set +e
reap_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode plan 2>&1)
reap_rc=$?
set -e
check_contains "an exited container is reaped, then a new one is launched" "$reap_out" "LAUNCHED_INVESTIGATOR:plan:fake-container-id-reaped"
if [[ "$reap_rc" -eq 0 ]]; then ok "relaunch after reap exits 0"; else bad "relaunch after reap exits 0" "actual rc: ${reap_rc}"; fi
check_contains "the exited container is removed before relaunch" "$(cat "$DOCKER_CALL_LOG")" "rm -f ${CONTAINER_NAME}"
check_contains "docker run is actually invoked after the reap" "$(cat "$DOCKER_CALL_LOG")" "$RUN_DETACHED"

echo ""
echo "== REQUIRED TEST evidence — a genuinely still-running container is refused, never reaped (Issue #3930) =="
# The other half of the same guard: a container this script can observe is
# still alive (running/restarting/created) must never be removed or raced --
# only "exited" is safe to reap. This must remain true after the fix above.
: > "$DOCKER_CALL_LOG"
cat > "${FAKEBIN}/podman" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "${DOCKER_CALL_LOG:?}"
case "$1" in
  ps)  echo "running" ;;
  *) exit 0 ;;
esac
STUB
chmod +x "${FAKEBIN}/podman"
set +e
running_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode plan 2>&1)
running_rc=$?
set -e
check_contains "a still-running container is refused" "$running_out" "INVESTIGATOR_REFUSED:plan:container_exists"
if [[ "$running_rc" -eq 3 ]]; then ok "still-running refusal exits 3"; else bad "still-running refusal exits 3" "actual rc: ${running_rc}"; fi
check_not_contains "a still-running container is never removed" "$(cat "$DOCKER_CALL_LOG")" "rm -f"
check_not_contains "a still-running container is never raced with a new launch" "$(cat "$DOCKER_CALL_LOG")" "$RUN_DETACHED"

echo ""
echo "== functional: missing sweep directory is a hard failure =="
set +e
missing_out=$(PATH="${FAKEBIN}:${PATH}" CFGMS_TEST_REPO_ROOT="$REPO_ROOT" HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "${SANDBOX}/does-not-exist" --snapshot-dir "$SNAPSHOT_DIR" --bundle-dir "$BUNDLE_DIR" --mode plan 2>&1)
missing_rc=$?
set -e
check_contains "reports sweep directory not found" "$missing_out" "sweep directory not found"
if [[ "$missing_rc" -ne 0 ]]; then ok "missing sweep dir exits non-zero"; else bad "missing sweep dir exits non-zero" "exited 0"; fi

echo ""
echo "== REQUIRED TEST evidence — trusted-harness identity (Issue #3952, epic"
echo "   #3950's D1 correction on revision 3): launch-investigator hashes"
echo "   exactly investigator-entrypoint.sh and --lane-entrypoint's script into"
echo "   <sweep-dir>/harness_identity.json (plus, since Issue #3982, every"
echo "   non-test .py under the mounted trusted harness tree), sensitive to"
echo "   the mounted inputs and insensitive to everything else =="

HARNESS_ID_REPO="${SANDBOX}/harness-id-repo"
mkdir -p "${HARNESS_ID_REPO}/.claude/tooling/devcontainer/scripts" "${HARNESS_ID_REPO}/.claude/tooling/security-review" "${HARNESS_ID_REPO}/.claude/agents"
ENTRYPOINT_FIXTURE="${HARNESS_ID_REPO}/.claude/tooling/devcontainer/scripts/investigator-entrypoint.sh"
SIBLING_FIXTURE="${HARNESS_ID_REPO}/.claude/tooling/security-review/schema.py"
# Plan mode's own agent-profile mount (Issue #4003) requires this file to
# exist under CFGMS_TEST_REPO_ROOT for every plan-mode call below, exactly as
# it requires investigator-entrypoint.sh to exist -- a missing one is now a
# hard failure, same as a missing entrypoint would be.
AGENT_PROFILE_FIXTURE="${HARNESS_ID_REPO}/.claude/agents/investigator.md"
printf 'investigator agent profile v1\n' > "$AGENT_PROFILE_FIXTURE"
mkdir -p "${HARNESS_ID_REPO}/.claude/tooling/security-review/docs"
printf 'methodology v1\n' > "${HARNESS_ID_REPO}/.claude/tooling/security-review/docs/methodology.md"
LANE_ENTRYPOINT_A="${SANDBOX}/lane-entrypoint-a.py"
LANE_ENTRYPOINT_B="${SANDBOX}/lane-entrypoint-b.py"
printf 'lane entrypoint content A\n' > "$LANE_ENTRYPOINT_A"
printf 'lane entrypoint content B\n' > "$LANE_ENTRYPOINT_B"

cat > "${FAKEBIN}/podman" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "${DOCKER_CALL_LOG:?}"
case "$1" in
  ps)  echo "" ;;
  run) echo "fake-container-id" ;;
  wait) exit 0 ;;
  *) exit 0 ;;
esac
STUB
chmod +x "${FAKEBIN}/podman"

HID_SWEEP_DIR="${SANDBOX}/sweep-hid/2026-09-05T0000Z-hid"
mkdir -p "${HID_SWEEP_DIR}/plan" "${HID_SWEEP_DIR}/lanes"
HID_SNAPSHOT_DIR="${HID_SWEEP_DIR}/snapshot"
mkdir -p "$HID_SNAPSHOT_DIR"
HID_BUNDLE_DIR="${HID_SWEEP_DIR}/bundle"
mkdir -p "$HID_BUNDLE_DIR"

# run_hid_launch <mode> <lane-entrypoint-or-empty> -- launches (stubbed
# docker, no real container) and prints the recorded harness_identity.json's
# "hash" field. Reused across the four tests below; each fresh call
# overwrites harness_identity.json, matching the real "recorded, never
# frozen" contract. Passes both --snapshot-dir and --bundle-dir regardless of
# mode -- harmless for whichever one the mode does not require (Issue #3979).
run_hid_launch() {
  local mode="$1" lane_entrypoint="$2"
  local extra=()
  [[ -n "$lane_entrypoint" ]] && extra=(--lane-entrypoint "$lane_entrypoint" --harness claude --model sonnet-5)
  : > "$DOCKER_CALL_LOG"
  PATH="${FAKEBIN}:${PATH}" \
    CFGMS_TEST_REPO_ROOT="$HARNESS_ID_REPO" \
    CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
    CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
    HOME="${SANDBOX}/HOME" \
    bash "$DISPATCH" launch-investigator --sweep-dir "$HID_SWEEP_DIR" --snapshot-dir "$HID_SNAPSHOT_DIR" --bundle-dir "$HID_BUNDLE_DIR" \
      --mode "$mode" "${extra[@]}" >/dev/null 2>&1
  # The path is passed as its own argv element, not embedded inside the -c
  # string: Git Bash's MSYS layer auto-converts a POSIX path that appears as
  # a whole argument to a native Windows one before a non-MSYS python.exe
  # ever sees it, but does NOT convert one buried inside a larger string --
  # embedding it directly here silently read a wrong (nonexistent) path on
  # Windows despite the file having just been written correctly by the
  # production code, which already passes its own path as a bare argv
  # element (Issue #4158).
  python3 -c "import json, sys; print(json.load(open(sys.argv[1]))['hash'])" "${HID_SWEEP_DIR}/harness_identity.json"
}

echo ""
echo "== REQUIRED TEST — two launches with unchanged harness files record the"
echo "   identical hash (deterministic, not time- or PID-seeded) =="
printf '#!/usr/bin/env bash\necho entrypoint-v1\n' > "$ENTRYPOINT_FIXTURE"
printf 'sibling module v1\n' > "$SIBLING_FIXTURE"
hash_det_1="$(run_hid_launch plan "")"
hash_det_2="$(run_hid_launch plan "")"
if [[ -n "$hash_det_1" && "$hash_det_1" == "$hash_det_2" ]]; then
  ok "unchanged harness files record an identical hash across two calls"
else
  bad "unchanged harness files record an identical hash across two calls" "first=${hash_det_1} second=${hash_det_2}"
fi

echo ""
echo "== REQUIRED TEST — changing investigator-entrypoint.sh's content between"
echo "   two calls changes the recorded hash =="
printf '#!/usr/bin/env bash\necho entrypoint-v1\n' > "$ENTRYPOINT_FIXTURE"
hash_entry_before="$(run_hid_launch plan "")"
printf '#!/usr/bin/env bash\necho entrypoint-v2-CHANGED\n' > "$ENTRYPOINT_FIXTURE"
hash_entry_after="$(run_hid_launch plan "")"
if [[ -n "$hash_entry_before" && -n "$hash_entry_after" && "$hash_entry_before" != "$hash_entry_after" ]]; then
  ok "changing investigator-entrypoint.sh's content changes the recorded hash"
else
  bad "changing investigator-entrypoint.sh's content changes the recorded hash" "before=${hash_entry_before} after=${hash_entry_after}"
fi

echo ""
echo "== REQUIRED TEST (Issue #4003) — changing .claude/agents/investigator.md's"
echo "   content between two PLAN-mode calls changes the recorded hash: the"
echo "   agent profile is now one of the files this command individually mounts"
echo "   into the plan-mode container, so its identity belongs in"
echo "   harness_identity.json exactly like the entrypoint's does =="
printf '#!/usr/bin/env bash\necho entrypoint-v1\n' > "$ENTRYPOINT_FIXTURE"
printf 'investigator agent profile v1\n' > "$AGENT_PROFILE_FIXTURE"
hash_agent_profile_before="$(run_hid_launch plan "")"
printf 'investigator agent profile v2 CHANGED\n' > "$AGENT_PROFILE_FIXTURE"
hash_agent_profile_after="$(run_hid_launch plan "")"
if [[ -n "$hash_agent_profile_before" && -n "$hash_agent_profile_after" && "$hash_agent_profile_before" != "$hash_agent_profile_after" ]]; then
  ok "changing .claude/agents/investigator.md's content changes the recorded hash in plan mode"
else
  bad "changing .claude/agents/investigator.md's content changes the recorded hash in plan mode" "before=${hash_agent_profile_before} after=${hash_agent_profile_after}"
fi
check_contains "harness_identity.json lists the agent profile among plan mode's hashed files" \
  "$(cat "${HID_SWEEP_DIR}/harness_identity.json")" '.claude/agents/investigator.md'
printf 'investigator agent profile v1\n' > "$AGENT_PROFILE_FIXTURE"

echo ""
echo "== REQUIRED TEST (Issue #4003) — a missing .claude/agents/investigator.md"
echo "   is a hard failure in plan mode, before any docker run, exactly like a"
echo "   missing investigator-entrypoint.sh already is =="
rm -f "$AGENT_PROFILE_FIXTURE"
: > "$DOCKER_CALL_LOG"
set +e
missing_profile_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$HARNESS_ID_REPO" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$HID_SWEEP_DIR" --snapshot-dir "$HID_SNAPSHOT_DIR" --bundle-dir "$HID_BUNDLE_DIR" --mode plan 2>&1)
missing_profile_rc=$?
set -e
check_contains "missing investigator agent profile is reported" "$missing_profile_out" "investigator agent profile not found"
if [[ "$missing_profile_rc" -ne 0 ]]; then ok "missing agent profile exits non-zero"; else bad "missing agent profile exits non-zero" "exited 0"; fi
check_not_contains "missing agent profile never reaches docker run" "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "$RUN_DETACHED"
printf 'investigator agent profile v1\n' > "$AGENT_PROFILE_FIXTURE"

echo ""
echo "== REQUIRED TEST evidence — planner mode loads the investigator agent"
echo "   profile FROM THE CONTAINER FILESYSTEM (Issue #4003): since Issue #3979"
echo "   moved plan mode's /workspace from a repo checkout to the read-only"
echo "   bundle, .claude/agents/ is no longer reachable from inside the"
echo "   container at all unless mounted individually, or 'claude --agent"
echo "   investigator' fails closed with 'not found' before the planner ever"
echo "   runs. Removing this mount is exactly the regression this test guards"
echo "   against =="
run_hid_launch plan "" >/dev/null
plan_profile_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "plan mode mounts the agent profile read-only at the user-level agents path" \
  "$plan_profile_run_call" "${HARNESS_ID_REPO}/.claude/agents/investigator.md:/home/agent/.claude/agents/investigator.md:ro"

echo ""
echo "== REQUIRED TEST — passing a different --lane-entrypoint VALUE (different"
echo "   content, same investigator-entrypoint.sh) between two lane-mode calls"
echo "   changes the recorded hash (Tech Lead finding, revision 3: without this,"
echo "   a hardcoded lane-entrypoint path in the hash computation would pass"
echo "   every other test here while recording a wrong identity for any lane"
echo "   other than the hardcoded one) =="
printf '#!/usr/bin/env bash\necho entrypoint-v1\n' > "$ENTRYPOINT_FIXTURE"
hash_lane_a="$(run_hid_launch hid-lane "$LANE_ENTRYPOINT_A")"
hash_lane_b="$(run_hid_launch hid-lane "$LANE_ENTRYPOINT_B")"
if [[ -n "$hash_lane_a" && -n "$hash_lane_b" && "$hash_lane_a" != "$hash_lane_b" ]]; then
  ok "a different --lane-entrypoint VALUE changes the recorded hash"
else
  bad "a different --lane-entrypoint VALUE changes the recorded hash" "a=${hash_lane_a} b=${hash_lane_b}"
fi

echo ""
echo "== REQUIRED TEST (Issue #3982) — the whole trusted harness tree"
echo "   .claude/tooling/security-review/ is now bind-mounted read-only at"
echo "   /opt/cfgms-harness/security-review for a lane, so changing a sibling"
echo "   .py module between two calls MUST change the recorded hash (it is"
echo "   mounted, executed code), while a *_test.py sibling (never executed by a"
echo "   lane) must NOT =="
printf '#!/usr/bin/env bash\necho entrypoint-v1\n' > "$ENTRYPOINT_FIXTURE"
printf 'sibling module v1\n' > "$SIBLING_FIXTURE"
hash_sibling_before="$(run_hid_launch hid-lane "$LANE_ENTRYPOINT_A")"
printf 'sibling module v2 CHANGED\n' > "$SIBLING_FIXTURE"
hash_sibling_after="$(run_hid_launch hid-lane "$LANE_ENTRYPOINT_A")"
if [[ -n "$hash_sibling_before" && -n "$hash_sibling_after" && "$hash_sibling_before" != "$hash_sibling_after" ]]; then
  ok "changing a mounted sibling harness module changes the recorded hash"
else
  bad "changing a mounted sibling harness module changes the recorded hash" "before=${hash_sibling_before} after=${hash_sibling_after}"
fi
SIBLING_TEST_FIXTURE="${HARNESS_ID_REPO}/.claude/tooling/security-review/schema_test.py"
printf 'test v1\n' > "$SIBLING_TEST_FIXTURE"
hash_testfile_before="$(run_hid_launch hid-lane "$LANE_ENTRYPOINT_A")"
printf 'test v2 CHANGED\n' > "$SIBLING_TEST_FIXTURE"
hash_testfile_after="$(run_hid_launch hid-lane "$LANE_ENTRYPOINT_A")"
if [[ -n "$hash_testfile_before" && "$hash_testfile_before" == "$hash_testfile_after" ]]; then
  ok "changing a *_test.py sibling does NOT change the recorded hash"
else
  bad "changing a *_test.py sibling does NOT change the recorded hash" "before=${hash_testfile_before} after=${hash_testfile_after}"
fi
check_contains "lane launch bind-mounts the trusted harness tree read-only at /opt/cfgms-harness/security-review" \
  "$(cat "$DOCKER_CALL_LOG")" "${HARNESS_ID_REPO}/.claude/tooling/security-review:/opt/cfgms-harness/security-review:ro"
check_contains "lane launch exports CFGMS_SECURITY_REVIEW_HARNESS_DIR" \
  "$(cat "$DOCKER_CALL_LOG")" "CFGMS_SECURITY_REVIEW_HARNESS_DIR=/opt/cfgms-harness/security-review"
check_contains "lane launch bind-mounts the trusted methodology beside the harness" \
  "$(cat "$DOCKER_CALL_LOG")" "${HARNESS_ID_REPO}/.claude/tooling/security-review/docs:/opt/cfgms-harness/docs/security-review:ro"
printf 'methodology v2 CHANGED\n' > "${HARNESS_ID_REPO}/.claude/tooling/security-review/docs/methodology.md"
hash_method_after="$(run_hid_launch hid-lane "$LANE_ENTRYPOINT_A")"
if [[ -n "$hash_sibling_after" && -n "$hash_method_after" && "$hash_sibling_after" != "$hash_method_after" ]]; then
  ok "changing the mounted methodology changes the recorded hash"
else
  bad "changing the mounted methodology changes the recorded hash" "before=${hash_sibling_after} after=${hash_method_after}"
fi
hash_plan="$(run_hid_launch plan "")"
if grep -q "/opt/cfgms-harness/security-review" "$DOCKER_CALL_LOG"; then
  bad "plan-mode launch does not mount the harness tree" "$(grep -o '/opt/cfgms-harness[^ ]*' "$DOCKER_CALL_LOG" | head -1)"
else
  ok "plan-mode launch does not mount the harness tree"
fi
# Restore the lane-mode call log the checks below read.
hash_sibling_after="$(run_hid_launch hid-lane "$LANE_ENTRYPOINT_A")"

echo ""
echo "== functional — harness_identity.json shape and the env var injection =="
last_hid_json="${HID_SWEEP_DIR}/harness_identity.json"
check_contains "harness_identity.json records the sha256 algorithm" "$(cat "$last_hid_json")" '"algorithm": "sha256"'
check_contains "harness_identity.json lists investigator-entrypoint.sh" "$(cat "$last_hid_json")" 'investigator-entrypoint.sh'
last_hid_run_call="$(grep "$RUN_D" "$DOCKER_CALL_LOG" | tail -1)"
check_contains "the container env carries CFGMS_SECURITY_REVIEW_HARNESS_IDENTITY" "$last_hid_run_call" "CFGMS_SECURITY_REVIEW_HARNESS_IDENTITY=${hash_sibling_after}"

echo ""
echo "== REQUIRED TEST — plan-mode investigator-entrypoint.sh passes --model to"
echo "   claude when CFGMS_SECURITY_REVIEW_MODEL is set (Issue #3954). Before this"
echo "   fix, --harness/--model reached the container as env vars (this file's"
echo "   own docker-run-rendering checks above already prove that) and were"
echo "   silently dropped inside the entrypoint: claude ran with no --model at"
echo "   all, regardless of what the roster entry configured =="
# No docker daemon here (this file's own header), so the container never
# actually runs -- but the case-arm ITSELF is ordinary bash with no
# docker/firewall dependency of its own except one hardcoded path,
# /workspace-out (the container's real bind mount; investigator-entrypoint.sh
# never writes outside it, by design). Extract the REAL, unmodified text of
# the plan-mode arm and substitute /workspace-out for a throwaway sandbox
# directory -- a rewrite that happens only in this test's own copy of the
# text, never touching the committed script -- so the conditional/flag logic
# actually under test is exactly what production runs, with a stubbed
# `claude` on PATH standing in for the real CLI.
PLAN_BODY="$(sed -n '/^  plan)/,/^    ;;$/p' "$ENTRYPOINT" | sed '1d;$d')"
check_contains "extracted the plan-mode case arm (sanity check on the sed range)" "$PLAN_BODY" 'claude --dangerously-skip-permissions --agent investigator'

MODEL_TEST_DIR="$(mktemp -d)"
MODEL_TEST_HOME="${MODEL_TEST_DIR}/HOME"
MODEL_TEST_OUT="${MODEL_TEST_DIR}/workspace-out"
MODEL_TEST_BIN="${MODEL_TEST_DIR}/bin"
mkdir -p "${MODEL_TEST_HOME}/.claude" "$MODEL_TEST_OUT" "$MODEL_TEST_BIN"
echo '{}' > "${MODEL_TEST_HOME}/.claude/.credentials.json"
echo 'plan prompt text' > "${MODEL_TEST_OUT}/.investigator-plan-prompt.md"

CLAUDE_ARGV_LOG="${MODEL_TEST_DIR}/claude_argv.log"
cat > "${MODEL_TEST_BIN}/claude" <<'CLAUDE_STUB'
#!/usr/bin/env bash
echo "$@" > "${CLAUDE_ARGV_LOG:?}"
CLAUDE_STUB
chmod +x "${MODEL_TEST_BIN}/claude"

PLAN_SCRIPT="${MODEL_TEST_DIR}/plan-arm.sh"
{
  echo '#!/usr/bin/env bash'
  echo 'set -euo pipefail'
  printf '%s\n' "${PLAN_BODY//\/workspace-out/$MODEL_TEST_OUT}"
} > "$PLAN_SCRIPT"
chmod +x "$PLAN_SCRIPT"

set +e
CLAUDE_ARGV_LOG="$CLAUDE_ARGV_LOG" \
  CFGMS_INVESTIGATOR_DISALLOWED_TOOLS="Edit,Write" \
  CFGMS_SECURITY_REVIEW_MODEL="glm-4.6" \
  HOME="$MODEL_TEST_HOME" \
  PATH="${MODEL_TEST_BIN}:${PATH}" \
  bash "$PLAN_SCRIPT" >/dev/null 2>&1
plan_script_rc=$?
set -e
if [[ "$plan_script_rc" -eq 0 ]]; then
  ok "plan-mode arm (with CFGMS_SECURITY_REVIEW_MODEL set) runs to completion"
else
  bad "plan-mode arm (with CFGMS_SECURITY_REVIEW_MODEL set) runs to completion" "exit ${plan_script_rc}"
fi
claude_argv_with_model="$(cat "$CLAUDE_ARGV_LOG" 2>/dev/null || true)"
check_contains "plan-mode passes --model <value> to claude when --harness/--model were supplied" "$claude_argv_with_model" "--model glm-4.6"
check_contains "plan-mode also requests --output-format json alongside --model" "$claude_argv_with_model" "--output-format json"

echo ""
echo "== plan-mode WITHOUT CFGMS_SECURITY_REVIEW_MODEL (legacy, no --harness) never"
echo "   passes --model -- the original single-hardcoded-planner call is unchanged =="
: > "$CLAUDE_ARGV_LOG"
set +e
CLAUDE_ARGV_LOG="$CLAUDE_ARGV_LOG" \
  CFGMS_INVESTIGATOR_DISALLOWED_TOOLS="Edit,Write" \
  HOME="$MODEL_TEST_HOME" \
  PATH="${MODEL_TEST_BIN}:${PATH}" \
  bash "$PLAN_SCRIPT" >/dev/null 2>&1
plan_script_legacy_rc=$?
set -e
if [[ "$plan_script_legacy_rc" -eq 0 ]]; then
  ok "plan-mode arm (legacy, no CFGMS_SECURITY_REVIEW_MODEL) runs to completion"
else
  bad "plan-mode arm (legacy, no CFGMS_SECURITY_REVIEW_MODEL) runs to completion" "exit ${plan_script_legacy_rc}"
fi
claude_argv_legacy="$(cat "$CLAUDE_ARGV_LOG" 2>/dev/null || true)"
check_not_contains "legacy plan-mode call (no --harness/--model) never passes --model" "$claude_argv_legacy" "--model"
check_not_contains "legacy plan-mode call never requests --output-format json" "$claude_argv_legacy" "--output-format"

rm -rf "$MODEL_TEST_DIR"

echo ""
echo "== REQUIRED TEST — the launch persists the container's log under"
echo "   <--sweep-dir>/container-logs/<mode>.log, because a later same-name launch"
echo "   reaps the container it lives in (Issue #4132) =="

# Structural: the capture must be wired into the SUCCESS branch, before the
# launch is announced. A capture started after the caller has already been told
# the container is up is a capture that can miss the start of a short run.
check_contains "launch block starts log capture" "$launch_block" \
  'start_investigator_log_capture "$inv_sweep_dir" "$inv_mode_safe" "$container_id"'
check_contains "capture is defined as a helper" "$dispatch_src" \
  'start_investigator_log_capture() {'

# The shared stub's catch-all returns silently for every verb but `run`, which
# would leave an empty log indistinguishable from a working capture. This stub
# makes `docker logs` emit, so "non-empty" actually means the capture ran AND
# its output reached the file.
cat > "${FAKEBIN}/podman" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "${DOCKER_CALL_LOG:?}"
case "$1" in
  ps)   echo "" ;;
  run)  echo "fake-container-id" ;;
  wait) exit 0 ;;
  logs) printf '%s\n' '{"event": "step_written", "state": "complete"}' ;;
  *)    exit 0 ;;
esac
STUB
chmod +x "${FAKEBIN}/podman"

: > "$DOCKER_CALL_LOG"
rm -rf "${SWEEP_DIR}/container-logs"
capture_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --bundle-dir "$BUNDLE_DIR" --mode plan 2>&1)
check_contains "launch with capture still reports LAUNCHED_INVESTIGATOR" "$capture_out" \
  "LAUNCHED_INVESTIGATOR:plan:fake-container-id"

# The capture is detached deliberately — it has to outlive the dispatch shell —
# so poll for the file rather than assume it is scheduled by the time launch
# returns. Bounded: a real regression fails here in ~5s, not by hanging.
captured_log="${SWEEP_DIR}/container-logs/plan.log"
for _ in $(seq 1 50); do
  [[ -s "$captured_log" ]] && break
  sleep 0.1
done

if [[ -f "$captured_log" ]]; then ok "container log is created under <sweep>/container-logs"
else bad "container log is created under <sweep>/container-logs" "missing: ${captured_log}"; fi
if [[ -s "$captured_log" ]]; then ok "container log is non-empty"
else bad "container log is non-empty" "empty or missing: ${captured_log}"; fi
check_contains "capture follows the container with timestamps" \
  "$(cat "$DOCKER_CALL_LOG" 2>/dev/null || true)" "logs -f --timestamps fake-container-id"

# A capture that cannot write must not take the launch down with it: the log is
# a diagnostic, the sweep is the work. Block ONLY the log directory -- occupying
# its name with a regular file makes the helper's `mkdir -p` fail while leaving
# the rest of the sweep tree writable, so this exercises the capture's own
# failure path rather than breaking the launch somewhere upstream.
: > "$DOCKER_CALL_LOG"
rm -rf "${SWEEP_DIR}/container-logs"
: > "${SWEEP_DIR}/container-logs"
set +e
blocked_out=$(PATH="${FAKEBIN}:${PATH}" \
  CFGMS_TEST_REPO_ROOT="$REPO_ROOT" \
  CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" \
  CFGMS_AGENT_LEDGER_DIR="${SANDBOX}/ledger" \
  HOME="${SANDBOX}/HOME" \
  bash "$DISPATCH" launch-investigator --sweep-dir "$SWEEP_DIR" --bundle-dir "$BUNDLE_DIR" --mode plan 2>&1)
blocked_rc=$?
set -e
rm -f "${SWEEP_DIR}/container-logs"
if [[ "$blocked_rc" -eq 0 ]]; then ok "an uncreatable log dir does not fail the launch"
else bad "an uncreatable log dir does not fail the launch" "exited ${blocked_rc}: ${blocked_out}"; fi
check_contains "launch still reports success when the log cannot be persisted" "$blocked_out" \
  "LAUNCHED_INVESTIGATOR:plan:fake-container-id"
check_contains "an unpersistable log is warned about, not silent" "$blocked_out" \
  "container log will not be persisted"

echo ""
echo "-----------------------------------------"
printf 'PASS: %d checks\n' "$ran"
if [[ $fail -gt 0 ]]; then
  printf '%d FAILED\n' "$fail"
  exit 1
fi
