#!/usr/bin/env python3
"""Copy an approved ADR from a Reeve issue to cfgms `docs/`, and check the copy.

The founder approves an ADR's text in a conversation with Reeve. Reeve puts
that text, word for word, in a cfgms issue, in one marked block that names the
target path (the format is in README.md, "ADR publish block"). This script,
run on the host by the /orc cycle (`po-act.sh adr-publish-sweep`) or by a
person, copies the text to that path byte for byte and opens the pull request. No agent writes or changes the text. The pull request
is class approval (no_story_class.py: an ADR): a person reads and merges it.

Command line (scripts/adr-publish.sh runs this file):

  adr_publish.py <issue>
      Publish. Refused when CFGMS_AUTONOMOUS is set (not empty/0/false/no):
      an agent container must not run it; the /orc host cycle (variable
      unset) runs it through `po-act.sh adr-publish-sweep`. Reads the issue with gh and refuses unless
        - the issue author is Reeve's GitHub App (GraphQL author: Bot
          `cfg-reeve`), and the last editor of the body and every entry of
          the body's edit history are that App too (a person or another
          account that edited the body even once: refused);
        - the issue is locked;
        - the body holds exactly one well-formed block;
        - the path is `docs/architecture/decisions/NNN-<slug>.md` (ASCII,
          lowercase slug words joined by `-`, no `..`), the first line of
          the text is `# ADR-NNN: <title>` with the same NNN, and the title
          holds no GitHub closing keyword (CLOSING_RE);
        - the text is valid UTF-8 with no control character other than tab
          and line feed (so no CR) and no character of the classes Cf, Zl,
          Zp, Co, Cn or Cs.
      Then it makes a fresh clone of cfg-is/cfgms at develop in a temporary
      folder (`gh repo clone`), and refuses when the path exists (unless the
      start marker says `replace`, then it must exist as a regular file) or
      another ADR has the same number, or a folder on the way is not a real
      folder. It writes the text byte for byte (no link followed), commits
      `docs: add ADR NNN <title> (Issue #N)` with `Refs #N` in the body, as
      the account gh acts as (author and committer, its noreply address),
      pushes branch `adr/issue-<N>` (never forced) and opens a pull request
      to develop whose body states the text's sha256.
      The CFGMS_AUTONOMOUS refusal is advisory (agents hold the same token);
      the control is the founder's release of the class-approval PR.
      Idempotent: when a pull request from `adr/issue-<N>` of cfg-is/cfgms
      exists (any state; a PR from a fork's branch of that name does not
      count) or the branch exists on GitHub, it prints that and changes
      nothing.

      The body says `Refs #N`, never a closing keyword: GitHub links a
      closing keyword in the body or a commit message, and a pull request
      that closes an issue takes the story path in review-pr and enqueue,
      where an agent's PASS enqueues it. With no closing reference it stays
      a no-story pull request of class approval: a person's release.

  adr_publish.py verify <pr> [--head <sha>]
      The check that the pull request's text equals the issue's text. Read
      only; allowed when CFGMS_AUTONOMOUS is set (review-pr runs it on the
      host). Passes only when the pull request's head is `adr/issue-<N>` in
      cfg-is/cfgms (not a fork), its base is develop, it has no closing issue
      reference; it has exactly one commit, the head, whose author and
      committer are the account gh acts as, whose message has no closing
      keyword and whose one parent is the merge base; it changes exactly one
      file, the block's path (status `added`, or `modified` for `replace`;
      no rename); on develop no other ADR has the number and the path is
      absent (present for `replace`); at the head, read from the git trees
      API (no link followed), every folder on the way is a real folder and
      the path is a regular file (mode 100644) whose blob equals the block's
      text; and issue N passes the same author, editor, lock and block rules
      as publish. With --head, the pull request's head must be that commit.
      Prints one line: `ADR_VERIFY:PASS issue=#N path=<path> sha256=<hex>
      head=<sha>` (exit 0) or `ADR_VERIFY:FAIL:<reason> <detail>` (exit 1).

  adr_publish.py --from-canon <NNN> <canon-commit> --sha256 <hex>
      Publish from cfgms-canon, where the approved ADR text lives at
      adr/<NNN>-<slug>.md. The founder runs it on the host; refused when
      CFGMS_AUTONOMOUS is set. --sha256 (the sha256 of the text the founder
      read) is required. It makes a fresh clone of canon main (no checkout,
      no blob until read; never git in the shared host clone of canon:
      Reeve's container can write its .git/config) and refuses unless
      <canon-commit> is on canon main, it and the last commit that changed
      the file have author and committer Reeve's git identity (cfg-reeve
      <reeve@cfg.is>), that change is the file's last change on main (no
      rollback), and exactly one entry of that commit's adr/ folder (a real
      folder; nothing else is read) matches <NNN>-*.md, a regular file (mode
      100644, no link) with a plain name. It prints `ADR_SHA256:<file>:<hex>`,
      refuses when --sha256 differs, and runs the issue mode's text rules on
      the whole file (strict UTF-8; no CR or other refused character). The
      drift check (canon_drift) refuses when the cfgms file on develop is no
      canon version since the last publish. It copies the blob byte for byte
      to docs/architecture/decisions/<same name>; after the commit the
      committed blob id must equal the canon blob id, before any push. The
      commit message and PR body end with `Canon-Commit: <sha>`, the drift
      check's record. Branch `adr/<NNN>-canon-<7 hex>`; the body says `Refs`
      to the canon commit, no closing keyword. Output:
      `ADR_PUBLISHED:<NNN>:<url>`, `ADR_PUBLISH_EXISTS:<NNN>:<what>` (exit 0)
      or `ADR_PUBLISH_REFUSED:<NNN>:<reason> <detail>` (exit 1; 2 for usage).

  adr_publish.py verify-canon <pr> [--head <sha>]
      The host check of a --from-canon pull request, read only, the same
      output lines as verify (PASS line `ADR_VERIFY:PASS canon=<sha>
      path=<path> sha256=<hex> head=<sha>`). review-pr runs it for a branch
      adr/<NNN>-canon-<sha7>.

Output of publish: `ADR_PUBLISH:opened <url>`, `ADR_PUBLISH:exists <what>`
(exit 0) or `ADR_PUBLISH:refused:<reason> <detail>` (exit 1; 2 for usage).
"""
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata

REPO = "cfg-is/cfgms"
OWNER, NAME = REPO.split("/")


