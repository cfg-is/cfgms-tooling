#!/usr/bin/env python3
"""Check a body for the private-security-draft marker. Never prints the body.

  private-marker.py check <file|->          marker anywhere in the text?
  private-marker.py private-fix <file>      rules for file-private-fix

`check` exit codes: 0 no marker, 3 marker found, 2 the text cannot be read
(callers refuse on 2: fail closed).
`private-fix` exit codes: 0 ok, 4 first line is not exactly the marker line,
5 a routing marker that must not be there (owner-flow, owner-followup),
2 cannot read.

The marker pattern is the one in po-cycle-preflight.py
(PRIVATE_SECURITY_MARKER_RE); a test keeps the two equal. It matches in any
case and with any spacing. pipeline-helper.sh and project-queue.sh both call
this file, so no other place holds the pattern.
"""
import re
import sys

PRIVATE_SECURITY_MARKER_RE = re.compile(r"<!--\s*private-security-draft\s*-->", re.IGNORECASE)
# Routing markers a private fix must not carry (same patterns as the preflight).
FORBIDDEN_RE = re.compile(r"<!--\s*(?:owner-flow|owner-followup)\s*-->", re.IGNORECASE)
MARKER_LINE = "<!-- private-security-draft -->"


def read(path):
    try:
        data = sys.stdin.buffer.read() if path == "-" else open(path, "rb").read()
    except (OSError, ValueError):
        return None
    return data.decode("utf-8", errors="replace")


def main(argv):
    if len(argv) != 3 or argv[1] not in ("check", "private-fix"):
        return 2
    text = read(argv[2])
    if text is None:
        return 2
    if argv[1] == "check":
        return 3 if PRIVATE_SECURITY_MARKER_RE.search(text) else 0
    if text.split("\n", 1)[0] != MARKER_LINE:
        return 4
    if FORBIDDEN_RE.search(text):
        return 5
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
