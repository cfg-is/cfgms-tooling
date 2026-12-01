#!/usr/bin/env bash
# adr-publish.sh — copy an approved ADR from a Reeve issue to cfgms docs/ and
# open the pull request; or check that a pull request's text equals the issue's.
#
#   adr-publish.sh <issue>                  publish (a person, on the host)
#   adr-publish.sh verify <pr> [--head <sha>]
#                                           the byte check (read only)
#
# The rules, the output lines and the marked-block format are in
# adr_publish.py and README.md ("ADR publish block"). Publish is refused when
# CFGMS_AUTONOMOUS is set: an agent must not run it.
set -euo pipefail
exec python3 "$(dirname "$(realpath "$0")")/adr_publish.py" "$@"