def _load_basebranch():
    """fsm/basebranch.py next to this file: the one place the cfgms base
    branch (CFGMS_BASE_BRANCH, default develop) is resolved and checked."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "fsm", "basebranch.py")
    spec = importlib.util.spec_from_file_location("cfgms_basebranch", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


#: The branch below written "develop" in this file's text: the clone, the PR
#: base and the trees verify reads. An invalid CFGMS_BASE_BRANCH stops the
#: import (InvalidBaseBranch).
BASE_BRANCH = _load_basebranch().name()
REEVE_LOGIN = "cfg-reeve"   # GraphQL login of Reeve's GitHub App (REST: cfg-reeve[bot])
REEVE_TYPE = "Bot"
ADR_DIR = "docs/architecture/decisions"

MARK = "<!-- adr-publish"
BEGIN_RE = re.compile(
    r'<!-- adr-publish begin path="(docs/architecture/decisions/([0-9]{3})-[a-z0-9]+(?:-[a-z0-9]+)*\.md)"'
    r'( replace)? -->')
END_LINE = "<!-- adr-publish end -->"
HEADING_RE = re.compile(r"# ADR-([0-9]{3}): (\S(?:.{0,148}\S)?)")
BRANCH_RE = re.compile(r"adr/issue-([1-9][0-9]{0,6})")
NUM_RE = re.compile(r"[1-9][0-9]{0,6}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
MAX_PATH = 120
MAX_TEXT = 256 * 1024
MAX_EDITS = 100
# Refused in the text: control characters (Cc) other than tab and LF, format
# characters (Cf: bidirectional controls, zero-width characters, the byte
# order mark), line and paragraph separators (Zl, Zp), private use (Co),
# unassigned code points (Cn) and surrogates (Cs). Each can make the text
# show differently from its bytes.
_REFUSED_CATEGORIES = {"Cc", "Cf", "Zl", "Zp", "Co", "Cn", "Cs"}
# GitHub's closing keywords, any case, an optional colon, then #N,
# owner/repo#N or an issue URL. In a commit message or a title they would
# link the pull request to the issue as closing it (the story path).
CLOSING_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s*"
    r"(?:#[0-9]+|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+"
    r"|https?://(?:www\.)?github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/[0-9]+)")

ISSUE_QUERY = """query($n: Int!) { repository(owner: "%s", name: "%s") { issue(number: $n) {
  number title locked body lastEditedAt
  labels(first: 100) { totalCount nodes { name } }
  author { __typename login }
  editor { __typename login }
  userContentEdits(first: %d) { totalCount nodes { editor { __typename login } } }
} } }""" % (OWNER, NAME, MAX_EDITS)

CLOSING_QUERY = """query($n: Int!) { repository(owner: "%s", name: "%s") { pullRequest(number: $n) {
  closingIssuesReferences(first: 1) { totalCount }
} } }""" % (OWNER, NAME)


class Refusal(Exception):
    def __init__(self, reason, detail=""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _clean(text):
    """One line of safe characters, for output a review prompt quotes."""
    return re.sub(r"[^A-Za-z0-9 #=:._/@()+-]", "?", str(text))[:300]


def is_autonomous():
    v = os.environ.get("CFGMS_AUTONOMOUS", "").strip().lower()
    return v not in ("", "0", "false", "no")


# ── gh and git ─────────────────────────────────────────────────────────────

def _run(args, cwd=None, what="command", env=None):
    full_env = None
    if env:
        full_env = dict(os.environ)
        full_env.update(env)
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, timeout=240, stdin=subprocess.DEVNULL,
                           env=full_env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refusal(what + "_failed", type(exc).__name__)
    if r.returncode != 0:
        last = r.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        raise Refusal(what + "_failed", last[0] if last else "exit %d" % r.returncode)
    return r.stdout


def gh_json(args, what="gh"):
    out = _run(["gh"] + args, what=what)
    try:
        return json.loads(out.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refusal(what + "_unreadable")


def git(clone, *args):
    return _run(["git", "-c", "core.hooksPath=/dev/null", "-C", clone] + list(args), what="git")


# ── the issue ──────────────────────────────────────────────────────────────

def read_issue(number):
    data = gh_json(["api", "graphql", "-f", "query=" + ISSUE_QUERY, "-F", "n=%d" % number], "issue_read")
    try:
        issue = data["data"]["repository"]["issue"]
    except (KeyError, TypeError):
        raise Refusal("issue_unreadable")
    if not isinstance(issue, dict):
        raise Refusal("issue_not_found", "#%d" % number)
    return issue


def _is_reeve(actor):
    return (isinstance(actor, dict) and actor.get("__typename") == REEVE_TYPE
            and actor.get("login") == REEVE_LOGIN)


def check_issue(issue):
    """Refuse unless Reeve's App wrote the issue and every version of its body,
    and the issue is locked."""
    if not _is_reeve(issue.get("author")):
        raise Refusal("author_not_reeve", (issue.get("author") or {}).get("login", "?"))
    if issue.get("locked") is not True:
        raise Refusal("issue_not_locked")
    editor = issue.get("editor")
    if editor is not None and not _is_reeve(editor):
        raise Refusal("last_editor_not_reeve", (editor or {}).get("login", "?"))
    edits = issue.get("userContentEdits")
    if not isinstance(edits, dict) or not isinstance(edits.get("nodes"), list):
        raise Refusal("edit_history_unreadable")
    nodes, total = edits["nodes"], edits.get("totalCount")
    if not isinstance(total, int) or total > MAX_EDITS or total != len(nodes):
        raise Refusal("edit_history_unreadable", "count %r" % total)
    if issue.get("lastEditedAt") is not None and (editor is None or total == 0):
        raise Refusal("edit_history_unreadable", "edited, no editor")
    for node in nodes:
        if not isinstance(node, dict) or not _is_reeve(node.get("editor")):
            who = ((node or {}).get("editor") or {}).get("login", "?") if isinstance(node, dict) else "?"
            raise Refusal("edit_by_other_than_reeve", who)


def parse_block(body):
    """The one marked block of `body`: {path, number, replace, text (bytes),
    title, sha256}. Refuses anything else."""
    if not isinstance(body, str):
        raise Refusal("no_body")
    try:
        body.encode("utf-8")
    except UnicodeEncodeError:
        raise Refusal("not_utf8")
    lines = body.split("\n")
    begins, ends = [], []
    for i, line in enumerate(lines):
        if MARK not in line:
            continue
        if line == END_LINE:
            ends.append(i)
        elif BEGIN_RE.fullmatch(line):
            begins.append(i)
        else:
            raise Refusal("malformed_marker", "line %d" % (i + 1))
    if not begins and not ends:
        raise Refusal("no_block")
    if len(begins) != 1 or len(ends) != 1:
        raise Refusal("not_exactly_one_block", "%d begin, %d end" % (len(begins), len(ends)))
    b, e = begins[0], ends[0]
    if e < b:
        raise Refusal("malformed_block", "end before begin")
    m = BEGIN_RE.fullmatch(lines[b])
    path, number, replace = m.group(1), m.group(2), m.group(3) is not None
    if len(path) > MAX_PATH or not path.isascii() or ".." in path or "//" in path:
        raise Refusal("bad_path")
    text_lines = lines[b + 1:e]
    if not text_lines:
        raise Refusal("empty_text")
    text = "\n".join(text_lines) + "\n"
    for ch in text:
        if ch in "\t\n":
            continue
        cat = unicodedata.category(ch)
        if cat in _REFUSED_CATEGORIES:
            raise Refusal("refused_character", "U+%04X (%s)" % (ord(ch), cat))
    data = text.encode("utf-8")
    if len(data) > MAX_TEXT:
        raise Refusal("text_too_large", "%d bytes" % len(data))
    h = HEADING_RE.fullmatch(text_lines[0])
    if not h or h.group(1) != number:
        raise Refusal("heading_mismatch", "first line must be '# ADR-%s: <title>'" % number)
    if CLOSING_RE.search(h.group(2)):
        raise Refusal("title_closing_keyword", "the title would close an issue")
    return {"path": path, "number": number, "replace": replace, "text": data,
            "title": h.group(2), "sha256": hashlib.sha256(data).hexdigest()}


def check_body_characters(body):
    """Refuse a body (the whole issue body, not only the block) with a
    character the block refuses: a category in _REFUSED_CATEGORIES, tab and
    LF allowed (CR is refused, as in the block). The text around the block
    is not published, but the issue page shows it next to the block."""
    for i, line in enumerate(body.split("\n")):
        for ch in line:
            if ch == "\t":
                continue
            cat = unicodedata.category(ch)
            if cat in _REFUSED_CATEGORIES:
                raise Refusal("body_refused_character", "U+%04X (%s) line %d" % (ord(ch), cat, i + 1))


def issue_block(number):
    issue = read_issue(number)
    check_issue(issue)
    return parse_block(issue.get("body"))


# ── publish ────────────────────────────────────────────────────────────────

def _check_target(clone, block):
    """The path rules against the develop tree of `clone`."""
    parts = block["path"].split("/")
    cur = clone
    for seg in parts[:-1]:   # every folder on the way: a real folder, no link
        cur = os.path.join(cur, seg)
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            raise Refusal("adr_folder_missing", "/".join(parts[:-1]))
        if not stat.S_ISDIR(st.st_mode):
            raise Refusal("adr_folder_not_a_folder", seg)
    full = os.path.join(clone, block["path"])
    try:
        st = os.lstat(full)
        exists, regular = True, stat.S_ISREG(st.st_mode)
    except FileNotFoundError:
        exists, regular = False, False
    if block["replace"]:
        if not exists or not regular:
            raise Refusal("replace_target_missing", block["path"])
    elif exists:
        raise Refusal("path_exists", block["path"])
    prefix = block["number"] + "-"
    name = parts[-1]
    for other in os.listdir(os.path.join(clone, ADR_DIR)):
        if other.startswith(prefix) and other != name:
            raise Refusal("adr_number_taken", other)
    return full


def _commit_subject(block, number):
    verb = "replace" if block["replace"] else "add"
    return "docs: %s ADR %s %s (Issue #%d)" % (verb, block["number"], block["title"], number)


def _pr_body(block, number):
    return "\n".join([
        "Copies the approved ADR text from issue #%d to `%s`, byte for byte (%s)."
        % (number, block["path"], "replaces the file" if block["replace"] else "new file"),
        "No agent wrote or changed the text: `adr-publish.sh` read the issue's marked block and wrote it.",
        "",
        "- Issue: #%d (author and every body edit: Reeve's GitHub App; locked)" % number,
        "- Path: `%s`" % block["path"],
        "- Text sha256: `%s`" % block["sha256"],
        "- Check: `adr-publish.sh verify <this PR>` compares this file with the issue's block.",
        "",
        "Refs #%d" % number,
        "",
        "ADR class: a person reads and merges this pull request.",
        "",
    ])


def existing(branch, clone=None):
    """What already exists for this issue: a PR from `branch` of this
    repository (any state) or the branch on GitHub; None when nothing does.
    `gh pr list --head` also lists a PR from a fork's branch of the same
    name: such a PR (isCrossRepository true) is not ours and does not count,
    so a fork cannot stop a publish by opening one first."""
    prs = gh_json(["pr", "list", "--repo", REPO, "--head", branch, "--state", "all",
                   "--limit", "100", "--json", "number,state,url,isCrossRepository"], "pr_list")
    if not isinstance(prs, list):
        raise Refusal("pr_list_unreadable")
    prs = [p for p in prs if isinstance(p, dict) and p.get("isCrossRepository") is not True]
    if prs:
        p = prs[0]
        return "pr #%s %s %s" % (p.get("number"), p.get("state"), p.get("url"))
    if clone is not None:
        out = git(clone, "ls-remote", "--heads", "origin", "refs/heads/" + branch)
        if out.strip():
            return "branch %s" % branch
    return None


def token_account():
    """(login, id) of the account gh acts as on this host."""
    u = gh_json(["api", "user"], "user_read")
    if not isinstance(u, dict) or not isinstance(u.get("login"), str) or not isinstance(u.get("id"), int):
        raise Refusal("user_unreadable")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,39}", u["login"]):
        raise Refusal("user_unreadable", "login")
    return u["login"], u["id"]


def write_new_bytes(full, data):
    """Write `data` to `full` without following a symbolic link at `full`."""
    fd = os.open(full, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def token_ident():
    """The git author and committer of a publish commit: the token account
    (its GitHub noreply address), so verify can tell this commit from any
    other."""
    login, uid = token_account()
    email = "%d+%s@users.noreply.github.com" % (uid, login)
    return {"GIT_AUTHOR_NAME": login, "GIT_COMMITTER_NAME": login,
            "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_EMAIL": email}


def write_commit_push_pr(clone, full, path, data, ident, message, branch, subject, body, expect_blob=None):
    """Write `data` to `full` (the path `path` of `clone`), commit exactly
    that one file as `ident`, push `branch` (never forced) and open the pull
    request to develop. Returns the PR URL. Both publish modes end here.

    Before the push, the committed blob must be `data` unchanged: a
    .gitattributes rule of the target repository (eol, text, ident) can
    change the bytes on `git add`. The blob id must equal the id of `data`
    hashed with no filter, and `expect_blob` when given (the canon blob)."""
    write_new_bytes(full, data)
    git(clone, "add", "--", path)
    staged = git(clone, "diff", "--cached", "--name-only", "-z").split(b"\0")
    staged = [s for s in staged if s]
    if staged == []:
        raise Refusal("no_change", "the file already has this text")
    if staged != [path.encode()]:
        raise Refusal("unexpected_change", "%d files" % len(staged))
    _run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", "-C", clone,
          "commit", "--quiet", "--no-verify", "-m", message], what="git", env=ident)
    committed = git(clone, "rev-parse", "--verify", "HEAD:" + path).decode().strip()
    raw = git(clone, "hash-object", "--no-filters", "--", full).decode().strip()
    if committed != raw or (expect_blob is not None and committed != expect_blob):
        raise Refusal("blob_mismatch", "committed blob %s is not the text (%s): a .gitattributes rule "
                      "changed the bytes" % (committed[:12], (expect_blob or raw)[:12]))
    git(clone, "push", "--quiet", "origin", "HEAD:refs/heads/" + branch)
    out = _run(["gh", "pr", "create", "--repo", REPO, "--base", BASE_BRANCH, "--head", branch,
                "--title", subject, "--body", body], what="pr_create")
    url = out.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
    return url[0]


def publish(number):
    if is_autonomous():
        raise Refusal("autonomous", "CFGMS_AUTONOMOUS is set: the /orc cycle or a person runs adr-publish on the host")
    block = issue_block(number)
    branch = "adr/issue-%d" % number
    found = existing(branch)
    if found:
        return "ADR_PUBLISH:exists " + found
    subject = _commit_subject(block, number)
    message = "%s\n\nRefs #%d\n\nText: the adr-publish block of issue #%d, sha256 %s.\n" % (
        subject, number, number, block["sha256"])
    if CLOSING_RE.search(message):
        raise Refusal("commit_closing_keyword")
    ident = token_ident()
    tmp = tempfile.mkdtemp(prefix="adr-publish-")
    try:
        clone = os.path.join(tmp, "cfgms")
        _run(["gh", "repo", "clone", REPO, clone, "--", "--quiet", "--depth", "1",
              "--single-branch", "--branch", BASE_BRANCH, "--no-tags"], what="clone")
        found = existing(branch, clone)
        if found:
            return "ADR_PUBLISH:exists " + found
        full = _check_target(clone, block)
        url = write_commit_push_pr(clone, full, block["path"], block["text"], ident, message, branch,
                                   subject, _pr_body(block, number))
        return "ADR_PUBLISH:opened " + url
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── publish from canon ─────────────────────────────────────────────────────
#
# The approved text of an ADR lives in cfgms-canon at adr/<NNN>-<slug>.md
# (canon decision 2026-12-07-adrs-live-in-canon-and-publish-copies-from-canon).
# The founder runs `adr-publish.sh --from-canon <NNN> <canon-commit>` on the
# host; it copies that file byte for byte to docs/architecture/decisions/ and
# opens the pull request. README.md, "Publish from canon", has the rules.

CANON_REPO = "cfg-is/cfgms-canon"
CANON_MAIN = "main"
CANON_ADR_DIR = "adr"
#: Reeve's git identity in canon (reeve-container-setup.sh sets it: name
#: cfg-reeve, email reeve@cfg.is). The name is REEVE_LOGIN, Reeve's App login.
REEVE_GIT_NAME = REEVE_LOGIN
REEVE_GIT_EMAIL = "reeve@cfg.is"
CANON_TRAILER = "Canon-Commit"
# The trailer line in a cfgms develop commit message, anywhere in it (a
# squash merge keeps the commit message body; other lines may follow it).
CANON_TRAILER_RE = re.compile(r"(?m)^[ \t]*Canon-Commit:[ \t]*([0-9a-f]{40})[ \t]*$")
CANON_REF_RE = re.compile(r"[0-9a-f]{7,40}")
ADR_NUMBER_RE = re.compile(r"[0-9]{3}")
CANON_NAME_RE = re.compile(r"([0-9]{3})-[a-z0-9]+(?:-[a-z0-9]+)*\.md")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
MAX_CANON_TEXT = 1024 * 1024
# The subject of a publish commit (_canon_commit_subject); a squash merge in
# cfgms may add " (#<pr>)".
CANON_SUBJECT_RE = re.compile(r"docs: (?:add|replace) ADR ([0-9]{3}) .+ \(canon ([0-9a-f]{7})\)(?: \(#[1-9][0-9]*\))?")
CANON_BRANCH_RE = re.compile(r"adr/([0-9]{3})-canon-([0-9a-f]{7})")


def canon_clone(dest):
    """A fresh clone of canon main into `dest`, never the shared host clone:
    Reeve's container can write that clone's .git/config (reeve-launch.sh).
    No checkout and no blob until one is read: every read is a git object."""
    _run(["gh", "repo", "clone", CANON_REPO, dest, "--", "--quiet", "--no-checkout", "--filter=blob:none",
          "--single-branch", "--branch", CANON_MAIN, "--no-tags"], what="canon_clone")
    return dest


def _git_ok(clone, *args):
    """True when the git command exits 0, False when it exits 1; any other
    end is a refusal."""
    try:
        r = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", clone] + list(args),
                           capture_output=True, timeout=240, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refusal("git_failed", type(exc).__name__)
    if r.returncode not in (0, 1):
        raise Refusal("git_failed", "exit %d" % r.returncode)
    return r.returncode == 0


def _ls_tree_entries(clone, treeish):
    """[(mode, type, sha, name)] of one tree level (no recursion)."""
    out = git(clone, "ls-tree", "-z", "--end-of-options", treeish)
    rows = []
    for row in out.split(b"\0"):
        if not row:
            continue
        meta, _, name = row.partition(b"\t")
        mode, kind, sha = meta.decode("ascii", "replace").split()
        rows.append((mode, kind, sha, name.decode("utf-8", "surrogateescape")))
    return rows


def canon_resolve(canon, ref):
    """The full sha of `ref` (7 to 40 hex) in the canon clone; refuses one
    that is not a commit on canon main."""
    if not CANON_REF_RE.fullmatch(ref):
        raise Refusal("bad_canon_commit", "7 to 40 lowercase hex")
    if not _git_ok(canon, "rev-parse", "--quiet", "--verify", "--end-of-options", ref + "^{commit}"):
        raise Refusal("canon_commit_not_on_main", ref)
    sha = git(canon, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    if not SHA_RE.fullmatch(sha):
        raise Refusal("canon_commit_not_on_main", ref)
    if not _git_ok(canon, "merge-base", "--is-ancestor", sha, "refs/remotes/origin/" + CANON_MAIN):
        raise Refusal("canon_commit_not_on_main", sha[:12])
    return sha


def canon_adr_entry(canon, commit, number):
    """(name, blob sha) of the one file adr/<number>-*.md at `commit`. Reads
    only the adr/ folder: the root entry named adr (a real folder) and its
    own entries."""
    root = [e for e in _ls_tree_entries(canon, commit + "^{tree}") if e[3] == CANON_ADR_DIR]
    if not root:
        raise Refusal("adr_file_not_found", "no %s/ folder" % CANON_ADR_DIR)
    mode, kind, tree_sha, _ = root[0]
    if mode != "040000" or kind != "tree":
        raise Refusal("canon_adr_folder_not_a_folder", "mode %s" % mode)
    prefix = number + "-"
    matches = [e for e in _ls_tree_entries(canon, tree_sha)
               if e[3].startswith(prefix) and e[3].endswith(".md")]
    if not matches:
        raise Refusal("adr_file_not_found", "%s/%s*.md" % (CANON_ADR_DIR, prefix))
    if len(matches) > 1:
        raise Refusal("adr_file_ambiguous", "%d files %s/%s*.md" % (len(matches), CANON_ADR_DIR, prefix))
    mode, kind, sha, name = matches[0]
    if "/" in name or "\\" in name or ".." in name or not CANON_NAME_RE.fullmatch(name):
        raise Refusal("bad_file_name", name)
    if mode != "100644" or kind != "blob" or not SHA_RE.fullmatch(sha):
        raise Refusal("not_regular_file", "%s mode %s" % (name, mode))
    return name, sha


def _ident_of(canon, commit):
    out = git(canon, "show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce", "--end-of-options", commit)
    return out.decode("utf-8", "replace").rstrip("\n").split("\0")


def check_reeve_commit(canon, commit, reason):
    """Refuse unless author and committer of `commit` are Reeve's git
    identity (REEVE_GIT_NAME, REEVE_GIT_EMAIL)."""
    who = _ident_of(canon, commit)
    if who != [REEVE_GIT_NAME, REEVE_GIT_EMAIL, REEVE_GIT_NAME, REEVE_GIT_EMAIL]:
        raise Refusal(reason, "%s author %s <%s> committer %s <%s>" % ((commit[:12],) + tuple((who + ["?"] * 4)[:4])))


def check_canon_text(data):
    """The issue mode's text rules on the whole canon file: not empty, at
    most MAX_CANON_TEXT bytes, strict UTF-8, and no character of a category
    in _REFUSED_CATEGORIES (Cc but tab and LF, Cf, Zl, Zp, Co, Cn, Cs). CR is
    refused (Cc): the cfgms .gitattributes rule `*.md text eol=lf` would turn
    CRLF into LF on `git add`, so the copy would not be byte for byte."""
    if not data:
        raise Refusal("empty_text")
    if len(data) > MAX_CANON_TEXT:
        raise Refusal("text_too_large", "%d bytes" % len(data))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Refusal("not_utf8", "byte %d" % exc.start)
    for i, line in enumerate(text.split("\n")):
        for ch in line:
            if ch == "\t":
                continue
            cat = unicodedata.category(ch)
            if cat in _REFUSED_CATEGORIES:
                raise Refusal("refused_character", "U+%04X (%s) line %d" % (ord(ch), cat, i + 1))


def canon_title(number, data):
    """The title from the first line `# ADR-NNN: <title>` of a text that
    passed check_canon_text. The title goes in the commit subject and the PR
    title, so it must hold no closing keyword."""
    line = data.split(b"\n", 1)[0].decode("utf-8")
    h = HEADING_RE.fullmatch(line)
    if not h or h.group(1) != number:
        raise Refusal("heading_mismatch", "first line must be '# ADR-%s: <title>'" % number)
    title = h.group(2)
    if CLOSING_RE.search(title):
        raise Refusal("title_closing_keyword", "the title would close an issue")
    return title


def _blob_at(repo, commit, path):
    """The object id at `commit`:`path` (read from the tree, no blob is
    fetched), or None when the path is not there."""
    try:
        r = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", repo, "rev-parse", "--quiet",
                            "--verify", "--end-of-options", "%s:%s" % (commit, path)],
                           capture_output=True, timeout=240, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refusal("git_failed", type(exc).__name__)
    if r.returncode != 0:
        return None
    oid = r.stdout.decode("ascii", "replace").strip()
    if not SHA_RE.fullmatch(oid):
        raise Refusal("git_failed", "rev-parse %s" % path)
    return oid


def check_no_rollback(canon, sha, canon_path):
    """The last change of `canon_path` at `sha` must be its last change on
    canon main: a commit older than a later edit of the file would publish
    the older text over the newer. Returns that last change."""
    at = git(canon, "log", "-1", "--format=%H", "--end-of-options", sha, "--", canon_path).decode().strip()
    on_main = git(canon, "log", "-1", "--format=%H", "refs/remotes/origin/" + CANON_MAIN, "--",
                  canon_path).decode().strip()
    if not SHA_RE.fullmatch(at):
        raise Refusal("canon_history_unreadable", canon_path)
    if at != on_main:
        raise Refusal("rollback", "%s changed on canon main at %s, after its change %s in the given commit"
                      % (canon_path, on_main[:12], at[:12]))
    return at


def canon_record(clone, number, path):
    """The last publish of `path` from canon, as (develop commit, canon sha),
    or (None, None). It is the newest develop commit that touched the file
    and whose message is a publish record: the subject
    `docs: (add|replace) ADR <number> <title> (canon <sha7>)` (a squash merge
    may add ` (#<pr>)`), and a `Canon-Commit: <sha>` line whose first seven
    characters are that sha7. A trailer on any other commit (a restore, a
    cherry-pick with a new subject, a hand edit) does not count."""
    for c in git(clone, "log", "--format=%H", "HEAD", "--", path).decode().split():
        msg = git(clone, "show", "-s", "--format=%B", "--end-of-options", c).decode("utf-8", "replace")
        m = CANON_SUBJECT_RE.fullmatch(msg.split("\n", 1)[0])
        found = CANON_TRAILER_RE.findall(msg)
        if m and m.group(1) == number and found and found[-1][:7] == m.group(2):
            return c, found[-1]
    return None, None


def canon_versions(canon, canon_path, upto, since=None):
    """The blob ids of `canon_path` in canon history up to `upto`: at every
    commit that changed it, and at `since` when given (then only the commits
    after `since`)."""
    rng = upto if since is None else "%s..%s" % (since, upto)
    commits = git(canon, "log", "--format=%H", "--end-of-options", rng, "--", canon_path).decode().split()
    if since is not None:
        commits.append(since)
    ids = set()
    for c in commits:
        oid = _blob_at(canon, c, canon_path)
        if oid:
            ids.add(oid)
    return ids


def canon_drift(clone, canon, number, path, name, sha):
    """The drift check: the cfgms file on develop must be a version of the
    canon file, so the copy loses no develop change. It reads git objects
    only (the blob ids at develop HEAD and in canon history), never a
    working tree. Returns a one-line note.

    - a file not on develop: nothing to lose (a new ADR);
    - with a publish record (canon_record) naming canon commit R: the develop
      bytes must equal adr/<name> at R or at a later canon commit up to
      `sha`; R must be in the history of `sha`, else the publish would roll
      the file back;
    - with no record (the first publish of the file from canon): the develop
      bytes must equal adr/<name> at some canon commit up to `sha`. Reeve's
      first add is a pure copy of the develop file, in its own commit, before
      any edit; after a `drift` refusal, Reeve commits a pure copy of the
      develop file into canon, then the edit in a later commit.

    Refuses `drift`, `drift_base_unknown` or `rollback`."""
    develop = _blob_at(clone, "HEAD", path)
    if develop is None:
        return "new file: no drift check"
    canon_path = CANON_ADR_DIR + "/" + name
    c, rec = canon_record(clone, number, path)
    if rec is None:
        if develop in canon_versions(canon, canon_path, sha):
            return "first publish: develop blob %s is a version of %s in canon" % (develop[:12], canon_path)
        raise Refusal("drift", "%s on develop (blob %s) is no version of %s in canon up to %s: Reeve copies "
                      "the develop file into canon unchanged, in its own commit, first"
                      % (name, develop[:12], canon_path, sha[:12]))
    try:
        rec_sha = canon_resolve(canon, rec)
    except Refusal as r:
        raise Refusal("drift_base_unknown", "develop %s names canon %s: %s" % (c[:12], rec[:12], r.reason))
    if _blob_at(canon, rec_sha, canon_path) is None:
        raise Refusal("drift_base_unknown", "canon %s has no %s" % (rec[:12], canon_path))
    if not _git_ok(canon, "merge-base", "--is-ancestor", rec_sha, sha):
        raise Refusal("rollback", "develop %s was published from canon %s, which %s does not contain"
                      % (c[:12], rec[:12], sha[:12]))
    if develop in canon_versions(canon, canon_path, sha, since=rec_sha):
        return "matches canon %s or a later version, last published by develop %s" % (rec[:12], c[:12])
    raise Refusal("drift", "%s on develop differs from canon %s and later, last published by develop %s: "
                  "Reeve copies the cfgms change into canon first" % (name, rec[:12], c[:12]))


def _canon_commit_subject(number, title, replace, canon_sha):
    verb = "replace" if replace else "add"
    return "docs: %s ADR %s %s (canon %s)" % (verb, number, title, canon_sha[:7])


def _canon_pr_body(path, name, canon_sha, sha256, replace, drift_note):
    return "\n".join([
        "Copies `%s/%s` from cfgms-canon commit `%s` to `%s`, byte for byte (%s)."
        % (CANON_ADR_DIR, name, canon_sha, path, "replaces the file" if replace else "new file"),
        "No agent wrote or changed the text: the founder ran `adr-publish.sh --from-canon` on the host.",
        "",
        "- Canon commit: `%s` (on canon main; it and the last change of the file: Reeve)" % canon_sha,
        "- Path: `%s`" % path,
        "- Text sha256: `%s`" % sha256,
        "- Drift check: %s" % drift_note,
        "",
        "Refs %s@%s" % (CANON_REPO, canon_sha),
        "",
        "ADR class: a person reads and merges this pull request.",
        "",
        "%s: %s" % (CANON_TRAILER, canon_sha),
    ])


def canon_text(canon, sha, number):
    """The checks on canon at `sha` that publish and verify-canon share:
    `sha` and the last change of the file are Reeve's, that change is the
    file's last change on main (no rollback), and the text is at most MAX_CANON_TEXT bytes. Returns (name, blob id, bytes)."""
    check_reeve_commit(canon, sha, "canon_commit_not_reeve")
    name, blob = canon_adr_entry(canon, sha, number)
    last = check_no_rollback(canon, sha, CANON_ADR_DIR + "/" + name)
    check_reeve_commit(canon, last, "file_change_not_reeve")
    size = int(git(canon, "cat-file", "-s", blob).decode().strip())
    if size > MAX_CANON_TEXT:
        raise Refusal("text_too_large", "%d bytes" % size)
    data = git(canon, "cat-file", "blob", blob)
    return name, blob, data


