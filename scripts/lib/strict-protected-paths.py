#!/usr/bin/env python3
"""Read the `## Protected Paths` section of a strict-filing body.

Used by pipeline-helper.sh `file-fix` and `file-fix-protected`.

An owner run may change a protected path (`snapshot.PROTECTED_GLOBS`, plus
the run's gate scripts) only when its issue body unlocks it
(`epic.protected_allowlist`, EPIC-DESIGN.md section 7). `## Protected Paths`
is the section that unlocks protected paths, and it is added only on the
founder's release. This file reads that section with the reader the owner
run uses (`extract_section`, `SECTION_RE`, `_header_matches` and
`extract_scope_paths` in po-cycle-preflight.py, loaded through
`fsm/outputs.py` `_preflight`, the loader `outputs.strip_protected_paths`
uses), so a check here and the owner run cannot read a body differently
when both run the same tooling revision. A newer reader in the owner run can
take a heading form this copy does not know.

Command line (exit 0 on success, 3 on a refusal, 4 on a control character,
1 when it cannot run):

Both commands refuse (exit 4, "control") a body with a NUL or another
control character other than tab, LF and CR: a layer that drops such a
character later can make a heading appear that no check saw.

  strict-protected-paths.py body-check <body_file>
      `file-fix`. Prints "absent" (exit 0), or "present" (exit 3) when the
      reader finds a `## Protected Paths` section: any heading form the
      reader takes (decorated, `## protected paths:`), CRLF line ends, and
      a heading inside a code fence (the reader counts it). The check also
      reads the body with invisible characters removed (BOM, zero-width,
      soft hyphen; every format, surrogate and C1 control character; variation
      selectors; fillers), with U+2028/U+2029/U+0085 as line ends, and in
      Unicode NFKC form, and refuses a section found in any of them.

  strict-protected-paths.py body-list <body_file>
      `file-fix-protected`. The section must be there once and non-empty,
      and every non-blank line in it must be one list item that names one
      exact file path in backticks (a ` — reason` after it is allowed): no glob, no directory, no `.`/`..`, not
      absolute, printable ASCII only, and a path the reader reads
      (`extract_scope_paths`). Every printed problem has its characters
      that are not printable ASCII escaped (`\\u202e`). Prints
      the paths, one per line (exit 0), or one line per problem, each
      starting with "refused: " (exit 3).
"""
import os
import re
import sys
import unicodedata

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fsm"))

import outputs  # noqa: E402  (the reader loader and the section name)

# One list item that names one path in backticks, optionally followed by a
# reason after a separator the section parser treats as commentary
# (`ITEM_SEPARATOR_RE`: " — ", " – ", " -- ", " - ").
_ITEM_RE = re.compile(r"^\s*[-*+]\s+`([^`]+)`(?:\s+(?:—|–|--|-)\s+.*)?\s*$")
_GLOB_CHARS = set("*?[]{}")


def _read(path):
    with open(path, "rb") as fh:
        return fh.read().decode("utf-8", "surrogateescape")


# Characters a renderer or a sanitizer can drop without a visible change.
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))


def has_control(text):
    """True for NUL or any C0 control character other than tab, LF and CR,
    and for DEL."""
    return any((ord(c) < 32 and c not in "\t\n\r") or ord(c) == 127 for c in text)


# Other line separators a later layer can turn into a line end.
_LINE_SEPS = {0x2028: "\n", 0x2029: "\n", 0x85: "\n"}
# Fillers that render as nothing and are not in a format category.
_FILLERS = {0x3164, 0xFFA0, 0x115F, 0x1160, 0x2800, 0x034F}


def _bare(text, seps_are_line_ends):
    """The body with every character removed that can be dropped without a
    visible change: format (Cf), surrogate (Cs) and control (Cc) characters
    other than tab and LF, variation selectors, and fillers. U+2028, U+2029
    and U+0085 become LF first when `seps_are_line_ends`, else they are
    removed (a later layer can do either). These characters are not refused (emoji use
    some of them); only a section found in this form is."""
    out = []
    drop = () if seps_are_line_ends else _LINE_SEPS
    for c in (text.translate(_LINE_SEPS) if seps_are_line_ends else text):
        o = ord(c)
        if c in "\t\n":
            out.append(c)
        elif o in drop or unicodedata.category(c) in ("Cf", "Cs", "Cc"):
            continue
        elif 0xFE00 <= o <= 0xFE0F or 0xE0100 <= o <= 0xE01EF or o in _FILLERS:
            continue
        else:
            out.append(c)
    return "".join(out)


