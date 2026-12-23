#!/usr/bin/env python3
"""
repair_findings.py: the findings to repair that a PASS review left open on the merged
slice pull requests of an epic.

The rule is the founder's decision in cfgms-canon
`decisions/2026-12-23-only-findings-that-can-hurt-stop-a-merge.md`. It goes by
effect: a finding stops a merge when it can hurt a user, data or security, or
makes a test give a false result, or when that is not clear. The reviewer says
so for each finding. A review whose findings all cannot hurt says PASS and
lists every one of them under one heading:

    ### Findings to repair
    - R1: <file>: <text>
    - R2: <file>: <text>

The pull request merges; the owner repairs the items in its next slice; the
epic does not close while one is open. The id of an item is `<PR>-R<n>`.

collect(repo, n, gh, comments, run_prs) -> (items, why)
    items  [{"id", "pr", "file", "text"}] of the findings to repair
    why    None when the answer is known, else a short reason. An unknown
           answer is never zero: the callers refuse or say `unknown`.

Which pull requests. The merged PRs whose head branch is `feature/epic-<N>-slice-<k>`
(fsm/epic.py slice_branch). Two sources, joined: the PR numbers in the
`epic-result.json` of the epic's owner runs (`run_prs`: gone when the run
folder is removed after 24 hours) and a GitHub search by head branch prefix
(durable, but the search index is a few minutes late). Every number from
either source is read again from the pull request itself: merged, and the
head branch matches exactly.

Which comment. The newest comment of a PR that fsm/landing.py reads as a
verdict (review_verdict), by an account with write access (the supervisor's
TRUSTED_PERMS). A lookup that fails other than "not found" is unknown. FAIL,
no verdict or a PASS without the heading: no findings to repair. The comment is
text from GitHub: a strict line format, at most 64 KiB, at most 50 items of
at most 500 characters, no control character. A heading with anything that
does not parse (also a heading that is almost right, or twice) is unknown.
"""
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fsm"))

import landing  # noqa: E402
import supervisor  # noqa: E402

HEADING = "### Findings to repair"
BODY_MAX = 64 * 1024
ITEMS_MAX = 50
PRS_MAX = 200
TOTAL_MAX = 500
SEARCH_PAGES = 10
SLICE_RE = re.compile(r"^feature/epic-([1-9][0-9]*)-slice-[0-9]+$")
ITEM_RE = re.compile(r"^- R([1-9][0-9]{0,2}): ([A-Za-z0-9._/@+-]{1,200}): (\S.{0,499})$")
_NEAR_HEADING_RE = re.compile(r"^\s*#{1,6}\s*(?:low\s+)?findings\s+to\s+repair\b", re.I)
_END_OF_SECTION_RE = re.compile(r"^\s*(#{1,6}\s|<!--)")


class Unparsable(Exception):
    """The findings to repair heading is there and its items cannot be read."""


def clean(text):
    """True when `text` has no control, format or line-separator character."""
    return not any(unicodedata.category(c)[0] == "C" or unicodedata.category(c) in ("Zl", "Zp")
                   for c in text)


def parse_repair(body):
    """None when the comment has no findings to repair heading, else a list of
    (n, file, text). Unparsable when the section cannot be read."""
    body = body or ""
    lines = body.split("\n")
    heads = [i for i, ln in enumerate(lines) if _NEAR_HEADING_RE.match(ln)]
    if not heads:
        return None
    if len(body) > BODY_MAX or len(heads) != 1 or lines[heads[0]].rstrip() != HEADING:
        raise Unparsable()
    items, seen = [], set()
    for ln in lines[heads[0] + 1:]:
        ln = ln.rstrip("\r")
        if _END_OF_SECTION_RE.match(ln):
            break
        if not ln.strip():
            continue
        m = ITEM_RE.match(ln)
        if not m or not clean(ln) or m.group(1) in seen:
            raise Unparsable()
        seen.add(m.group(1))
        items.append((int(m.group(1)), m.group(2), m.group(3).rstrip()))
    if not items or len(items) > ITEMS_MAX:
        raise Unparsable()
    return items


