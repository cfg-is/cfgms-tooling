#!/usr/bin/env python3
"""The class of a pull request with no story, from the paths it changes.

A pull request with no story merges with no person only when a mistake in
it cannot change what agents run or what the founder decided. Every agent
container holds the host's GitHub token, so an internal author is not proof
that a person wrote it. One rule, used by `agent-dispatch.sh review-pr`,
`po-act.sh enqueue` (both through this file's command line) and
`po-cycle-preflight.py` (by import):

  auto          only files under `docs/` that are not in an approval folder
                below. The agent review decides; a PASS enqueues.
  claude_dir    the `.claude/tooling` gitlink (the tools themselves) and
                `.md` files under `.claude/` (agent, command and skill
                text: what agents are told), and/or auto paths. A `.md`
                file is claude_dir only when it is under no `hooks/`
                folder at any depth, and (in `check`, from the diff) no
                added or removed line in its YAML frontmatter (between the
                leading `---` lines) sets one of GUARDED_KEYS (hooks,
                permissionMode, allowed-tools, allowedTools, tools,
                disallowedTools, disallowed-tools, mcpServers): those keys
                bound what an agent may run. A diff that cannot be read, or
                a changed line that may sit in the frontmatter and cannot be
                shown to be harmless, is approval (fail closed). Two
                independent clean agent reviews of the head (two review
                runs whose verdicts the host recorded, review_record.py)
                let it merge; no person.
  approval      everything else under `.claude/`: scripts, JSON, YAML and
                any other file that is not `.md` (for example
                `.claude/pipeline.yaml`, `.claude/skills/a/hooks/b.sh`),
                any file under a `hooks/` folder at any depth, the
                permission settings (a path segment `settings.json` or
                `settings.local.json` anywhere under `.claude/`), and a
                `.md` file whose frontmatter change touches a guarded key:
                the rules and the code that bound what agents may run. An
                agent that changes them changes the rules it runs under, so
                agent reviews are not enough. And the approval folders under
                `docs/`: `architecture/decisions/` (ADRs), `product/`
                (product intent) and `development/` (the procedures that
                agent definitions and CLAUDE.md tell agents to follow). All
                are compared without case and with trailing dots and spaces
                cut from each segment, so a look-alike
                (`docs/Architecture/decisions/`, `docs/product./`,
                `.claude/Settings.json.`, `.claude/Hooks./`,
                `.claude/a/HOOKS /b.md`) is approval too.
                The agent reviews; a person lets it merge.
  product_code  anything else (product code, scripts, `.github/`,
                `Makefile`, `go.mod`, files at the top): no no-story path; it
                needs an issue. Also a path that is not a plain relative path.

The class of a pull request is the strictest class of its paths; the path
named is the first path of that class (sorted). For a rename both the old
and the new name count.

Command line:
  no_story_class.py           paths on stdin, one per line; prints
                              "<class> <path>", or "unknown" for no path.
  no_story_class.py check <changed_files>
                              stdin: line 1 the head tree as JSON
                              ({"truncated", "tree": [{"path", "mode"}]} with
                              the gitlink and symlink entries), then one JSON
                              object per changed file ({"filename",
                              "previous_filename", "status", "changes",
                              "patch"}), as GitHub gives them (raw names,
                              never tsv-escaped). The patch of each `.md` file
                              under `.claude/` is read for frontmatter
                              changes; no patch (GitHub leaves it out for a
                              large diff) is approval, except for a rename
                              with 0 changes.
                              Prints "<class> <path>", "bad_mode <path>" or
                              "unknown", then "tooling=yes|no".
"""
import json
import re
import sys

