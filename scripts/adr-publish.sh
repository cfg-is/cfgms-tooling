#!/usr/bin/env bash
# adr-publish.sh — copy an approved ADR from a Reeve issue to cfgms docs/ and
# open the pull request; or check that a pull request's text equals the issue's.
#
#   adr-publish.sh <issue>                  publish (on the host: the /orc cycle
#                                           through po-act.sh adr-publish-sweep,
#                                           or a person)
#   adr-publish.sh verify <pr> [--head <sha>]
#                                           the byte check (read only)
#
# The rules, the output lines and the marked-block format are in
# adr_publish.py and README.md ("ADR publish block"). Publish is refused when
# CFGMS_AUTONOMOUS is set: an agent must not run it.
set -euo pipefail
# Count this helper's gh commands in the host usage log (host only; #172).
# shellcheck source=lib/gh-usage.sh
_gh_usage_lib="$(dirname "$(realpath "$0")")/lib/gh-usage.sh"
if [[ -f "$_gh_usage_lib" ]]; then source "$_gh_usage_lib" adr-publish; fi
exec python3 "$(dirname "$(realpath "$0")")/adr_publish.py" "$@"
