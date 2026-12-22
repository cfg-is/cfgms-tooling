# shellcheck shell=bash
# gh-usage.sh — count this helper's gh commands in the host usage log
# (cfgms-tooling #172; the log format and the report are in ../gh_usage.py).
#
# Usage, from a host shell entry, after its other `source` lines:
#   source "<scripts>/lib/gh-usage.sh" <tool>
#
# Sets CFGMS_GH_TOOL=<tool> (the innermost helper wins), CFGMS_GH_TOOL_ROOT
# only when it is unset (the first host helper in the chain), and puts
# lib/gh-shim first on PATH, so every `gh` this process and its children run
# goes through the shim. Python children inherit both variables and PATH.
#
# Host only: inside a container (/.dockerenv or /run/.containerenv exists)
# nothing changes. The test-only CFGMS_GH_USAGE_CONTAINER_FILES
# (colon-separated paths) replaces those two files. Nothing changes either
# when the shim is missing (a partial copy of the scripts).

_gh_usage_activate() {
  local tool="${1:-}" shim_dir f
  local -a markers=()
  [[ -n "${tool}" ]] || return 0
  IFS=':' read -r -a markers <<< "${CFGMS_GH_USAGE_CONTAINER_FILES-/.dockerenv:/run/.containerenv}"
  # Guarded expansion: bash 3.2 treats an empty array as unset under set -u.
  for f in ${markers[@]+"${markers[@]}"}; do
    [[ -n "${f}" && -e "${f}" ]] && return 0
  done
  shim_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/gh-shim"
  [[ -x "${shim_dir}/gh" ]] || return 0
  export CFGMS_GH_TOOL="${tool}"
  if [[ -z "${CFGMS_GH_TOOL_ROOT:-}" ]]; then
    export CFGMS_GH_TOOL_ROOT="${tool}"
  fi
  case ":${PATH:-}:" in
    *":${shim_dir}:"*) ;;
    *) export PATH="${shim_dir}${PATH:+:${PATH}}" ;;
  esac
  return 0
}

_gh_usage_activate "${1:-}" || true
unset -f _gh_usage_activate
