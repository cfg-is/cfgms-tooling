#!/usr/bin/env bash
# validator-gate.sh -- validator_gate_live: whether the PR validator gate is
# live (scripts/fsm/DESIGN.md §7.1). The same rule as scripts/fsm/validatorgate.py:
# CFGMS_VALIDATOR_GATE=1 or =0 overrides; else the first word of
# ${CFGMS_VALIDATOR_GATE_FILE:-~/.config/cfgms/validator-gate} (first non-blank
# line) is 1, on or live.
validator_gate_live() {
  case "${CFGMS_VALIDATOR_GATE:-}" in
    1) return 0 ;;
    0) return 1 ;;
  esac
  local f="${CFGMS_VALIDATOR_GATE_FILE:-${HOME}/.config/cfgms/validator-gate}" w=""
  [[ -f "$f" ]] || return 1
  # the first word of the first non-blank line, like validatorgate.py
  w=$(awk 'NF { print $1; exit }' "$f" 2>/dev/null) || w=""
  # tr, not ${w,,}: bash 3.2 (macOS /bin/bash) has no case conversion.
  case "$(printf '%s' "$w" | tr '[:upper:]' '[:lower:]')" in
    1|on|live) return 0 ;;
  esac
  return 1
}
