#!/bin/bash
# Fetch GitHub Advanced Security findings INTRODUCED BY a PR — hardened against
# prompt injection and against false positives from stale/inherited findings.
#
# Why this exists: the acceptance-reviewer / security-engineer / pr-reviewer
# agents read PR data when deciding PASS / FAIL. This helper gives them a safe,
# precise view of GHAS findings the PR introduces.
#
# Design (learned the hard way — see the rejected approaches below):
#   SOURCE = github-advanced-security check-run annotations on the PR head
#   commit, filtered to checks whose conclusion is `failure`.
#
#   This is the authoritative "new in this PR" view. GHAS (CodeQL, zizmor, ...)
#   reports the findings a PR *introduces* as check-run annotations on the head
#   commit. It has three properties we need:
#     1. New-in-PR only. Inherited develop alerts are NOT annotated on the PR's
#        checks. (A RAW `code-scanning/alerts?ref=refs/pull/<N>/merge` query,
#        emitting every returned alert, returns the UNION of develop's ~70 open
#        alerts + the PR's new ones and would fail every PR — rejected for Pass 1.
#        Pass 2 below DOES query that merge ref but intersects with the lines the
#        PR adds, so develop's inherited alerts on untouched lines drop out.)
#     2. Respects human dismissal. When a human dismisses an alert, its check
#        flips to `success` and it drops out here — preserving the human-sign-off
#        model with NO agent dismiss path. (Reading inline bot review comments
#        instead does NOT respect dismissal — anchored comments persist and
#        cause false FAILs. Rejected.)
#     3. Untrusted-input safe. We read GitHub-generated annotation fields
#        (path/line/title), never human-authored comment bodies, so there is no
#        prompt-injection surface.
#
# The `CodeQL` check is a REQUIRED check on `develop`, but it runs in ADVISORY
# mode (no `fail-on`), so it concludes `success` even when it reports findings —
# the findings are NOT a merge-queue backstop and do NOT surface as a `failure`
# check-run (Pass 1 is blind to them; #2623 merged a log-injection alert this
# way). Pass 2 (Issue #2634) closes that: open code-scanning alerts intersected
# with the lines the PR ADDS. state=open respects human dismissal; the
# added-line intersection keeps it new-in-PR (inherited develop alerts on
# untouched lines don't FP). Pass 2 queries the PR-MERGE ref
# (`ref=refs/pull/<N>/merge`, Issue #2913): the default-branch alert set has NO
# alerts for a file the PR newly ADDS, so a HIGH/CRITICAL CodeQL finding in a
# new file was invisible — its alert exists only on the merge ref. The
# added-line intersection is what makes querying that ref safe (it discards the
# ~70 inherited alerts the raw query above would have emitted).
#
# Output: one finding per line, `<path>:<line>:<rule-or-title>`. Empty stdout =
# no PR-introduced GHAS findings = safe to PASS. Any output = blocking FAIL:
# the reviewer classifies each (likely-real / likely-false-positive /
# needs-human-judgment) but NEVER dismisses — only a code fix or a HUMAN
# dismissal clears a finding.
#
# Exit codes: 0 = success (with or without findings), 2 = usage error.
#
# Usage: .claude/tooling/scripts/pr-security-findings.sh <PR_NUM>

set -euo pipefail

# Count this helper's gh commands in the host usage log (host only; #172).
# shellcheck source=lib/gh-usage.sh
_gh_usage_lib="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/gh-usage.sh"
if [[ -f "$_gh_usage_lib" ]]; then source "$_gh_usage_lib" pr-security-findings; fi

if [ $# -ne 1 ]; then
    echo "usage: $0 <PR_NUM>" >&2
    exit 2
fi

PR="$1"
case "$PR" in
    ''|*[!0-9]*)
        echo "error: PR must be a positive integer (got: $PR)" >&2
        exit 2
        ;;
esac

REPO="${CFGMS_REPO:-cfg-is/cfgms}"

# Resolve the PR head commit. A missing/empty SHA (deleted branch, API error)
# yields no output rather than an error.
HEAD_SHA=$(gh pr view "${PR}" --repo "${REPO}" --json headRefOid --jq '.headRefOid' 2>/dev/null || true)
[ -n "${HEAD_SHA}" ] || exit 0

