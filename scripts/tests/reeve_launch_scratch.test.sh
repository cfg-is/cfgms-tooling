#!/usr/bin/env bash
# Test: reeve-launch.sh gives Reeve exactly one writable folder in its
# read-only cfgms clone: /workspace/cfgms/.pipeline-scratch, from the host's
# $STATE_DIR/scratch (mode 700). pipeline-helper.sh create-tooling-issue and
# file-fix take body files only from <repo>/.pipeline-scratch/.
#
# It runs `reeve-launch.sh start` and reads the container command line that a
# stand-in tmux receives. Nothing is started, no token is made, nothing is
# signalled.
#
# WHY THIS CANNOT REACH A REAL HOST TOOL (a live Reeve may run on the host):
#  1. The launcher runs under `env -i PATH="$BIN"`: no system directory is on
#     PATH, so a command not in $BIN is "not found", never a host program.
#  2. Every outside program the launcher can call is a stand-in script in
#     $BIN that accepts only the exact arguments listed in it and otherwise
#     records the call and exits 99 (the test then fails):
#       curl docker git id jq openssl pgrep pkill podman setsid sg sleep
#       systemd-creds timeout tmux
#     timeout runs the systemd-creds stand-in by its absolute $BIN path.
#  3. Plain utilities the launcher needs are symlinks in $BIN to absolute
#     paths: bash basename cat chmod cp date dirname grep head mkdir mv
#     realpath rm sed stat tr. A guard refuses to run when one of them points
#     at a program whose name is on the stand-in list.
#  4. Before any launch, a guard checks: every stand-in name resolves
#     (`command -v` with PATH=$BIN) to a regular, executable, non-symlink file
#     in $BIN that carries the stand-in marker; every utility resolves into
#     $BIN; the launcher's non-comment lines name no absolute program path
#     other than the container's `--entrypoint /bin/bash` argument (which is
#     data for the stand-in tmux, not run). Any failure: exit 1, nothing run.
#  5. set -euo pipefail; stub() verifies each file it writes.
#
# Run: bash .claude/tooling/scripts/tests/reeve_launch_scratch.test.sh
set -euo pipefail
# Never reach the host's real container runtime (lib-test-runtime.sh).
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib-test-runtime.sh"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LAUNCH="$(cd "$SCRIPT_DIR/.." && pwd)/reeve-launch.sh"
if [[ ! -f "$LAUNCH" ]]; then echo "FAIL: not found: $LAUNCH" >&2; exit 1; fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
TMP="$(cd "$TMP" && pwd -P)"

ran=0; fail=0
check() { # check <desc> <0|1> [detail]
  ran=$((ran + 1))
  if [[ "$2" == 0 ]]; then printf '  ok    %s\n' "$1"
  else fail=$((fail + 1)); printf '  FAIL  %s\n' "$1"; if [[ -n "${3:-}" ]]; then printf '        %s\n' "$3"; fi; fi
}
yes_no() { if "$@"; then echo 0; else echo 1; fi; }

BASH_BIN="$(command -v bash)"
BIN="$TMP/bin"; mkdir -p "$BIN"
UNEXPECTED="$TMP/unexpected"
LOG="$TMP/log"

STANDINS=(curl docker git id jq openssl pgrep pkill podman setsid sg sleep systemd-creds timeout tmux)
UTILS=(basename cat chmod cp date dirname grep head mkdir mv realpath rm sed stat tr)

# stub <name> <body>: a stand-in. `unexpected` records the call and exits 99.
stub() {
  local f="$BIN/$1"
  {
    printf '#!%s\n# STANDIN for the reeve_launch_scratch test\n' "$BASH_BIN"
    printf 'unexpected() { printf "%%s %%s\\n" %q "$*" >> "$FAKE_UNEXPECTED"; exit 99; }\n' "$1"
    printf '%s\n' "$2"
  } > "$f"
  chmod 755 "$f"
  if [[ ! -f "$f" || -L "$f" || ! -x "$f" ]]; then echo "FAIL: stand-in not written: $f" >&2; exit 1; fi
}

