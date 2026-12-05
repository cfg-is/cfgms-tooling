#!/usr/bin/env bash
# lib-test-runtime.sh — keep a test away from the host's real container
# runtime. Source it at the top of every suite (run-tooling-tests.sh sources
# it too, so its children inherit the same setup).
#
# The pipeline scripts pick docker or podman from CFGMS_CONTAINER_RUNTIME,
# then from CFGMS_CONTAINER_RUNTIME_FILE or ~/.config/cfgms/container-runtime
# (scripts/lib/container-runtime.sh, scripts/fsm/runtime.py). On a host whose
# file says podman, a test that fakes only `docker` reached the real podman.
# After sourcing:
#   CFGMS_CONTAINER_RUNTIME=docker      a test that wants podman sets it itself
#                                       and installs a fake `podman`
#   CFGMS_CONTAINER_RUNTIME_FILE        a path that does not exist, so no host
#                                       file is read
#   PATH                                starts with runtime-guard/, whose
#                                       `docker` and `podman` fail every call
#                                       and record it (see runtime-guard/docker).
#                                       A test's own fakes go before it on PATH.
#   TOOLING_TEST_HOST_PATH              PATH as it was before the first source,
#                                       for a check a person opts in to that
#                                       must use the real runtime
#                                       (investigator-entrypoint_test.sh,
#                                       TOOLING_TEST_REAL_IMAGE=1)

export CFGMS_CONTAINER_RUNTIME=docker
export CFGMS_CONTAINER_RUNTIME_FILE=/nonexistent/cfgms-tooling-tests/container-runtime
# Nor the host's validator gate file (scripts/lib/validator-gate.sh).
export CFGMS_VALIDATOR_GATE_FILE=/nonexistent/cfgms-tooling-tests/validator-gate
export TOOLING_TEST_HOST_PATH="${TOOLING_TEST_HOST_PATH:-$PATH}"
_tooling_test_guard_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/runtime-guard"
case ":${PATH}:" in
  *":${_tooling_test_guard_dir}:"*) ;;
  *) PATH="${_tooling_test_guard_dir}:${PATH}" ;;
esac
export PATH
unset _tooling_test_guard_dir