def _forms(text):
    """The forms of the body a check that refuses reads: as given; with
    CRLF/CR made LF; with invisible characters removed; in NFKC form; with
    both; and the two `_bare` forms. A heading the reader does not see now cannot be one that it
    sees after GitHub or a sanitizer changes the text. Refusing more is the
    safe direction."""
    seen = set()
    lf = text.replace("\r\n", "\n").replace("\r", "\n")
    stripped = lf.translate(_INVISIBLE)
    bare, bare2 = _bare(lf, True), _bare(lf, False)
    for t in (text, lf, stripped, unicodedata.normalize("NFKC", lf),
              unicodedata.normalize("NFKC", stripped), bare,
              unicodedata.normalize("NFKC", bare), bare2,
              unicodedata.normalize("NFKC", bare2)):
        if t not in seen:
            seen.add(t)
            yield t


def _section_headers(pf, text):
    """Headings the reader takes as the section (the predicate of
    `outputs.strip_protected_paths`)."""
    name = outputs.PROTECTED_SECTION
    return [m for m in pf.SECTION_RE.finditer(text)
            if m.group(1).strip().lower() == name.lower() or pf._header_matches(m.group(1), name)]


def has_section(text):
    pf = outputs._preflight()
    return any(pf.extract_section(t, outputs.PROTECTED_SECTION) is not None or _section_headers(pf, t)
               for t in _forms(text))


def safe(text):
    """`text` with every character that is not printable ASCII, and the
    backslash, escaped: a refusal line shows a terminal what was written.
    The same as `protected_approval.safe`."""
    import protected_approval
    return protected_approval.safe(text)


def _path_problem(p):
    if not all(" " <= c <= "~" for c in p):
        return "has a character that is not printable ASCII (paths must be ASCII only)"
    if p != p.strip() or not p:
        return "has leading or trailing space, or is empty"
    if any(c in _GLOB_CHARS for c in p):
        return "is a glob (a glob unlocks nothing: filter_entries allows exact paths only)"
    if p.endswith("/"):
        return "is a directory (a directory unlocks nothing: filter_entries allows exact paths only)"
    if p.startswith("/") or "\\" in p:
        return "is not a plain repository-relative path"
    if any(c in ("", ".", "..") for c in p.split("/")):
        return "has an empty, '.' or '..' component"
    return None


def section_paths(text):
    """(paths, problems) for `body-list`."""
    pf = outputs._preflight()
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    headers = _section_headers(pf, text)
    if not headers:
        return [], ["the body has no `## Protected Paths` section"]
    if len(headers) > 1:
        return [], [f"the body has {len(headers)} `## Protected Paths` headings (also counted: one "
                    "inside a code fence); the reader takes only one, so give exactly one"]
    section = pf.extract_section(text, outputs.PROTECTED_SECTION) or ""
    listed, problems = [], []
    for line in section.split("\n"):
        if not line.strip():
            continue
        m = _ITEM_RE.match(line)
        if not m:
            problems.append(f"line is not one list item with one path in backticks: '{safe(line.strip())}'")
            continue
        p = m.group(1)
        why = _path_problem(p)
        if why:
            problems.append(f"`{safe(p)}` {why}")
        elif p not in listed:
            listed.append(p)
    if not listed and not problems:
        problems.append("the `## Protected Paths` section is empty")
    if listed:
        read = pf.extract_scope_paths(section)
        for p in listed:
            if p not in read:
                problems.append(f"`{safe(p)}` is not read by the section parser (extract_scope_paths), so it "
                                "would unlock nothing (a directory, or a name with no known extension)")
        if not problems:
            for p in read:
                if p not in listed:
                    problems.append(f"the section parser also reads `{safe(p)}`, which is not a listed path")
    return listed, problems


def main(argv):
    if len(argv) == 2 and argv[0] in ("body-check", "body-list") and has_control(_read(argv[1])):
        print("control")
        return 4
    if len(argv) == 2 and argv[0] == "body-check":
        if has_section(_read(argv[1])):
            print("present")
            return 3
        print("absent")
        return 0
    if len(argv) == 2 and argv[0] == "body-list":
        paths, problems = section_paths(_read(argv[1]))
        if problems:
            for p in problems:
                print(f"refused: {p}")
            return 3
        print("\n".join(paths))
        return 0
    print("usage: strict-protected-paths.py body-check|body-list <body_file>", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
