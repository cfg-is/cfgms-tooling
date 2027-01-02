#!/usr/bin/env bash
# Helper for pipeline agents (BA, Tech Lead, Acceptance Reviewer, PO).
# Wraps gh CLI calls that require heredocs, subshells, or compound commands
# so subagents can invoke them without triggering approval prompts.
#
# All body/comment content is passed via file paths to avoid quoting issues.
#
# Usage: ./.claude/tooling/scripts/pipeline-helper.sh <command> [args...]
set -euo pipefail

# Container runtime selection (docker or rootless podman); defines the
# `docker` function that every call below goes through.
# shellcheck source=lib/container-runtime.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/container-runtime.sh"
# Count this helper's gh commands in the host usage log (host only; #172).
# shellcheck source=lib/gh-usage.sh
_gh_usage_lib="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/gh-usage.sh"
if [[ -f "$_gh_usage_lib" ]]; then source "$_gh_usage_lib" pipeline-helper; fi

REPO="cfg-is/cfgms"

# The private key range (lib/private-range.sh): no argument of any verb may
# be a number of the private range (it is never an issue or a PR), and
# lease-acquire refuses an item ID or such a number in a key. A library that
# cannot load refuses every verb (fail closed).
# shellcheck source=lib/private-range.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/private-range.sh" \
  || { echo "ERROR: lib/private-range.sh could not load (fail closed)"; exit 3; }
private_range_args_refuse "${1:-}" "$@" || exit 3

usage() {
  cat <<'USAGE'
Pipeline Helper — wraps gh CLI for subagent permission compatibility

Story lifecycle:
  create-story <epic_num> <title> <body_file> [--defer] [--cap <c1,c2>] [--dep-draft <PVTI_id>] [--skip-validation]
                                                 Create story and materialize it immediately as a locked
                                                 `internal` issue linked under its epic (ADR-015). With
                                                 --defer, stay a private project draft until dispatch —
                                                 for security-sensitive or business-adjacent bodies.
                                                 --cap applies descriptive cap:* capability tags (the
                                                 consuming product capability; multi-valued, e.g.
                                                 cms,twin). Deferred: intent rides a body marker until
                                                 materialize. Vocabulary: docs/product/roadmap.md.
  edit-body <issue_num> <body_file> <expected_updated_at>
                                                 Replace issue body from file. Fails closed
                                                 (non-zero, no write) when the issue's live
                                                 updatedAt no longer matches expected_updated_at —
                                                 fetch it from `view <issue_num>` immediately before
                                                 writing. On refusal, the live body is written to a
                                                 predictable conflict file for merging (Issue #4433).
  append-section <issue_num> <section> <file>    Append content after ## <section> heading

Sub-issue linking:
  link-child <parent_num> <child_num>            Link child as sub-issue of parent
  sub-issue-summary <issue_num>                  Query sub-issue total and completed count

Comments:
  comment <issue_num> <body_file>                Post comment from file
  comment-inline <issue_num> <text>              Post short comment (single line, no special chars)

Issue queries:
  view <issue_num>                               View issue JSON (title, body, labels, state, updatedAt)
  list-prs <search>                              List open PRs matching search (JSON)

Epic operations:
  create-epic <title> <body_file> [--cap <c1,c2>]
                                                 Create epic issue (epic+internal label, locked). --cap
                                                 applies descriptive cap:* tags stories inherit at decomposition.

Materialization (privileged — called by create-story at decomposition; by
po-act.sh dispatch for --defer drafts):
  materialize-issue <item_id> [epic_num] [--cap <c1,c2>]
                                                 Convert a draft to a locked internal issue; link under epic.
                                                 Applies cap:* from --cap, or from the body marker on defer.

Standalone fix issues (no parent epic):
  create-fix-issue <title> <body_file> [--cap <c1,c2>] [--defer] [--skip-validation]
                                                 Create a locked `internal` + `bug` issue with NO epic
                                                 parent. Use for a defect found after an epic's scope was
                                                 defined: attaching it to that epic would grow the epic's
                                                 denominator and stop it ever closing on delivery.

Community issues (human-directed, interactive sessions only):
  create-community-issue <title> <body_file>     Create a PUBLIC, UNLOCKED community issue

Strict filing (safe to allow by prefix — no argument can widen what they do):
  create-tooling-issue <title> <body_file>       Create + lock an issue in cfg-is/cfgms-tooling only; no flags.
  file-fix <title> <body_file> [--cap <tag>]... [--pin]
                                                 create-fix-issue with validation always on; only --cap and
                                                 --pin allowed. Refuses a body with a `## Protected Paths`
                                                 section (use file-fix-protected). --pin adds the
                                                 `dependencies` label; the title must start with `deps:`.
                                                 All: body_file must resolve under <repo>/.pipeline-scratch/
                                                 and end in .md; it is read once into a private copy that
                                                 is checked and published; known token shapes are refused;
                                                 refused when CFGMS_AUTONOMOUS is set (not empty/0/false/no).
  file-adr <title> <body_file>                   File the ADR issue that adr-publish.sh reads: a locked
                                                 `internal` issue, no `story`/`bug` label, no project item.
                                                 The body's adr-publish block passes adr_publish.py
                                                 parse_block, the whole body passes check_body_characters,
                                                 the title has no closing keyword and the target passes
                                                 check_develop_target before the create; the body is sent
                                                 byte for byte; the filed issue is read back and checked
                                                 with check_issue, its title and its `internal` label. On a
                                                 failure after the create: close the issue it names before
                                                 filing again. Same body_file,
                                                 token and CFGMS_AUTONOMOUS rules as file-fix. Prints
                                                 CREATED_ADR_ISSUE:<n>:<url> and ADR_CHECKED:#<n>:<path>:<sha256>.

Private security drafts (the marker `<!-- private-security-draft -->`):
  These paths refuse a body or text with the marker, before they create or
  write anything: here create-story, create-fix-issue, file-fix,
  file-fix-protected, create-epic, create-community-issue, create-tooling-issue,
  file-adr, materialize-issue, edit-body, append-section, comment and
  comment-inline; also po-act.sh log, rerun, block and unblock, the supervisor's
  gh calls (fsm/adapters.py), and project-queue.sh materialize (the one place a
  draft becomes an issue: it reads the draft body first). create-story and
  create-fix-issue take a marked body only with --defer. The marker is found in
  any case and with any spacing. If the text cannot be checked, the path
  refuses. A path that is not named here has no check. There is no bypass flag
  and no environment variable. To make a private draft public, file a new body
  without the marker (the founder's release) and delete the old draft. To name
  the marker in public text, write private-security-draft without the comment
  signs.

Keyed slice pull requests (head branch feature/slice-<T>-<n>, a slice of a
private run):
  comment reads the target. A pull request with a keyed head branch passes the
  text through the public-text guard of its run (lib/public-text-check.py,
  fsm/publicguard.py) and refuses a hit (PUBLIC_TEXT_REFUSED:<kinds>) or a
  guard that cannot run (PUBLIC_TEXT_GUARD_UNAVAILABLE). The text must also be
  one of two fixed forms: a four-line verdict or the one WAIT line
  (PUBLIC_TEXT_SHAPE_REFUSED); spaces at line ends and blank lines at the ends
  are stripped and the stripped text is posted. edit-body, append-section and
  comment-inline are refused on such a pull request (PUBLIC_TEXT_KEYED_REFUSED:
  not on a pull request of a private run). Any other target is posted as before.
  file-private-fix <title> <body_file> [--cap <tag>]...
                                                 File a private security fix as a project draft. No issue.
                                                 The rules of file-fix (scratch body, token check, title
                                                 check, cap tags, validation always on, no other flag,
                                                 refused when CFGMS_AUTONOMOUS is set), and: the first line
                                                 of the body is exactly `<!-- private-security-draft -->`;
                                                 no `<!-- owner-flow -->` and no `<!-- owner-followup -->`;
                                                 no `## Protected Paths` section. The draft stays at
                                                 status Draft and the preflight holds it
                                                 (private_security_draft). Prints CREATED_DRAFT:<item id>.
                                                 No message holds the title or the body: the title of a
                                                 private draft is private too.

Protected-path filing and approval:
  file-fix-protected <title> <body_file> [--cap <tag>]...
                                                 file-fix for a body WITH a `## Protected Paths` section. The
                                                 section must list exact ASCII paths, one per line, in
                                                 backticks. Prints PROTECTED_PATHS:#<n>:<path> per unlocked
                                                 path and PROTECTED_APPROVAL:#<n>:pending; it writes no
                                                 approval record (run protected-judge <n> next).
  protected-judge <issue_num>                    Starts one fresh, independent judge session (the FSM agent
                                                 launcher, prompt devcontainer/fsm/prompts/protected-judge.md,
                                                 no GitHub credential) on the live title and body. Its input is only
                                                 the checked body, the paths and their base-branch content.
                                                 On the judge's JUDGE_APPROVE it reads the body again and writes
                                                 the approval record bound to the judged hash; an issue that
                                                 changed meanwhile is not approved. Prints
                                                 PROTECTED_JUDGED:#<n>:approved:<sha256> (exit 0) or
                                                 PROTECTED_JUDGED:#<n>:rejected:<reason> (exit 1). Every verdict
                                                 is appended to ~/.local/state/cfgms/protected-judge.log for a
                                                 person to review (and revert). Refused inside a container.
                                                 One judge run per body hash: a second run for a hash
                                                 that has a verdict prints PROTECTED_JUDGE_REFUSED:#<n>:
                                                 already judged ... and starts nothing. The judge session
                                                 is read-only (Read under /fsm/context only).
  approve-protected <issue_num> <sha256>         A person's manual override (NEVER allow by a settings rule):
                                                 reads the live `## Protected Paths` section with gh, checks it
                                                 with the file-fix-protected rules (exact ASCII paths, no control
                                                 characters), refuses unless <sha256> is the full body hash,
                                                 64 lowercase hex characters (protected-status prints it with
                                                 the paths), prints APPROVED:#<n>:<path> per path and writes the
                                                 approval record.
  An owner run's `## Protected Paths` section unlocks nothing unless this host holds an approval
  record for that issue and repository with the same title-and-body hash. Any edit voids it
  (~/.local/state/cfgms/protected-approvals/<n>.json,
  mode 600; see EPIC-DESIGN.md section 7). protected-judge and approve-protected write it, and
  both refuse when CFGMS_AUTONOMOUS is set. Run them on the host that runs the owner: a record
  written inside a container does not reach the host.

Protected-path status (read-only):
  protected-status <issue_num>                   PROTECTED_STATUS:#<n>:approved | not_approved | changed |
                                                 needs_new_judgement | no_section | invalid (<why>), from the
                                                 live issue body; with
                                                 a section also PROTECTED_HASH:#<n>:<sha256>,
                                                 PROTECTED_PATH:#<n>:<path> per path and
                                                 PROTECTED_REFUSED:#<n>:<problem> per reason approve-protected
                                                 would refuse. Characters that are not printable ASCII are
                                                 printed escaped.

Lock maintenance (run from the PO cron):
  lock-sweep                                     Lock+internal pipeline PRs; re-lock any unlocked internal issue

Distributed leases (multi-host cron coordination — atomic git-ref lock):
  lease-acquire <key> [ttl_seconds]              Try to claim <key>; ACQUIRED/RECLAIMED (rc0), HELD (rc1), ACQUIRE_ERROR (rc2)
  lease-release <key>                            Release <key> (idempotent)
  lease-renew <key> [ttl_seconds]                Extend a lease this host holds; RENEWED (rc0), NOT_HOLDER (rc1), RENEW_ERROR (rc2)
  lease-status <key>                             HELD:<holder>:exp:expired | FREE (rc0; FREE only on HTTP 404), LEASE_STATUS_ERROR:<key>:<reason> (rc2)
  lease-list                                     TSV of all live leases: key, holder, exp, expired
  lease-gc                                       Delete all expired lease refs (run from cleanup-stale)

GitHub API usage (host log; README "GitHub API usage log"):
  gh-usage snapshot                              Append one `gh api rate_limit` snapshot (core, graphql) and
                                                 delete log files older than 14 days; prints nothing on success
                                                 (the watcher runs it once per slow tick)
  gh-usage report [--since <N>m|<N>h]            Commands per host tool and root, rate-limit failures per tool,
                                                 budget used from the snapshots and the other-callers estimate
                                                 (default --since 1h)

Secret check:
  secret-check                                   Check text on stdin against the strict credential shapes
                                                 (STRICT_SECRET_RULES); SECRET_RULE:<name> (rc1),
                                                 SECRET_CLEAN (rc0), SECRET_CHECK_FAILED:<why> (rc2)
USAGE
  exit 1
}

# ── Strict filing checks (create-tooling-issue, file-fix, file-fix-protected)
# These subcommands exist so that one permission rule per subcommand,
# matched by prefix on the command line, cannot be widened by appending
# arguments. Every check below runs before any network call.

# The only repository create-tooling-issue writes to. A constant: nothing is
# read from the environment, the git remote, or the arguments.
TOOLING_ISSUE_REPO="cfg-is/cfgms-tooling"
# GitHub rejects issue bodies over 65536 characters; a byte limit at the same
# number is never looser than that.
STRICT_BODY_MAX_BYTES=65536
# GitHub's issue title limit.
STRICT_TITLE_MAX_CHARS=256
# The only folder strict filing reads body files from, relative to the repo
# root. Not under .claude/: Claude Code treats .claude/ as a protected path,
# and a settings allow rule cannot pre-approve a write there, so an
# unattended agent could not write its body file without a prompt.
STRICT_SCRATCH_REL=".pipeline-scratch"
# cap:* vocabulary, as listed in the cfgms docs/product/roadmap.md
# "Capability Tags" section. Only file-fix and file-fix-protected check
# against it.
CAP_VOCABULARY="cms twin dex workflow directory web msp"
STRICT_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Known credential shapes, as <name>|<flags>|<extended regex>; flag `i` is
# case-insensitive. A body that matches one is refused; the message names the
# rule, never the matched text. This catches token shapes, not confidential
# prose.
STRICT_SECRET_RULES=(
  'private-key|i|-----BEGIN [A-Z ]*PRIVATE KEY( BLOCK)?-----'
  'github-token||gh[pousr]_[A-Za-z0-9]{36,}'
  'github-fine-grained-pat||github_pat_[A-Za-z0-9_]{20,}'
  'aws-access-key-id||AKIA[0-9A-Z]{16}'
  'slack-token||xox[baprs]-[A-Za-z0-9-]{10,}'
  'anthropic-api-key||sk-ant-[A-Za-z0-9_-]{10,}'
  'openai-project-key||sk-proj-[A-Za-z0-9_-]{20,}'
  'google-api-key||AIza[0-9A-Za-z_-]{35}'
  'gitlab-pat||glpat-[A-Za-z0-9_-]{20,}'
  'stripe-live-key||sk_live_[A-Za-z0-9]{20,}'
  'npm-token||npm_[A-Za-z0-9]{36}'
  'jwt||eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.'
)

# Always '/'-separated: on a Windows host (Git Bash with native Python) realpath
# returns '\' separators, and the callers join and compare paths with '/'
# (scratch="${root}/..."), so a mixed-separator path never equalled its own
# realpath and every strict verb refused a real scratch folder. On POSIX
# os.sep is already '/', so this changes nothing there.
strict_realpath() {
  python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]).replace(os.sep, "/"))' "$1"
}

