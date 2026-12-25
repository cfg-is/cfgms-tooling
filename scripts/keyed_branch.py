#!/usr/bin/env python3
"""The branch name of a keyed slice, a slice of a private run
(fsm/workkey.py slice_branch): `feature/slice-<T>-<n>`. One rule for the Python
callers (private_review.py, lib/public-text-check.py, po-cycle-preflight.py,
the lock-sweep of pipeline-helper.sh). The shell callers use
lib/keyed-branch.sh, which holds the same two tests; test-private-review.py
checks that the two agree.

  exact(branch)     (token, n) for the exact form, else None. <T> is eight
                    characters of a-z2-7, <n> a number from 1 with no leading
                    zero; nothing before, nothing after.
  in_space(branch)  True for any name that holds `feature/slice-` in any letter
                    case, anywhere: the keyed name space. An exact name is in
                    it. A name in it that is not exact is a NEAR MISS, which no
                    flow takes (no review prompt, no story way, no comment
                    posted without a guard).
  near_miss(branch) in_space and not exact.

No imports beyond the standard library: the preflight loads this file.
"""
import re

#: The letters are listed because a range can match other characters in a UTF-8
#: locale; re.ASCII keeps the digits ASCII.
KEYED_BRANCH_RE = re.compile(r"feature/slice-([abcdefghijklmnopqrstuvwxyz234567]{8})-([1-9][0-9]*)", re.ASCII)


def exact(branch):
    m = KEYED_BRANCH_RE.fullmatch(branch or "")
    return (m.group(1), int(m.group(2))) if m else None


def in_space(branch):
    return "feature/slice-" in (branch or "").lower()


def near_miss(branch):
    return in_space(branch) and exact(branch) is None