def publish_from_canon(number, ref, want_sha256, emit=print):
    """`adr-publish.sh --from-canon <NNN> <canon-commit> --sha256 <hex>`.
    Prints ADR_SHA256:<file>:<hex> through `emit` once the file is chosen;
    returns the result line. `want_sha256` is required: the founder gives
    the sha256 of the text they read, and nothing is pushed unless the file
    has it."""
    if is_autonomous():
        raise Refusal("autonomous", "CFGMS_AUTONOMOUS is set: the founder runs --from-canon on the host")
    if not isinstance(want_sha256, str) or not SHA256_RE.fullmatch(want_sha256):
        raise Refusal("sha256_required", "--sha256 <64 lowercase hex>")
    tmp = tempfile.mkdtemp(prefix="adr-publish-canon-")
    try:
        canon = canon_clone(os.path.join(tmp, "canon"))
        sha = canon_resolve(canon, ref)
        name, blob, data = canon_text(canon, sha, number)
        digest = hashlib.sha256(data).hexdigest()
        emit("ADR_SHA256:%s:%s" % (name, digest))
        if want_sha256 != digest:
            raise Refusal("sha256_mismatch", "file %s, given %s" % (digest, want_sha256))
        check_canon_text(data)
        title = canon_title(number, data)
        branch = "adr/%s-canon-%s" % (number, sha[:7])
        found = existing(branch)
        if found:
            return "ADR_PUBLISH_EXISTS:%s:%s" % (number, _clean(found))
        ident = token_ident()
        clone = os.path.join(tmp, "cfgms")
        # Full develop history (no file contents until read) for the drift check.
        _run(["gh", "repo", "clone", REPO, clone, "--", "--quiet", "--filter=blob:none",
              "--single-branch", "--branch", BASE_BRANCH, "--no-tags"], what="clone")
        found = existing(branch, clone)
        if found:
            return "ADR_PUBLISH_EXISTS:%s:%s" % (number, _clean(found))
        path = ADR_DIR + "/" + name
        replace = os.path.lexists(os.path.join(clone, path))
        target = {"path": path, "number": number, "replace": replace}
        full = _check_target(clone, target)
        note = canon_drift(clone, canon, number, path, name, sha)
        subject = _canon_commit_subject(number, title, replace, sha)
        message = "%s\n\nRefs %s@%s\n\nText: %s/%s of cfgms-canon at %s, sha256 %s.\n\n%s: %s\n" % (
            subject, CANON_REPO, sha, CANON_ADR_DIR, name, sha, digest, CANON_TRAILER, sha)
        body = _canon_pr_body(path, name, sha, digest, replace, note)
        if CLOSING_RE.search(message) or CLOSING_RE.search(body):
            raise Refusal("commit_closing_keyword")
        url = write_commit_push_pr(clone, full, path, data, ident, message, branch, subject, body,
                                   expect_blob=blob)
        return "ADR_PUBLISHED:%s:%s" % (number, url)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── verify ─────────────────────────────────────────────────────────────────