# strict_repo_root — the product repository that holds this helper.
# The helper lives at <repo>/.claude/tooling/scripts/ (project-queue.sh finds
# <repo>/.claude/pipeline.yaml from the same location). The candidate is
# accepted only when git names it as its own work-tree top level.
strict_repo_root() {
  local cand top
  cand=$(strict_realpath "${STRICT_SCRIPT_DIR}/../../..") || return 1
  top=$(cd "$cand" && env -u GIT_DIR -u GIT_WORK_TREE git rev-parse --show-toplevel 2>/dev/null) || return 1
  [ -n "$top" ] || return 1
  top=$(strict_realpath "$top") || return 1
  [ "$top" = "$cand" ] || return 1
  printf '%s\n' "$cand"
}

# strict_check_title <verb> <title> — one line, no control characters, no
# Unicode bidi or line/paragraph separators.
strict_check_title() {
  local verb="$1" t="$2"
  if [ -z "$t" ]; then
    echo "ERROR: ${verb} refused — title is empty"; return 1
  fi
  if [ "${t#-}" != "$t" ]; then
    echo "ERROR: ${verb} refused — title starts with '-' (flags are not accepted)"; return 1
  fi
  # Bytes 0x01-0x1F and 0x7F (an argument cannot hold 0x00). The comparison
  # also catches a trailing newline: $(...) drops it from tr's output only.
  if [ "$(printf '%s' "$t" | LC_ALL=C tr -d '\001-\037\177')" != "$t" ]; then
    echo "ERROR: ${verb} refused — title contains a control character (newline, tab, escape, ...)"; return 1
  fi
  # UTF-8 of U+2028-U+202E (line/paragraph separators, bidi embeddings and
  # overrides) and U+2066-U+2069 (bidi isolates).
  if printf '%s' "$t" | LC_ALL=C grep -q -e $'\xe2\x80[\xa8-\xae]' -e $'\xe2\x81[\xa6-\xa9]'; then
    echo "ERROR: ${verb} refused — title contains a Unicode bidi control or line/paragraph separator"; return 1
  fi
  if [ "${#t}" -gt "$STRICT_TITLE_MAX_CHARS" ]; then
    echo "ERROR: ${verb} refused — title is longer than ${STRICT_TITLE_MAX_CHARS} characters"; return 1
  fi
}

# strict_stage_body <verb> <path> — on success sets STRICT_BODY_COPY to a
# private copy of the body, and every later check and the publish use that
# copy, so a file changed after the checks cannot change what is published.
#   path:    resolved once (realpath) under <repo>/$STRICT_SCRATCH_REL/, which
#            must itself be a real directory; name ends in .md; not a symlink;
#            basename not on the credential-name denylist.
#   read:    one read, walking from the scratch folder with O_NOFOLLOW on
#            every component (a component swapped for a symlink after the
#            resolve is refused); a regular, readable, non-empty file of at
#            most STRICT_BODY_MAX_BYTES; written to a mode-600 mktemp file in
#            the system temp dir (removed on exit).
#   content: no known credential shape (STRICT_SECRET_RULES), on the copy.
STRICT_BODY_COPY=""
strict_cleanup_copy() { if [ -n "$STRICT_BODY_COPY" ]; then rm -f -- "$STRICT_BODY_COPY"; fi; }
strict_stage_body() {
  local verb="$1" f="$2" root scratch real rel copy rule name rest flags re
  if [ "${f#-}" != "$f" ]; then
    echo "ERROR: ${verb} refused — body_file starts with '-' (flags are not accepted)"; return 1
  fi
  if ! root=$(strict_repo_root); then
    echo "ERROR: ${verb} refused — cannot determine the repository that holds this helper (expected <repo>/.claude/tooling/scripts/ in a git work tree)"; return 1
  fi
  scratch="${root}/${STRICT_SCRATCH_REL}"
  if [ -L "$scratch" ] || [ ! -d "$scratch" ] || [ "$(strict_realpath "$scratch")" != "$scratch" ]; then
    echo "ERROR: ${verb} refused — ${scratch} must exist as a real directory (not a symbolic link)"; return 1
  fi
  if [ -L "$f" ]; then
    echo "ERROR: ${verb} refused — body_file is a symbolic link: $f"; return 1
  fi
  real=$(strict_realpath "$f") || { echo "ERROR: ${verb} refused — cannot resolve body_file: $f"; return 1; }
  case "$real" in
    "${scratch}/"*) ;;
    *) echo "ERROR: ${verb} refused — body_file must be under ${scratch}/ (resolved: ${real})"; return 1 ;;
  esac
  case "$real" in
    *.md) ;;
    *) echo "ERROR: ${verb} refused — body_file name must end in .md: $f"; return 1 ;;
  esac
  # Second layer: the credential-name denylist of the FSM export scan
  # (CREDENTIAL_NAME_GLOBS in scripts/fsm/secrets_scan.py), used, not copied.
  if ! STRICT_FSM_DIR="${STRICT_SCRIPT_DIR}/fsm" python3 -I -c '
import os, sys
sys.dont_write_bytecode = True
sys.path.insert(0, os.environ["STRICT_FSM_DIR"])
import secrets_scan
sys.exit(1 if secrets_scan.credential_name_hit(sys.argv[1]) else 0)
' "$real" 2>/dev/null; then
    echo "ERROR: ${verb} refused — body_file name is on the credential-name denylist (or the denylist could not be read): $f"; return 1
  fi

  rel="${real#"${scratch}/"}"
  copy=$(mktemp) || { echo "ERROR: ${verb} refused — cannot make a private copy in the temp dir"; return 1; }
  STRICT_BODY_COPY="$copy"
  trap strict_cleanup_copy EXIT
  chmod 600 "$copy"
  if ! python3 -I "${STRICT_SCRIPT_DIR}/lib/strict-body-read.py" "$verb" "$scratch" "$rel" "$copy" "$STRICT_BODY_MAX_BYTES" "$f"; then
    return 1
  fi

  local hit_rc=0
  name=$(strict_secret_rule_hit "$copy") || hit_rc=$?
  if [ "$hit_rc" -eq 0 ]; then
    echo "ERROR: ${verb} refused — body_file matches secret rule '${name}'"; return 1
  elif [ "$hit_rc" -ne 1 ]; then
    echo "ERROR: ${verb} refused — the secret check could not run (grep failed)"; return 1
  fi
}

# strict_secret_rule_hit <file> — prints the name of the first
# STRICT_SECRET_RULES rule that matches <file> and returns 0; returns 1 when
# none matches; returns 2 when grep fails (exit 2 or more, also 127 for no
# grep): the text is then not known clean, and callers refuse. The one regex
# engine for these rules (grep -E, C locale): strict_stage_body and the
# secret-check verb both use it.
strict_secret_rule_hit() {
  local f="$1" rule name rest flags re grc
  for rule in "${STRICT_SECRET_RULES[@]}"; do
    name="${rule%%|*}"
    rest="${rule#*|}"
    flags="${rest%%|*}"
    re="${rest#*|}"
    grc=0
    if [ "$flags" = "i" ]; then
      LC_ALL=C grep -qiE -e "$re" -- "$f" || grc=$?
    else
      LC_ALL=C grep -qE -e "$re" -- "$f" || grc=$?
    fi
    case "$grc" in
      0) printf '%s\n' "$name"; return 0 ;;
      1) ;;
      *) return 2 ;;
    esac
  done
  return 1
}

# strict_refuse_autonomous <verb> — autonomous agents may not create issues
# through these helpers (the product's hook blocks raw `gh issue create` for
# them; these must not be a way round it). Allowed only when CFGMS_AUTONOMOUS
# is unset, empty, 0, false or no (any case).
strict_refuse_autonomous() {
  local v
  v=$(printf '%s' "${CFGMS_AUTONOMOUS:-}" | tr '[:upper:]' '[:lower:]')
  case "$v" in
    ""|0|false|no) ;;
    *)
      echo "ERROR: $1 refused — CFGMS_AUTONOMOUS is set (autonomous agents do not file issues with this subcommand)"
      return 1 ;;
  esac
}

# strict_container_note — the approval record is for the host that runs the
# owner start; one written inside a container stays in that container.
strict_container_note() {
  if [ -e /.dockerenv ] || [ -e /run/.containerenv ]; then
    echo "NOTE: this ran inside a container: the approval record is in the container, not on the host. Run approve-protected on the host that runs the owner."
  fi
}

# private_marker_refuse <verb> <file|-> — a body that carries the
# `<!-- private-security-draft -->` marker must never become a public issue or
# public text. Call it before anything is created or written. <file> is the
# body file, or `-` to read the text on stdin. Returns 1 (and prints a refusal
# that never holds the body) when the marker is found, and also when the text
# cannot be read or the checker is missing: fail closed. The one pattern is in
# lib/private-marker.py (see there). There is no bypass flag and no variable.
private_marker_refuse() {
  local verb="$1" src="$2" rc=0
  python3 -I "${STRICT_SCRIPT_DIR}/lib/private-marker.py" check "$src" >/dev/null 2>&1 || rc=$?
  case "$rc" in
    0) return 0 ;;
    3)
      echo "ERROR: ${verb} refused — the text has the private-security-draft marker, so it must not become public. Nothing was created or written."
      echo "       A private draft is filed with file-private-fix (or create-story/create-fix-issue --defer). The founder's release files a new body without the marker."
      echo "       To name the marker in public text, write private-security-draft without the comment signs."
      return 1 ;;
    *)
      echo "ERROR: ${verb} refused — the text could not be checked for the private-security-draft marker (fail closed). Nothing was created or written."
      return 1 ;;
  esac
}

# Temporary files of the verbs that stage a private copy of a body (and
# create-story's cap and dependency copies): removed on every exit.
PM_TMPFILES=()
PM_COPY=""
private_tmp_cleanup() {
  local f
  for f in ${PM_TMPFILES[@]+"${PM_TMPFILES[@]}"}; do rm -f -- "$f"; done
  return 0
}
private_tmp_add() { PM_TMPFILES+=("$1"); trap private_tmp_cleanup EXIT; }

# private_marker_stage <verb> <file> [copy-only] — copy <file> once to a
# private temp file (PM_COPY, mode 600, removed on exit), then check THAT
# copy. The caller sends PM_COPY, never <file> again, so what was checked is
# what is sent: a file changed after the check changes nothing. With
# copy-only the copy is made and the marker is not refused (a --defer draft).
private_marker_stage() {
  local verb="$1" src="$2" mode="${3:-}"
  PM_COPY=$(mktemp) || { echo "ERROR: ${verb} refused — cannot make a private copy in the temp dir"; return 1; }
  private_tmp_add "$PM_COPY"
  chmod 600 "$PM_COPY"
  if ! cat -- "$src" > "$PM_COPY" 2>/dev/null; then
    echo "ERROR: ${verb} refused — the text could not be read (fail closed). Nothing was created or written."
    return 1
  fi
  if [ "$mode" = "copy-only" ]; then return 0; fi
  private_marker_refuse "$verb" "$PM_COPY"
}

# keyed_comment_guard <verb> <issue_or_pr_num> <file> — a public comment on
# a keyed slice pull request (the head branch `feature/slice-<T>-<n>`, a
# slice of a private run) passes the public-text guard of that run
# (lib/public-text-check.py, fsm/publicguard.py: the check the supervisor runs
# on what it publishes). A hit refuses; so does a guard that cannot run (no
# guard data, a text or a target that cannot be read): fail closed. Any other
# target (an issue, a pull request of another branch) is not checked. The
# refusal holds a reason code only: never the text, a term or the item. Call
# it with the file that is sent (a private 0600 copy: private_marker_stage, or
# the copy comment-inline makes), and send that same file. The function reads
# no standard input; each gh call gets /dev/null.
#
# A 4th argument `review` (the `comment` verb) also holds the text to the two
# fixed forms of the review of a keyed slice (lib/public-text-check.py
# --shape review): a verdict of four lines, or the WAIT line. The guard check
# comes first; a text of another shape is refused after it.
keyed_comment_guard() {
  local verb="$1" num="$2" src="$3" shape="${4:-}" is_pr branch out rc=0 shape_args=()
  [[ "$shape" == review ]] && shape_args=(--shape review)
  # every verb but `comment` takes free text, which has no allowed form on a
  # pull request of a private run: refused there
  [[ "$verb" != comment ]] && shape_args=(--refuse-keyed)
  if ! [[ "$num" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: ${verb} refused — the target is not a plain number, so the public-text check cannot run (fail closed). Nothing was written."
    return 1
  fi
  if ! is_pr=$(gh api "repos/${REPO}/issues/${num}" --jq 'has("pull_request")' 2>/dev/null </dev/null) \
     || [[ "$is_pr" != "true" && "$is_pr" != "false" ]]; then
    echo "ERROR: ${verb} refused — the target could not be read, so the public-text check cannot run (fail closed). Nothing was written."
    return 1
  fi
  [[ "$is_pr" == "false" ]] && return 0
  if ! branch=$(gh api "repos/${REPO}/pulls/${num}" --jq .head.ref 2>/dev/null </dev/null) || [[ -z "$branch" ]]; then
    echo "ERROR: ${verb} refused — the pull request could not be read, so the public-text check cannot run (fail closed). Nothing was written."
    return 1
  fi
  out=$(python3 -I "${STRICT_SCRIPT_DIR}/lib/public-text-check.py" check "$branch" "$src" ${shape_args[@]+"${shape_args[@]}"} 2>/dev/null </dev/null) || rc=$?
  case "$rc" in
    0) return 0 ;;
    3) echo "ERROR: ${verb} refused — ${out}. Nothing was written." ;;
    6) echo "ERROR: ${verb} refused — ${verb} is not on a pull request of a private run (PUBLIC_TEXT_KEYED_REFUSED). Nothing was written." ;;
    5) echo "ERROR: ${verb} refused — PUBLIC_TEXT_SHAPE_REFUSED: a comment on a pull request of a private run is either the four lines of a verdict (<!-- cfgms-acceptance-review -->, '## Acceptance Review — PASS' or FAIL, 'Reviewed head: <40 hex>', and 'No findings.' or 'N findings were given to the owner.') or the one line 'The review waits for the checks to finish.' Nothing was written." ;;
    *) echo "ERROR: ${verb} refused — PUBLIC_TEXT_GUARD_UNAVAILABLE (fail closed). Nothing was written." ;;
  esac
  return 1
}

