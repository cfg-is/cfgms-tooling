#!/usr/bin/env python3
"""
The banned phrases of the acceptance reviewer, checked at `slice-submit`.

The reviewer fails a pull request that adds a line with one of these phrases
(`.claude/agents/acceptance-reviewer.md`, "Banned-phrase scan on diff
additions"). Found there, a phrase costs a validator run and a review round.
epic.py runs the same scan before a submit takes a round.

One source: the list is read from the reviewer's own file on the base branch,
never from the candidate. A file with no readable list gives no phrases: the
submit goes on, and the reviewer still scans.
"""
import re

REVIEWER_FILE = ".claude/agents/acceptance-reviewer.md"
_HEAD_RE = re.compile(r"^\s*(?:\d+\.\s+)?\*\*Banned-phrase scan\b")
_ITEM_RE = re.compile(r"^\s*-\s+`([^`]{3,80})`\s*$")
#: The reviewer's one exception: `// Deferred: tracked in #NNN`.
_DEFERRED_RE = re.compile(r"\bDeferred: tracked in #\d+")
HITS_MAX = 200


def phrases(reviewer_text):
    """The phrases in the list below the "Banned-phrase scan" line, in order;
    [] when there is no such line or no list directly below it."""
    out, inside = [], False
    for ln in (reviewer_text or "").splitlines():
        if not inside:
            inside = bool(_HEAD_RE.match(ln))
            continue
        m = _ITEM_RE.match(ln)
        if m:
            out.append(m.group(1))
        elif out or ln.strip():
            break
    return out


def hits(added, removed, words):
    """[(path, line number, phrase)] of the added lines that hold a phrase,
    in any letter case. `added` is [(path, [(line number, text)])], `removed`
    the texts of the removed lines. A line that the same diff removes
    somewhere (moved code) is not new, and a Deferred line is the reviewer's
    exception: neither is a hit."""
    low = [(w, w.lower()) for w in words]
    gone = {t.strip() for t in removed}
    out = []
    for path, lines in added:
        for ln, text in lines:
            found = next((w for w, lw in low if lw in text.lower()), None)
            if found is None or text.strip() in gone or _DEFERRED_RE.search(text):
                continue
            out.append((path, ln, found))
            if len(out) >= HITS_MAX:
                return out
    return out


def refusal(found, shown=12):
    """The answer to the owner: what to change, and that no round was used."""
    where = "; ".join(f"{path[:120]}:{ln} \"{w}\"" for path, ln, w in found[:shown])
    more = f"; and {len(found) - shown} more" if len(found) > shown else ""
    return (f"an added line holds a phrase that the reviewer refuses: {where}{more}. Finish the "
            f"code, or say in other words what it does, and submit again. This request used no round.")