# Both passes emit `path:line:rule-or-title`; control chars are squashed to
# spaces so each finding stays on one line; CR stripped; results de-duplicated.
{
    # Pass 1: failing github-advanced-security check annotations on the head
    # commit (fail-on findings: zizmor, secret scanning, dependency review).
    for crid in $(gh api "repos/${REPO}/commits/${HEAD_SHA}/check-runs" --paginate \
        --jq '.check_runs[]
              | select(.app.slug == "github-advanced-security" and .conclusion == "failure")
              | .id' 2>/dev/null); do
        gh api "repos/${REPO}/check-runs/${crid}/annotations" \
            --jq '.[]
                  | "\(.path):\(.start_line):\(.title // "code-scanning")"' 2>/dev/null || true
    done

    # Pass 2 (Issue #2634): open code-scanning alerts on lines the PR ADDS.
    # Catches advisory-mode findings (CodeQL) that Pass 1 misses because their
    # check concludes `success`. state=open respects human dismissal; the
    # added-line intersection keeps it new-in-PR (no inherited-alert FP).
    # Queries the PR-merge ref (Issue #2913) so new-file alerts are visible.
    #
    # Both `gh api` calls run here in bash, not inside python's subprocess
    # module (Issue #3686): native Windows Python's subprocess.run(['gh', ...])
    # cannot exec the test harness's fake `gh` (an extensionless shebang
    # script) — it silently falls through PATH to a real installed gh.exe
    # instead of erroring, defeating PATH-interception test mocks. Python
    # below only parses the pre-fetched JSON.
    pr_files_json=$(gh api "repos/${REPO}/pulls/${PR}/files" --paginate 2>/dev/null || echo '[]')
    alerts_json=$(gh api "repos/${REPO}/code-scanning/alerts?ref=refs/pull/${PR}/merge&state=open&per_page=100" --paginate 2>/dev/null || echo '[]')
    pr_files_file=$(mktemp)
    alerts_file=$(mktemp)
    trap 'rm -f "$pr_files_file" "$alerts_file"' EXIT
    printf '%s' "$pr_files_json" > "$pr_files_file"
    printf '%s' "$alerts_json" > "$alerts_file"
    python3 - "$pr_files_file" "$alerts_file" <<'PYEOF' 2>/dev/null || true
import json, re, sys

def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None

pr_files = load_json(sys.argv[1]) or []
alerts = load_json(sys.argv[2]) or []

# Lines this PR ADDS, per file, from the unified-diff patch (new-file numbering).
added = {}
for f in pr_files:
    path, patch = f.get("filename"), f.get("patch")
    if not path or not patch:
        continue
    ln, s = None, added.setdefault(path, set())
    for line in patch.split("\n"):
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if m:
            ln = int(m.group(1))
            continue
        if ln is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            s.add(ln); ln += 1
        elif line.startswith("-") and not line.startswith("---"):
            pass  # deletion: no new-file line advance
        else:
            ln += 1  # context line

# Open alerts whose location falls on an added line → new-in-PR finding.
# Query the PR-MERGE ref (Issue #2913): the default-branch alert set has ZERO
# alerts for a file the PR newly ADDS (it doesn't exist on develop yet), so a
# HIGH/CRITICAL finding in a new file was invisible. Alerts for new-file lines
# live only on refs/pull/<N>/merge. The added-line intersection below still
# filters develop's inherited alerts on untouched lines, so widening the query
# to the merge ref adds no false-positives (see header).
for a in alerts:
    loc = ((a.get("most_recent_instance") or {}).get("location")) or {}
    path, start = loc.get("path"), loc.get("start_line")
    if path in added and start in added[path]:
        rule = (a.get("rule") or {}).get("id") or "code-scanning"
        print(f"{path}:{start}:{rule}")
PYEOF
    rm -f "$pr_files_file" "$alerts_file"
    trap - EXIT
} | tr -d '\r' | tr '\000-\010\013-\037' ' ' | grep -v '^$' | sort -u | head -200 || true

# Always succeed: an empty result (grep filtering all lines -> exit 1 under
# pipefail) is "no findings", not an error. The reviewer decides PASS/FAIL from
# stdout content, never the exit code.
exit 0