def _tree(ref):
    t = gh_json(["api", "repos/%s/git/trees/%s" % (REPO, ref)], "tree_read")
    if not isinstance(t, dict) or t.get("truncated") is not False or not isinstance(t.get("tree"), list):
        raise Refusal("tree_unreadable", str(ref)[:40])
    return t["tree"]


def _entry(entries, name):
    for e in entries:
        if isinstance(e, dict) and e.get("path") == name:
            return e
    return None


def adr_folder(ref):
    """The entries of docs/architecture/decisions at `ref` (a commit sha or a
    branch), from the git trees API: no symbolic link is followed. Every
    folder on the way must be a real folder (mode 040000)."""
    entries = _tree(ref)
    for seg in ADR_DIR.split("/"):
        e = _entry(entries, seg)
        if e is None:
            raise Refusal("adr_folder_missing", seg)
        if e.get("mode") != "040000" or e.get("type") != "tree" or not SHA_RE.fullmatch(str(e.get("sha"))):
            raise Refusal("adr_folder_not_a_folder", "%s mode %s" % (seg, e.get("mode")))
        entries = _tree(e["sha"])
    return entries


def check_develop_target(block, entries=None):
    """The target rules on develop, read with the git trees API (no clone):
    the ADR number is free (or this file is the one replaced), and the file
    is absent (present, for `replace`). `entries` is the decisions folder on
    develop (adr_folder); None reads it. Returns the file name. verify runs
    it, and `pipeline-helper.sh file-adr` runs it before the issue create."""
    if entries is None:
        entries = adr_folder(BASE_BRANCH)
    name = block["path"].rsplit("/", 1)[1]
    for e in entries:
        other = e.get("path") if isinstance(e, dict) else None
        if isinstance(other, str) and other.startswith(block["number"] + "-") and other != name:
            raise Refusal("adr_number_taken", other)
    if (_entry(entries, name) is not None) != block["replace"]:
        raise Refusal("replace_target_missing" if block["replace"] else "path_exists_on_develop", name)
    return name