AUTO, CLAUDE_DIR, APPROVAL, PRODUCT = "auto", "claude_dir", "approval", "product_code"
TOOLING_GITLINK = ".claude/tooling"
_APPROVAL_DOCS = (("architecture", "decisions"), ("product",), ("development",))
# Under .claude/: the permission settings, at any depth, and the hooks
# folder (`.claude/hooks/`, the scripts those settings run on every tool call).
_APPROVAL_CLAUDE_NAMES = ("settings.json", "settings.local.json")
_HOOKS_DIR = "hooks"
# Frontmatter keys that bound what an agent, command or skill may run.
GUARDED_KEYS = ("hooks", "permissionMode", "allowed-tools", "allowedTools", "tools",
                "disallowedTools", "disallowed-tools", "mcpServers")
_GUARDED_RE = re.compile(r"""^\s*["']?(%s)["']?\s*:""" % "|".join(re.escape(k) for k in GUARDED_KEYS),
                         re.IGNORECASE)
_HUNK_RE = re.compile(r"^@@ -([0-9]+)(?:,[0-9]+)? \+([0-9]+)(?:,[0-9]+)? @@")
_RANK = {AUTO: 0, CLAUDE_DIR: 1, APPROVAL: 2, PRODUCT: 3}
GITLINK, SYMLINK = "160000", "120000"
MAX_LISTED = 3000  # GitHub lists at most 3000 files of a pull request


def _norm(seg):
    return seg.rstrip(". ").lower()


def path_class(path):
    parts = path.split("/")
    if not path or path.startswith("/") or any(p in ("", ".", "..") for p in parts):
        return PRODUCT
    if path == TOOLING_GITLINK:
        return CLAUDE_DIR
    if parts[0] == "docs" and len(parts) > 1:
        segs = [_norm(p) for p in parts[1:-1]]
        for folder in _APPROVAL_DOCS:
            if tuple(segs[:len(folder)]) == folder:
                return APPROVAL
        return AUTO
    if parts[0] == ".claude" and len(parts) > 1:
        segs = [_norm(p) for p in parts[1:]]
        if (_HOOKS_DIR in segs[:-1] or segs[-1] == _HOOKS_DIR
                or any(seg in _APPROVAL_CLAUDE_NAMES for seg in segs)
                or not segs[-1].endswith(".md")):
            return APPROVAL
        return CLAUDE_DIR
    return PRODUCT


def _opens(text):
    """Line 1 may open a frontmatter block (read loosely: fail closed)."""
    return text.strip("\ufeff \t\r").startswith("---")


def _may_be_frontmatter(lines, n):
    """Line n of a file, of which `lines` (number -> text) are known, may sit
    in the YAML frontmatter. It is outside only when line 1 is known and opens
    no frontmatter, or a known `---` line sits between line 2 and line n (the
    frontmatter closes at the first one)."""
    if n <= 1:
        return True
    first = lines.get(1)
    if first is not None and not _opens(first):
        return False
    return not any(lines.get(k, "").rstrip("\r") == "---" for k in range(2, n))


def _parent_key(lines, n):
    """The text of the top-level line that holds line n (an indented or a
    list line), or None when a line in between is not known."""
    for k in range(n - 1, 0, -1):
        if k not in lines:
            return None
        t = lines[k].rstrip("\r")
        if t.strip() == "" or t.lstrip().startswith("#"):
            continue
        if t[0] in " \t-":
            continue
        return t
    return None


def _risky(lines, n, text):
    """A changed line in the frontmatter that sets a guarded key, or that
    cannot be shown not to (a delimiter, a YAML form this check does not
    follow, or a continuation of a guarded or unknown key)."""
    t = text.rstrip("\r")
    s = t.strip("\ufeff \t")
    if s == "" or s.startswith("#"):
        return False
    if s.startswith("---") or s.startswith("...") or s[0] in "?{[&*!|>%@`" or "<<" in s:
        return True
    if _GUARDED_RE.match(t):
        return True
    if t[0] in " \t-":
        parent = _parent_key(lines, n)
        return parent is None or bool(_GUARDED_RE.match(parent)) or parent.lstrip()[:1] in "?{[&*!|>%@`"
    return False


