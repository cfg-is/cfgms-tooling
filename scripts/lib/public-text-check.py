#!/usr/bin/env python3
"""Check a public comment on a keyed slice pull request with the public-text
guard of its private run (fsm/publicguard.py). One check: no second word list.
Never prints the checked text or a term of a hit.

  public-text-check.py check <branch> <file|->

<branch> is the head branch of the pull request. A branch that is not a keyed
slice (`feature/slice-<T>-<n>`) is not checked: exit 0. For a keyed slice the
guard data is the file named by CFGMS_PUBLIC_GUARD_FILE (the reviewer's
container: the host mounts it read-only), else the newest guard file of this
host's private run with the token <T> (private_review.py).

Exit codes:
  0  not a keyed slice, or no hit
  3  a hit: prints `PUBLIC_TEXT_REFUSED:<kind>[,<kind>...]` (the kinds of
     publicguard.Hit: a code, never the term)
  4  a keyed slice and the guard cannot run (no data, data that does not load,
     the text cannot be read): prints `PUBLIC_TEXT_GUARD_UNAVAILABLE`
  2  bad arguments
Callers refuse on 3 and on 4 (fail closed).
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "fsm"))

import private_review  # noqa: E402
import publicguard  # noqa: E402

TEXT_CAP = 1024 * 1024


def read_text(path):
    try:
        data = sys.stdin.buffer.read(TEXT_CAP + 1) if path == "-" else Path(path).read_bytes()
    except (OSError, ValueError):
        return None
    if len(data) > TEXT_CAP:
        return None
    return data.decode("utf-8", errors="replace")


def load_guard(token):
    env = os.environ.get("CFGMS_PUBLIC_GUARD_FILE")
    if env:
        p = Path(env)
        if p.name != publicguard.FILE_NAME:
            raise publicguard.GuardUnavailable("guard file name")
        return publicguard.Guard.load(p.parent)
    f = private_review.find_guard_file(token)
    if f is None:
        raise publicguard.GuardUnavailable("no guard data")
    return publicguard.Guard.load(f.parent)


def main(argv):
    if len(argv) != 4 or argv[1] != "check":
        print(__doc__, file=sys.stderr)
        return 2
    token = private_review.keyed_token(argv[2])
    if token is None:
        if "feature/slice-" in argv[2].lower():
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
    except publicguard.GuardUnavailable:
        print("PUBLIC_TEXT_GUARD_UNAVAILABLE")
        return 4
    except Exception:  # any other failure: the guard did not run
        print("PUBLIC_TEXT_GUARD_UNAVAILABLE")
        return 4
    if hits:
        kinds = sorted({h.kind for h in hits})
        print("PUBLIC_TEXT_REFUSED:" + ",".join(kinds))
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
