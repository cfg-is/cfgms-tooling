#!/usr/bin/env bash
# The verbs of agent-dispatch.sh that start an agent, or make a clone for one,
# on a branch or a pull request never take a branch of a private run.
#
# A name in the feature/slice- space (lib/keyed-branch.sh _keyed_slice_branch:
# any case, anywhere in the name) is the slice branch of a private run
# (feature/slice-<T>-<n>) or a near miss of it. Such a branch gets no plain
# clone, no live session, no interactive session and no plain review prompt:
#
#   create-clone-branch <branch>   BRANCH_REFUSED:<branch>:keyed_slice_branch
#   create-clone-pr <PR>           FIX_REFUSED:<PR>:keyed_slice_branch (before the
#                                  author gate: no comment, no fetch, no clone)
#   live <branch>                  LIVE_REFUSED:<branch>:keyed_slice_branch
#   launch-interactive <branch>    LAUNCH_REFUSED:<branch>:keyed_slice_branch
#   review-pr <PR>                 an exact keyed branch gets the private review
#                                  (review_pr_detection.test.sh); a near miss is
#                                  REVIEW_REFUSED:<PR>:keyed_slice_branch
#
# Each refusal exits 3, makes no clone folder, and calls no container program.
# A branch outside that space (a story branch, a public epic slice) is not
# refused for this reason. The name test is one function, shared with po-act.sh.
#
# Hermetic: gh is a stand-in that answers `pr view` from GH_BRANCH and logs its
# calls; podman and docker are stand-ins that log; the repository is local.
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"
export CFGMS_NO_TSS_REEXEC=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPTS="$(cd "$SCRIPT_DIR/.." && pwd)"
DISPATCH="$SCRIPTS/agent-dispatch.sh"

ran=0; fail=0
check() {  # check <desc> <actual> <expected>
  ran=$((ran + 1))
  if [[ "$2" == "$3" ]]; then printf '  ok    %s\n' "$1"
  else fail=$((fail + 1)); printf '  FAIL  %s\n        want: %q\n        got:  %q\n' "$1" "$3" "$2"; fi
}
contains() {  # contains <desc> <haystack> <needle>
  ran=$((ran + 1))
  if [[ "$2" == *"$3"* ]]; then printf '  ok    %s\n' "$1"
  else fail=$((fail + 1)); printf '  FAIL  %s\n        want to contain: %q\n        got: %q\n' "$1" "$3" "$2"; fi
}

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/bin" "$TMP/home" "$TMP/wt"
CALLS="$TMP/calls.log"

# stand-ins: every call is logged; gh answers pr view with one head and branch
cat > "$TMP/bin/gh" <<'EOF'
#!/usr/bin/env bash
printf 'gh %s\n' "$*" >> "$CALLS"
case "$*" in
  "auth token") echo ghs_test_only ;;
  "pr view"*"--json headRefName,headRefOid"*)
    printf '{"headRefName":"%s","headRefOid":"%s","baseRefName":"main","body":"x","labels":[],"author":{"login":"jrdnr"}}\n' "$GH_BRANCH" "$GH_HEAD" ;;
  *) exit 1 ;;
esac
EOF
for rt in podman docker; do
  printf '#!/usr/bin/env bash\nprintf "%s %%s\\n" "$*" >> "$CALLS"\nexit 0\n' "$rt" > "$TMP/bin/$rt"
done
chmod +x "$TMP/bin/gh" "$TMP/bin/podman" "$TMP/bin/docker"

# a local repository with an origin, as the dispatcher expects
git init -q --bare "$TMP/origin.git"
git clone -q "$TMP/origin.git" "$TMP/repo" 2>/dev/null
git -C "$TMP/repo" -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m init
git -C "$TMP/repo" branch -M main
git -C "$TMP/repo" push -q origin main 2>/dev/null

HEAD40=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
run() {  # run <branch for pr view> <dispatch args...>   (output in $out, exit in $rc)
  local pr_branch="$1"; shift
  : > "$CALLS"
  rc=0
  out=$(cd "$TMP/repo" && CALLS="$CALLS" GH_BRANCH="$pr_branch" GH_HEAD="$HEAD40" \
    PATH="$TMP/bin:$PATH" HOME="$TMP/home" \
    CFGMS_TEST_REPO_ROOT="$TMP/repo" CFGMS_TEST_WORKTREE_BASE="$TMP/wt" \
    CFGMS_TEST_CREDS_STATUS="CREDS_OK:test" CFGMS_AGENT_CAPACITY_GATE=off \
    bash "$DISPATCH" "$@" 2>&1) || rc=$?
}
clones() { find "$TMP/wt" -mindepth 1 -maxdepth 1 | wc -l | tr -d ' '; }
runtime_calls() { grep -cE '^(podman|docker) ' "$CALLS" || true; }