stub id 'if [[ "$*" == "-nG" ]]; then echo "agent tss"; else unexpected "$@"; fi'
stub sg 'unexpected "$@"'
stub pgrep 'unexpected "$@"'
stub podman 'unexpected "$@"'
stub sleep 'unexpected "$@"'
stub pkill '
if [[ $# -eq 3 && "$1" == "-KILL" && "$2" == "-f" && "$3" == "reeve-launch.sh _refresh-loop" ]]; then
  printf "pkill %s\n" "$*" >> "$FAKE_LOG"; exit 1
fi
unexpected "$@"'
stub setsid '
if [[ $# -eq 3 && "$1" == "$FAKE_LAUNCH" && "$2" == "_refresh-loop" && -n "$3" ]]; then
  printf "setsid %s\n" "$*" >> "$FAKE_LOG"; exit 0
fi
unexpected "$@"'
stub systemd-creds '
if [[ $# -eq 4 && "$1" == decrypt && "$2" == "--name=reeve-app-key" && "$3" == "$FAKE_CRED" && "$4" == "-" ]]; then
  echo key; exit 0
fi
unexpected "$@"'
stub timeout "
if [[ \$# -eq 6 && \"\$1\" == 15 && \"\$2\" == systemd-creds ]]; then shift 2; exec \"$BIN/systemd-creds\" \"\$@\"; fi
unexpected \"\$@\""
stub openssl '
if [[ "$*" == "base64 -A" ]]; then cat >/dev/null; printf eA; exit 0; fi
if [[ $# -eq 5 && "$1 $2 $3 $4" == "dgst -sha256 -binary -sign" && "$5" == /dev/fd/* ]]; then cat >/dev/null; printf sig; exit 0; fi
unexpected "$@"'
stub jq 'if [[ "$*" == "-er .token" ]]; then cat >/dev/null; echo tok; exit 0; fi; unexpected "$@"'
stub curl '
last="${!#}"
if [[ "$1" == -fsS && "$2" == -X && "$3" == POST && "$last" == "https://api.github.com/app/installations/2/access_tokens" ]]; then
  echo "{\"token\":\"tok\"}"; exit 0
fi
if [[ "$1" == -sS && "$*" == *"-X DELETE"* && "$last" == "https://api.github.com/installation/token" ]]; then
  echo 204; exit 0
fi
unexpected "$@"'
stub docker '
if [[ "$*" == "rm -f cfg-reeve" ]]; then exit 0; fi
if [[ "$*" == "inspect -f {{.State.Running}} cfg-reeve" ]]; then echo false; exit 0; fi
if [[ "$*" == "inspect -f {{.Id}} cfg-reeve" ]]; then echo cid0123456789abcdef; exit 0; fi
unexpected "$@"'
# tmux new-session: record the container command line, one argument per
# line, and the state of the two scratch folders at that moment. It never
# runs the command line.
stub tmux '
if [[ "$*" == "kill-session -t cfg-reeve" ]]; then exit 0; fi
if [[ "$*" == "set-option -t cfg-reeve remain-on-exit on" ]]; then exit 0; fi
if [[ "$*" == "capture-pane -p -t cfg-reeve" ]]; then exit 0; fi
if [[ "$1 $2 $3 $4 $5 $6 $7 $8 $9 ${10}" == "new-session -d -s cfg-reeve -x 200 -y 50 docker run" ]]; then
  printf "%s\n" "$@" > "$FAKE_LOG.run"
  st="$XDG_STATE_HOME/cfgms/reeve"
  {
    if [[ -d "$st/scratch" ]]; then echo "scratch $(stat -c %a "$st/scratch")"; else echo "scratch missing"; fi
    if [[ -d "$st/cfgms/.pipeline-scratch" && ! -L "$st/cfgms/.pipeline-scratch" ]]; then echo "mountpoint ok"; else echo "mountpoint missing"; fi
  } > "$FAKE_LOG.state"
  exit 0
fi
unexpected "$@"'
# git: only what prepare_cfgms_clone runs, and only on paths under $FAKE_TMP.
# A clone gets a .git folder and the agent definition; no .pipeline-scratch (it
# is not tracked upstream).
stub git '
under() { [[ "$1" == "$FAKE_TMP"/* ]]; }
if [[ $# -eq 6 && "$1 $2 $3 $4" == "clone --quiet --local --no-checkout" ]] && under "$5" && under "$6"; then
  mkdir -p "$6/.git" "$6/.claude/agents"; echo def > "$6/.claude/agents/reeve.md"; exit 0
fi
if [[ "$1" == -C ]] && under "$2"; then
  case "${*:3}" in
    "remote get-url origin") echo https://github.com/cfg-is/cfgms.git; exit 0 ;;
    "remote set-url origin https://github.com/cfg-is/cfgms.git") exit 0 ;;
    "fetch --quiet origin $FAKE_BASE") exit 0 ;;
    "checkout --quiet -B $FAKE_BASE origin/$FAKE_BASE") exit 0 ;;
    "submodule update --quiet --init .claude/tooling") exit 0 ;;
  esac
fi
unexpected "$@"'

for u in "${UTILS[@]}" bash; do
  if [[ "$u" == bash ]]; then src="$BASH_BIN"; else src="$(command -v "$u" || true)"; fi
  if [[ "$src" != /* || ! -x "$src" ]]; then echo "FAIL: utility not found on the host: $u" >&2; exit 1; fi
  ln -s "$src" "$BIN/$u"
done

# ── Guard: nothing below runs unless all of this holds ──────────────────
guard() {
  local n r tgt
  for n in "${STANDINS[@]}"; do
    r="$(env -i PATH="$BIN" "$BIN/bash" -c 'command -v "$1"' _ "$n" || true)"
    if [[ "$r" != "$BIN/$n" ]]; then echo "GUARD: $n resolves to '$r', not the stand-in" >&2; return 1; fi
    if [[ -L "$r" || ! -f "$r" || ! -x "$r" ]]; then echo "GUARD: $r is not a regular executable stand-in" >&2; return 1; fi
    if ! grep -q '^# STANDIN for the reeve_launch_scratch test$' "$r"; then echo "GUARD: $r has no stand-in marker" >&2; return 1; fi
  done
  for n in "${UTILS[@]}" bash; do
    r="$(env -i PATH="$BIN" "$BIN/bash" -c 'command -v "$1"' _ "$n" || true)"
    if [[ "$r" != "$BIN/$n" || ! -L "$r" ]]; then echo "GUARD: utility $n resolves to '$r'" >&2; return 1; fi
    tgt="$(readlink -f "$r")"
    for s in "${STANDINS[@]}" kill killall runuser; do
      if [[ "$(basename "$tgt")" == "$s" ]]; then echo "GUARD: utility $n points at $tgt" >&2; return 1; fi
    done
  done
  # No absolute program path in the launcher, except two container-side
  # strings: the entrypoint argument and the setup script's mount target.
  local bad
  bad="$(grep -vE '^\s*#' "$LAUNCH" | grep -E '(^|[^A-Za-z0-9_.-])/(usr/)?(s?bin|local/bin)/' \
       | grep -vE -- '--entrypoint /bin/bash$' \
       | grep -vE -- '-v "\$CONTAINER_SETUP:/usr/local/bin/reeve-container-setup\.sh:ro"$' || true)"
  if [[ -n "$bad" ]]; then
    echo "GUARD: reeve-launch.sh names an absolute program path; extend the stand-ins first" >&2; return 1
  fi
  # Every program the launcher's code names is a stand-in, a utility, a
  # shell builtin/keyword, or one of its own functions.
  local words w
  words="$(grep -vE '^\s*#' "$LAUNCH" | grep -oE '(^|[|;&(]|\$\(|then|do|else|&&|\|\|)\s*[a-z][a-z0-9_-]+' \
           | grep -oE '[a-z][a-z0-9_-]+$' | sort -u)"
  for w in $words; do
    if [[ " ${STANDINS[*]} ${UTILS[*]} bash " == *" $w "* ]]; then continue; fi
    if [[ "$(type -t "$w" 2>/dev/null || true)" == builtin || "$(type -t "$w" 2>/dev/null || true)" == keyword ]]; then continue; fi
    if grep -qE "^${w}\(\) *\{|^ *${w}\(\) *\{" "$LAUNCH"; then continue; fi
    case "$w" in
      # words that the scan picks up but that are not commands run on the
      # host: text in strings, case labels, and runuser (inside the
      # container's -c string, run by the stand-in tmux never).
      b64url|canon|cfgms|code|container_id|default|header|jwt|leave|now|payload|retry|runuser|screen|session|sig|start|status|stop|tries|url|use|waited) continue ;;
    esac
    echo "GUARD: reeve-launch.sh may call '$w', which has no stand-in" >&2; return 1
  done
}
if ! guard; then echo "FAIL: guard refused; the launcher was not run" >&2; exit 1; fi

H="$TMP/home"
ST="$TMP/state/cfgms/reeve"
setup_env() {
  rm -rf "$H" "$TMP/state" "$TMP/run" "$TMP/root" "$TMP/ccmem" "$LOG" "$LOG.run" "$LOG.state" "$UNEXPECTED"
  mkdir -p "$H/.claude" "$H/.config/cfgms" "$TMP/run" "$TMP/state" \
    "$TMP/root/cfgms" "$TMP/root/cfgms-canon/.git" "$TMP/root/cfgms-memory" "$TMP/ccmem"
  echo '{}' > "$H/.claude/.credentials.json"; echo '{}' > "$H/.claude.json"
  echo sealed > "$H/.config/cfgms/reeve-app-key.cred"
  : > "$UNEXPECTED"
}
launch() {
  if ! guard; then echo "FAIL: guard refused before a launch" >&2; exit 1; fi
  env -i PATH="$BIN" HOME="$H" FAKE_LOG="$LOG" FAKE_UNEXPECTED="$UNEXPECTED" FAKE_TMP="$TMP" \
    FAKE_LAUNCH="$LAUNCH" FAKE_CRED="$H/.config/cfgms/reeve-app-key.cred" \
    FAKE_BASE="${LAUNCH_BASE:-main}" ${LAUNCH_BASE:+CFGMS_BASE_BRANCH="$LAUNCH_BASE"} \
    XDG_STATE_HOME="$TMP/state" XDG_RUNTIME_DIR="$TMP/run" \
    CFGMS_CONTAINER_RUNTIME=docker CFGMS_CONTAINER_RUNTIME_FILE=/nonexistent \
    CFGMS_REEVE_ROOT="$TMP/root" CFGMS_REEVE_CC_MEMORY="$TMP/ccmem" \
    CFGMS_REEVE_APP_ID=1 CFGMS_REEVE_INSTALLATION_ID=2 CFGMS_REEVE_CONF=/nonexistent \
    "$BIN/bash" "$LAUNCH" start 2>&1
}
no_unexpected() {
  check "no stand-in got an unexpected call ($1)" "$(yes_no test ! -s "$UNEXPECTED")" "$(cat "$UNEXPECTED" 2>/dev/null)"
}

echo ""
echo "reeve_launch_scratch.test.sh"
echo "----------------------------"

setup_env
rc=0; out=$(launch) || rc=$?
check "start succeeds with stand-ins" "$(yes_no test "$rc" -eq 0)" "rc=$rc out=$out"
no_unexpected "start"
run_args="$(cat "$LOG.run" 2>/dev/null || true)"
check "clone still mounted read-only at /workspace/cfgms" \
  "$(yes_no grep -qxF -- "$ST/cfgms:/workspace/cfgms:ro" <<<"$run_args")" "$run_args"
check "writable mount \$STATE_DIR/scratch -> /workspace/cfgms/.pipeline-scratch" \
  "$(yes_no grep -qxF -- "$ST/scratch:/workspace/cfgms/.pipeline-scratch" <<<"$run_args")" "$run_args"
n_rw="$(grep -E ':/workspace/cfgms(/|$)' <<<"$run_args" | grep -vcE ':ro$' || true)"
check "exactly one writable mount inside /workspace/cfgms" "$(yes_no test "$n_rw" = 1)" \
  "$(grep -E ':/workspace/cfgms(/|$)' <<<"$run_args" || true)"
sc_line="$(grep -nxF -- "$ST/scratch:/workspace/cfgms/.pipeline-scratch" <<<"$run_args" | cut -d: -f1 || true)"
prev_arg=""
if [[ -n "$sc_line" ]]; then prev_arg="$(sed -n "$((sc_line - 1))p" <<<"$run_args")"; fi
check "the scratch mount is a -v argument" "$(yes_no test "$prev_arg" = "-v")" "$run_args"
check "\$STATE_DIR/scratch exists with mode 700 before run" \
  "$(yes_no grep -qx 'scratch 700' "$LOG.state")" "$(cat "$LOG.state" 2>/dev/null || true)"
check "mount point \$STATE_DIR/cfgms/.pipeline-scratch exists before run" \
  "$(yes_no grep -qx 'mountpoint ok' "$LOG.state")" "$(cat "$LOG.state" 2>/dev/null || true)"
check "claude command carries crossSessionInbound accept" \
  "$(yes_no grep -qF -- 'claude --dangerously-skip-permissions --settings "{\"crossSessionInbound\":\"accept\"}" --remote-control reeve' <<<"$run_args")" "$run_args"
check "the launcher's pkill reached the stand-in" \
  "$(yes_no grep -qx 'pkill -KILL -f reeve-launch.sh _refresh-loop' "$LOG")" "$(cat "$LOG" 2>/dev/null || true)"

# A folder left with a wider mode is set back to 700.
setup_env; mkdir -p "$ST/scratch"; chmod 755 "$ST/scratch"
rc=0; out=$(launch) || rc=$?
check "an existing \$STATE_DIR/scratch with mode 755 is set to 700" \
  "$(yes_no grep -qx 'scratch 700' "$LOG.state")" "rc=$rc $(cat "$LOG.state" 2>/dev/null || true)"
no_unexpected "mode 755"

# A symbolic link in place of either folder is refused before run.
setup_env; mkdir -p "$ST" "$TMP/elsewhere"; ln -s "$TMP/elsewhere" "$ST/scratch"
rc=0; out=$(launch) || rc=$?
check "\$STATE_DIR/scratch as a symlink: refused, no container" \
  "$(yes_no test "$rc" -ne 0 -a ! -f "$LOG.run" -a -n "$(grep -F 'symbolic link' <<<"$out" || true)")" "rc=$rc out=$out"
no_unexpected "scratch symlink"
setup_env; mkdir -p "$ST/cfgms/.git" "$ST/cfgms/.claude/agents" "$TMP/elsewhere"
echo def > "$ST/cfgms/.claude/agents/reeve.md"
ln -s "$TMP/elsewhere" "$ST/cfgms/.pipeline-scratch"
rc=0; out=$(launch) || rc=$?
check "mount point as a symlink: refused, no container" \
  "$(yes_no test "$rc" -ne 0 -a ! -f "$LOG.run" -a -n "$(grep -F 'symbolic link' <<<"$out" || true)")" "rc=$rc out=$out"
no_unexpected "mount point symlink"

# The clone follows the base branch: an explicit CFGMS_BASE_BRANCH=develop
# fetches and checks out develop (the git stand-in takes only the FAKE_BASE
# commands); the launches above, with no CFGMS_BASE_BRANCH, used main.
setup_env
rc=0; out=$(LAUNCH_BASE=develop launch) || rc=$?
check "start with CFGMS_BASE_BRANCH=develop succeeds" "$(yes_no test "$rc" -eq 0)" "rc=$rc out=$out"
no_unexpected "base develop (the clone fetched and checked out develop)"

echo "----------------------------"
printf 'ran %d, failed %d\n' "$ran" "$fail"
if [[ "$fail" -ne 0 ]]; then exit 1; fi