def _check_commits(pr, sha):
    """Exactly one commit, the head; author and committer the token account;
    no closing keyword in its message; its parent is the merge base."""
    commits = gh_json(["api", "repos/%s/pulls/%d/commits?per_page=100" % (REPO, pr)], "commits_read")
    if not isinstance(commits, list):
        raise Refusal("commits_unreadable")
    if len(commits) != 1:
        raise Refusal("not_one_commit", "%d commits" % len(commits))
    c = commits[0] if isinstance(commits[0], dict) else {}
    if c.get("sha") != sha:
        raise Refusal("commit_not_head")
    login, _ = token_account()
    author = (c.get("author") or {}).get("login")
    committer = (c.get("committer") or {}).get("login")
    if author != login or committer != login:
        raise Refusal("commit_not_token_account", "author %s committer %s" % (author, committer))
    message = (c.get("commit") or {}).get("message")
    if not isinstance(message, str):
        raise Refusal("commits_unreadable", "message")
    if CLOSING_RE.search(message):
        raise Refusal("commit_closing_keyword")
    cmp_ = gh_json(["api", "repos/%s/compare/%s...%s" % (REPO, BASE_BRANCH, sha)], "compare_read")
    base = ((cmp_.get("merge_base_commit") or {}).get("sha")) if isinstance(cmp_, dict) else None
    parents = [p.get("sha") for p in (c.get("parents") or []) if isinstance(p, dict)]
    if not base or parents != [base]:
        raise Refusal("commit_parent_not_merge_base")
    return message


