#!/usr/bin/env bash
# Test: reeve-launch.sh gives Reeve exactly one writable folder in its
# read-only cfgms clone: /workspace/cfgms/.claude/scratch, from the host's
# $STATE_DIR/scratch (mode 700). pipeline-helper.sh create-tooling-issue and
# file-fix take body files only from <repo>/.claude/scratch/.
#
# Runs `reeve-launch.sh start` with stand-ins for every outside program
# (docker, tmux, git, openssl, systemd-creds, curl, jq, setsid, pkill, pgrep,
# id, sg) and reads the container command line that the stand-in tmux
# receives. Nothing is started, no token is made, nothing is killed: the test
# refuses to run unless `pkill` and `pgrep` resolve to the stand-ins.
#
# Run: bash .claude/tooling/scripts/tests/reeve_launch_scratch.test.sh
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LAUNCH="$(cd "$SCRIPT_DIR/.." && pwd)/reeve-launch.sh"
[[ -f "$LAUNCH" ]] || { echo "FAIL: not found: $LAUNCH" >&2; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
TMP="$(cd "$TMP" && pwd -P)"

ran=0; fail=0
check() { # check <desc> <rc> [detail]
  ran=$((ran + 1))
  if [[ "$2" -eq 0 ]]; then printf '  ok    %s\n' "$1"
  else fail=$((fail + 1)); printf '  FAIL  %s\n' "$1"; [[ -n "${3:-}" ]] && printf '        %s\n' "$3"; fi
}

BIN="$TMP/bin"; mkdir -p "$BIN"
LOG="$TMP/log"
export FAKE_LOG="$LOG"

stub() { # stub <name> <body>
  printf '#!/usr/bin/env bash\n%s\n' "$2" > "$BIN/$1"; chmod +x "$BIN/$1"
}
stub id        'echo "agent tss"'
stub sg        'echo "sg must not be called" >&2; exit 1'
stub pkill     'echo "pkill $*" >> "$FAKE_LOG"; exit 1'
stub pgrep     'exit 1'
stub setsid    'echo "setsid $*" >> "$FAKE_LOG"; exit 0'
stub systemd-creds 'echo key'
stub jq        'cat >/dev/null; echo tok'
stub curl      'for a in "$@"; do [[ "$a" == DELETE ]] && { echo 204; exit 0; }; done; echo "{\"token\":\"tok\"}"'
stub openssl   'cat >/dev/null; echo c2ln'
stub docker '
case "$1" in
  inspect)
    case "$3" in
      "{{.State.Running}}") echo false ;;
      "{{.Id}}") echo cid0123456789abcdef ;;
    esac ;;
  *) exit 0 ;;
esac'
# tmux new-session: record the container command line, one argument per
# line, and the state of the two scratch folders at that moment.
stub tmux '
if [[ "$1" == new-session ]]; then
  printf "%s\n" "$@" > "$FAKE_LOG.run"
  st="$XDG_STATE_HOME/cfgms/reeve"
  { stat -c "scratch %a" "$st/scratch" 2>/dev/null || echo "scratch missing"
    [[ -d "$st/cfgms/.claude/scratch" && ! -L "$st/cfgms/.claude/scratch" ]] && echo "mountpoint ok" || echo "mountpoint missing"
  } > "$FAKE_LOG.state"
fi
exit 0'
# git: only what prepare_cfgms_clone runs. A clone gets a .git folder and the
# agent definition; no .claude/scratch (it is gitignored upstream).
stub git '
if [[ "$1" == clone ]]; then
  dest="${!#}"; mkdir -p "$dest/.git" "$dest/.claude/agents"; echo def > "$dest/.claude/agents/reeve.md"
elif [[ "$1" == -C && "$3 $4" == "remote get-url" ]]; then
  echo https://github.com/cfg-is/cfgms.git
fi
exit 0'

for p in pkill pgrep; do
  if [[ "$(PATH="$BIN:$PATH" command -v "$p")" != "$BIN/$p" ]]; then
    echo "FAIL: refusing to run: $p does not resolve to the stand-in" >&2; exit 1
  fi
done

