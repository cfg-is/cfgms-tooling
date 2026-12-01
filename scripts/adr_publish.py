#!/usr/bin/env python3
"""Copy an approved ADR from a Reeve issue to cfgms `docs/`, and check the copy.

The founder approves an ADR's text in a conversation with Reeve. Reeve puts
that text, word for word, in a cfgms issue, in one marked block that names the
target path (the format is in README.md, "ADR publish block"). This script,
run by a person on the host, copies the text to that path byte for byte and
opens the pull request. No agent writes or changes the text. The pull request
is class approval (no_story_class.py: an ADR): a person reads and merges it.

Command line (scripts/adr-publish.sh runs this file):

  adr_publish.py <issue>
      Publish. Refused when CFGMS_AUTONOMOUS is set (not empty/0/false/no):
      an agent must not run it. Reads the issue with gh and refuses unless
        - the issue author is Reeve's GitHub App (GraphQL author: Bot
          `cfg-reeve`), and the last editor of the body and every entry of
          the body's edit history are that App too (a person or another
          account that edited the body even once: refused);
        - the issue is locked;
        - the body holds exactly one well-formed block;
        - the path is `docs/architecture/decisions/NNN-<slug>.md` (ASCII,
          lowercase slug words joined by `-`, no `..`), the first line of
          the text is `# ADR-NNN: <title>` with the same NNN;
        - the text is valid UTF-8 with no control character other than tab
          and line feed (so no CR), no bidirectional control and no BOM.
      Then it makes a fresh clone of cfg-is/cfgms at develop in a temporary
      folder (`gh repo clone`), and refuses when the path exists (unless the
      start marker says `replace`, then it must exist as a regular file) or
      another ADR has the same number. It writes the text byte for byte,
      commits `docs: add ADR NNN <title> (Issue #N)` with `Refs #N` in the
      body, pushes branch `adr/issue-<N>` (never forced) and opens a pull
      request to develop whose body states the text's sha256.
      Idempotent: when a pull request from `adr/issue-<N>` exists (any
      state) or the branch exists on GitHub, it prints that and changes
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
      reference, it changes exactly one file, that file is the block's path
      (status `added`, or `modified` for `replace`; no rename), the file at
      the head commit is a regular file whose bytes equal the block's text,
      and issue N passes the same author, editor, lock and block rules as
      publish. With --head, the pull request's head must be that commit.
      Prints one line: `ADR_VERIFY:PASS issue=#N path=<path> sha256=<hex>
      head=<sha>` (exit 0) or `ADR_VERIFY:FAIL:<reason> <detail>` (exit 1).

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
BASE_BRANCH = "develop"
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
# Bidirectional controls (they can show text in another order than its bytes)
# and the byte order mark.
_BIDI = set("؜‎‏‪‫‬‭‮⁦⁧⁨⁩﻿")

ISSUE_QUERY = """query($n: Int!) { repository(owner: "%s", name: "%s") { issue(number: $n) {
  number locked body lastEditedAt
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

def _run(args, cwd=None, what="command"):
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, timeout=240, stdin=subprocess.DEVNULL)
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
        if unicodedata.category(ch) == "Cc":
            raise Refusal("control_character", "U+%04X" % ord(ch))
        if ch in _BIDI:
            raise Refusal("bidi_or_bom_character", "U+%04X" % ord(ch))
    data = text.encode("utf-8")
    if len(data) > MAX_TEXT:
        raise Refusal("text_too_large", "%d bytes" % len(data))
    h = HEADING_RE.fullmatch(text_lines[0])
    if not h or h.group(1) != number:
        raise Refusal("heading_mismatch", "first line must be '# ADR-%s: <title>'" % number)
    return {"path": path, "number": number, "replace": replace, "text": data,
            "title": h.group(2), "sha256": hashlib.sha256(data).hexdigest()}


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
    """What already exists for this issue: a PR from `branch` (any state) or
    the branch on GitHub; None when nothing does."""
    prs = gh_json(["pr", "list", "--repo", REPO, "--head", branch, "--state", "all",
                   "--json", "number,state,url"], "pr_list")
    if not isinstance(prs, list):
        raise Refusal("pr_list_unreadable")
    if prs:
        p = prs[0]
        return "pr #%s %s %s" % (p.get("number"), p.get("state"), p.get("url"))
    if clone is not None:
        out = git(clone, "ls-remote", "--heads", "origin", "refs/heads/" + branch)
        if out.strip():
            return "branch %s" % branch
    return None


def publish(number):
    if is_autonomous():
        raise Refusal("autonomous", "CFGMS_AUTONOMOUS is set: a person runs adr-publish on the host")
    block = issue_block(number)
    branch = "adr/issue-%d" % number
    found = existing(branch)
    if found:
        return "ADR_PUBLISH:exists " + found
    tmp = tempfile.mkdtemp(prefix="adr-publish-")
    try:
        clone = os.path.join(tmp, "cfgms")
        _run(["gh", "repo", "clone", REPO, clone, "--", "--quiet", "--depth", "1",
              "--single-branch", "--branch", BASE_BRANCH, "--no-tags"], what="clone")
        found = existing(branch, clone)
        if found:
            return "ADR_PUBLISH:exists " + found
        full = _check_target(clone, block)
        fd = os.open(full, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "wb") as f:
            f.write(block["text"])
        git(clone, "add", "--", block["path"])
        staged = git(clone, "diff", "--cached", "--name-only", "-z").split(b"\0")
        staged = [s for s in staged if s]
        if staged == []:
            raise Refusal("no_change", "the file already has this text")
        if staged != [block["path"].encode()]:
            raise Refusal("unexpected_change", "%d files" % len(staged))
        subject = _commit_subject(block, number)
        message = "%s\n\nRefs #%d\n\nText: the adr-publish block of issue #%d, sha256 %s.\n" % (
            subject, number, number, block["sha256"])
        git(clone, "commit", "--quiet", "--no-verify", "-m", message)
        git(clone, "push", "--quiet", "origin", "HEAD:refs/heads/" + branch)
        out = _run(["gh", "pr", "create", "--repo", REPO, "--base", BASE_BRANCH, "--head", branch,
                    "--title", subject, "--body", _pr_body(block, number)], what="pr_create")
        url = out.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        return "ADR_PUBLISH:opened " + url[0]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── verify ─────────────────────────────────────────────────────────────────

def verify(pr, head=None):
    meta = gh_json(["api", "repos/%s/pulls/%d" % (REPO, pr)], "pr_read")
    try:
        ref, sha = meta["head"]["ref"], meta["head"]["sha"]
        head_repo = (meta["head"].get("repo") or {}).get("full_name")
        base = meta["base"]["ref"]
    except (KeyError, TypeError):
        raise Refusal("pr_unreadable")
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise Refusal("pr_unreadable", "head sha")
    if head is not None and head != sha:
        raise Refusal("head_moved", "PR head %s" % sha)
    if head_repo != REPO:
        raise Refusal("fork_head", str(head_repo))
    m = BRANCH_RE.fullmatch(ref) if isinstance(ref, str) else None
    if not m:
        raise Refusal("not_adr_branch", str(ref))
    number = int(m.group(1))
    if base != BASE_BRANCH:
        raise Refusal("base_not_develop", str(base))
    closing = gh_json(["api", "graphql", "-f", "query=" + CLOSING_QUERY, "-F", "n=%d" % pr], "closing_read")
    try:
        count = closing["data"]["repository"]["pullRequest"]["closingIssuesReferences"]["totalCount"]
    except (KeyError, TypeError):
        raise Refusal("closing_unreadable")
    if count != 0:
        raise Refusal("closing_reference", "the PR closes %r issue(s): it would take the story path" % count)
    files = gh_json(["api", "repos/%s/pulls/%d/files?per_page=100" % (REPO, pr)], "files_read")
    if not isinstance(files, list):
        raise Refusal("files_unreadable")
    if len(files) != 1:
        raise Refusal("not_exactly_one_file", "%d files" % len(files))
    f = files[0] if isinstance(files[0], dict) else {}
    block = issue_block(number)
    if f.get("filename") != block["path"] or f.get("previous_filename"):
        raise Refusal("wrong_file", str(f.get("filename")))
    want = "modified" if block["replace"] else "added"
    if f.get("status") != want:
        raise Refusal("wrong_status", "%s, block wants %s" % (f.get("status"), want))
    content = gh_json(["api", "repos/%s/contents/%s?ref=%s" % (REPO, block["path"], sha)], "content_read")
    if not isinstance(content, dict) or content.get("type") != "file" or content.get("encoding") != "base64":
        raise Refusal("content_not_a_file")
    try:
        data = base64.b64decode(content.get("content") or "", validate=False)
    except (ValueError, TypeError):
        raise Refusal("content_unreadable")
    if data != block["text"]:
        raise Refusal("content_differs", "file sha256 %s, block sha256 %s"
                      % (hashlib.sha256(data).hexdigest(), block["sha256"]))
    return "ADR_VERIFY:PASS issue=#%d path=%s sha256=%s head=%s" % (number, block["path"], block["sha256"], sha)


# ── command line ───────────────────────────────────────────────────────────

USAGE = "usage: adr-publish.sh <issue> | adr-publish.sh verify <pr> [--head <sha>]"


def main(argv):
    if len(argv) >= 2 and argv[0] == "verify":
        if not NUM_RE.fullmatch(argv[1]) or len(argv) not in (2, 4) or (len(argv) == 4 and (
                argv[2] != "--head" or not SHA_RE.fullmatch(argv[3]))):
            print(USAGE, file=sys.stderr)
            return 2
        try:
            print(verify(int(argv[1]), argv[3] if len(argv) == 4 else None))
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
