#!/usr/bin/env python3
"""Write or show the host's approval record of an issue body with a
`## Protected Paths` section (fsm/protected_approval.py; EPIC-DESIGN.md
section 7). The hash covers the whole body except `## Founder Notes`.

Used by pipeline-helper.sh `approve-protected` and `protected-status`, and
by `lib/protected-judge.py` (pipeline-helper.sh `protected-judge`), which
runs `write` on its judge's approve. `file-fix-protected` writes no record. The record directory is
`protected_approval.approval_dir()`: `~/.local/state/cfgms/protected-approvals`
(the home from the password database), or the test seam directory only with
CFGMS_TEST_SEAMS=1.

Every line it prints has its characters that are not printable ASCII escaped
(`protected_approval.safe`), so a body cannot send control sequences to the
terminal of the person who reads it.

Command line (<repo> is `<owner>/<name>`, the repository of the issue; the
record stores it and the owner start refuses a record of another one):

  protected-approval.py hash <body_file>
      Prints the full body hash, 64 lowercase hex characters (exit 0), or
      `no_section` (exit 3).

  protected-approval.py write <repo> <issue> <body_file> <sha256>
      Refused (exit 6) when CFGMS_AUTONOMOUS is set (not empty/0/false/no).
      Checks the body with the rules of `strict-protected-paths.py body-list`
      (no NUL or other control character; one `## Protected Paths` section;
      every line one exact path in backticks; printable ASCII paths), from
      the same bytes it then hashes. Refused (exit 1) when <sha256> is not
      exactly 64 lowercase hex characters, and (exit 5, `hash_mismatch`)
      when it is not that body's full hash (hmac.compare_digest):
      the approval is of the body that `status` showed (or that the
      judge saw), not one that changed after. Then writes the record. Prints
      `APPROVED:#<n>:<path>` for each path and `APPROVAL_RECORD:<file>`.
      Exit 0; 3 the section is refused (one `refused: ...` line per
      problem); 4 a control character; 1 the record cannot be written or a
      bad argument.

  protected-approval.py status <repo> <issue> <body_file>
      Read-only. Prints `PROTECTED_STATUS:#<n>:<state>`: `approved`,
      `not_approved` (no record), `changed` (the body changed after
      approval), `needs_new_judgement` (an old section-hash record),
      `no_section`, or `invalid (<why>)`. When there is a section it then prints
      `PROTECTED_HASH:#<n>:<sha256>` (the full hash) and `PROTECTED_PATH:#<n>:<path>` for
      each path the owner start reads from it, and
      `PROTECTED_REFUSED:#<n>:<problem>` for each reason `write` would
      refuse it. Exit 0 for `approved` and `no_section`, 3 otherwise.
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

safe = PA.safe


def _strict():
    spec = importlib.util.spec_from_file_location(
        "strict_protected_paths", os.path.join(_HERE, "strict-protected-paths.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _issue(arg):
    if not re.fullmatch(r"[1-9][0-9]{0,9}", arg or ""):
        raise SystemExit(f"invalid issue number: {safe(arg)}")
    return int(arg)


def _repo(arg):
    if not PA.valid_repo(arg):
        raise SystemExit(f"invalid repository: {safe(arg)}")
    return arg


def _read(path):
    with open(path, "rb") as fh:
        return fh.read().decode("utf-8", "surrogateescape")


def autonomous(env=None):
    """True when CFGMS_AUTONOMOUS is set to anything but empty, 0, false or
    no (any case): the rule of pipeline-helper.sh strict_refuse_autonomous."""
    v = (os.environ if env is None else env).get("CFGMS_AUTONOMOUS", "").strip().lower()
    return v not in ("", "0", "false", "no")


def _hash(body):
    return PA.approval_hash(body, outputs._preflight())


def cmd_hash(body_file):
    h = _hash(_read(body_file))
    if h is None:
        print("no_section")
        return 3
    print(h)
    return 0


def cmd_write(repo, issue, body_file, want):
    if autonomous():
        print("refused: CFGMS_AUTONOMOUS is set (autonomous agents do not approve Protected Paths)")
        return 6
    if not PA.valid_sha256(want):
        print("error: the hash must be the full body hash, 64 lowercase hex characters "
              "(from protected-status)")
        return 1
    sp = _strict()
    body = _read(body_file)
    if sp.has_control(body):
        print("control")
        return 4
    paths, problems = sp.section_paths(body)
    if problems:
        for p in problems:
            print(f"refused: {p}")          # section_paths escapes what it quotes
        return 3
    have = _hash(body)
    if not PA.same_hash(have, want):
        print(f"hash_mismatch: the body hash is now {safe(have)}, not {want}; "
              "run protected-status again and check the paths")
        return 5
    directory, seam = PA.approval_dir()
    if seam:
        print(f"TEST SEAM: approval record written to {safe(directory)}")
    try:
        PA.write_record(issue, body, outputs._preflight(), paths, directory, repo=repo)
    except PA.ApprovalError as exc:
        print(f"error: {safe(exc)}")
        return 1
    for p in paths:
        print(f"APPROVED:#{issue}:{safe(p)}")
    print(f"APPROVAL_RECORD:{safe(os.path.join(directory, f'{issue}.json'))}")
    return 0


def cmd_status(repo, issue, body_file):
    body = _read(body_file)
    pf = outputs._preflight()
    try:
        directory, _ = PA.approval_dir()
    except PA.ApprovalError as exc:
        print(f"PROTECTED_STATUS:#{issue}:invalid ({safe(exc)})")
        return 3
    state, _, detail = PA.check(issue, body, pf, directory, repo)
    word = {PA.APPROVED: "approved", PA.NO_RECORD: "not_approved", PA.CHANGED: "changed",
            PA.OLD_FORMAT: "needs_new_judgement",
            PA.NO_SECTION: "no_section"}.get(state, f"invalid ({detail})")
    print(f"PROTECTED_STATUS:#{issue}:{safe(word)}")
    if state != PA.NO_SECTION:
        try:
            sec = PA.section_text(body, pf)
        except Exception:                            # nothing more to show
            sec = None
        if sec is not None:
            print(f"PROTECTED_HASH:#{issue}:{_hash(body)}")
            for p in pf.extract_scope_paths(sec):
                print(f"PROTECTED_PATH:#{issue}:{safe(p)}")
            sp = _strict()
            problems = ["the body has a NUL or another control character"] if sp.has_control(body) \
                else sp.section_paths(body)[1]
            for p in problems:                       # section_paths escapes what it quotes
                print(f"PROTECTED_REFUSED:#{issue}:{p}")
    return 0 if state in (PA.APPROVED, PA.NO_SECTION) else 3


def main(argv):
    if len(argv) == 2 and argv[0] == "hash":
        return cmd_hash(argv[1])
    if len(argv) == 5 and argv[0] == "write":
        return cmd_write(_repo(argv[1]), _issue(argv[2]), argv[3], argv[4])
    if len(argv) == 4 and argv[0] == "status":
        return cmd_status(_repo(argv[1]), _issue(argv[2]), argv[3])
    print("usage: protected-approval.py hash <body_file> | "
          "write <repo> <issue> <body_file> <sha256> | status <repo> <issue> <body_file>",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
