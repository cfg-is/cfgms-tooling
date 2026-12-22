#!/usr/bin/env python3
"""
held_watch.py: the file probe behind the `held_new` and `handoff_new` events of
pipeline-watch.sh.

  held_watch.py <memory_dir> <canon_dir>

Prints one row per line, tab separated:

  ok<TAB>held        <memory>/held and <canon>/decisions could be listed
  ok<TAB>handoff     <memory>/areas/shared/handoffs/reeve could be listed
  held<TAB><name>    an OPEN held question (see below)
  handoff<TAB><name> a hand-off file for Reeve

A section without its `ok` row was unreadable: the caller keeps its previous
state for it. Nothing else is printed; the exit status is always 0.

Open held question: the rule of audit_close.open_held. A <memory>/held/*.md file
is settled when its front matter says `outcome: decided` or `outcome: sent-back`,
or when a canon decisions/*.md names its file name. Every other file is open,
including one whose front matter cannot be read: a question is not dropped
because its file is odd.

Names are data from agents. Every name is cut to [A-Za-z0-9._-] (any other
character becomes `?`), 120 characters at most, and only regular files (no
link) with the suffix .md are listed, 200 rows at most for each folder.
"""
import os
import re
import stat
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "fsm"))
import audit_close  # noqa: E402

MAX_ROWS = 200
NAME_MAX = 120


def clean(name):
    return re.sub(r"[^A-Za-z0-9._-]", "?", name)[:NAME_MAX]


def regular_md(folder):
    """Sorted names of the regular .md files of `folder`, or None when it
    cannot be listed."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    out = []
    for name in names:
        if not name.endswith(".md"):
            continue
        try:
            if not stat.S_ISREG(os.lstat(os.path.join(folder, name)).st_mode):
                continue
        except OSError:
            continue
        out.append(name)
    return out[:MAX_ROWS]


def open_held_names(memory, canon):
    """Names of the open held files, or None when they cannot be told."""
    held_dir = os.path.join(memory, "held")
    dec_dir = os.path.join(canon, "decisions")
    names = regular_md(held_dir)
    dec_names = regular_md(dec_dir)
    if names is None or dec_names is None:
        return None
    pending = []
    for name in names:
        text = audit_close._read_text(os.path.join(held_dir, name), audit_close.HELD_MAX, strict=True)
        outcome = (audit_close._front_matter(text) or {}).get("outcome", "").lower()
        if outcome in ("decided", "sent-back"):
            continue
        pending.append(name)
    if not pending:
        return []
    canon_text = "\n".join(audit_close._read_text(os.path.join(dec_dir, d), audit_close.DECISION_MAX) or ""
                           for d in dec_names)
    return [n for n in pending if not audit_close._names(canon_text, n)]


def main(argv):
    if len(argv) != 3:
        return 0
    memory, canon = argv[1], argv[2]
    held = open_held_names(memory, canon)
    if held is not None:
        print("ok\theld")
        for name in held:
            print("held\t" + clean(name))
    hand = regular_md(os.path.join(memory, "areas", "shared", "handoffs", "reeve"))
    if hand is not None:
        print("ok\thandoff")
        for name in hand:
            print("handoff\t" + clean(name))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