def run_pr_numbers(runs):
    """The PR numbers of merged slices in the epic-result.json of the given
    run rows (audit_close.epic_runs), a plain file only."""
    out = set()
    for r in runs or []:
        if not r.get("path"):
            continue
        try:
            fd = os.open(str(Path(r["path"]) / "epic-result.json"),
                         os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as fh:
                slices = json.loads(fh.read(64 * 1024).decode("utf-8", "replace")).get("slices")
        except (OSError, ValueError, AttributeError):
            continue
        for s in slices if isinstance(slices, list) else []:
            if isinstance(s, dict) and s.get("state") == "MERGED" and type(s.get("pr")) is int \
                    and s["pr"] > 0:
                out.add(s["pr"])
    return out


def not_found(exc):
    text = str(getattr(exc, "text", "") or exc)
    return "404" in text or "Not Found" in text


def slice_prs(repo, n, gh, run_prs):
    """(sorted PR numbers, why)."""
    found = set(run_prs or ())
    for page in range(1, SEARCH_PAGES + 1):
        try:
            got = gh(["search/issues?q=repo:%s+is:pr+is:merged+head:feature/epic-%d-slice-"
                      "&per_page=100&page=%d" % (repo, n, page)])
        except Exception:
            return [], "search_failed"
        items = got.get("items") if isinstance(got, dict) else None
        if not isinstance(items, list):
            return [], "search_failed"
        found.update(i["number"] for i in items if isinstance(i, dict) and type(i.get("number")) is int)
        if len(items) < 100:
            break
    else:
        return [], "too_many_prs"
    if len(found) > PRS_MAX:
        return [], "too_many_prs"
    merged = []
    for pr in sorted(found):
        try:
            ok = merged_slice(repo, n, pr, gh)
        except Exception:
            return [], "pr_unreadable:%d" % pr
        if ok:
            merged.append(pr)
    return merged, None


def merged_slice(repo, n, pr, gh):
    """True when PR `pr` is merged and its head branch is a slice branch of
    epic `n`. A pull request that is not there is False; another failure raises."""
    try:
        data = gh(["repos/%s/pulls/%d" % (repo, pr)])
    except Exception as exc:
        if not_found(exc):
            return False
        raise
    head = ((data or {}).get("head") or {}).get("ref") if isinstance(data, dict) else None
    m = SLICE_RE.match(head or "")
    return bool(m and int(m.group(1)) == n and data.get("merged_at"))


def pr_repair(repo, pr, gh, comments):
    """(items, why) of one merged PR: see the module text."""
    try:
        rows = comments(repo, pr)
    except Exception:
        return [], "comments_unreadable:%d" % pr
    verdicts = [c for c in rows if isinstance(c, dict)
                and landing.review_verdict(str(c.get("body") or ""))]
    trusted = {}
    for c in reversed(verdicts):            # the API lists oldest first
        login = (c.get("user") or {}).get("login") if isinstance(c.get("user"), dict) else None
        if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?", login):
            continue
        if login not in trusted:
            try:
                perm = (gh(["repos/%s/collaborators/%s/permission" % (repo, login)]) or {}).get("permission")
            except Exception as exc:
                if not not_found(exc):
                    return [], "permission_unreadable:%d" % pr
                perm = ""
            trusted[login] = perm in supervisor.TRUSTED_PERMS
        if not trusted[login]:
            continue
        body = str(c.get("body") or "")
        if landing.review_verdict(body) != "PASS":
            return [], None
        try:
            parsed = parse_repair(body)
        except Unparsable:
            return [], "unparsable:%d" % pr
        return [{"id": "%d-R%d" % (pr, k), "pr": pr, "file": f, "text": t}
                for k, f, t in parsed or []], None
    return [], None


def collect(repo, n, gh, comments, run_prs=()):
    """(items, why) for epic `n`: gh(args) -> parsed JSON of `gh api`, comments(repo, pr)
    -> the PR's issue comments (raise on failure)."""
    prs, why = slice_prs(repo, n, gh, run_prs)
    if why:
        return [], why
    items = []
    for pr in prs:
        got, why = pr_repair(repo, pr, gh, comments)
        if why:
            return [], why
        items.extend(got)
    if len(items) > TOTAL_MAX:
        return [], "too_many_items"
    return items, None


def note_text(n, pr, items):
    """The orc note for the owner: the owner-note header, then the items."""
    lines = ["- %s: %s: %s" % (i["id"], i["file"], i["text"]) for i in items]
    return ("area: shared\nauthor: orc\ndate: %s\ncommit: unknown\nreplaces: none\nexpires: none\n\n"
            "# Findings to repair: epic %d, pull request %d\n\n"
            "The review of the merged pull request %d passed it and left these findings to repair. "
            "Repair each one in your next slice and say so in that slice's pull request.\n\n%s\n"
            % (time.strftime("%Y-%m-%d", time.gmtime()), n, pr, pr, "\n".join(lines)))
