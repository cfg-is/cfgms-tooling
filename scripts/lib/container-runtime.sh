#!/usr/bin/env bash
# container-runtime.sh — select the container program: docker (default) or
# rootless podman. Source this file; do not execute it.
#
# The selection, first match wins:
#   1. CFGMS_CONTAINER_RUNTIME in the environment
#   2. the first word of ~/.config/cfgms/container-runtime (a host setting:
#      the runtime is a property of the host, not of a repository)
#   3. docker
#
# After sourcing:
#   CFGMS_CONTAINER_RUNTIME   "docker" or "podman"
#   docker ...                a shell function that calls the selected program.
#                             Every existing `docker <cmd>` call site keeps
#                             working unchanged.
#   CFGMS_CONTAINER_RUN       array to use where a function cannot be used:
#                             exec "${CFGMS_CONTAINER_RUN[@]}" -it --rm ...
#   container_runtime_root    prints the directory that holds images and
#                             volumes (for the disk-space gate)
#
# Rootless podman and users. In rootless podman the host user is root inside
# the container, and the image's `agent` user (uid 1000) is some other,
# unprivileged host id. Bind-mounted host folders would then be unwritable for
# `agent`. `--userns=keep-id:uid=1000,gid=1000` makes the host user and `agent`
# the same user; `--user 0` keeps the container starting as its own root, which
# every entrypoint needs for the firewall setup before it drops to `agent`.
# `--init` makes PID 1 podman's init, which reaps orphaned processes; the
# entrypoints' `runuser` never does, and zombies then fill the pids limit.
# All three options are added to every `run` and `create`.
#
# Podman and `build`. Podman writes OCI-format images by default, and that
# format has no SHELL instruction: podman prints a warning and runs every RUN
# step under /bin/sh. devcontainer/Dockerfile sets a bash `pipefail` SHELL so a
# failed download in a pipe stops the build. `--format docker` keeps it, and is
# added to every `build`.

# The uid and gid of `agent` in the cfg-agent image (devcontainer/Dockerfile).
CFGMS_AGENT_UID=1000
CFGMS_AGENT_GID=1000

_cfgms_runtime_setting="${CFGMS_CONTAINER_RUNTIME:-}"
if [[ -z "$_cfgms_runtime_setting" ]]; then
  _cfgms_runtime_file="${CFGMS_CONTAINER_RUNTIME_FILE:-${HOME}/.config/cfgms/container-runtime}"
  if [[ -r "$_cfgms_runtime_file" ]]; then
    read -r _cfgms_runtime_setting _ < "$_cfgms_runtime_file" || true
  fi
  unset _cfgms_runtime_file
fi
case "${_cfgms_runtime_setting:-docker}" in
  docker) CFGMS_CONTAINER_RUNTIME=docker ;;
  podman) CFGMS_CONTAINER_RUNTIME=podman ;;
  *)
    echo "ERROR: unknown container runtime '${_cfgms_runtime_setting}' (use docker or podman)" >&2
    unset _cfgms_runtime_setting
    # shellcheck disable=SC2317
    return 2 2>/dev/null || exit 2
    ;;
esac
unset _cfgms_runtime_setting
export CFGMS_CONTAINER_RUNTIME

if [[ "$CFGMS_CONTAINER_RUNTIME" == "podman" ]]; then
  CFGMS_CONTAINER_RUN_ARGS=(--init --user 0 "--userns=keep-id:uid=${CFGMS_AGENT_UID},gid=${CFGMS_AGENT_GID}")
  docker() {
    case "${1:-}" in
      run|create)
        local sub="$1"
        shift
        command podman "$sub" "${CFGMS_CONTAINER_RUN_ARGS[@]}" "$@"
        ;;
      build)
        shift
        command podman build --format docker "$@"
        ;;
      *) command podman "$@" ;;
    esac
  }
  container_runtime_root() {
    command podman info --format '{{.Store.GraphRoot}}' 2>/dev/null \
      || echo "${HOME}/.local/share/containers/storage"
  }
else
  CFGMS_CONTAINER_RUN_ARGS=()
  docker() { command docker "$@"; }
  container_runtime_root() {
    command docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo /var/lib/docker
  }
fi
# ${arr[@]+"${arr[@]}"}: bash 3.2 (macOS /bin/bash) treats an empty array as
# unset under `set -u`; the guarded form expands to nothing there and is
# identical to "${arr[@]}" on bash 4.4+.
CFGMS_CONTAINER_RUN=("$CFGMS_CONTAINER_RUNTIME" run ${CFGMS_CONTAINER_RUN_ARGS[@]+"${CFGMS_CONTAINER_RUN_ARGS[@]}"})

