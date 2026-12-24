# shellcheck shell=bash
# private-range.sh — the private key range in bash (fsm/workkey.py holds the
# same rules in Python, and test-private-start.py checks that both agree).
#
# A run that builds a private project item has an internal number N in
# [900000000, 999999998]. N is never a GitHub issue or PR number, and no
# GitHub call and no lease key may carry it. An item ID (`PVTI_...`) is never
# a lease key either: a lease is a ref in the public repository.
#
#   private_range_number <text>   0 when <text> is a whole number (an
#                                 optional leading `#`) of the private range
#   private_range_args_refuse <verb> <args...>
#                                 prints PRIVATE_RANGE_REFUSED:<verb> and
#                                 returns 1 when an argument is such a number
#   private_lease_key_refused <key>
#                                 prints the reason (item_id, private_number)
#                                 and returns 0 when <key> must not be a lease

private_range_number() {
  local t="${1#\#}"
  [[ "$t" =~ ^[0-9]{9}$ ]] || return 1
  (( 10#$t >= 900000000 && 10#$t <= 999999998 ))
}

private_range_args_refuse() {
  local verb="$1" a
  shift
  for a in "$@"; do
    if private_range_number "$a"; then
      echo "PRIVATE_RANGE_REFUSED:${verb} (a number of the private range is not a GitHub issue or pull request; a private item starts with po-act.sh dispatch --private <ITEM_ID>)"
      return 1
    fi
  done
  return 0
}

private_lease_key_refused() {
  local key="$1" rest run
  if [[ "${key,,}" == *pvti_* ]]; then
    echo item_id
    return 0
  fi
  # a branch run's key is made from the branch name, which is public
  # already; a branch run is never a private run
  [[ "$key" == branch-* ]] && return 1
  rest="$key"
  while [[ "$rest" =~ ([0-9]+) ]]; do
    run="${BASH_REMATCH[1]}"
    if [[ ${#run} -eq 9 ]] && private_range_number "$run"; then
      echo private_number
      return 0
    fi
    rest="${rest#*"$run"}"
  done
  return 1
}
