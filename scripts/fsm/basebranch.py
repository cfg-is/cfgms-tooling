#!/usr/bin/env python3
"""
basebranch: the cfgms branch the pipeline merges into (the base of every pull
request, the branch with the merge queue, the branch clones start from). The
Python twin of scripts/lib/base-branch.sh; the two must accept and refuse the
same values.

The value, first match wins:
  1. CFGMS_BASE_BRANCH in the environment
  2. main (develop is retired: frozen and read-only)

The FSM supervisor reads `fsm_name()`: CFGMS_FSM_BASE_BRANCH first (the older
FSM-only override), then the value above. A run keeps the base it started
with: it is written into the run's run.json and a resumed run reads it there.

The value must be a plain branch name: letters, digits and . _ - in components
joined by single /, at most 100 characters, no "..", not ending in ".lock" or
".", not HEAD. Anything else is refused (fail closed): the value goes into git
refspecs, GitHub search strings and GraphQL variables.

Other scripts outside scripts/fsm load this file by path (importlib), so it
imports nothing outside the standard library.
"""

import os
import re

DEFAULT = "main"
ENV = "CFGMS_BASE_BRANCH"
FSM_ENV = "CFGMS_FSM_BASE_BRANCH"

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*")


class InvalidBaseBranch(ValueError):
    pass


def valid(value):
    """True when `value` is an accepted branch name."""
    return (isinstance(value, str) and 1 <= len(value) <= 100
            and _NAME_RE.fullmatch(value) is not None
            and ".." not in value and not value.endswith(".lock")
            and not value.endswith(".") and value != "HEAD")


def check(value, source=ENV):
    """`value` when it is accepted; InvalidBaseBranch otherwise."""
    if not valid(value):
        raise InvalidBaseBranch(f"{source} {value!r} is not a plain branch name "
                                f"(letters, digits, . _ - and /)")
    return value


def name(environ=None):
    """The base branch: CFGMS_BASE_BRANCH, else main. Validated."""
    env = os.environ if environ is None else environ
    return check(env.get(ENV) or DEFAULT)


def fsm_name(environ=None):
    """The base branch of a new FSM run: CFGMS_FSM_BASE_BRANCH, else name()."""
    env = os.environ if environ is None else environ
    if env.get(FSM_ENV):
        return check(env[FSM_ENV], FSM_ENV)
    return name(env)


def remote_ref(branch):
    """refs/remotes/origin/<branch>: the name clones and workspaces give the
    fetched base."""
    return f"refs/remotes/origin/{check(branch, 'base branch')}"


def heads_ref(branch):
    """refs/heads/<branch> on the remote."""
    return f"refs/heads/{check(branch, 'base branch')}"
