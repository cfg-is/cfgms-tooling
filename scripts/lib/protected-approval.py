#!/usr/bin/env python3
"""Write or show the host's approval record of an issue's `## Protected Paths`
section (fsm/protected_approval.py; EPIC-DESIGN.md section 7).

Used by pipeline-helper.sh `file-fix-protected`, `approve-protected` and
`protected-status`. The record directory is
`protected_approval.approval_dir()`: `~/.local/state/cfgms/protected-approvals`
(the home from the password database), or the test seam directory only with
CFGMS_TEST_SEAMS=1.

Command line:

  protected-approval.py write <issue> <body_file>
      Checks the body with the rules of `strict-protected-paths.py body-list`
      (no NUL or other control character; one `## Protected Paths` section;
      every line one exact path in backticks), from the same bytes it then
      hashes, and writes the record. Prints `APPROVED:#<n>:<path>` for each
      path and `APPROVAL_RECORD:<file>`. Exit 0; 3 the section is refused
      (one `refused: ...` line per problem); 4 a control character; 1 the
      record cannot be written.

  protected-approval.py status <issue> <body_file>
      Read-only. Prints one line `PROTECTED_STATUS:#<n>:<state>`:
      `approved`, `not_approved` (no record), `changed` (a record of another
      section text: the section changed since approval), `no_section`, or
      `invalid (<why>)`. Exit 0 for `approved` and `no_section`, 3 otherwise.
"""
import importlib.util
import os
import re
import sys

sys.dont_write_bytecode = True
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), "fsm"))

import outputs  # noqa: E402
import protected_approval as PA  # noqa: E402


def _strict():
    spec = importlib.util.spec_from_file_location(
        "strict_protected_paths", os.path.join(_HERE, "strict-protected-paths.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _issue(arg):
    if not re.fullmatch(r"[1-9][0-9]{0,9}", arg or ""):
        raise SystemExit(f"invalid issue number: {arg!r}")
    return int(arg)


def _read(path):
    with open(path, "rb") as fh:
        return fh.read().decode("utf-8", "surrogateescape")


def cmd_write(issue, body_file):
    sp = _strict()
    body = _read(body_file)
    if sp.has_control(body):
        print("control")
        return 4
    paths, problems = sp.section_paths(body)
    if problems:
        for p in problems:
            print(f"refused: {p}")
        return 3
    directory, seam = PA.approval_dir()
    if seam:
        print(f"TEST SEAM: approval record written to {directory}")
    try:
        PA.write_record(issue, body, outputs._preflight(), paths, directory)
    except PA.ApprovalError as exc:
        print(f"error: {exc}")
        return 1
    for p in paths:
        print(f"APPROVED:#{issue}:{p}")
    print(f"APPROVAL_RECORD:{os.path.join(directory, f'{issue}.json')}")
    return 0


def cmd_status(issue, body_file):
    body = _read(body_file)
    try:
        directory, _ = PA.approval_dir()
    except PA.ApprovalError as exc:
        print(f"PROTECTED_STATUS:#{issue}:invalid ({exc})")
        return 3
    state, _, detail = PA.check(issue, body, outputs._preflight(), directory)
    word = {PA.APPROVED: "approved", PA.NO_RECORD: "not_approved", PA.CHANGED: "changed",
            PA.NO_SECTION: "no_section"}.get(state, f"invalid ({detail})")
    print(f"PROTECTED_STATUS:#{issue}:{word}")
    return 0 if state in (PA.APPROVED, PA.NO_SECTION) else 3


def main(argv):
    if len(argv) == 3 and argv[0] in ("write", "status"):
        issue = _issue(argv[1])
        return (cmd_write if argv[0] == "write" else cmd_status)(issue, argv[2])
    print("usage: protected-approval.py write|status <issue> <body_file>", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
