#!/usr/bin/env python3
"""
private_review: the checks of a review of a keyed slice pull request, a
slice of a private run (EPIC-DESIGN.md §9a, fsm/workkey.py). The pull request
branch is `feature/slice-<T>-<n>`; <T> is the run's public token. Each
subcommand prints one line and never the item's title, body or ID in a
refusal:

  resolve <T>                stdin: `project-queue.sh list-work-keys` JSON.
                             `item:<ITEM_ID>` when exactly one item holds the
                             key <T>, else `refuse:<reason>`:
                             work_key_unknown (no item, or <T> is no token),
                             work_keys_unreadable (the list is no list),
                             work_key_collision (two items hold <T>).
  check                      stdin: `project-queue.sh get-item` JSON.
                             `ok`, or `refuse:private_item_unreadable` (no
                             body) or `refuse:not_a_private_item` (no marker,
                             or the item has an issue: a private item never
                             has one).
  guard-file <T> <ITEM_ID>   the guard data of this host's newest private run
                             of the item with the token <T>:
                             `file:<path>`, or `refuse:private_guard_unavailable`.
                             The data is checked: it must load as a
                             publicguard.Guard. This file is mounted read-only
                             into the reviewer, and the comment path of
                             pipeline-helper.sh reads it (lib/public-text-check.py).

Exit status 0 with the line; 2 for bad arguments.
"""
import json
import os
import re
import stat
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "fsm"))

import publicguard  # noqa: E402
import workkey  # noqa: E402
from private_start import PRIVATE_MARKER_RE  # noqa: E402

#: The branch of a keyed slice. A copy of the form workkey.slice_branch makes
#: and of resolve_pr_story_or_item in agent-dispatch.sh (KEYED:<T>:<n>); the
#: letters are listed because a range can match other characters in a UTF-8
#: locale.
KEYED_BRANCH_RE = re.compile(r"feature/slice-([abcdefghijklmnopqrstuvwxyz234567]{8})-([1-9][0-9]*)", re.ASCII)
ITEM_RE = re.compile(r"PVTI_[A-Za-z0-9_-]+")


def keyed_token(branch):
    """The token <T> of a keyed slice branch, or None."""
    m = KEYED_BRANCH_RE.fullmatch(branch or "")
    return m.group(1) if m else None


def resolve(token, stdin_text):
    if not workkey.is_token(token):
        return "refuse:work_key_unknown"
    try:
        rows = json.loads(stdin_text)
    except ValueError:
        return "refuse:work_keys_unreadable"
    if not isinstance(rows, list):
        return "refuse:work_keys_unreadable"
    found = set()
    for row in rows:
        if isinstance(row, dict) and row.get("work_key") == token:
            iid = row.get("item_id")
            if isinstance(iid, str) and ITEM_RE.fullmatch(iid):
                found.add(iid)
    if not found:
        return "refuse:work_key_unknown"
    if len(found) > 1:
        return "refuse:work_key_collision"
    return "item:" + next(iter(found))


def check(stdin_text):
    try:
        item = json.loads(stdin_text)
    except ValueError:
        return "refuse:private_item_unreadable"
    if not isinstance(item, dict) or not isinstance(item.get("body"), str):
        return "refuse:private_item_unreadable"
    if item.get("issue_num") is not None or not PRIVATE_MARKER_RE.search(item["body"]):
        return "refuse:not_a_private_item"
    return "ok"


def runs_dir():
    return Path(os.environ.get("CFGMS_FSM_RUNS_DIR") or Path.home() / ".cache" / "cfgms-fsm-runs")


def find_guard_file(token, item_id=None, base=None):
    """The newest guard data file of a private run with this token (and, when
    given, this item) in the runs folder, or None. A file that is not a
    regular file (a link) or that does not load is left out."""
    base = Path(base) if base else runs_dir()
    best = None
    try:
        names = os.listdir(base)
    except OSError:
        return None
    for name in names:
        run_dir = base / name
        try:
            params = json.loads((run_dir / "run.json").read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(params, dict) or params.get("public_token") != token or params.get("private") is not True:
            continue
        if item_id is not None and params.get("item_id") != item_id:
            continue
        f = run_dir / publicguard.FILE_NAME
        try:
            st = os.lstat(f)
            if not stat.S_ISREG(st.st_mode):
                continue
            publicguard.Guard.load(run_dir)
        except (OSError, publicguard.GuardUnavailable):
            continue
        if best is None or st.st_mtime > best[0]:
            best = (st.st_mtime, f)
    return best[1] if best else None


def guard_file(token, item_id):
    if not workkey.is_token(token) or not ITEM_RE.fullmatch(item_id or ""):
        return "refuse:private_guard_unavailable"
    f = find_guard_file(token, item_id)
    return f"file:{f}" if f else "refuse:private_guard_unavailable"


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "resolve" and len(argv) == 3:
        print(resolve(argv[2], sys.stdin.read()))
    elif cmd == "check" and len(argv) == 2:
        print(check(sys.stdin.read()))
    elif cmd == "guard-file" and len(argv) == 4:
        print(guard_file(argv[2], argv[3]))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