cmd="${1:-}"
shift || true

case "$cmd" in

  # ── Story lifecycle ──────────────────────────────────────────────

  validate-story-body)
    # Run the REAL dispatch parser over a story body and fail on any condition
    # that would make a gate silently stop working (Issue #3634). Creates
    # nothing and touches no network — safe to run on a draft at any time, and
    # the entry point create-story delegates to.
    vbody="${1:?Usage: validate-story-body <body_file> [epic_num]}"
    vepic="${2:-}"
    VPREFLIGHT="$(cd "$(dirname "$0")" && pwd)/po-cycle-preflight.py"
    if [ ! -f "$vbody" ]; then
      echo "ERROR: Body file not found: $vbody" >&2
      exit 1
    fi
    if [ ! -f "$VPREFLIGHT" ]; then
      echo "  WARN: preflight parser not found at $VPREFLIGHT — validation skipped" >&2
      exit 0
    fi
    PF_PATH="$VPREFLIGHT" EPIC_NUM="$vepic" VALIDATE_NO_OVERRIDE_HINT="${VALIDATE_NO_OVERRIDE_HINT:-}" python3 - "$vbody" <<'VALIDATE_EOF'
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("preflight", os.environ["PF_PATH"])
pf = importlib.util.module_from_spec(spec); spec.loader.exec_module(pf)
body = open(sys.argv[1]).read()
r = pf.parse_story({"body": body, "number": None, "title": "", "labels": []})
fatal, warn = [], []
for w in r["parse_warnings"]:
    if "Dependencies" in w and "no #NNN" in w:
        fatal.append(f"{w}\n    -> the dependency gate would be DROPPED: this story would "
                     "dispatch as if it declared None. Use real #NNN refs, a PVTI_ draft id "
                     "(--dep-draft), or a bare 'None'.")
    elif "Files In Scope" in w and "no file paths" in w:
        fatal.append(f"{w}\n    -> file-overlap conflict detection would be DISABLED: two "
                     "agents could edit the same files concurrently. Note bare DIRECTORY "
                     "entries match nothing; list representative files.")
    else:
        warn.append(w)
epic = (os.environ.get("EPIC_NUM") or "").strip()
if epic.isdigit() and int(epic) in r["deps_parsed"]:
    fatal.append(f"'## Dependencies' names the parent epic #{epic} as a dependency\n"
                 "    -> parent epics do not close until all children merge, so this story "
                 "would be held forever.")
for w in warn:
    print(f"  WARN: {w}", file=sys.stderr)
if fatal:
    print("ERROR: story body failed dispatch-parser validation:", file=sys.stderr)
    for f in fatal:
        print(f"  - {f}", file=sys.stderr)
    if not os.environ.get("VALIDATE_NO_OVERRIDE_HINT"):
        print("  (re-run with --skip-validation to override)", file=sys.stderr)
    sys.exit(1)
print(f"  validation ok: deps={r['deps_parsed']} draft_deps={r['draft_deps_parsed']} "
      f"files={len(r['files_parsed'])}", file=sys.stderr)
VALIDATE_EOF
    exit $?
    ;;

  create-story)
    epic_num="${1:?Usage: create-story <epic_num> <title> <body_file> [--defer] [--cap <c1,c2>] [--dep-draft <PVTI_id>] [--skip-validation]}"
    title="${2:?Usage: create-story <epic_num> <title> <body_file> [--defer] [--cap <c1,c2>] [--dep-draft <PVTI_id>] [--skip-validation]}"
    body_file="${3:?Usage: create-story <epic_num> <title> <body_file> [--defer] [--cap <c1,c2>] [--dep-draft <PVTI_id>] [--skip-validation]}"
    shift 3
    # Flags may appear in any order after the three positionals.
    defer=""
    cap=""
    dep_drafts=""
    skip_validation=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --defer) defer="--defer"; shift ;;
        --cap)   cap="${2:?--cap requires a comma-separated value (e.g. cms,twin)}"; shift 2 ;;
        --dep-draft)
          # Depend on a --defer'd sibling that has no issue number yet (Issue
          # #3634). Repeatable. The id is appended to the story's
          # `## Dependencies` section, where the dispatch gate reads it and
          # holds until the draft materializes and its issue closes.
          dep_drafts="${dep_drafts}${dep_drafts:+ }${2:?--dep-draft requires a PVTI_ draft item id}"
          shift 2 ;;
        --skip-validation) skip_validation="1"; shift ;;
        *) echo "ERROR: unknown create-story arg: $1"; exit 1 ;;
      esac
    done

    if [ ! -f "$body_file" ]; then
      echo "ERROR: Body file not found: $body_file"
      exit 1
    fi
    # Only a --defer draft may hold the private marker: it stays a private
    # project draft. Without --defer the story becomes a public issue. The
    # body is copied once, checked, and every later step reads the copy.
    if [ "$defer" = "--defer" ]; then
      private_marker_stage create-story "$body_file" copy-only || exit 1
    else
      private_marker_stage create-story "$body_file" || exit 1
    fi
    body_file="$PM_COPY"

    PROJECT_QUEUE="$(cd "$(dirname "$0")" && pwd)/project-queue.sh"
    PREFLIGHT="$(cd "$(dirname "$0")" && pwd)/po-cycle-preflight.py"

    # cap:* capability tags (descriptive, multi-valued) name the product capability
    # that CONSUMES this story — see docs/product/roadmap.md. For a --defer draft
    # (no labels until dispatch) the intent must ride in the body as a
    # machine-readable marker so materialize-issue can apply it later.
    effective_body="$body_file"
    if [ "$defer" = "--defer" ] && [ -n "$cap" ]; then
      effective_body="$(mktemp)"
      private_tmp_add "$effective_body"
      cat "$body_file" > "$effective_body"
      printf '\n\n<!-- cap: %s -->\n' "$cap" >> "$effective_body"
    fi

    # --dep-draft: splice draft-item dependencies into `## Dependencies` so the
    # author does not hand-edit the section (Issue #3634). A section reading
    # exactly `None` is replaced; otherwise the ids are appended as list items.
    if [ -n "$dep_drafts" ]; then
      spliced="$(mktemp)"
      private_tmp_add "$spliced"
      # `if !` rather than a trailing `$?` check: `set -e` would abort the script
      # on a non-zero python exit before any post-hoc test could run.
      if ! DEP_DRAFTS="$dep_drafts" python3 - "$effective_body" > "$spliced" <<'SPLICE_EOF'
import os, re, sys
body = open(sys.argv[1]).read()
ids = os.environ["DEP_DRAFTS"].split()
bad = [i for i in ids if not re.fullmatch(r"PVTI_[A-Za-z0-9_-]{8,}", i)]
if bad:
    sys.exit(f"ERROR: --dep-draft value(s) are not project draft item ids: {', '.join(bad)}")
lines = "\n".join(f"- {i}" for i in ids)
m = re.search(r'(?ms)^## Dependencies\n(.*?)(?=^## |\Z)', body)
if not m:
    sys.exit("ERROR: --dep-draft given but the body has no '## Dependencies' section")