H="$TMP/home"
setup_env() {
  rm -rf "$H" "$TMP/state" "$TMP/run" "$LOG" "$LOG.run" "$LOG.state"
  mkdir -p "$H/.claude" "$H/.config/cfgms" "$TMP/run" "$TMP/state" \
    "$TMP/root/cfgms" "$TMP/root/cfgms-canon/.git" "$TMP/root/cfgms-memory" "$TMP/ccmem"
  echo '{}' > "$H/.claude/.credentials.json"; echo '{}' > "$H/.claude.json"
  echo sealed > "$H/.config/cfgms/reeve-app-key.cred"
}
launch() {
  env -i PATH="$BIN:$PATH" HOME="$H" FAKE_LOG="$LOG" \
    XDG_STATE_HOME="$TMP/state" XDG_RUNTIME_DIR="$TMP/run" \
    CFGMS_CONTAINER_RUNTIME=docker CFGMS_REEVE_ROOT="$TMP/root" \
    CFGMS_REEVE_CC_MEMORY="$TMP/ccmem" CFGMS_REEVE_APP_ID=1 CFGMS_REEVE_INSTALLATION_ID=2 \
    bash "$LAUNCH" start 2>&1
}
ST="$TMP/state/cfgms/reeve"

echo ""
echo "reeve_launch_scratch.test.sh"
echo "----------------------------"

setup_env
rc=0; out=$(launch) || rc=$?
check "start succeeds with stand-ins" "$rc" "rc=$rc out=$out"
run_args=$(cat "$LOG.run" 2>/dev/null)
grep -qxF -- "$ST/cfgms:/workspace/cfgms:ro" <<<"$run_args"
check "clone still mounted read-only at /workspace/cfgms" $? "$run_args"
grep -qxF -- "$ST/scratch:/workspace/cfgms/.claude/scratch" <<<"$run_args"
check "writable mount \$STATE_DIR/scratch -> /workspace/cfgms/.claude/scratch" $? "$run_args"
n_rw=$(grep -E ':/workspace/cfgms(/|$)' <<<"$run_args" | grep -vcE ':ro$')
[[ "$n_rw" -eq 1 ]]
check "exactly one writable mount inside /workspace/cfgms" $? "$(grep -E ':/workspace/cfgms(/|$)' <<<"$run_args")"
ro_line=$(grep -nxF -- "$ST/cfgms:/workspace/cfgms:ro" <<<"$run_args" | cut -d: -f1)
sc_line=$(grep -nxF -- "$ST/scratch:/workspace/cfgms/.claude/scratch" <<<"$run_args" | cut -d: -f1)
prev=$((sc_line - 1))
[[ -n "$ro_line" && -n "$sc_line" && "$(sed -n "${prev}p" <<<"$run_args")" == "-v" ]]
check "the scratch mount is a -v argument" $? "$run_args"
grep -qx 'scratch 700' "$LOG.state" 2>/dev/null
check "\$STATE_DIR/scratch exists with mode 700 before run" $? "$(cat "$LOG.state" 2>/dev/null)"
grep -qx 'mountpoint ok' "$LOG.state" 2>/dev/null
check "mount point \$STATE_DIR/cfgms/.claude/scratch exists before run" $? "$(cat "$LOG.state" 2>/dev/null)"

# A folder left with a wider mode is set back to 700.
setup_env; mkdir -p "$ST/scratch"; chmod 755 "$ST/scratch"
rc=0; out=$(launch) || rc=$?
grep -qx 'scratch 700' "$LOG.state" 2>/dev/null
check "an existing \$STATE_DIR/scratch with mode 755 is set to 700" $? "rc=$rc $(cat "$LOG.state" 2>/dev/null)"

# A symbolic link in place of either folder is refused before run.
setup_env; mkdir -p "$ST" "$TMP/elsewhere"; ln -s "$TMP/elsewhere" "$ST/scratch"
rc=0; out=$(launch) || rc=$?
[[ $rc -ne 0 && ! -f "$LOG.run" && "$out" == *"symbolic link"* ]]
check "\$STATE_DIR/scratch as a symlink: refused, no container" $? "rc=$rc out=$out"
setup_env; mkdir -p "$ST/cfgms/.git" "$ST/cfgms/.claude/agents"; echo def > "$ST/cfgms/.claude/agents/reeve.md"
ln -s "$TMP/elsewhere" "$ST/cfgms/.claude/scratch"
rc=0; out=$(launch) || rc=$?
[[ $rc -ne 0 && ! -f "$LOG.run" && "$out" == *"symbolic link"* ]]
check "mount point \$STATE_DIR/cfgms/.claude/scratch as a symlink: refused, no container" $? "rc=$rc out=$out"

# The launcher's host-wide `pkill -f` reached the stand-in, not the host.
setup_env; rc=0; out=$(launch) || rc=$?
grep -q '^pkill -KILL -f reeve-launch.sh _refresh-loop$' "$LOG" 2>/dev/null
check "pkill went to the stand-in (nothing on the host was signalled)" $? "$(cat "$LOG" 2>/dev/null)"

echo "----------------------------"
printf 'ran %d, failed %d\n' "$ran" "$fail"
[[ "$fail" -eq 0 ]] || exit 1
