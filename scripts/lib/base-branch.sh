#!/usr/bin/env bash
# base-branch.sh — the cfgms branch the pipeline merges into (the base of
# every pull request, the branch with the merge queue, the branch clones start
# from). Source this file; do not execute it.
#
# The value, first match wins:
#   1. CFGMS_BASE_BRANCH in the environment
#   2. main (develop is retired: frozen and read-only)
#
# The value must be a plain branch name: letters, digits and . _ - in
# components joined by single /, at most 100 characters, no "..", not ending
# in ".lock" or ".", not HEAD. Anything else is refused (fail closed): the
# value goes into git refspecs, GitHub search strings and GraphQL variables.
#
# The FSM (scripts/fsm) reads the same value through scripts/fsm/basebranch.py,
# the Python twin of this file; the two must accept and refuse the same values.
#
# After sourcing:
#   CFGMS_BASE_BRANCH    the validated branch name (exported)
#   CFGMS_BASE_REF       refs/remotes/origin/<branch>, the name clones and
#                        workspaces give the fetched base

CFGMS_BASE_BRANCH_DEFAULT=main

# cfgms_base_branch_valid <value>: exit 0 when <value> is an accepted name.
# The letters and digits are listed one by one, not as ranges: under a UTF-8
# locale a range such as A-Z or 0-9 in a bash regex also matches non-ASCII
# letters and digits, which the Python twin refuses. LC_ALL=C (local to the
# check) also makes ${#v} count bytes.
CFGMS_BASE_BRANCH_ALNUM='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
cfgms_base_branch_valid() {
  local LC_ALL=C v="$1" a="$CFGMS_BASE_BRANCH_ALNUM"
  local re="^[${a}][${a}._-]*(/[${a}][${a}._-]*)*\$"
  [[ ${#v} -ge 1 && ${#v} -le 100 ]] || return 1
  [[ "$v" =~ $re ]] || return 1
  [[ "$v" != *..* && "$v" != *.lock && "$v" != *. && "$v" != HEAD ]] || return 1
  return 0
}

_cfgms_base_value="${CFGMS_BASE_BRANCH:-$CFGMS_BASE_BRANCH_DEFAULT}"
if ! cfgms_base_branch_valid "$_cfgms_base_value"; then
  printf 'ERROR: CFGMS_BASE_BRANCH %q is not a plain branch name (letters, digits, . _ - and /)\n' \
    "$_cfgms_base_value" >&2
  unset _cfgms_base_value
  # shellcheck disable=SC2317
  return 2 2>/dev/null || exit 2
fi
CFGMS_BASE_BRANCH="$_cfgms_base_value"
CFGMS_BASE_REF="refs/remotes/origin/${CFGMS_BASE_BRANCH}"
unset _cfgms_base_value
export CFGMS_BASE_BRANCH