# container_label_rows LABEL[,LABEL...] [ps filter args...] prints
# "<name><TAB><value>[<TAB><value>...]" for each container `ps` selects (pass
# -a among the ps args for stopped ones too), one value per LABEL in the order
# given (empty when unset). It reads labels with `inspect` and .Config.Labels,
# the one form docker and podman both accept: the ps template field `.Label`
# is docker-only (podman refuses the template, and a caller that hides stderr
# then sees no containers at all), and `ps --format '{{index .Labels "x"}}'`
# is podman-only.
container_label_rows() {
  local labels="$1" ids label fmt="{{.Name}}"
  local -a list
  shift
  [[ "$labels" =~ ^[A-Za-z0-9._-]+(,[A-Za-z0-9._-]+)*$ ]] \
    || { echo "container_label_rows: bad label name" >&2; return 2; }
  IFS=, read -r -a list <<< "$labels"
  for label in "${list[@]}"; do
    fmt+=$'\t'"{{index .Config.Labels \"${label}\"}}"
  done
  ids=$(docker ps -q "$@") || return 1
  [[ -n "$ids" ]] || return 0
  # --type container: an id is never read as an image or volume of the same
  # name (docker and podman both accept the option).
  # shellcheck disable=SC2086  # one container id per word
  docker inspect --type container --format "$fmt" $ids | sed 's#^/##'
}

# container_time_epoch TIME prints TIME as whole epoch seconds (UTC), or
# returns 1 when it cannot read TIME. TIME is a time as `inspect` prints
# .State.StartedAt, .State.FinishedAt or .Created:
#   docker  2026-12-02T20:59:40.189750459Z            RFC 3339: Z or an
#           2026-12-02T04:40:38.735424806+01:00       offset, fraction optional
#   podman  2026-12-02 21:59:40.031239582 +0100 CET   Go time.Time String:
#           2026-12-02 14:35:24.833665532 +0000 UTC   offset, then a zone name
# GNU `date -d` rejects the podman form, so a caller that used it read every
# podman time as unreadable. The zero time of a container that never started
# or never finished (year 0001), and any year before 1970, return 1: a caller
# treats it as unknown, never as "epoch, therefore ancient". So do an
# impossible date or time (31 April, 29 February 2026, hour 24, an offset of
# +01:60) and a time that is before 1970 in UTC. Pure bash, no
# `date`, so GNU and BSD hosts read the same. The capacity probe's Python
# parse_started (agent-dispatch.sh) reads the same two forms; it runs inside
# a Python program and cannot call this function.
container_time_epoch() {
  local s="${1:-}" re
  re='^([0-9]{4})-([0-9]{2})-([0-9]{2})[T ]([0-9]{2}):([0-9]{2}):([0-9]{2})(\.[0-9]+)?[[:space:]]*(Z|[+-][0-9]{2}:?[0-9]{2})([[:space:]]+[A-Za-z+-][A-Za-z0-9+-]*)?[[:space:]]*$'
  [[ "$s" =~ $re ]] || return 1
  local y=$((10#${BASH_REMATCH[1]})) m=$((10#${BASH_REMATCH[2]})) d=$((10#${BASH_REMATCH[3]}))
  local hh=$((10#${BASH_REMATCH[4]})) mi=$((10#${BASH_REMATCH[5]})) ss=$((10#${BASH_REMATCH[6]}))
  local tz="${BASH_REMATCH[8]}"
  (( y >= 1970 && m >= 1 && m <= 12 && hh < 24 && mi < 60 && ss <= 60 )) || return 1
  # The day must exist in that month: no 31 April, no 29 February outside a
  # leap year (every 4th year, except centuries not divisible by 400).
  local mdays=31
  case "$m" in
    4|6|9|11) mdays=30 ;;
    2) if (( y % 4 == 0 && (y % 100 != 0 || y % 400 == 0) )); then mdays=29; else mdays=28; fi ;;
  esac
  (( d >= 1 && d <= mdays )) || return 1
  # Days since 1970-01-01 of a Gregorian date (H. Hinnant's days_from_civil;
  # y >= 1970, so every division is of a non-negative number).
  local yy era yoe doy doe days epoch
  yy=$(( m <= 2 ? y - 1 : y ))
  era=$(( yy / 400 ))
  yoe=$(( yy - era * 400 ))
  doy=$(( (153 * (m > 2 ? m - 3 : m + 9) + 2) / 5 + d - 1 ))
  doe=$(( yoe * 365 + yoe / 4 - yoe / 100 + doy ))
  days=$(( era * 146097 + doe - 719468 ))
  epoch=$(( days * 86400 + hh * 3600 + mi * 60 + ss ))
  if [[ "$tz" != "Z" ]]; then
    local sign="${tz:0:1}" off="${tz:1}"
    off="${off/:/}"
    local oh=$((10#${off:0:2})) om=$((10#${off:2:2}))
    (( oh < 24 && om < 60 )) || return 1
    off=$(( oh * 3600 + om * 60 ))
    # +0100 is one hour ahead of UTC: subtract it to get UTC.
    if [[ "$sign" == "+" ]]; then epoch=$(( epoch - off )); else epoch=$(( epoch + off )); fi
  fi
  # 1970-01-01T00:30:00+01:00 is before the epoch: unknown, as year 0001 is.
  (( epoch >= 0 )) || return 1
  printf '%s\n' "$epoch"
}
