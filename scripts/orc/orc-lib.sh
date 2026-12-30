# shellcheck shell=bash
# orc-lib.sh: shared setup of the orchestrator's host scripts in this folder. Source it; do not run it.
#
# Goes to the cfgms checkout that holds this tooling (CFGMS_ORC_REPO when set) and sets:
#   S           the tooling scripts of that checkout
#   D           the state folder, CFGMS_ORC_STATE_DIR (default <checkout>/.pipeline-scratch/orc)
#   CONF        the folder of the CPU ceiling files, CFGMS_ORC_CONFIG_DIR (default ~/.config/cfgms)
#   GH_REPO_ID  the GitHub repository, CFGMS_ORC_GH_REPO (default cfg-is/cfgms)
#   NOGATE      an `env -u ...` prefix: no capacity override reaches a long run
# and the functions below.
_orc_here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_orc_repo="${CFGMS_ORC_REPO:-$(git -C "$_orc_here/../../../.." rev-parse --show-toplevel 2>/dev/null)}"
if [[ -z "$_orc_repo" || ! -d "$_orc_repo/.claude/tooling/scripts" ]]; then
  echo "ERROR: no cfgms checkout with .claude/tooling found (set CFGMS_ORC_REPO)" >&2
  exit 2
fi
cd "$_orc_repo" || exit 2
# shellcheck source=../lib/base-branch.sh
source "$_orc_here/../lib/base-branch.sh" || exit 2
# shellcheck source=../lib/gh-usage.sh
source "$_orc_here/../lib/gh-usage.sh" orc
S=./.claude/tooling/scripts
D="${CFGMS_ORC_STATE_DIR:-$PWD/.pipeline-scratch/orc}"
CONF="${CFGMS_ORC_CONFIG_DIR:-$HOME/.config/cfgms}"
GH_REPO_ID="${CFGMS_ORC_GH_REPO:-cfg-is/cfgms}"
NOGATE=(env -u CFGMS_AGENT_CAPACITY_GATE -u CFGMS_AGENT_REVIEW_RESERVE -u CFGMS_AGENT_MEM_BURST_MB)
LOADAVG="${CFGMS_ORC_LOADAVG_FILE:-/proc/loadavg}"
mkdir -p "$D" "$CONF" || exit 2

say() { echo "$(date +%T) $*"; }

names() { podman ps --format '{{.Names}}' 2>/dev/null; }

free_mb() { free -m | awk 'NR==2{print $7}'; }

# room: this host can take one more start. LOAD_MAX is the 5-minute load.
room() {
  awk -v m="${LOAD_MAX:-25}" '{exit !($2<m)}' "$LOADAVG" \
    && [ "$(free_mb)" -gt "${CFGMS_ORC_MIN_FREE_MB:-6000}" ] \
    && [ "$(df --output=pcent / | tail -1 | tr -dc 0-9)" -lt "${CFGMS_ORC_DISK_MAX_PCT:-92}" ]
}

# review_env: reviews are light, so they start on room() and not on the dispatch capacity gate.
review_env() { export CFGMS_AGENT_CAPACITY_GATE=off CFGMS_AGENT_REVIEW_RESERVE=0 CFGMS_AGENT_MEM_BURST_MB=1024; }

# launch CMD...: one launch at a time over all scripts here. The child gets none of the lock files
# (a detached supervisor would hold them after this script ended). A lock that is not free in time is
# a deferral, so the caller tries again.
launch() {
  local rc=0
  flock -o -E 213 -w "${CFGMS_ORC_LAUNCH_WAIT_SECS:-900}" "$D/.launch.lock" "$@" 7>&- 8>&- 9>&- || rc=$?
  [ "$rc" != 213 ] || echo "DISPATCH_DEFERRED:orc_launch_lock"
  return "$rc"
}

# drop_line FILE LINE: take one exact line out of a list file.
drop_line() { grep -vxF -- "$2" "$1" > "$1.new"; mv "$1.new" "$1"; }

# green PR: every required check of the head passed and none is missing.
green() {
  local c
  c=$("$S/pr-review-helper.sh" pr-checks "$1" 2>&1)
  grep -q '^CHECKS_RC:0' <<< "$c" && grep -q '^MISSING_COUNT:0' <<< "$c"
}

# review_bodies PR: a JSON list of the review comments. Only accounts with write trust count: the
# repository is public and anybody can post the marker.
review_bodies() {
  gh pr view "$1" --repo "$GH_REPO_ID" --json comments --jq '[.comments[]
    | select(.authorAssociation=="OWNER" or .authorAssociation=="MEMBER" or .authorAssociation=="COLLABORATOR")
    | .body | select(contains("cfgms-acceptance-review"))]' 2>/dev/null
}