def _pr_head(pr, head, branch_re):
    """The pull request rules both verify modes share: the head is `head`
    when given, on cfg-is/cfgms, its branch matches `branch_re`, the base is
    develop, and it closes no issue. Returns (meta, head sha, branch match)."""
    meta = gh_json(["api", "repos/%s/pulls/%d" % (REPO, pr)], "pr_read")
    try:
        ref, sha = meta["head"]["ref"], meta["head"]["sha"]
        head_repo = (meta["head"].get("repo") or {}).get("full_name")
        base = meta["base"]["ref"]
    except (KeyError, TypeError, AttributeError):
        raise Refusal("pr_unreadable")
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise Refusal("pr_unreadable", "head sha")
    if head is not None and head != sha:
        raise Refusal("head_moved", "PR head %s" % sha)
    if head_repo != REPO:
        raise Refusal("fork_head", str(head_repo))
    m = branch_re.fullmatch(ref) if isinstance(ref, str) else None
    if not m:
        raise Refusal("not_adr_branch", str(ref))
    if base != BASE_BRANCH:
        raise Refusal("base_not_" + BASE_BRANCH, str(base))
    closing = gh_json(["api", "graphql", "-f", "query=" + CLOSING_QUERY, "-F", "n=%d" % pr], "closing_read")
    try:
        count = closing["data"]["repository"]["pullRequest"]["closingIssuesReferences"]["totalCount"]
    except (KeyError, TypeError):
        raise Refusal("closing_unreadable")
    if count != 0:
        raise Refusal("closing_reference", "the PR closes %r issue(s): it would take the story path" % count)
    return meta, sha, m


