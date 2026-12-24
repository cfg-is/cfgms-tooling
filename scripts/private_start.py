#!/usr/bin/env python3
"""
private_start: the checks of `po-act.sh dispatch --private <ITEM_ID>`, the
start of an owner run that builds a private project item (EPIC-DESIGN.md
§9a, fsm/workkey.py).

Each subcommand prints one line and never the item's title or body:

  check                   stdin: `project-queue.sh get-item` JSON.
                          `ok:<fingerprint>` or `refuse:<reason>`. The item
                          must be a project draft (no issue), carry the
                          private marker, be at Ready, and have no
                          `## Protected Paths` section. The fingerprint (a
                          hash of status, title and body) lets the start see
                          that the item did not change between two reads.
  runs <ITEM_ID> <T|->    the runs of this host for the item: `ok`, or
                          `refuse:work_key_cleared` (an earlier run used a
                          token and the field is now empty) or
                          `refuse:work_key_changed` (an earlier run used
                          another token).
  pick <ITEM_ID>          stdin: `project-queue.sh list-work-keys` JSON. A
                          new token whose internal number no other item's
                          key has: `token:<T>`, or `refuse:<reason>`.
  verify <ITEM_ID> <T>    stdin: the same list. `ok`, or `refuse:<reason>`
                          when T is not a token, or another item has the
                          same token or the same internal number.

Exit status 0 with the line; 2 for bad arguments.
"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "fsm"))

import workkey  # noqa: E402

PRIVATE_MARKER_RE = re.compile(r"<!--\s*private-security-draft\s*-->", re.I)
PROTECTED_PATHS_RE = re.compile(r"^\s*#{1,6}\s*protected\s+paths\b", re.I | re.M)
ITEM_RE = re.compile(r"PVTI_[A-Za-z0-9_-]+")


def check(item):
    if not isinstance(item, dict) or not isinstance(item.get("body"), str):
        return "refuse:item_unreadable"
    if item.get("issue_num") is not None:
        return "refuse:private_item_has_issue"
    body = item["body"]
    if not PRIVATE_MARKER_RE.search(body):
        return "refuse:not_a_private_item"
    if item.get("status") != "Ready":
        return "refuse:not_ready"
    if PROTECTED_PATHS_RE.search(body):
        return "refuse:private_protected_paths"
    fp = hashlib.sha256(json.dumps([item.get("status"), item.get("title") or "", body],
                                   ensure_ascii=True).encode()).hexdigest()[:16]
    return f"ok:{fp}"


def run_tokens(item_id, base=None):
    """The public tokens of this host's runs of the item (run.json), and
    whether a run.json could not be read."""
    base = Path(base or os.environ.get("CFGMS_FSM_RUNS_DIR") or
                Path.home() / ".cache" / "cfgms-fsm-runs")
    tokens, unreadable = set(), False
    try:
        names = os.listdir(base)
    except FileNotFoundError:
        return tokens, False
    except OSError:
        return tokens, True
    for name in names:
        f = base / name / "run.json"
        if not f.is_file():
            continue
        try:
            p = json.loads(f.read_text())
        except (OSError, ValueError):
            unreadable = True
            continue
        if p.get("item_id") == item_id and p.get("public_token"):
            tokens.add(str(p["public_token"]))
    return tokens, unreadable


def runs(item_id, token):
    tokens, unreadable = run_tokens(item_id)
    if unreadable:
        return "refuse:run_index_unreadable"
    if not tokens:
        return "ok"
    if token == "-":
        return "refuse:work_key_cleared"
    if tokens != {token}:
        return "refuse:work_key_changed"
    return "ok"


def _keys(stdin_text):
    data = json.loads(stdin_text)
    if not isinstance(data, list):
        raise ValueError("not a list")
    return [(str(d.get("item_id")), str(d.get("work_key"))) for d in data if isinstance(d, dict)]


def _taken_numbers(keys, item_id):
    taken = set()
    for iid, key in keys:
        if iid == item_id:
            continue
        if workkey.is_token(key):
            taken.add(workkey.number_of(key))
    return taken


def pick(item_id, stdin_text):
    try:
        keys = _keys(stdin_text)
    except (ValueError, TypeError):
        return "refuse:work_keys_unreadable"
    taken = _taken_numbers(keys, item_id)
    for _ in range(20):
        t = workkey.new_token()
        if workkey.number_of(t) not in taken:
            return f"token:{t}"
    return "refuse:work_key_no_free_number"


def verify(item_id, token, stdin_text):
    if not workkey.is_token(token):
        return "refuse:work_key_invalid"
    try:
        keys = _keys(stdin_text)
    except (ValueError, TypeError):
        return "refuse:work_keys_unreadable"
    if not any(iid == item_id and key == token for iid, key in keys):
        return "refuse:work_key_changed"
    if workkey.number_of(token) in _taken_numbers(keys, item_id):
        return "refuse:work_key_collision"
    return "ok"


def main(argv):
    if len(argv) >= 2 and argv[1] == "check" and len(argv) == 2:
        try:
            item = json.loads(sys.stdin.read())
        except ValueError:
            item = None
        print(check(item))
    elif len(argv) == 4 and argv[1] == "runs" and ITEM_RE.fullmatch(argv[2]):
        print(runs(argv[2], argv[3]))
    elif len(argv) == 3 and argv[1] == "pick" and ITEM_RE.fullmatch(argv[2]):
        print(pick(argv[2], sys.stdin.read()))
    elif len(argv) == 4 and argv[1] == "verify" and ITEM_RE.fullmatch(argv[2]):
        print(verify(argv[2], argv[3], sys.stdin.read()))
    else:
        print("usage: private_start.py check | runs <ITEM> <T|-> | pick <ITEM> | verify <ITEM> <T>",
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
