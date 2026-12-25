#!/usr/bin/env python3
"""Check a public comment on a keyed slice pull request with the public-text
guard of its private run (fsm/publicguard.py). One check: no second word list.
Never prints the checked text or a term of a hit.

  public-text-check.py check <branch> <file|-> [--shape review | --refuse-keyed]

--shape review: the text is the comment of a review of a keyed slice
(`pipeline-helper.sh comment`). It has one of two fixed forms and nothing else:
the four lines of a verdict (marker, `## Acceptance Review \u2014 PASS|FAIL`,
`Reviewed head: <40 hex>`, and the count line `No findings.` or `<n> findings
were given to the owner.`), or the one line `The review waits for the checks to finish.`. Any other text
is refused after the guard check.

<branch> is the head branch of the pull request. A branch that is not a keyed
slice (`feature/slice-<T>-<n>`) is not checked: exit 0. For a keyed slice the
guard data is the file named by CFGMS_PUBLIC_GUARD_FILE (the reviewer's
container: the host mounts it read-only), else the newest guard file of this
host's private run with the token <T> (private_review.py).

Exit codes:
  0  not a keyed slice, or no hit
  3  a hit: prints `PUBLIC_TEXT_REFUSED:<kind>[,<kind>...]` (the kinds of
     publicguard.Hit: a code, never the term)
  6  --refuse-keyed: a keyed slice (or the keyed name space): prints
     `PUBLIC_TEXT_KEYED_REFUSED`, no text is read
  5  --shape: a keyed slice and a text that has neither form: prints
     `PUBLIC_TEXT_SHAPE_REFUSED`
  4  a keyed slice and the guard cannot run (no data, data that does not load,
     the text cannot be read): prints `PUBLIC_TEXT_GUARD_UNAVAILABLE`
  2  bad arguments
Callers refuse on 3 and on 4 (fail closed).
"""
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "fsm"))

import keyed_branch  # noqa: E402
import private_review  # noqa: E402
import publicguard  # noqa: E402

TEXT_CAP = 1024 * 1024
SHAPE_WAIT = "The review waits for the checks to finish."
_VERDICT_RE = re.compile(
    r"<!-- cfgms-acceptance-review -->\n"
    r"## Acceptance Review \u2014 (?:PASS|FAIL)\n"
    r"Reviewed head: [0-9a-f]{40}\n"
    r"(?:No findings\.|[1-9][0-9]* findings were given to the owner\.|1 finding was given to the owner\.)")


def review_shape(text):
    """The text with spaces at the ends of its lines and blank lines at its
    start and end taken off (and one newline at the end), when that is a
    verdict comment or the wait line and nothing else; else None. Every
    other character must match."""
    lines = [ln.rstrip(" \t") for ln in text.replace("\r\n", "\n").split("\n")]
    while lines and lines[0] == "":
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    body = "\n".join(lines)
    if body == SHAPE_WAIT or _VERDICT_RE.fullmatch(body):
        return body + "\n"
    return None


def write_back(path, text):
    """Replace the file with `text` (the stripped comment, which is the text
    that is posted). False when it cannot be done."""
    if path == "-":
        return True
    try:
        fd = os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_NOCTTY)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        return True
    except OSError:
        return False


def read_text(path):
    """The text, or None (unreadable, over TEXT_CAP, or not a regular file:
    a FIFO is never waited for)."""
    try:
        data = sys.stdin.buffer.read(TEXT_CAP + 1) if path == "-" else private_review.read_regular(path, TEXT_CAP)
    except (OSError, ValueError):
        return None
    if data is None or len(data) > TEXT_CAP:  # (the stdin read is one byte over the cap at most)
        return None
    return data.decode("utf-8", errors="replace")


def load_guard(token):
    """The guard of the comment check: private_review.load_comment_guard (the
    run's guard data and the judge verdict names), from the file named by
    CFGMS_PUBLIC_GUARD_FILE (the reviewer's container) or from this host's
    newest run with the token."""
    env = os.environ.get("CFGMS_PUBLIC_GUARD_FILE")
    if env:
        return private_review.load_comment_guard(env)
    f = private_review.find_guard_file(token)
    if f is None:
        raise publicguard.GuardUnavailable("no guard data")
    return private_review.load_comment_guard(f)


def main(argv):
    shape = refuse_keyed = False
    if len(argv) == 6 and argv[4] == "--shape" and argv[5] == "review":
        shape, argv = True, argv[:4]
    elif len(argv) == 5 and argv[4] == "--refuse-keyed":
        refuse_keyed, argv = True, argv[:4]
    if len(argv) != 4 or argv[1] != "check":
        print(__doc__, file=sys.stderr)
        return 2
    token = private_review.keyed_token(argv[2])
    if refuse_keyed:
        if token is not None or keyed_branch.in_space(argv[2]):
            print("PUBLIC_TEXT_KEYED_REFUSED")
            return 6
        return 0
    if token is None:
        if keyed_branch.in_space(argv[2]):
            # the keyed name space, but not the exact form: no run to take
            # guard data from. Refused, never posted unchecked.
            print("PUBLIC_TEXT_GUARD_UNAVAILABLE")
            return 4
        return 0
    text = read_text(argv[3])
    try:
        if text is None:
            raise publicguard.GuardUnavailable("text unreadable")
        guard = load_guard(token)
        hits = guard.check_texts({"round comment": text})
    except Exception:  # no guard data, data that does not load, any failure: the guard did not run
        print("PUBLIC_TEXT_GUARD_UNAVAILABLE")
        return 4
    if hits:
        kinds = sorted({h.kind for h in hits})
        print("PUBLIC_TEXT_REFUSED:" + ",".join(kinds))
        return 3
    if shape:
        stripped = review_shape(text)
        if stripped is None or not write_back(argv[3], stripped):
            print("PUBLIC_TEXT_SHAPE_REFUSED")
            return 5
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