def _head_blob(sha, name):
    """The blob id of the decisions file `name` at head `sha`: a regular file
    (mode 100644), read from the trees API, no link followed."""
    e = _entry(adr_folder(sha), name)
    if (e is None or e.get("mode") != "100644" or e.get("type") != "blob"
            or not SHA_RE.fullmatch(str(e.get("sha")))):
        raise Refusal("target_not_regular_file", "mode %s" % (e or {}).get("mode"))
    return e["sha"]


def _one_file(pr, meta):
    files = gh_json(["api", "repos/%s/pulls/%d/files?per_page=100" % (REPO, pr)], "files_read")
    if not isinstance(files, list):
        raise Refusal("files_unreadable")
    if len(files) != 1 or meta.get("changed_files") != 1:
        raise Refusal("not_exactly_one_file", "%d rows, changed_files %r" % (len(files), meta.get("changed_files")))
    return files[0] if isinstance(files[0], dict) else {}


def verify(pr, head=None):
    meta, sha, m = _pr_head(pr, head, BRANCH_RE)
    number = int(m.group(1))
    _check_commits(pr, sha)
    f = _one_file(pr, meta)
    block = issue_block(number)
    if f.get("filename") != block["path"] or f.get("previous_filename"):
        raise Refusal("wrong_file", str(f.get("filename")))
    want = "modified" if block["replace"] else "added"
    if f.get("status") != want:
        raise Refusal("wrong_status", "%s, block wants %s" % (f.get("status"), want))
    name = check_develop_target(block)
    blob = gh_json(["api", "repos/%s/git/blobs/%s" % (REPO, _head_blob(sha, name))], "blob_read")
    if not isinstance(blob, dict) or blob.get("encoding") != "base64":
        raise Refusal("blob_unreadable")
    try:
        data = base64.b64decode(blob.get("content") or "", validate=False)
    except (ValueError, TypeError):
        raise Refusal("blob_unreadable")
    if data != block["text"]:
        raise Refusal("content_differs", "file sha256 %s, block sha256 %s"
                      % (hashlib.sha256(data).hexdigest(), block["sha256"]))
    return "ADR_VERIFY:PASS issue=#%d path=%s sha256=%s head=%s" % (number, block["path"], block["sha256"], sha)