echo ""
echo "keyed_branch_verbs.test.sh"
echo "--------------------------"

KEYED_NAMES=(
  feature/slice-k7m2q5xa-2          # the exact form
  feature/slice-K7m2q5xa-2          # upper case token
  feature/slice-k7m2q9xa-2          # a character outside the alphabet
  feature/slice-k7m2q5xa-0          # slice number 0
  feature/slice-k7m2q5xa-2-agent    # a suffix
  feature/slice-short-1             # a short token
  xfeature/slice-k7m2q5xa-2         # a prefix
  FEATURE/SLICE-k7m2q5xa-2          # any case
)

printf '\n== create-clone-branch ==\n'
for b in "${KEYED_NAMES[@]}"; do
  run none create-clone-branch "$b"
  check "create-clone-branch '$b': refused" "$out" "BRANCH_REFUSED:${b}:keyed_slice_branch"
  check "create-clone-branch '$b': exit 3" "$rc" "3"
  check "create-clone-branch '$b': no clone folder" "$(clones)" "0"
  check "create-clone-branch '$b': no container program, no gh call" "$(wc -c < "$CALLS" | tr -d ' ')" "0"
done

printf '\n== create-clone-pr ==\n'
for b in "${KEYED_NAMES[@]}"; do
  run "$b" create-clone-pr 7
  check "create-clone-pr '$b': refused" "$out" "FIX_REFUSED:7:keyed_slice_branch"
  check "create-clone-pr '$b': exit 3" "$rc" "3"
  check "create-clone-pr '$b': no clone folder" "$(clones)" "0"
  check "create-clone-pr '$b': only the PR read, no comment, no author read" \
    "$(grep -vc '^gh pr view' "$CALLS" || true)" "0"
done

printf '\n== live ==\n'
for b in "${KEYED_NAMES[@]}"; do
  run none live "$b"
  check "live '$b': refused" "$out" "LIVE_REFUSED:${b}:keyed_slice_branch"
  check "live '$b': exit 3" "$rc" "3"
  check "live '$b': no clone folder" "$(clones)" "0"
  check "live '$b': no container started, no token read" "$(wc -c < "$CALLS" | tr -d ' ')" "0"
done

printf '\n== launch-interactive ==\n'
mkdir -p "$TMP/someclone"
for b in "${KEYED_NAMES[@]}"; do
  run none launch-interactive "$b" "$TMP/someclone"
  check "launch-interactive '$b': refused" "$out" "LAUNCH_REFUSED:${b}:keyed_slice_branch"
  check "launch-interactive '$b': exit 3" "$rc" "3"
  check "launch-interactive '$b': no container started, no token read" "$(wc -c < "$CALLS" | tr -d ' ')" "0"
  check "launch-interactive '$b': the clone folder given is not removed" "$([[ -d "$TMP/someclone" ]] && echo kept || echo gone)" "kept"
done

printf '\n== a branch outside the keyed space is not refused for this reason ==\n'
for b in feature/story-5-agent feature/epic-77-slice-2 feature/slices-1 adr/issue-12; do
  run none create-clone-branch "$b"
  check "create-clone-branch '$b': not refused as keyed" "$([[ "$out" == *keyed_slice_branch* ]] && echo refused || echo ok)" "ok"
  run "$b" create-clone-pr 7
  check "create-clone-pr '$b': not refused as keyed" "$([[ "$out" == *keyed_slice_branch* ]] && echo refused || echo ok)" "ok"
  rm -rf "$TMP/wt"/*
done

printf '\n== one name test, shared ==\n'
ran=$((ran + 1))
if [[ "$(grep -c '^_keyed_slice_branch()' "$SCRIPTS/po-act.sh" "$SCRIPTS/agent-dispatch.sh" "$SCRIPTS/lib/keyed-branch.sh" | grep -v ':0$' | wc -l | tr -d ' ')" == "1" ]]; then
  printf '  ok    _keyed_slice_branch is defined once (lib/keyed-branch.sh)\n'
else
  fail=$((fail + 1)); printf '  FAIL  _keyed_slice_branch is defined in more than one file\n'
fi

echo ""
echo "keyed_branch_verbs: $((ran - fail))/$ran passed"
[[ $fail -eq 0 ]]
