#!/usr/bin/env bash
# adr-publish.sh — copy an approved ADR from a Reeve issue, or from
# cfgms-canon, to cfgms docs/ and open the pull request; or check that a pull
# request's text equals the issue's.
#
#   adr-publish.sh <issue>                  publish (on the host: the /orc cycle
#                                           through po-act.sh adr-publish-sweep,
#                                           or a person)
#   adr-publish.sh verify <pr> [--head <sha>]
#                                           the byte check (read only)
#   adr-publish.sh --from-canon <NNN> <canon-commit> --sha256 <hex>
#                                           publish canon adr/<NNN>-*.md at that
#                                           commit (on canon main, by Reeve);
#                                           the founder runs it on the host and
#                                           gives the sha256 of the text they
#                                           read (required). Prints
#                                           ADR_SHA256:<file>:<hex>; refuses on
#                                           drift or rollback (README.md,
#                                           "Publish from canon")
#   adr-publish.sh verify-canon <pr> [--head <sha>]
#                                           the host check of a --from-canon
#                                           pull request (read only)
#
# The rules, the output lines and the marked-block format are in
# adr_publish.py and README.md ("ADR publish block", "Publish from canon").
# Both publish modes are refused when CFGMS_AUTONOMOUS is set: an agent must
# not run them.
set -euo pipefail
exec python3 "$(dirname "$(realpath "$0")")/adr_publish.py" "$@"
