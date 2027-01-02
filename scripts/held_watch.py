#!/usr/bin/env python3
"""
held_watch.py: the file probe behind the `held_new` and `handoff_new` events of
pipeline-watch.sh.

  held_watch.py <memory_dir> <canon_dir> <held_first_run: 0|1>

Prints one row per line, tab separated:

  ok<TAB>held        <memory>/held could be listed
  ok<TAB>handoff     <memory>/areas/shared/handoffs/reeve could be listed
  held<TAB><name>    a held file to report
  held_quiet<TAB><name>  a held file to record without a report (a settled one, first run)
  handoff<TAB><name> a hand-off file

A section without its `ok` row was unreadable: the caller keeps its state. A
folder that does not exist (the memory folder itself does) is an empty list.
Nothing is cut: every .md file that is a regular file (no link) is listed. The
caller limits what it reports in one poll.

Only a first run (held_first_run=1) reads file contents: then a held file is
listed when it is open by the rule of audit_close.open_held, run for each epic
the files name. A file that rule cannot read, and every file of an epic for
which it cannot tell, is listed too: when in doubt, report. The one line of the
epic's body (`Settled held question:`) needs GitHub, so it is not used here; a
question settled only that way is reported once too often. Later polls list
every name and read nothing: a new held file is reported whether it is open or
not.

Names are data from agents. A name that has a character outside
[A-Za-z0-9._-] or is longer than 120 characters is cut to that set (other
characters become `?`) and gets `~<8 hex of the sha1 of the real name>`, so the
event still names one file.
"""
import hashlib
import os
import re
import stat
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "fsm"))
import audit_close  # noqa: E402

NAME_MAX = 120


def clean(name):
    safe = re.sub(r"[^A-Za-z0-9._-]", "?", name)
    if safe == name and len(name) <= NAME_MAX:
        return name
    digest = hashlib.sha1(os.fsencode(name)).hexdigest()[:8]
    return safe[:NAME_MAX] + "~" + digest


def regular_md(folder, parent):
    """Sorted names of the regular .md files of `folder`; [] when it does not
    exist but `parent` does; None when it cannot be listed."""
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return [] if os.path.isdir(parent) else None
    except OSError:
        return None
    out = []
    for name in names:
        if not name.endswith(".md"):
            continue
        try:
            if stat.S_ISREG(os.lstat(os.path.join(folder, name)).st_mode):
                out.append(name)
        except OSError:
            continue
    return out


def first_run_names(memory, canon, names):
    """The names of `names` that the first run reports, or None when the canon
    decisions folder cannot be listed."""
    if not names:
        return []
    if not os.path.isdir(os.path.join(canon, "decisions")):
        return None
    held_dir = os.path.join(memory, "held")
    epics_of = {n: audit_close._held_meta(n, os.path.join(held_dir, n))[0] for n in names}
    out = {n for n in names if not epics_of[n]}           # no epic readable: report
    for epic in sorted(set().union(*[e for e in epics_of.values() if e])):
        found, _why = audit_close.open_held(epic, memory, canon)
        if found is None:                                 # cannot tell: report all of the epic
            out.update(n for n in names if epics_of[n] and epic in epics_of[n])
        else:
            out.update(found)
    return [n for n in names if n in out]


def main(argv):
    if len(argv) != 4:
        return 0
    memory, canon, first = argv[1], argv[2], argv[3] == "1"
    held = regular_md(os.path.join(memory, "held"), memory)
    report = held
    if held is not None and first:
        report = first_run_names(memory, canon, held)
        if report is None:
            held = None
    if held is not None:
        print("ok\theld")
        for name in held:
            print(("held\t" if name in report else "held_quiet\t") + clean(name))
    hand = regular_md(os.path.join(memory, "areas", "shared", "handoffs", "reeve"), memory)
    if hand is not None:
        print("ok\thandoff")
        for name in hand:
            print("handoff\t" + clean(name))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
