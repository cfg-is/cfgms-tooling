#!/usr/bin/env bash
# Mock pipeline-helper.sh for hermetic script tests. Points CFGMS_TEST_PIPELINE_HELPER
# at this so po-act.sh / agent-dispatch.sh lease calls never touch real GitHub.
#
# Default: every lease-acquire succeeds (ACQUIRED), every release is a no-op.
# Override per-test with MOCK_LEASE=<held|error> to force the contention/error
# branches, and MOCK_LEASE_STATUS=<line> to set the lease-status answer.
# MOCK_OLD_LEASE=<held|error>: the lease-status answer for a name of the old
# form (`story-PVTI_...`, `draft-PVTI_...`) only. MOCK_LEASE_LOG=<file>: each
# lease call is appended there (`<verb> <key>`). Only the
# lease-* subcommands are implemented; anything else is a
# loud failure so a test that needs a real helper call is caught.
set -euo pipefail

cmd="${1:-}"; shift || true
[[ -n "${MOCK_LEASE_LOG:-}" && "$cmd" == lease-* ]] && printf '%s %s\n' "$cmd" "${1:-}" >> "$MOCK_LEASE_LOG"
if [[ "$cmd" == lease-status && "${1:-}" =~ ^(story|draft)-PVTI_ && -n "${MOCK_OLD_LEASE:-}" ]]; then
  case "$MOCK_OLD_LEASE" in
    held)  echo "HELD:${1}:other-host:exp=9999999999:expired=false"; exit 0 ;;
    error) echo "ERROR:${1}:mock forced error"; exit 1 ;;
  esac
fi
case "$cmd" in
  lease-acquire)
    key="${1:-}"
    case "${MOCK_LEASE:-ok}" in
      held)  echo "HELD:${key}:other-host:exp=9999999999"; exit 1 ;;
      error) echo "ACQUIRE_ERROR:${key}:mock forced error"; exit 2 ;;
      *)     echo "ACQUIRED:${key}:mock-host:exp=9999999999"; exit 0 ;;
    esac
    ;;
  lease-release) echo "RELEASED:${1:-}"; exit 0 ;;
  lease-status)  echo "${MOCK_LEASE_STATUS:-FREE:${1:-}}"; exit 0 ;;
  lease-list)    exit 0 ;;
  lease-gc)      echo "LEASE_GC_DONE:0"; exit 0 ;;
  *)
    echo "MOCK_PIPELINE_HELPER_UNEXPECTED_CALL:${cmd}" >&2
    exit 1
    ;;
esac