def frontmatter_guarded(patch):
    """True when the unified diff `patch` adds or removes a line that may
    sit in the file's YAML frontmatter and sets (or may set) a guarded key;
    True too when the patch cannot be read (fail closed)."""
    if not isinstance(patch, str) or not patch:
        return True
    rows = patch.split("\n")
    if rows and rows[-1] == "":
        rows.pop()
    old, new, changed = {}, {}, []
    o = n = None
    for row in rows:
        m = _HUNK_RE.match(row)
        if m:
            o, n = int(m.group(1)), int(m.group(2))
            continue
        if o is None:
            return True
        if row.startswith("\\"):  # "\ No newline at end of file"
            continue
        if row.startswith("+"):
            new[n] = row[1:]
            changed.append((new, n, row[1:]))
            n += 1
        elif row.startswith("-"):
            old[o] = row[1:]
            changed.append((old, o, row[1:]))
            o += 1
        elif row.startswith(" ") or row == "":
            old[o] = new[n] = row[1:]
            o += 1
            n += 1
        else:
            return True
    return any(_may_be_frontmatter(lines, k) and _risky(lines, k, text) for lines, k, text in changed)


def _row_guarded(row):
    """The content check of one changed `.md` file under `.claude/`."""
    patch = row.get("patch")
    if not isinstance(patch, str) or not patch:
        changes = row.get("changes")
        return not (row.get("status") == "renamed" and isinstance(changes, int)
                    and not isinstance(changes, bool) and changes == 0)
    return frontmatter_guarded(patch)


def classify(paths, approval=()):
    """(class, first path of that class) for `paths`, or (None, None) when
    there is none. Paths in `approval` (a `.md` file whose frontmatter change
    touches a guarded key) are approval whatever their path."""
    paths = sorted(set(p for p in paths if p is not None))
    if not paths:
        return None, None
    classes = {p: (APPROVAL if p in approval and path_class(p) != PRODUCT else path_class(p))
               for p in paths}
    best = max(classes.values(), key=_RANK.get)
    return best, next(p for p in paths if classes[p] == best)


def check(changed_files, lines):
    """The lines `check` prints, from the tree and the file rows (see the
    module text). Fails closed: "unknown" for anything it cannot read."""
    try:
        count = int(changed_files)
        tree = json.loads(lines[0])
        rows = [json.loads(line) for line in lines[1:] if line.strip()]
    except (ValueError, IndexError, TypeError):
        return ["unknown"]
    if (not rows or count != len(rows) or count >= MAX_LISTED
            or tree.get("truncated") is not False or not isinstance(tree.get("tree"), list)):
        return ["unknown"]
    modes = {e.get("path"): e.get("mode") for e in tree["tree"] if isinstance(e, dict)}
    names, touches, guarded = [], False, set()
    for r in rows:
        if not isinstance(r, dict):
            return ["unknown"]
        f, old = r.get("filename"), r.get("previous_filename")
        if not isinstance(f, str) or not f:
            return ["unknown"]
        names.append(f)
        if isinstance(old, str) and old:
            names.append(old)
        if TOOLING_GITLINK in (f, old):
            touches = True
        row_names = [x for x in (f, old) if isinstance(x, str) and x]
        if any(x != TOOLING_GITLINK and x.startswith(".claude/") and path_class(x) == CLAUDE_DIR
               for x in row_names) and _row_guarded(r):
            guarded.update(row_names)
        if r.get("status") == "removed":
            continue
        mode = modes.get(f)
        if mode == SYMLINK or (f == TOOLING_GITLINK) != (mode == GITLINK):
            return ["bad_mode %s" % f, "tooling=%s" % ("yes" if touches else "no")]
    cls, first = classify(names, guarded)
    return ["%s %s" % (cls, first), "tooling=%s" % ("yes" if touches else "no")]


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "check":
        print("\n".join(check(sys.argv[2], sys.stdin.read().split("\n"))))
        return
    paths = [line.rstrip("\n") for line in sys.stdin if line.rstrip("\n")]
    cls, first = classify(paths)
    print("unknown" if cls is None else "%s %s" % (cls, first))


if __name__ == "__main__":
    main()