def verify_canon(pr, head=None):
    """`adr-publish.sh verify-canon <pr> [--head <sha>]`: the host check of a
    pull request from `--from-canon` (branch adr/<NNN>-canon-<sha7>). One
    commit by the token account with the publish subject and a
    `Canon-Commit:` line whose sha7 is the branch's; one file, the decisions
    file of ADR NNN, added or modified as develop needs; and its blob id at
    the head equals the canon blob at that commit, read from a fresh canon
    clone with the publish rules (Reeve's commit on main, no rollback, the
    text rules)."""
    meta, sha, m = _pr_head(pr, head, CANON_BRANCH_RE)
    number, sha7 = m.group(1), m.group(2)
    message = _check_commits(pr, sha)
    s = CANON_SUBJECT_RE.fullmatch(message.split("\n", 1)[0])
    if not s or s.group(1) != number or s.group(2) != sha7:
        raise Refusal("bad_subject", "subject does not name ADR %s and canon %s" % (number, sha7))
    found = CANON_TRAILER_RE.findall(message)
    if not found or found[-1][:7] != sha7:
        raise Refusal("trailer_mismatch", "no %s line for canon %s" % (CANON_TRAILER, sha7))
    canon_sha = found[-1]
    f = _one_file(pr, meta)
    filename = f.get("filename")
    name = filename.rsplit("/", 1)[-1] if isinstance(filename, str) else ""
    c = CANON_NAME_RE.fullmatch(name)
    if (filename != ADR_DIR + "/" + name or not c or c.group(1) != number or f.get("previous_filename")):
        raise Refusal("wrong_file", str(filename))
    entries = adr_folder(BASE_BRANCH)
    replace = _entry(entries, name) is not None
    want = "modified" if replace else "added"
    if f.get("status") != want:
        raise Refusal("wrong_status", "%s, develop wants %s" % (f.get("status"), want))
    check_develop_target({"path": filename, "number": number, "replace": replace}, entries)
    head_blob = _head_blob(sha, name)
    tmp = tempfile.mkdtemp(prefix="adr-verify-canon-")
    try:
        canon = canon_clone(os.path.join(tmp, "canon"))
        if canon_resolve(canon, canon_sha) != canon_sha:
            raise Refusal("canon_commit_not_on_main", canon_sha[:12])
        cname, cblob, data = canon_text(canon, canon_sha, number)
        if cname != name:
            raise Refusal("wrong_file", "canon has %s/%s" % (CANON_ADR_DIR, cname))
        if cblob != head_blob:
            raise Refusal("content_differs", "head blob %s, canon blob %s" % (head_blob[:12], cblob[:12]))
        check_canon_text(data)
        canon_title(number, data)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return "ADR_VERIFY:PASS canon=%s path=%s sha256=%s head=%s" % (
        canon_sha, filename, hashlib.sha256(data).hexdigest(), sha)


# ── command line ───────────────────────────────────────────────────────────

USAGE = ("usage: adr-publish.sh <issue> | adr-publish.sh verify <pr> [--head <sha>]"
         " | adr-publish.sh --from-canon <NNN> <canon-commit> --sha256 <hex>"
         " | adr-publish.sh verify-canon <pr> [--head <sha>]")


def _main_from_canon(argv):
    ok = (len(argv) == 4 and ADR_NUMBER_RE.fullmatch(argv[0]) and CANON_REF_RE.fullmatch(argv[1])
          and argv[2] == "--sha256" and SHA256_RE.fullmatch(argv[3]))
    if not ok:
        print(USAGE, file=sys.stderr)
        return 2
    number = argv[0]
    try:
        print(publish_from_canon(number, argv[1], argv[3]))
        return 0
    except Refusal as r:
        print("ADR_PUBLISH_REFUSED:%s:%s %s" % (number, r.reason, _clean(r.detail)))
        return 1


def main(argv):
    if argv and argv[0] == "--from-canon":
        return _main_from_canon(argv[1:])
    if len(argv) >= 2 and argv[0] in ("verify", "verify-canon"):
        if not NUM_RE.fullmatch(argv[1]) or len(argv) not in (2, 4) or (len(argv) == 4 and (
                argv[2] != "--head" or not SHA_RE.fullmatch(argv[3]))):
            print(USAGE, file=sys.stderr)
            return 2
        check = verify_canon if argv[0] == "verify-canon" else verify
        try:
            print(check(int(argv[1]), argv[3] if len(argv) == 4 else None))
            return 0
        except Refusal as r:
            print("ADR_VERIFY:FAIL:%s %s" % (r.reason, _clean(r.detail)))
            return 1
    if len(argv) != 1 or not NUM_RE.fullmatch(argv[0]):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        print(publish(int(argv[0])))
        return 0
    except Refusal as r:
        print("ADR_PUBLISH:refused:%s %s" % (r.reason, _clean(r.detail)))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