cur = m.group(1).strip()
new = lines if cur.lower().rstrip(".") in ("", "none", "n/a") else cur + "\n" + lines
sys.stdout.write(body[:m.start(1)] + new + "\n\n" + body[m.end(1):])
SPLICE_EOF
      then
        rm -f "$spliced"
        echo "ERROR: create-story aborted — could not apply --dep-draft."
        exit 1
      fi
      effective_body="$spliced"
    fi

    # Author-time validation (Issue #3634) — delegated to the `validate-story-body`
    # subcommand so it is reachable, and testable, WITHOUT creating anything. The
    # test suite for this gate targets that subcommand directly; an earlier
    # revision tested it through create-story and created five real issues.
    if [ -z "$skip_validation" ]; then
      if ! bash "$0" validate-story-body "$effective_body" "$epic_num"; then
        echo "ERROR: create-story aborted — body would dispatch with a broken gate."
        exit 1
      fi
    fi

    # Create a project draft item first. epic_num doubles as the traceability
    # hint (story_num) on the board; 0 = no epic.
    draft_json=$(bash "$PROJECT_QUEUE" create-draft "$epic_num" "$title" "$effective_body")
    item_id=$(echo "$draft_json" | python3 -c "import json,sys; print(json.load(sys.stdin)['item_id'])")

    # --defer keeps the story a private draft until dispatch. Reserved for
    # bodies that must not be world-readable while queued: security fixes
    # describing live vulnerabilities, business/customer specifics.
    if [ "$defer" = "--defer" ]; then
      echo "CREATED_DRAFT:${item_id}"
      exit 0
    fi

    # Default (ADR-015): materialize at decomposition. The issue is created by
    # CONVERT (never `gh issue create`), born locked + `internal`, and linked
    # under its epic so subIssuesSummary tracks decomposition machine-visibly.
    # Injection stays closed by the lock; deferral never added protection.
    link_epic=""
    if [ "$epic_num" != "0" ]; then link_epic="$epic_num"; fi
    mat_args=("$item_id")
    if [ -n "$link_epic" ]; then mat_args+=("$link_epic"); fi
    if [ -n "$cap" ]; then mat_args+=(--cap "$cap"); fi
    mat_out=$(bash "$0" materialize-issue "${mat_args[@]}") || {
      echo "ERROR: create-story materialize failed for ${item_id}: ${mat_out}"
      echo "CREATED_DRAFT:${item_id}"
      exit 1
    }
    issue_num=$(echo "$mat_out" | grep -oE '#[0-9]+' | tr -d '#' | head -1)
    echo "CREATED_ISSUE:${item_id}:#${issue_num}"
    ;;

  edit-body)
    issue_num="${1:?Usage: edit-body <issue_num> <body_file> <expected_updated_at>}"
    body_file="${2:?Usage: edit-body <issue_num> <body_file> <expected_updated_at>}"
    expected_updated_at="${3:?Usage: edit-body <issue_num> <body_file> <expected_updated_at> — fetch expected_updated_at from 'view <issue_num>' immediately before writing; there is no flag to skip this check}"

    if [ ! -f "$body_file" ]; then
      echo "ERROR: Body file not found: $body_file"
      exit 1
    fi
    private_marker_stage edit-body "$body_file" || exit 1
    body_file="$PM_COPY"
    # a keyed slice pull request: the new body passes the run's public-text guard
    keyed_comment_guard edit-body "$issue_num" "$body_file" || exit 1

    # Scratch files hold complete issue bodies in cleartext, so they never live
    # in a world-writable directory: a predictable name under /tmp is both a
    # symlink-traversal write primitive (`mkdir -p` succeeds silently on a
    # pre-existing symlink-to-directory and the later redirect writes through
    # it) and a world-readable copy of the body. Use the caller's own runtime
    # or cache directory, verify what we ended up with, and keep it 0700.
    scratch_root="${XDG_RUNTIME_DIR:-}"
    if [ -z "$scratch_root" ]; then
      if [ -z "${HOME:-}" ]; then
        echo "ERROR: edit-body needs XDG_RUNTIME_DIR or HOME set for its scratch directory"
        exit 1
      fi
      scratch_root="${HOME}/.cache"
    fi
    scratch_dir="${scratch_root}/cfgms/edit-body"
    umask 077
    mkdir -p "$scratch_dir"
    # -L catches the symlink swap on the components we create ourselves; -O
    # catches a directory planted by another user before we ever ran.
    for scratch_check in "${scratch_root}/cfgms" "$scratch_dir"; do
      if [ -L "$scratch_check" ]; then
        echo "ERROR: refusing edit-body — scratch path is a symlink: ${scratch_check}"
        exit 1
      fi
    done
    for scratch_check in "$scratch_root" "${scratch_root}/cfgms" "$scratch_dir"; do
      if [ ! -d "$scratch_check" ]; then
        echo "ERROR: refusing edit-body — scratch path is not a directory: ${scratch_check}"
        exit 1
      fi
      if [ ! -O "$scratch_check" ]; then
        echo "ERROR: refusing edit-body — scratch path is not owned by the current user: ${scratch_check}"
        exit 1
      fi
    done
    chmod 700 "$scratch_dir"
    conflict_file="${scratch_dir}/${issue_num}-conflict.md"
    applied_file="${scratch_dir}/${issue_num}-applied.md"

    # Optimistic concurrency (Issue #4433): two sessions that both read a body,
    # both revise it, and both write it used to silently last-writer-wins —
    # both were told UPDATED. Refuse the write instead when the live issue has
    # moved since the caller's read.
    live_json=$(gh issue view "$issue_num" --repo "$REPO" --json updatedAt,body)
    live_updated_at=$(printf '%s' "$live_json" | python3 -c "import json,sys; print(json.load(sys.stdin)['updatedAt'])")

    if [ "$live_updated_at" != "$expected_updated_at" ]; then
      rm -f "$conflict_file"
      printf '%s' "$live_json" | python3 -c "import json,sys; sys.stdout.write(json.load(sys.stdin)['body'])" > "$conflict_file"
      chmod 600 "$conflict_file"
      echo "ERROR: refusing edit-body for #${issue_num} — issue changed since it was read."
      echo "  expected updatedAt: ${expected_updated_at}"
      echo "  live updatedAt:     ${live_updated_at}"
      echo "  live body written to: ${conflict_file}"
      echo "Merge your intended changes into that file, re-read updatedAt, and retry."
      exit 1
    fi

    # Stage the body at a predictable path (not a random mktemp name) so that
    # if the edit below is lost, it is recoverable without the caller having
    # kept its own copy.
    rm -f "$applied_file"
    cp "$body_file" "$applied_file"
    chmod 600 "$applied_file"

    if ! gh issue edit "$issue_num" --repo "$REPO" --body-file "$body_file"; then
      echo "ERROR: gh issue edit failed for #${issue_num} — intended body retained at: ${applied_file}"
      exit 1
    fi
    # The copy exists only to make a *lost* write recoverable. Once GitHub has
    # the body, retaining a cleartext issue body on disk is exposure with no
    # recovery value, so it is removed on success.
    rm -f "$applied_file"
    echo "UPDATED:${issue_num}"
    ;;

  append-section)
    issue_num="${1:?Usage: append-section <issue_num> <section_name> <content_file>}"
    section="${2:?Usage: append-section <issue_num> <section_name> <content_file>}"
    content_file="${3:?Usage: append-section <issue_num> <section_name> <content_file>}"

    if [ ! -f "$content_file" ]; then
      echo "ERROR: Content file not found: $content_file"
      exit 1
    fi
    private_marker_stage append-section "$content_file" || exit 1
    content_file="$PM_COPY"
    # a keyed slice pull request: the added text passes the run's public-text guard
    keyed_comment_guard append-section "$issue_num" "$content_file" || exit 1

    # Fetch current body, append content after the section heading
    current_body=$(gh issue view "$issue_num" --repo "$REPO" --json body -q .body)
    new_content=$(cat "$content_file")

    # Find the section and append after it (before next ## or end of file).
    # The texts go to awk through ENVIRON, not `awk -v`: -v reads backslash
    # escapes, so the text sent would not be the text that was checked
    # (private_marker_stage), and ordinary backslashes would be changed.
    updated_body=$(printf '%s\n' "$current_body" | PM_SECTION="## $section" PM_CONTENT="$new_content" awk '
      $0 == ENVIRON["PM_SECTION"] { print; print ""; print ENVIRON["PM_CONTENT"]; next }
      { print }
    ')

    # Write to temp file to avoid quoting issues
    tmpfile=$(mktemp)
    printf '%s\n' "$updated_body" > "$tmpfile"
    gh issue edit "$issue_num" --repo "$REPO" --body-file "$tmpfile"
    rm -f "$tmpfile"
    echo "APPENDED:${issue_num}:${section}"
    ;;

  # ── Sub-issue linking ────────────────────────────────────────────

  link-child)
    parent_num="${1:?Usage: link-child <parent_num> <child_num>}"
    child_num="${2:?Usage: link-child <parent_num> <child_num>}"

    parent_id=$(gh issue view "$parent_num" --repo "$REPO" --json id -q .id)
    child_id=$(gh issue view "$child_num" --repo "$REPO" --json id -q .id)
    gh api graphql \
      -f query='mutation($parentId: ID!, $childId: ID!) { addSubIssue(input: {issueId: $parentId, subIssueId: $childId}) { issue { number } subIssue { number } } }' \
      -f parentId="$parent_id" \
      -f childId="$child_id" > /dev/null

    echo "LINKED:${child_num}:parent-${parent_num}"
    ;;

  sub-issue-summary)
    issue_num="${1:?Usage: sub-issue-summary <issue_num>}"
    issue_id=$(gh issue view "$issue_num" --repo "$REPO" --json id -q .id)
    gh api graphql \
      -f query='query($id: ID!) { node(id: $id) { ... on Issue { subIssuesSummary { total completed } } } }' \
      -f id="$issue_id"
    ;;

  # ── Comments ─────────────────────────────────────────────────────

  comment)
    issue_num="${1:?Usage: comment <issue_num> <body_file>}"
    body_file="${2:?Usage: comment <issue_num> <body_file>}"

    if [ ! -f "$body_file" ]; then
      echo "ERROR: Body file not found: $body_file"
      exit 1
    fi
    private_marker_stage comment "$body_file" || exit 1
    body_file="$PM_COPY"
    keyed_comment_guard comment "$issue_num" "$body_file" review || exit 1

    gh issue comment "$issue_num" --repo "$REPO" --body-file "$body_file"
    echo "COMMENTED:${issue_num}"
    ;;

  comment-inline)
    issue_num="${1:?Usage: comment-inline <issue_num> <text>}"
    shift
    text="$*"
    inline_copy=$(mktemp) || { echo "ERROR: comment-inline refused — cannot make a private copy in the temp dir"; exit 1; }
    private_tmp_add "$inline_copy"
    chmod 600 "$inline_copy"
    printf '%s' "$text" > "$inline_copy" || { echo "ERROR: comment-inline refused — the text could not be staged (fail closed)."; exit 1; }
    private_marker_refuse comment-inline "$inline_copy" || exit 1
    keyed_comment_guard comment-inline "$issue_num" "$inline_copy" || exit 1
    gh issue comment "$issue_num" --repo "$REPO" --body-file "$inline_copy"
    echo "COMMENTED:${issue_num}"
    ;;

  # ── Issue queries ────────────────────────────────────────────────

  view)
    issue_num="${1:?Usage: view <issue_num>}"
    gh issue view "$issue_num" --repo "$REPO" --json number,title,body,labels,state,assignees,updatedAt
    ;;

  list-prs)
    search="${1:?Usage: list-prs <search>}"
    gh pr list --repo "$REPO" --search "$search" --state open --json number,title,headRefName,state
    ;;

  # ── Epic operations ──────────────────────────────────────────────

  create-epic)
    title="${1:?Usage: create-epic <title> <body_file> [--cap <c1,c2>]}"
    body_file="${2:?Usage: create-epic <title> <body_file> [--cap <c1,c2>]}"
    shift 2
    cap=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --cap) cap="${2:?--cap requires a comma-separated value}"; shift 2 ;;
        *) echo "ERROR: unknown create-epic arg: $1"; exit 1 ;;
      esac
    done

    if [ ! -f "$body_file" ]; then
      echo "ERROR: Body file not found: $body_file"
      exit 1
    fi
    private_marker_stage create-epic "$body_file" || exit 1
    body_file="$PM_COPY"

    epic_url=$(gh issue create --repo "$REPO" \
      --title "$title" \
      --label "epic" \
      --body-file "$body_file")

    epic_num=$(echo "$epic_url" | grep -oE '[0-9]+$')
    # Epics are internal pipeline anchors: tag `internal` and lock to external comment.
    # cap:* capability tags (descriptive) declare which product capability the epic
    # serves; stories inherit them at decomposition. See docs/product/roadmap.md.
    epic_labels="internal"
    if [ -n "$cap" ]; then
      cap_labels=$(printf '%s' "$cap" | tr ',' '\n' | sed -E 's/^[[:space:]]*(cap:)?/cap:/; s/[[:space:]]*$//' | grep -vx 'cap:' | paste -sd, - || true)
      if [ -n "$cap_labels" ]; then epic_labels="${epic_labels},${cap_labels}"; fi
    fi
    gh issue edit "$epic_num" --repo "$REPO" --add-label "$epic_labels" >/dev/null
    epic_node=$(gh issue view "$epic_num" --repo "$REPO" --json id -q .id)
    gh api graphql \
      -f query='mutation($l: ID!) { lockLockable(input: {lockableId: $l}) { clientMutationId } }' \
      -f l="$epic_node" >/dev/null
    echo "CREATED:${epic_num}:${epic_url}"
    ;;

  # ── Dispatch-time issue materialization (privileged) ─────────────

  materialize-issue)
    # Convert a draft into a locked `internal` issue, then (optionally) link it
    # under its epic. Uses convert — NOT `gh issue create` — so it never trips
    # the autonomous gate. Called by create-story at decomposition (ADR-015
    # default) and by po-act.sh dispatch for --defer drafts.
    #   materialize-issue <item_id> [epic_num] [--cap <c1,c2>]
    item_id="${1:?Usage: materialize-issue <item_id> [epic_num] [--cap <c1,c2>]}"
    shift
    epic_num=""
    cap=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --cap) cap="${2:?--cap requires a comma-separated value}"; shift 2 ;;
        *) epic_num="$1"; shift ;;
      esac
    done

    PROJECT_QUEUE="$(cd "$(dirname "$0")" && pwd)/project-queue.sh"
    mat_json=$(bash "$PROJECT_QUEUE" materialize "$item_id")
    issue_num=$(echo "$mat_json" | python3 -c "import json,sys; print(json.load(sys.stdin)['issue_num'])")

    # Base labels. cap:* capability tags are descriptive/multi-valued (see
    # docs/product/roadmap.md) and orthogonal to Projects-V2 queue state.
    labels="internal,story"
    # For a --defer draft materialized later, --cap isn't passed; recover the
    # intent from the body marker create-story embedded.
    if [ -z "$cap" ]; then
      body=$(gh issue view "$issue_num" --repo "$REPO" --json body -q .body 2>/dev/null || true)
      cap=$(printf '%s' "$body" | grep -oE '<!-- cap:[^>]*-->' | sed -E 's/.*cap:[[:space:]]*//; s/[[:space:]]*-->.*//' | head -1 || true)
    fi
    if [ -n "$cap" ]; then
      cap_labels=$(printf '%s' "$cap" | tr ',' '\n' | sed -E 's/^[[:space:]]*(cap:)?/cap:/; s/[[:space:]]*$//' | grep -vx 'cap:' | paste -sd, - || true)
      if [ -n "$cap_labels" ]; then labels="${labels},${cap_labels}"; fi
    fi
    # Issue is already locked by project-queue materialize. Tag internal + story (+ cap:*).
    # On failure the issue exists: name it, so no caller reports only a draft.
    if ! gh issue edit "$issue_num" --repo "$REPO" --add-label "$labels" >/dev/null; then
      echo "ERROR: materialize-issue — issue #${issue_num} exists (converted from ${item_id}, locked) but labels '${labels}' could not be applied"
      exit 1
    fi

    # Link under the epic so subIssuesSummary tracks completion.
    if [ -n "$epic_num" ]; then
      parent_id=$(gh issue view "$epic_num" --repo "$REPO" --json id -q .id)
      child_id=$(gh issue view "$issue_num" --repo "$REPO" --json id -q .id)
      gh api graphql \
        -f query='mutation($p: ID!, $c: ID!) { addSubIssue(input: {issueId: $p, subIssueId: $c}) { issue { number } } }' \
        -f p="$parent_id" -f c="$child_id" >/dev/null 2>&1 || true
    fi

    echo "MATERIALIZED:${item_id}:#${issue_num}"
    ;;

  # ── Community issues (human-directed, interactive only) ──────────

  create-fix-issue)
    # A defect fix that belongs to NO epic (Issue #4055). Epics describe a
    # planned scope; a bug found afterwards is not part of that scope, and
    # attaching it re-opens the epic's denominator forever — an epic at N/N
    # gains an N+1th child and can never be closed on delivery. Standalone fix
    # issues keep epic completion meaningful: the epic closes when the scope it
    # declared is delivered, and later defects are tracked on their own.
    #
    # Identical to `create-story 0 ...` (epic_num 0 = no parent) plus a `bug`
    # label, exposed as its own verb because "pass zero" is not discoverable and
    # was, in practice, never used.
    title="${1:?Usage: create-fix-issue <title> <body_file> [--cap <c1,c2>] [--defer] [--skip-validation]}"
    body_file="${2:?Usage: create-fix-issue <title> <body_file> [--cap <c1,c2>] [--defer] [--skip-validation]}"
    shift 2

    # Same rule as create-story, checked here first so nothing at all runs for
    # a marked body that is not a --defer draft.
    fix_defer=0
    for fix_arg in "$@"; do
      if [ "$fix_arg" = "--defer" ]; then fix_defer=1; fi
    done
    if [ "$fix_defer" = 0 ] && [ -f "$body_file" ]; then
      private_marker_refuse create-fix-issue "$body_file" || exit 1
    fi

    out=$(bash "$0" create-story 0 "$title" "$body_file" "$@") || {
      echo "$out"
      echo "ERROR: create-fix-issue aborted — create-story failed."
      exit 1
    }
    echo "$out"

    # A --defer draft has no issue yet; materialize-issue applies labels later.
    issue_num=$(echo "$out" | grep -oE 'CREATED_ISSUE:[^:]+:#[0-9]+' | grep -oE '[0-9]+$' || true)
    if [ -n "$issue_num" ]; then
      # gh pr/issue edit --add-label hits the deprecated Projects-classic
      # GraphQL path and fails; the REST route is the one that works.
      gh api "repos/${REPO}/issues/${issue_num}/labels" \
        -f "labels[]=bug" >/dev/null || {
        echo "WARN: could not apply 'bug' label to #${issue_num}" >&2
      }
    fi
    ;;

  create-community-issue)
    # Public, UNLOCKED, `community`-labelled. For a human in an interactive
    # session to file an external-facing bug report / feature request.
    title="${1:?Usage: create-community-issue <title> <body_file>}"
    body_file="${2:?Usage: create-community-issue <title> <body_file>}"

    if [ ! -f "$body_file" ]; then
      echo "ERROR: Body file not found: $body_file"
      exit 1
    fi
    private_marker_stage create-community-issue "$body_file" || exit 1
    body_file="$PM_COPY"

    issue_url=$(gh issue create --repo "$REPO" \
      --title "$title" \
      --label "community" \
      --body-file "$body_file")
    issue_num=$(echo "$issue_url" | grep -oE '[0-9]+$')
    # Community issues stay public + unlocked by design — no lock, no internal label.
    echo "CREATED_COMMUNITY:${issue_num}:${issue_url}"
    ;;

  # ── Strict filing (safe to allow by prefix) ──────────────────────

  create-tooling-issue)
    # File an issue in cfg-is/cfgms-tooling and lock it. The whole argument
    # surface is two positionals: a rule that allows this subcommand by prefix
    # cannot be widened by a later --repo / -R, because no flag is accepted.
    if [ $# -ne 2 ]; then
      echo "ERROR: create-tooling-issue refused — takes exactly 2 arguments, got $#"
      echo "Usage: create-tooling-issue <title> <body_file>"
      exit 1
    fi
    strict_refuse_autonomous create-tooling-issue || exit 1
    title="$1"
    body_file="$2"
    strict_check_title create-tooling-issue "$title" || exit 1
    strict_stage_body create-tooling-issue "$body_file" || exit 1
    body_copy="$STRICT_BODY_COPY"
    private_marker_refuse create-tooling-issue "$body_copy" || exit 1

    # gh reads GH_REPO as a default repository and GH_HOST / GH_ENTERPRISE_TOKEN
    # as the host and its token; unsetting them keeps the target github.com and
    # independent of the caller's environment.
    unset GH_REPO GH_HOST GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN

    if ! create_out=$(gh issue create --repo "$TOOLING_ISSUE_REPO" \
        --title "$title" --body-file "$body_copy"); then
      echo "ERROR: create-tooling-issue — gh issue create failed for ${TOOLING_ISSUE_REPO}"
      exit 1
    fi
    issue_url=$(printf '%s\n' "$create_out" \
      | grep -E "^https://github\.com/${TOOLING_ISSUE_REPO}/issues/[0-9]+\$" | tail -1 || true)
    if [ -z "$issue_url" ]; then
      echo "ERROR: create-tooling-issue — gh output has no ${TOOLING_ISSUE_REPO} issue URL; an issue may exist UNLOCKED. gh output:"
      printf '%s\n' "$create_out"
      exit 1
    fi
    issue_num="${issue_url##*/}"

    # Lock in the same invocation: a locked issue takes no comments from
    # outside the repository. One retry, then fail loudly with the number.
    tooling_lock() {
      local node
      node=$(gh issue view "$issue_num" --repo "$TOOLING_ISSUE_REPO" --json id -q .id) || return 1
      [ -n "$node" ] || return 1
      gh api graphql \
        -f query='mutation($l: ID!) { lockLockable(input: {lockableId: $l}) { clientMutationId } }' \
        -f l="$node" >/dev/null
    }
    if ! tooling_lock && ! { sleep 2; tooling_lock; }; then
      echo "ERROR: create-tooling-issue — created ${TOOLING_ISSUE_REPO}#${issue_num} but could not lock it (2 attempts). The issue exists UNLOCKED: ${issue_url}"
      exit 1
    fi
    echo "CREATED_TOOLING_ISSUE:${issue_num}:${issue_url}"
    ;;

  file-fix|file-fix-protected)
    # Strict front door to create-fix-issue: --defer, --skip-validation,
    # --dep-draft and every other flag are refused, so a rule that allows this
    # subcommand by prefix always gets a validated, materialized, locked fix
    # issue. create-fix-issue itself is unchanged for its existing callers.
    #
    # A `## Protected Paths` section in an issue body lets an owner run change
    # protected paths (`epic.protected_allowlist`), but only once this host
    # holds an approval record of that section. The record is not written
    # here: `protected-judge <n>` starts an independent judge that writes it,
    # and `approve-protected <n> <sha256>` is a person's manual override.
    #   file-fix            refuses a body with the section, so a body with
    #                       the section always goes through the command below.
    #   file-fix-protected  takes a body with the section, and only with it.
    #                       It runs every check, files the issue and prints
    #                       PROTECTED_APPROVAL:#<n>:pending.
    # Both read the body with the reader the owner run uses
    # (lib/strict-protected-paths.py), so the two cannot read it differently.
    verb="$cmd"
    if [ "$verb" = "file-fix" ]; then
      usage="file-fix <title> <body_file> [--cap <tag>]... [--pin]"
      allowed="--cap <tag> and --pin"
    else
      usage="file-fix-protected <title> <body_file> [--cap <tag>]..."
      allowed="--cap <tag>"
    fi
    if [ $# -lt 2 ]; then
      echo "ERROR: ${verb} refused — needs <title> <body_file>"
      echo "Usage: ${usage}"
      exit 1
    fi
    strict_refuse_autonomous "$verb" || exit 1
    title="$1"
    body_file="$2"
    shift 2
    caps=""
    pin=0
    while [ $# -gt 0 ]; do
      case "$1" in
        --cap)
          if [ $# -lt 2 ]; then
            echo "ERROR: ${verb} refused — --cap needs one tag (allowed: ${CAP_VOCABULARY})"
            exit 1
          fi
          tag="$2"
          if ! [[ "$tag" =~ ^[a-z]+$ ]] || [[ " ${CAP_VOCABULARY} " != *" ${tag} "* ]]; then
            echo "ERROR: ${verb} refused — unknown cap tag: ${tag} (allowed, one per --cap: ${CAP_VOCABULARY})"
            exit 1
          fi
          caps="${caps}${caps:+,}${tag}"
          shift 2
          ;;
        --pin)
          if [ "$verb" != "file-fix" ]; then
            echo "ERROR: ${verb} refused — argument not allowed: $1 (only ${allowed} may follow the two positionals)"
            exit 1
          fi
          pin=1
          shift
          ;;
        *)
          echo "ERROR: ${verb} refused — argument not allowed: $1 (only ${allowed} may follow the two positionals)"
          exit 1
          ;;
      esac
    done
    strict_check_title "$verb" "$title" || exit 1
    # --pin files a dependency pin bump: the `dependencies` label, and a title
    # in the `deps:` commit scope the pin story uses.
    if [ "$pin" = 1 ] && ! [[ "$title" =~ ^deps:\ [^[:space:]] ]]; then
      echo "ERROR: file-fix refused — --pin needs a title that starts with 'deps: ' and a subject after it"
      exit 1
    fi
    strict_stage_body "$verb" "$body_file" || exit 1
    body_copy="$STRICT_BODY_COPY"
    # Neither verb files a private draft: a marked body goes to file-private-fix.
    private_marker_refuse "$verb" "$body_copy" || exit 1
    # materialize-issue reads a `<!-- cap: ... -->` body marker when no --cap
    # is given and applies it as labels; a bad tag there fails the label call
    # after the issue exists. Tags come from --cap only.
    if LC_ALL=C grep -qiE -e '<!--[[:space:]]*cap[[:space:]]*:' -- "$body_copy"; then
      echo "ERROR: ${verb} refused — body contains a '<!-- cap: -->' marker; give tags with --cap <tag> instead"
      exit 1
    fi
    pp_script="${STRICT_SCRIPT_DIR}/lib/strict-protected-paths.py"
    if [ "$verb" = "file-fix" ]; then
      pp_rc=0
      pp_out=$(python3 -I "$pp_script" body-check "$body_copy" 2>&1) || pp_rc=$?
      if [ "$pp_rc" -eq 3 ]; then
        echo "ERROR: file-fix refused — body has a '## Protected Paths' section (the section that lets an owner run change protected paths)."
        echo "       File a protected-path unlock with file-fix-protected; protected-judge then judges it."
        exit 1
      elif [ "$pp_rc" -eq 4 ]; then
        echo "ERROR: file-fix refused — body has a NUL or another control character (only tab and line ends are allowed)"
        exit 1
      elif [ "$pp_rc" -ne 0 ]; then
        echo "ERROR: file-fix refused — could not check the body for a '## Protected Paths' section: ${pp_out}"
        exit 1
      fi
    else
      pp_rc=0
      pp_out=$(python3 -I "$pp_script" body-list "$body_copy" 2>&1) || pp_rc=$?
      if [ "$pp_rc" -eq 4 ]; then
        echo "ERROR: file-fix-protected refused — body has a NUL or another control character (only tab and line ends are allowed)"
        exit 1
      elif [ "$pp_rc" -ne 0 ]; then
        echo "ERROR: file-fix-protected refused — the '## Protected Paths' section is not a list of exact paths:"
        printf '%s\n' "$pp_out"
        exit 1
      fi
    fi
    unset GH_REPO GH_HOST GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN

    # Validation always runs, and a missing parser is a refusal here (the
    # validate-story-body subcommand alone treats that as a skip).
    if [ ! -f "$(cd "$(dirname "$0")" && pwd)/po-cycle-preflight.py" ]; then
      echo "ERROR: ${verb} refused — preflight parser not found, so the body cannot be validated"
      exit 1
    fi
    if ! VALIDATE_NO_OVERRIDE_HINT=1 bash "$0" validate-story-body "$body_copy" 0; then
      echo "ERROR: ${verb} aborted — body failed validation; nothing was created (${verb} has no override)."
      exit 1
    fi

    fix_args=("$title" "$body_copy")
    if [ -n "$caps" ]; then fix_args+=(--cap "$caps"); fi
    # Not exec: the EXIT trap removes the private copy afterwards.
    if ! fix_out=$(bash "$0" create-fix-issue "${fix_args[@]}"); then
      printf '%s\n' "$fix_out"
      exit 1
    fi
    printf '%s\n' "$fix_out"
    issue_num=$(printf '%s\n' "$fix_out" | grep -oE 'CREATED_ISSUE:[^:]+:#[0-9]+' | grep -oE '[0-9]+$' || true)
    if [ "$verb" = "file-fix-protected" ]; then
      if [ -z "$issue_num" ]; then
        echo "ERROR: file-fix-protected — the issue number could not be read from the create output, so the unlocked paths cannot be reported"
        exit 1
      fi
      while IFS= read -r p; do
        [ -n "$p" ] && echo "PROTECTED_PATHS:#${issue_num}:${p}"
      done <<< "$pp_out"
      # No approval record here: the owner start honours the section only
      # with this host's record (fsm/protected_approval.py), and the record is
      # written by an independent judge (protected-judge) or, as a manual
      # override, by a person (approve-protected).
      echo "PROTECTED_APPROVAL:#${issue_num}:pending: run pipeline-helper.sh protected-judge ${issue_num}"
    fi
    if [ "$pin" = 1 ]; then
      if [ -z "$issue_num" ] || ! gh api "repos/${REPO}/issues/${issue_num}/labels" \
          -f "labels[]=dependencies" >/dev/null; then
        echo "ERROR: file-fix — issue #${issue_num:-?} exists but the 'dependencies' label could not be applied"
        exit 1
      fi
    fi
    ;;

  file-private-fix)
    # Strict front door for a PRIVATE security fix (canon 2026-12-23: an
    # agent-found security fix is filed and built private). It files a private
    # project draft through `create-story 0 ... --defer` and makes no issue, so
    # the body and the title stay out of public view. The rules are those of
    # file-fix (autonomous refusal, title check, body from scratch, cap
    # vocabulary, no other flag, validation always on), plus:
    #   - the first line is exactly `<!-- private-security-draft -->`;
    #   - the body holds no `<!-- owner-flow -->` and no `<!-- owner-followup -->`
    #     (any case, any spacing): those route a draft to an owner or to the
    #     public publish path;
    #   - no `## Protected Paths` section (as file-fix).
    # The draft stays at status Draft: the preflight holds it with reason
    # private_security_draft. Only the founder's release (techlead
    # --release-private) makes it public, by filing a new body without the
    # marker. Messages here never print the body or the title.
    verb="$cmd"
    if [ $# -lt 2 ]; then
      echo "ERROR: ${verb} refused — needs <title> <body_file>"
      echo "Usage: file-private-fix <title> <body_file> [--cap <tag>]..."
      exit 1
    fi
    strict_refuse_autonomous "$verb" || exit 1
    title="$1"
    body_file="$2"
    shift 2
    caps=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --cap)
          if [ $# -lt 2 ]; then
            echo "ERROR: ${verb} refused — --cap needs one tag (allowed: ${CAP_VOCABULARY})"
            exit 1
          fi
          tag="$2"
          if ! [[ "$tag" =~ ^[a-z]+$ ]] || [[ " ${CAP_VOCABULARY} " != *" ${tag} "* ]]; then
            echo "ERROR: ${verb} refused — unknown cap tag: ${tag} (allowed, one per --cap: ${CAP_VOCABULARY})"
            exit 1
          fi
          caps="${caps}${caps:+,}${tag}"
          shift 2
          ;;
        *)
          echo "ERROR: ${verb} refused — argument not allowed: $1 (only --cap <tag> may follow the two positionals)"
          exit 1
          ;;
      esac
    done
    strict_check_title "$verb" "$title" || exit 1
    strict_stage_body "$verb" "$body_file" || exit 1
    body_copy="$STRICT_BODY_COPY"
    pm_rc=0
    python3 -I "${STRICT_SCRIPT_DIR}/lib/private-marker.py" private-fix "$body_copy" >/dev/null 2>&1 || pm_rc=$?
    case "$pm_rc" in
      0) ;;
      4) echo "ERROR: ${verb} refused — the first line of the body must be exactly: <!-- private-security-draft -->"; exit 1 ;;
      5) echo "ERROR: ${verb} refused — the body has an owner-flow or owner-followup marker (a private fix is not routed to an owner or to the publish path)"; exit 1 ;;
      *) echo "ERROR: ${verb} refused — the body could not be checked for its markers (fail closed)"; exit 1 ;;
    esac
    if LC_ALL=C grep -qiE -e '<!--[[:space:]]*cap[[:space:]]*:' -- "$body_copy"; then
      echo "ERROR: ${verb} refused — body contains a '<!-- cap: -->' marker; give tags with --cap <tag> instead"
      exit 1
    fi
    pp_script="${STRICT_SCRIPT_DIR}/lib/strict-protected-paths.py"
    pp_rc=0
    pp_out=$(python3 -I "$pp_script" body-check "$body_copy" 2>&1) || pp_rc=$?
    if [ "$pp_rc" -eq 3 ]; then
      echo "ERROR: ${verb} refused — body has a '## Protected Paths' section (the section that lets an owner run change protected paths)."
      exit 1
    elif [ "$pp_rc" -eq 4 ]; then
      echo "ERROR: ${verb} refused — body has a NUL or another control character (only tab and line ends are allowed)"
      exit 1
    elif [ "$pp_rc" -ne 0 ]; then
      echo "ERROR: ${verb} refused — could not check the body for a '## Protected Paths' section"
      exit 1
    fi
    unset GH_REPO GH_HOST GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN

    if [ ! -f "$(cd "$(dirname "$0")" && pwd)/po-cycle-preflight.py" ]; then
      echo "ERROR: ${verb} refused — preflight parser not found, so the body cannot be validated"
      exit 1
    fi
    if ! VALIDATE_NO_OVERRIDE_HINT=1 bash "$0" validate-story-body "$body_copy" 0; then
      echo "ERROR: ${verb} aborted — body failed validation; nothing was created (${verb} has no override)."
      exit 1
    fi

    pf_args=(0 "$title" "$body_copy" --defer)
    if [ -n "$caps" ]; then pf_args+=(--cap "$caps"); fi
    # Not exec: the EXIT trap removes the private copy afterwards. The create
    # output is printed only on success: on a failure it could hold the title.
    if ! pf_out=$(bash "$0" create-story "${pf_args[@]}" 2>&1); then
      # One line may be passed on: the id of a draft that exists without a
      # status, so a retry does not make a second one. Id only, no title.
      pf_half=$(printf '%s\n' "$pf_out" | grep -oE 'draft PVTI_[A-Za-z0-9_-]+ exists without a status' | head -1 || true)
      echo "ERROR: ${verb} — the private draft could not be created (create-story failed; its output is not shown, it can hold private text)"
      if [ -n "$pf_half" ]; then echo "$pf_half"; fi
      exit 1
    fi
    pf_id=$(printf '%s\n' "$pf_out" | grep -oE '^CREATED_DRAFT:[^[:space:]]+$' | tail -1 || true)
    if [ -z "$pf_id" ]; then
      echo "ERROR: ${verb} — the draft item id could not be read from the create output"
      exit 1
    fi
    echo "$pf_id"
    ;;

  file-adr)
    # File the issue that scripts/adr-publish.sh reads (README "ADR publish"):
    # a locked `internal` issue with one adr-publish block, filed by Reeve's
    # GitHub App. Not a story and not a fix: no `story` / `bug` label, no
    # project item, so no board status the Draft drain, the Tech Lead or the
    # owner start reads (the preflight also holds any item whose body holds an
    # adr-publish marker: reason adr_publish_issue). The block is checked
    # with adr_publish.py itself (parse_block, CLOSING_RE,
    # check_body_characters, then check_develop_target: the target rules
    # adr-publish.sh verify runs, read from develop) before the create, and
    # the filed issue is read back and checked with adr_publish.check_issue,
    # its title, its `internal` label and parse_block after. A failure after
    # the create names the issue to close: a rerun makes a second issue.
    if [ $# -ne 2 ]; then
      echo "ERROR: file-adr refused — takes exactly 2 arguments, got $#"
      echo "Usage: file-adr <title> <body_file>"
      exit 1
    fi
    # No rule names Reeve's container (it runs with CFGMS_AUTONOMOUS unset,
    # as file-fix needs): the refusal is the same as the other strict verbs.
    strict_refuse_autonomous file-adr || exit 1
    title="$1"
    body_file="$2"
    strict_check_title file-adr "$title" || exit 1
    strict_stage_body file-adr "$body_file" || exit 1
    body_copy="$STRICT_BODY_COPY"
    private_marker_refuse file-adr "$body_copy" || exit 1
    adr_check() {  # adr_check pre|post <args>: adr_publish.py rules, one import
      ADR_SCRIPTS="$STRICT_SCRIPT_DIR" python3 -I -c '
import os, sys
sys.dont_write_bytecode = True
sys.path.insert(0, os.environ["ADR_SCRIPTS"])
import adr_publish as ap
mode = sys.argv[1]
try:
    with open(sys.argv[2], "rb") as f:
        raw = f.read()
    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ap.Refusal("not_utf8", "the body is not valid UTF-8")
    if mode == "pre":
        # GitHub trims the title, so the read-back compare would fail after
        # the create
        if sys.argv[3] != sys.argv[3].strip():
            raise ap.Refusal("title_whitespace", "the issue title starts or ends with white space")
        if ap.CLOSING_RE.search(sys.argv[3]):
            raise ap.Refusal("title_closing_keyword", "the issue title holds a closing keyword")
        block = ap.parse_block(body)
        ap.check_body_characters(body)
        # the network reads come last: adr-publish.sh verify target rules
        ap.check_develop_target(block)
        print("ADR_BLOCK:%s:%s" % (block["path"], block["sha256"]))
    else:
        issue = ap.read_issue(int(sys.argv[3]))
        ap.check_issue(issue)
        live = issue.get("body")
        if not isinstance(live, str) or live.encode("utf-8") != raw:
            raise ap.Refusal("body_differs", "the filed body is not byte for byte the body file")
        if issue.get("title") != sys.argv[4]:
            raise ap.Refusal("title_differs", "the filed title is not the title given")
        labels = issue.get("labels")
        nodes = labels.get("nodes") if isinstance(labels, dict) else None
        if not isinstance(nodes, list) or "internal" not in [
                n.get("name") for n in nodes if isinstance(n, dict)]:
            raise ap.Refusal("internal_label_missing",
                             "the token may lack triage or push rights: GitHub drops the label without an error")
        block = ap.parse_block(live)
        print("ADR_CHECKED:#%s:%s:%s" % (sys.argv[3], block["path"], block["sha256"]))
except ap.Refusal as r:
    print("%s:%s %s" % (mode, r.reason, ap._clean(r.detail)))
    sys.exit(1)
' "$@"
    }
    # Before the first network call (the develop tree reads of the pre-check):
    # a caller's GH_HOST or GH_REPO must not point any call at another server
    # or repository.
    unset GH_REPO GH_HOST GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN
    if ! pre_out=$(adr_check pre "$body_copy" "$title" 2>&1); then
      echo "ERROR: file-adr refused — the adr-publish block check failed (nothing was created): ${pre_out}"
      exit 1
    fi

    # One REST call makes the issue with its `internal` label. The payload
    # is JSON from the private copy, so the body is sent byte for byte.
    payload=$(mktemp) || { echo "ERROR: file-adr — cannot make a temp file"; exit 1; }
    chmod 600 "$payload"
    trap 'strict_cleanup_copy; rm -f -- "$payload"' EXIT
    if ! python3 -I -c '
import json, sys
with open(sys.argv[2], "rb") as f:
    body = f.read().decode("utf-8")
with open(sys.argv[3], "w", encoding="utf-8") as out:
    json.dump({"title": sys.argv[1], "body": body, "labels": ["internal"]}, out)
' "$title" "$body_copy" "$payload"; then
      echo "ERROR: file-adr — could not build the request (nothing was created)"
      exit 1
    fi
    adr_find_next="find it in ${REPO} by its title (${title}) and close it before you file again: a rerun makes a second issue."
    if ! create_out=$(gh api --method POST "repos/${REPO}/issues" --input "$payload"); then
      # a timeout or a 5xx can come after GitHub made the issue
      echo "ERROR: file-adr — the issue create call failed for ${REPO}; the issue may exist UNLOCKED."
      echo "NEXT: ${adr_find_next}"
      exit 1
    fi
    # One field per line; an empty field is "-", so a missing node id cannot
    # shift the URL into its place.
    { read -r issue_num; read -r issue_node; read -r issue_url; } < <(printf '%s' "$create_out" | python3 -I -c '
import json, sys
d = json.load(sys.stdin)
print(int(d["number"]))
for k in ("node_id", "html_url"):
    v = d.get(k)
    print(v if isinstance(v, str) and v and not any(c.isspace() for c in v) else "-")
' 2>/dev/null) || true
    if ! [[ "${issue_num:-}" =~ ^[1-9][0-9]*$ ]]; then
      echo "ERROR: file-adr — the create output has no issue number; an issue may exist UNLOCKED."
      echo "NEXT: ${adr_find_next}"
      exit 1
    fi
    adr_close_next="close issue #${issue_num} before you file again: a rerun makes a second issue (${issue_url:--})."
    if [ -z "${issue_node:-}" ] || [ "$issue_node" = "-" ]; then
      echo "ERROR: file-adr — created #${issue_num} but the create output has no node id, so it cannot be locked. The issue exists UNLOCKED."
      echo "NEXT: ${adr_close_next}"
      exit 1
    fi
    adr_lock() {
      gh api graphql \
        -f query='mutation($l: ID!) { lockLockable(input: {lockableId: $l}) { clientMutationId } }' \
        -f l="$issue_node" >/dev/null
    }
    if ! adr_lock && ! { sleep 2; adr_lock; }; then
      echo "ERROR: file-adr — created #${issue_num} but could not lock it (2 attempts). The issue exists UNLOCKED: ${issue_url}"
      echo "NEXT: ${adr_close_next}"
      exit 1
    fi
    if ! post_out=$(adr_check post "$body_copy" "$issue_num" "$title" 2>&1); then
      echo "ERROR: file-adr — #${issue_num} exists but adr-publish.sh would refuse it: ${post_out}"
      echo "NEXT: ${adr_close_next}"
      exit 1
    fi
    echo "CREATED_ADR_ISSUE:${issue_num}:${issue_url}"
    printf '%s\n' "$post_out"
    ;;

  approve-protected|protected-status)
    # approve-protected writes this host's approval record of an issue's
    # `## Protected Paths` section (fsm/protected_approval.py); without it the
    # owner start honours nothing in the section. No settings allow rule may
    # cover it: a person answers a prompt. It takes the full body hash
    # (64 lowercase hex characters; a short prefix can be forced to collide)
    # that protected-status printed with the paths, and refuses when the
    # live body does not have that hash.
    # protected-status only reads.
    verb="$cmd"
    if [ "$verb" = "approve-protected" ]; then
      if [ $# -ne 2 ] || ! [[ "$1" =~ ^[1-9][0-9]{0,9}$ ]] || ! [[ "$2" =~ ^[0-9a-f]{64}$ ]]; then
        echo "ERROR: ${verb} refused — needs one issue number and the full body hash (64 lowercase hex characters)"
        echo "Usage: ${verb} <issue_num> <sha256>   (protected-status <issue_num> prints the hash and the paths)"
        exit 1
      fi
      pp_hash="$2"
      strict_refuse_autonomous "$verb" || exit 1
    elif [ $# -ne 1 ] || ! [[ "$1" =~ ^[1-9][0-9]{0,9}$ ]]; then
      echo "ERROR: ${verb} refused — needs exactly one issue number"
      echo "Usage: ${verb} <issue_num>"
      exit 1
    fi
    issue_num="$1"
    unset GH_REPO GH_HOST GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN
    pp_copy=$(mktemp) || { echo "ERROR: ${verb} — cannot make a private copy in the temp dir"; exit 1; }
    STRICT_BODY_COPY="$pp_copy"
    trap strict_cleanup_copy EXIT
    chmod 600 "$pp_copy"
    if ! gh issue view "$issue_num" --repo "$REPO" --json title,body > "$pp_copy"; then
      echo "ERROR: ${verb} — could not read the body of ${REPO}#${issue_num}"
      exit 1
    fi
    pa_script="${STRICT_SCRIPT_DIR}/lib/protected-approval.py"
    if [ "$verb" = "protected-status" ]; then
      rc=0
      python3 -I "$pa_script" status "$REPO" "$issue_num" "$pp_copy" || rc=$?
      exit "$rc"
    fi
    rc=0
    pa_out=$(python3 -I "$pa_script" write "$REPO" "$issue_num" "$pp_copy" "$pp_hash" 2>&1) || rc=$?
    if [ "$rc" -eq 5 ]; then
      printf '%s\n' "$pa_out"
      echo "ERROR: approve-protected refused — the body of #${issue_num} does not match hash ${pp_hash}; nothing was approved. Run protected-status ${issue_num} and check the body again."
      exit 1
    elif [ "$rc" -eq 4 ]; then
      echo "ERROR: approve-protected refused — the body of #${issue_num} has a NUL or another control character (only tab and line ends are allowed); nothing was approved"
      exit 1
    elif [ "$rc" -eq 3 ]; then
      echo "ERROR: approve-protected refused — the '## Protected Paths' section of #${issue_num} is not a list of exact paths; nothing was approved:"
      printf '%s\n' "$pa_out"
      exit 1
    elif [ "$rc" -ne 0 ]; then
      printf '%s\n' "$pa_out"
      echo "ERROR: approve-protected — the approval record of #${issue_num} could not be written"
      exit 1
    fi
    printf '%s\n' "$pa_out"
    strict_container_note
    ;;

  protected-judge)
    # Starts one fresh, independent judge session (lib/protected-judge.py,
    # through the FSM agent-session launcher) on the live body of an issue
    # with a `## Protected Paths` section. Only its exact JUDGE_APPROVE writes
    # this host's approval record, through the same writer as
    # approve-protected, bound to the hash of the body the judge saw. A person is not asked; every
    # verdict goes to ~/.local/state/cfgms/protected-judge.log for review.
    if [ $# -ne 1 ] || ! [[ "$1" =~ ^[1-9][0-9]{0,9}$ ]]; then
      echo "ERROR: protected-judge refused — needs exactly one issue number"
      echo "Usage: protected-judge <issue_num>"
      exit 1
    fi
    strict_refuse_autonomous protected-judge || exit 1
    if [ -e /.dockerenv ] || [ -e /run/.containerenv ]; then
      echo "ERROR: protected-judge refused — this runs inside a container: an approval record written here never reaches the host. Run it on the host that runs the owner."
      exit 1
    fi
    issue_num="$1"
    unset GH_REPO GH_HOST GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN
    pp_copy=$(mktemp) || { echo "ERROR: protected-judge — cannot make a private copy in the temp dir"; exit 1; }
    STRICT_BODY_COPY="$pp_copy"
    trap strict_cleanup_copy EXIT
    chmod 600 "$pp_copy"
    if ! gh issue view "$issue_num" --repo "$REPO" --json title,body > "$pp_copy"; then
      echo "ERROR: protected-judge — could not read the body of ${REPO}#${issue_num}"
      exit 1
    fi
    rc=0
    python3 -I "${STRICT_SCRIPT_DIR}/lib/protected-judge.py" run "$REPO" "$issue_num" "$pp_copy" || rc=$?
    exit "$rc"
    ;;

  # ── Lock maintenance (run from the PO cron) ──────────────────────

  lock-sweep)
    # Idempotent backstop: lock + `internal`-tag pipeline PRs (which have no single
    # creation chokepoint), and re-lock any unlocked `internal` issue (covers the
    # create->lock race in materialize/create-epic). Locked items take no external
    # comments — the injection surface stays closed.
    # A slice PR of an owner-run epic (feature/epic-<N>-slice-<n>) is taken too,
    # but only from an internal author: a branch in this repository (not a
    # fork) whose author has push, maintain or admin permission. The name
    # alone is not proof, as in the preflight (SLICE_BRANCH_RE + is_external).
    python3 - "$REPO" "$STRICT_SCRIPT_DIR" <<'PYEOF'
import json, os, re, subprocess, sys

repo = sys.argv[1]
owner, name = repo.split('/')
sys.path.insert(0, sys.argv[2])
import keyed_branch  # the one rule for the name of a keyed slice

# Reads are batched: one paginated GraphQL query for open PRs and one for open
# `internal` issues, each giving `locked` and labels. A cycle in which nothing
# changed costs a few calls, not one call per item: GitHub's secondary (burst)
# limit counts calls in a short window, whatever points are left.
MAX_PAGES = 20
# A rate-limit answer (primary or secondary) stops the sweep at once, with no
# retry. Exit 75 (EX_TEMPFAIL): nothing was unlocked or marked locked; the next
# cycle takes what this one did not reach.
RATE_LIMIT_EXIT = 75
RATE_LIMIT_RE = re.compile(r'rate.?limit|abuse|secondary rate|HTTP 429|retry-after', re.I)


def check_rate_limit(r):
    hit = bool(RATE_LIMIT_RE.search(r.stderr or ''))
    if not hit and r.stdout and '"errors"' in r.stdout:
        try:
            errs = (json.loads(r.stdout) or {}).get('errors') or []
        except (ValueError, AttributeError):
            errs = []
        hit = any(isinstance(e, dict) and (str(e.get('type', '')).upper().startswith('RATE_LIMIT')
                                           or RATE_LIMIT_RE.search(str(e.get('message', ''))))
                  for e in errs)
    if hit:
        print((r.stderr or '').strip(), file=sys.stderr)
        print('LOCK_SWEEP_ABORTED:rate_limited')
        sys.exit(RATE_LIMIT_EXIT)


def gh(args):
    r = subprocess.run(['gh'] + args, capture_output=True, text=True)
    check_rate_limit(r)
    return r


def gh_json(args, partial_ok=False):
    """JSON from gh, or None on an error. partial_ok: a GraphQL answer with
    errors for some aliases still gives the data it has."""
    r = gh(args)
    if r.returncode != 0:
        print(r.stderr.strip(), file=sys.stderr)
        if not partial_ok:
            return None
    try:
        return json.loads(r.stdout) if r.stdout.strip() else None
    except ValueError:
        return None


def graphql(query, partial_ok=False, **vars):
    args = ['api', 'graphql', '-f', f'query={query}']
    # -f sends a string as it is; -F would turn a value such as "123" or
    # "true" into a number or a boolean. Only ints go through -F.
    for k, v in vars.items():
        args += ['-F' if isinstance(v, int) else '-f', f'{k}={v}']
    return gh_json(args, partial_ok=partial_ok)


def lock(node_id):
    graphql('mutation($l:ID!){lockLockable(input:{lockableId:$l}){clientMutationId}}', l=node_id)


def label_names(node):
    return [l['name'] for l in ((node.get('labels') or {}).get('nodes') or [])
            if l and l.get('name')]


def read_all(conn, filter_by, fields, label):
    """All open nodes of repository.<conn>, page by page. A failed page ends
    the read with LOCK_SWEEP_PARTIAL:<label>; the items already read are
    still handled, and items on pages not read are taken on a later cycle."""
    nodes, cursor = [], None
    for _ in range(MAX_PAGES):
        decl = ',$c:String!' if cursor else ''
        after = ',after:$c' if cursor else ''
        q = (f'query($o:String!,$n:String!{decl}){{repository(owner:$o,name:$n){{'
             f'{conn}(states:OPEN,first:100{after}{filter_by}){{'
             f'pageInfo{{hasNextPage endCursor}} nodes{{{fields}}}}}}}}}')
        extra = {'c': cursor} if cursor else {}
        res = graphql(q, o=owner, n=name, **extra)
        page = (((res or {}).get('data') or {}).get('repository') or {}).get(conn)
        if not page:
            print(f'LOCK_SWEEP_PARTIAL:{label}')
            break
        nodes += [n for n in (page.get('nodes') or []) if n]
        info = page.get('pageInfo') or {}
        if not info.get('hasNextPage') or not info.get('endCursor'):
            break
        cursor = info['endCursor']
    return nodes


locked_count = 0

SLICE_BRANCH_RE = re.compile(r'feature/epic-([1-9][0-9]*)-slice-[1-9][0-9]*')
# The legacy `permission` field of "Get repository permissions for a user" is
# admin, write, read or none (maintain is given as write, triage as read).
# admin and write can push.
TRUSTED_PERMS = ('admin', 'write')
_perms = {}


def internal_author(pr):
    """A PR from a branch of this repository whose author can push to it.
    Any answer that is not a clear yes is a no."""
    if pr.get('isCrossRepository') is not False:
        return False
    author = pr.get('author') or {}
    # A Bot or a Mannequin author is never internal; a Bot's login is its bare
    # app slug, which could match a user's login in the permission lookup.
    if author.get('__typename') != 'User':
        return False
    login = (author.get('login') or '').strip()
    if not login:
        return False
    if login not in _perms:
        r = gh(['api', f'repos/{repo}/collaborators/{login}/permission', '--jq', '.permission'])
        _perms[login] = r.stdout.strip() if r.returncode == 0 else ''
    return _perms[login] in TRUSTED_PERMS


# Read first: open PRs and open `internal` issues, with `locked` and labels.
# Only `locked: true` counts as locked; a missing value is unlocked (locking
# is idempotent), so a read gap never skips a lock.
prs = read_all('pullRequests', '',
               'number id headRefName isCrossRepository locked author{__typename login} '
               'labels(first:100){nodes{name}}', 'prs')
issues = read_all('issues', ',filterBy:{labels:["internal"]}',
                  'number id locked labels(first:100){nodes{name}}', 'issues')
issue_labels = {str(i['number']): label_names(i) for i in issues if 'number' in i}

# 1. Open pipeline PRs (feature/story-*, feature/item-*, and a slice of an
#    owner-run epic from an internal author): lock + internal label.
work = []
for pr in prs:
    head = pr.get('headRefName') or ''
    slice_m = SLICE_BRANCH_RE.fullmatch(head)
    keyed = keyed_branch.exact(head)
    if keyed_branch.near_miss(head):
        # the keyed name space, but not the exact form: held, never taken
        print(f"LOCK_SKIPPED_PR:#{pr['number']} (keyed_slice_branch)")
        continue
    if keyed:
        # a slice of a private run: locked and labelled `internal` like a public
        # slice, but only from an internal author (the name alone is no proof)
        if not internal_author(pr):
            print(f"LOCK_SKIPPED_PR:#{pr['number']} (keyed slice branch name, author not internal)")
            continue
    elif slice_m:
        if not internal_author(pr):
            print(f"LOCK_SKIPPED_PR:#{pr['number']} (slice branch name, author not internal)")
            continue
    elif not head.startswith(('feature/story-', 'feature/item-')):
        continue
    # Carry the linked story's cap:* capability tags onto the PR (issue -> PR).
    # feature/story-<N> branches key on the story issue number; feature/item-*
    # branches have no issue to read from, so cap carry only applies to story-*.
    # A slice carries the tags of its epic.
    m = slice_m or re.match(r'feature/story-(\d+)', head)
    work.append((pr, str(int(m.group(1))) if m else None))

# Labels of a linked issue that is not an open `internal` issue (read above):
# one aliased query per 50 issues. A failed alias = no cap carry this cycle.
# A number above GraphQL's Int range (2^31-1) is no issue and would fail the
# whole query, so it is left out (that PR gets no cap carry).
GRAPHQL_INT_MAX = 2147483647
need = sorted({n for _, n in work
               if n and n not in issue_labels and int(n) <= GRAPHQL_INT_MAX}, key=int)
for i in range(0, len(need), 50):
    chunk = need[i:i + 50]
    q = ('query($o:String!,$n:String!){repository(owner:$o,name:$n){'
         + ' '.join(f'i{n}:issue(number:{int(n)}){{labels(first:100){{nodes{{name}}}}}}'
                    for n in chunk)
         + '}}')
    res = graphql(q, partial_ok=True, o=owner, n=name)
    repo_data = ((res or {}).get('data') or {}).get('repository') or {}
    for n in chunk:
        node = repo_data.get(f'i{n}')
        if node:
            issue_labels[n] = label_names(node)

for pr, linked in work:
    labels = label_names(pr)
    if 'internal' not in labels:
        gh(['pr', 'edit', str(pr['number']), '--repo', repo, '--add-label', 'internal'])
    if linked:
        iss_caps = [l for l in issue_labels.get(linked, []) if l.startswith('cap:')]
        missing = [c for c in iss_caps if c not in labels]
        if missing:
            gh(['pr', 'edit', str(pr['number']), '--repo', repo, '--add-label', ','.join(missing)])
    if pr.get('locked') is not True:
        lock(pr['id'])
        locked_count += 1
        print(f"LOCKED_PR:#{pr['number']}")

# 2. Open `internal` issues that are unlocked: re-lock.
for iss in issues:
    if iss.get('locked') is not True:
        lock(iss['id'])
        locked_count += 1
        print(f"LOCKED_ISSUE:#{iss['number']}")

print(f"LOCK_SWEEP_DONE:{locked_count}")
PYEOF
    ;;

  # ── Distributed leases (multi-host cron coordination) ────────────────
  #
  # The pipeline can run `/orc` on more than one host concurrently. To keep
  # two hosts from dispatching the same work unit, every collision-prone action
  # (dev dispatch, PR review/fix/resolve, epic decompose, pin refresh, sweep)
  # acquires a lease keyed on the work unit BEFORE acting.
  #
  # The lease is a git ref under refs/cfgms-lease/<key>. Creating a ref is the
  # ONE server-atomic operation GitHub exposes — POST git/refs returns 422 if the
  # ref already exists — so exactly one racing host wins regardless of how many
  # attempt it. No host-local state is involved: the lock lives in GitHub, so
  # every host sees it. The ref points at an orphan commit whose message encodes
  # holder + acquired + exp epochs; a held lease past its exp is reclaimable
  # (covers a host that died holding it). Reclaim (PATCH ref --force) is the only
  # non-atomic step, but it is bounded to crash recovery, not steady state.
  #
  # Lifetimes:
  #  - Container ops (dev/review/fix/resolve): the launching host acquires, passes
  #    CFGMS_LEASE_KEY into the container, and the container's entrypoint releases
  #    on exit. Crash backstop = TTL reclaim.
  #  - Inline ops (decompose/pin/sweep/rebase): the host acquires, runs in-session,
  #    releases in a trap. Short TTL.

  lease-acquire)
    # lease-acquire <key> [ttl_seconds]
    # ACQUIRED:<key>:<holder>:exp=<exp>   (rc 0) — you now hold it
    # RECLAIMED:<key>:<holder> (was <prev>) (rc 0) — prior holder's lease expired
    # HELD:<key>:<holder>:exp=<exp>       (rc 1) — someone else holds a live lease
    # ACQUIRE_ERROR:<key>:<detail>        (rc 2) — API/transport failure
    key=$(printf '%s' "${1:?Usage: lease-acquire <key> [ttl_seconds]}" | tr -c 'A-Za-z0-9._-' '-')
    ttl="${2:-3600}"
    # A lease is a ref in the public repository: no item ID and no number of
    # the private range in its name (fsm/workkey.py lease_key_refused). An
    # item-keyed start uses workkey.py item-lease; a private run `w-<T>`.
    # Release, renew and status still take such a key (a lease made before
    # this rule ends normally).
    if why=$(private_lease_key_refused "$key"); then
      echo "ACQUIRE_REFUSED:${why}"
      exit 3
    fi
    owner="${REPO%%/*}"; name="${REPO##*/}"
    holder="${CFGMS_HOST_ID:-$(hostname 2>/dev/null || echo unknown)}"
    now=$(date +%s); exp=$(( now + ttl ))
    empty_tree="4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    msg="cfgms-lease key=${key} holder=${holder} acquired=${now} exp=${exp}"

    commit_sha=$(gh api -X POST "repos/${owner}/${name}/git/commits" \
      -f message="$msg" -f tree="$empty_tree" --jq '.sha' 2>/dev/null || true)
    if [ -z "$commit_sha" ]; then
      echo "ACQUIRE_ERROR:${key}:could not create lease commit object"
      exit 2
    fi

    err_file=$(mktemp)
    if gh api -X POST "repos/${owner}/${name}/git/refs" \
        -f ref="refs/cfgms-lease/${key}" -f sha="$commit_sha" >/dev/null 2>"$err_file"; then
      rm -f "$err_file"
      echo "ACQUIRED:${key}:${holder}:exp=${exp}"
      exit 0
    fi

    # createRef failed — distinguish "already exists" (contention) from real errors.
    if ! grep -qi "already exists" "$err_file"; then
      detail=$(tr -d '\n' < "$err_file" | cut -c1-200); rm -f "$err_file"
      echo "ACQUIRE_ERROR:${key}:${detail}"
      exit 2
    fi
    rm -f "$err_file"

    # Held — inspect the incumbent for staleness.
    cur_sha=$(gh api "repos/${owner}/${name}/git/ref/cfgms-lease/${key}" --jq '.object.sha' 2>/dev/null || true)
    cur_msg=""
    [ -n "$cur_sha" ] && cur_msg=$(gh api "repos/${owner}/${name}/git/commits/${cur_sha}" --jq '.message' 2>/dev/null || true)
    cur_exp=$(printf '%s' "$cur_msg" | grep -oE 'exp=[0-9]+' | head -1 | cut -d= -f2)
    cur_holder=$(printf '%s' "$cur_msg" | grep -oE 'holder=[^ ]+' | head -1 | cut -d= -f2)
    cur_holder="${cur_holder:-unknown}"

    if [ -n "$cur_exp" ] && [ "$now" -gt "$cur_exp" ]; then
      # Stale — reclaim by force-pointing the ref at our fresh commit.
      if gh api -X PATCH "repos/${owner}/${name}/git/refs/cfgms-lease/${key}" \
          -f sha="$commit_sha" -F force=true >/dev/null 2>&1; then
        echo "RECLAIMED:${key}:${holder} (was ${cur_holder}, expired)"
        exit 0
      fi
      echo "ACQUIRE_ERROR:${key}:reclaim of expired lease (holder ${cur_holder}) failed"
      exit 2
    fi
    echo "HELD:${key}:${cur_holder}:exp=${cur_exp:-unknown}"
    exit 1
    ;;

  lease-release)
    # lease-release <key>  →  RELEASED:<key> (idempotent; FREE if already gone)
    key=$(printf '%s' "${1:?Usage: lease-release <key>}" | tr -c 'A-Za-z0-9._-' '-')
    owner="${REPO%%/*}"; name="${REPO##*/}"
    if gh api -X DELETE "repos/${owner}/${name}/git/refs/cfgms-lease/${key}" >/dev/null 2>&1; then
      echo "RELEASED:${key}"
    else
      # 404/422 → ref already absent; any other error is non-fatal for a release.
      echo "FREE:${key}"
    fi
    exit 0
    ;;

  lease-renew)
    # lease-renew <key> [ttl_seconds]  -- extend a lease this host holds.
    # RENEWED:<key>:<holder>:exp=<exp>    (rc 0)
    # NOT_HOLDER:<key>:<current holder>   (rc 1) -- free, or held by someone else
    # RENEW_ERROR:<key>:<detail>          (rc 2)
    # The new lease commit has the current one as its parent and the ref is
    # moved with force=false, so the update is a compare-and-swap: it fails if
    # another host reclaimed the ref in between.
    key=$(printf '%s' "${1:?Usage: lease-renew <key> [ttl_seconds]}" | tr -c 'A-Za-z0-9._-' '-')
    ttl="${2:-3600}"
    owner="${REPO%%/*}"; name="${REPO##*/}"
    holder="${CFGMS_HOST_ID:-$(hostname 2>/dev/null || echo unknown)}"
    if ! cur_sha=$(gh api "repos/${owner}/${name}/git/ref/cfgms-lease/${key}" --jq '.object.sha' 2>/dev/null); then
      cur_sha=""
    fi
    if [ -z "$cur_sha" ]; then echo "NOT_HOLDER:${key}:none"; exit 1; fi
    cur_msg=$(gh api "repos/${owner}/${name}/git/commits/${cur_sha}" --jq '.message' 2>/dev/null || true)
    cur_holder=$(printf '%s' "$cur_msg" | grep -oE 'holder=[^ ]+' | head -1 | cut -d= -f2)
    if [ "${cur_holder:-}" != "$holder" ]; then
      echo "NOT_HOLDER:${key}:${cur_holder:-unknown}"; exit 1
    fi
    now=$(date +%s); exp=$(( now + ttl ))
    empty_tree="4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    msg="cfgms-lease key=${key} holder=${holder} acquired=${now} exp=${exp}"
    commit_sha=$(gh api -X POST "repos/${owner}/${name}/git/commits" \
      -f message="$msg" -f tree="$empty_tree" -f "parents[]=${cur_sha}" --jq '.sha' 2>/dev/null || true)
    if [ -z "$commit_sha" ]; then
      echo "RENEW_ERROR:${key}:could not create lease commit object"; exit 2
    fi
    if gh api -X PATCH "repos/${owner}/${name}/git/refs/cfgms-lease/${key}" \
        -f sha="$commit_sha" -F force=false >/dev/null 2>&1; then
      echo "RENEWED:${key}:${holder}:exp=${exp}"; exit 0
    fi
    now_sha=$(gh api "repos/${owner}/${name}/git/ref/cfgms-lease/${key}" --jq '.object.sha' 2>/dev/null || true)
    if [ "$now_sha" != "$cur_sha" ]; then
      echo "NOT_HOLDER:${key}:moved"; exit 1
    fi
    echo "RENEW_ERROR:${key}:ref update failed"; exit 2
    ;;

  lease-status)
    # lease-status <key>  →  HELD:<key>:<holder>:exp=<exp>:expired=<bool> (rc0)
    #                      | FREE:<key> (rc0, only on a confirmed HTTP 404 for the ref)
    #                      | LEASE_STATUS_ERROR:<key>:<reason> (rc2, the ref could not be read)
    key=$(printf '%s' "${1:?Usage: lease-status <key>}" | tr -c 'A-Za-z0-9._-' '-')
    owner="${REPO%%/*}"; name="${REPO##*/}"
    # FREE is decided from the HTTP status, never from empty output: gh api writes
    # the error body to stdout, ignores --jq on error and prints
    # "gh: <message> (HTTP <code>)" on stderr. Any failure that is not a 404
    # (5xx, rate limit, transport) means "not known", not "free" (Issue #154).
    err_file=$(mktemp) || { echo "LEASE_STATUS_ERROR:${key}:no_temp_file"; exit 2; }
    ls_rc=0
    cur_sha=$(gh api "repos/${owner}/${name}/git/ref/cfgms-lease/${key}" --jq '.object.sha' 2>"$err_file") || ls_rc=$?
    ls_err=$(tr '\n' ' ' < "$err_file"); rm -f "$err_file"
    if [ "$ls_rc" -ne 0 ]; then
      ls_http=$(printf '%s' "$ls_err" | grep -oE 'HTTP [0-9]{3}' | tail -1 | cut -d' ' -f2 || true)
      case "$ls_http" in
        404) echo "FREE:${key}"; exit 0 ;;
        429) ls_reason="rate_limited" ;;
        403) if printf '%s' "$ls_err" | grep -qi 'rate limit'; then ls_reason="rate_limited"; else ls_reason="http_403"; fi ;;
        "") ls_reason="transport" ;;
        *) ls_reason="http_${ls_http}" ;;
      esac
      echo "LEASE_STATUS_ERROR:${key}:${ls_reason}"; exit 2
    fi
    if ! printf '%s' "$cur_sha" | grep -qxE '[0-9a-f]{40}([0-9a-f]{24})?'; then
      echo "LEASE_STATUS_ERROR:${key}:unparseable"; exit 2
    fi
    cur_msg=$(gh api "repos/${owner}/${name}/git/commits/${cur_sha}" --jq '.message' 2>/dev/null) || {
      # The ref exists, so the lease is not free; who holds it is not known.
      echo "LEASE_STATUS_ERROR:${key}:commit_unreadable"; exit 2; }
    cur_exp=$(printf '%s' "$cur_msg" | grep -oE 'exp=[0-9]+' | head -1 | cut -d= -f2 || true)
    cur_holder=$(printf '%s' "$cur_msg" | grep -oE 'holder=[^ ]+' | head -1 | cut -d= -f2 || true)
    now=$(date +%s); expired=false
    [ -n "$cur_exp" ] && [ "$now" -gt "$cur_exp" ] && expired=true
    echo "HELD:${key}:${cur_holder:-unknown}:exp=${cur_exp:-unknown}:expired=${expired}"
    exit 0
    ;;

  lease-list)
    # lease-list  →  one TSV line per live lease ref: <key>\t<holder>\t<exp>\t<expired>
    # Exits 1 with LEASE_LIST_FAILED on stderr when the ref list cannot be
    # read: "no lease" and "not known" must not look the same to a caller
    # that counts leases (the preflight's owner limit).
    owner="${REPO%%/*}"; name="${REPO##*/}"
    now=$(date +%s)
    # Pure bash + local jq (Issue #3686), mirroring lease-status above: native
    # Windows Python's subprocess module can't exec the test harness's fake
    # `gh` (an extensionless shebang script) — it silently falls through PATH
    # to a real installed gh.exe instead of erroring, defeating
    # PATH-interception test mocks. Piping through the system `jq` binary
    # directly (not `gh api --jq`) avoids spawning a second process per ref,
    # so there is nothing here for that failure mode to attach to.
    if ! refs_json=$(gh api "repos/${owner}/${name}/git/matching-refs/cfgms-lease/" 2>/dev/null) \
       || ! printf '%s' "$refs_json" | jq -e 'type == "array"' >/dev/null 2>&1; then
      echo "LEASE_LIST_FAILED:matching-refs" >&2
      exit 1
    fi
    while IFS=$'\t' read -r ref sha; do
      [ -n "$ref" ] || continue
      key="${ref#refs/cfgms-lease/}"
      msg=""
      if [ -n "$sha" ]; then
        msg=$(gh api "repos/${owner}/${name}/git/commits/${sha}" --jq '.message' 2>/dev/null || true)
      fi
      exp=$(printf '%s' "$msg" | grep -oE 'exp=[0-9]+' | head -1 | cut -d= -f2)
      holder=$(printf '%s' "$msg" | grep -oE 'holder=[^ ]+' | head -1 | cut -d= -f2)
      expired=false
      [ -n "$exp" ] && [ "$now" -gt "$exp" ] && expired=true
      printf '%s\t%s\t%s\t%s\n' "$key" "$holder" "$exp" "$expired"
    done < <(printf '%s' "$refs_json" | jq -r '.[] | "\(.ref)\t\(.object.sha // "")"' 2>/dev/null | tr -d '\r' || true)
    exit 0
    ;;

  lease-gc)
    # lease-gc  →  delete every expired lease ref. Safe to run every cycle.
    # Belt-and-suspenders alongside acquire-time reclaim: keeps refs/cfgms-lease/
    # tidy when a crashed holder's work is picked up by status/stalled recovery
    # rather than by a direct re-acquire of the same key.
    # LIVENESS GUARD: a lease may expire while its holder is still working —
    # observed repeatedly with fix containers running 2h35m against a 1h PR TTL
    # and dev containers past 3h. Deleting the ref then leaves live work with no
    # interlock, so a second host can claim a PR that is actively being worked.
    # Agent containers carry a `pr=<N>` label, so a `pr-<N>` lease maps directly
    # to its holder; skip GC while that container is alive. Falls through to
    # plain TTL behaviour where docker is absent (GC may run off-host).
    owner="${REPO%%/*}"; name="${REPO##*/}"
    have_docker=false
    command -v "$CFGMS_CONTAINER_RUNTIME" >/dev/null 2>&1 && docker info >/dev/null 2>&1 && have_docker=true
    gced=0; skipped=0
    while IFS=$'\t' read -r key holder exp expired; do
      [ "$expired" = "True" ] || [ "$expired" = "true" ] || continue
      if [ "$have_docker" = true ] && [[ "$key" =~ ^pr-([0-9]+)$ ]]; then
        pr_num="${BASH_REMATCH[1]}"
        if [ -n "$(docker ps -q --filter "label=cfg-agent=true" --filter "label=pr=${pr_num}" 2>/dev/null)" ]; then
          echo "GC_SKIPPED:${key} (expired but holder container still running)"
          skipped=$(( skipped + 1 ))
          continue
        fi
      fi
      if gh api -X DELETE "repos/${owner}/${name}/git/refs/cfgms-lease/${key}" >/dev/null 2>&1; then
        echo "GC_RELEASED:${key} (was ${holder:-unknown}, expired)"
        gced=$(( gced + 1 ))
      fi
    done < <(bash "$0" lease-list)
    echo "LEASE_GC_DONE:${gced} LEASE_GC_SKIPPED:${skipped}"
    exit 0
    ;;

  secret-check)
    # secret-check  →  reads text on stdin and checks it against
    # STRICT_SECRET_RULES (strict_secret_rule_hit). SECRET_RULE:<name> (exit 1)
    # on a match, SECRET_CLEAN (exit 0) on none, SECRET_CHECK_FAILED:<why>
    # (exit 2) when it cannot check. Never prints the matched text.
    [ "${#STRICT_SECRET_RULES[@]}" -gt 0 ] || { echo "SECRET_CHECK_FAILED:no_rules"; exit 2; }
    sc_copy=$(mktemp) || { echo "SECRET_CHECK_FAILED:mktemp"; exit 2; }
    STRICT_BODY_COPY="$sc_copy"
    trap strict_cleanup_copy EXIT
    chmod 600 "$sc_copy"
    cat > "$sc_copy" || { echo "SECRET_CHECK_FAILED:read"; exit 2; }
    sc_rc=0
    sc_name=$(strict_secret_rule_hit "$sc_copy") || sc_rc=$?
    case "$sc_rc" in
      0) echo "SECRET_RULE:${sc_name}"; exit 1 ;;
      1) echo "SECRET_CLEAN"; exit 0 ;;
      *) echo "SECRET_CHECK_FAILED:grep"; exit 2 ;;
    esac
    ;;

  gh-usage)
    # gh-usage snapshot | report [--since <N>m|<N>h]  →  scripts/gh_usage.py
    # (the host usage log, cfgms-tooling #172).
    case "${1:-}" in
      snapshot|report) ;;
      *) echo "Usage: gh-usage snapshot | report [--since <N>m|<N>h]"; exit 2 ;;
    esac
    exec python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/gh_usage.py" "$@"
    ;;

  _test-secret-rules)
    # Hidden test hook (scripts/tests/test-audit-close.py): the rule list as
    # bash expands it, one rule per line.
    printf '%s\n' "${STRICT_SECRET_RULES[@]}"
    ;;

  *)
    echo "Unknown command: $cmd"
    usage
    ;;
esac
