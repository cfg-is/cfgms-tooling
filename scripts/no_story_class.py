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
                body-only changes to `.md` files under `.claude/` (agent,
                command and skill text: what agents are told), and/or auto
                paths. A `.md` file is claude_dir only when it is under no
                `hooks/` folder at any depth and (in `check`, from the full
                file at the merge base, the base branch tip and the head)
                its frontmatter block at the head is the same, byte for
                byte, as at the merge base and at the base tip. The
                frontmatter (hooks, tools, permissionMode, ...) bounds what
                an agent may run; it is compared, not parsed. Two
                independent clean agent reviews of the head (two review
                runs whose verdicts the host recorded, review_record.py)
                let it merge; no person.
  approval      everything else under `.claude/`: scripts, JSON, YAML and
                any other file that is not `.md` (for example
                `.claude/pipeline.yaml`, `.claude/skills/a/hooks/b.sh`),
                any file under a `hooks/` folder at any depth, the
                permission settings (a path segment `settings.json` or
                `settings.local.json` anywhere under `.claude/`), and a
                `.md` file whose frontmatter block differs between the base
                and the head in any byte (a description edit too), or that
                cannot be read, or whose start is unclear (see
                frontmatter_block). An added `.md` file, or one renamed in
                from outside `.claude/`, has an empty base: any frontmatter
                in it is approval. A deleted `.md` file with frontmatter is
                approval. These are the rules and the code that bound what
                agents may run. An agent that changes them changes the
                rules it runs under, so agent reviews are not enough. And
                the approval folders under
                `docs/`: `architecture/decisions/` (ADRs), `product/`
                (product intent) and `development/` (the procedures that
                agent definitions and CLAUDE.md tell agents to follow). All
                are compared without case and with trailing dots and spaces
                cut from each segment, so a look-alike
                (`docs/Architecture/decisions/`, `docs/product./`,
                `.claude/Settings.json.`, `.claude/Hooks./`,
                `.claude/a/HOOKS /b.md`) is approval too.
                The agent reviews; a person lets it merge.
  dependency    every path (old names of renames too) is product code
                whose basename is go.mod, go.sum, package.json or
                package-lock.json (DEPENDENCY_BASENAMES). It merges only
                when the PR passes the Dependabot gate (dependabot_gate.py:
                the Dependabot app's own verified commits on a
                same-repository `dependabot/` branch, modified regular
                manifest files, content within the allowlist, bound to the
                head); for any other author review-pr and enqueue treat it
                as product_code. One clean review of the head by a reviewer
                with no GitHub token that reads only the host-fetched diff
                (a review run the host recorded, review_record.py) lets it
                merge; no person.
  product_code  anything else (product code, scripts, `.github/`,
                `Makefile`, `go.mod` next to any other path, files at the
                top): no no-story path; it needs an issue. Also a path that
                is not a plain relative path.

The class of a pull request is dependency when every path is a dependency
manifest, else the strictest class of its paths; the path named is the
first path of that class (sorted). For a rename both the old and the new
name count.

Command line:
  no_story_class.py           paths on stdin, one per line; prints
                              "<class> <path>", or "unknown" for no path.
                              Paths only: no frontmatter check.
  no_story_class.py adr <changed_files>
                              file rows on stdin (JSON, as for check); prints
                              "yes" when a name or old name is under
                              docs/architecture/decisions/ (or is not a plain
                              relative path), "no", or "unknown" for a row
                              that cannot be read, a row count other than
                              <changed_files>, or <changed_files> of 3000 or
                              more
                              (agent-dispatch.sh _pr_touches_adr).
  no_story_class.py check <changed_files> <base sha> <head sha> <merge base sha>
                              stdin: line 1 the head tree as JSON
                              ({"truncated", "tree": [{"path", "mode"}]} with
                              the gitlink and symlink entries), then one JSON
                              object per changed file ({"filename",
                              "previous_filename", "status"}), as GitHub
                              gives them (raw names, never tsv-escaped).
                              Each `.md` file under `.claude/` is read in
                              full at the merge base, the base branch tip
                              and the head (`gh api` contents, raw); the
                              head's block must equal both; a read that
                              fails is approval.
                              Prints "<class> <path>", "bad_mode <path>" or
                              "unknown", then "tooling=yes|no".
"""
import json
import re
import subprocess
import sys
import urllib.parse

AUTO, CLAUDE_DIR, APPROVAL, PRODUCT = "auto", "claude_dir", "approval", "product_code"
DEPENDENCY = "dependency"
# The dependency manifests: one definition, read by dependabot_gate.py (the
# Dependabot gate that agent-dispatch.sh and po-cycle-preflight.py run).
DEPENDENCY_BASENAMES = frozenset({"go.mod", "go.sum", "package.json", "package-lock.json"})
TOOLING_GITLINK = ".claude/tooling"
REPO = "cfg-is/cfgms"
_APPROVAL_DOCS = (("architecture", "decisions"), ("product",), ("development",))
# Under .claude/: the permission settings, at any depth, and any hooks/
# folder (the scripts the settings run on every tool call).
_APPROVAL_CLAUDE_NAMES = ("settings.json", "settings.local.json")
_HOOKS_DIR = "hooks"
_RANK = {AUTO: 0, CLAUDE_DIR: 1, APPROVAL: 2, PRODUCT: 3}
GITLINK, SYMLINK = "160000", "120000"
MAX_LISTED = 3000  # GitHub lists at most 3000 files of a pull request
MAX_MD_READS = 200  # more `.md` files under .claude/ than this: approval
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DELIM = b"---"
SCAN_LINES = 50
SCAN_BYTES = 4096
BOM = b"\xef\xbb\xbf"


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


def is_dependency_path(path):
    """A plain relative path of product code whose basename is a dependency
    manifest (compared exactly: no case folding, no trimming)."""
    if not isinstance(path, str):
        return False
    parts = path.split("/")
    if not path or path.startswith("/") or any(p in ("", ".", "..") for p in parts):
        return False
    return path_class(path) == PRODUCT and parts[-1] in DEPENDENCY_BASENAMES


def _is_claude_md(path):
    """A `.md` file under `.claude/` that is claude_dir by its path."""
    return (isinstance(path, str) and path != TOOLING_GITLINK and path.startswith(".claude/")
            and path_class(path) == CLAUDE_DIR)


def frontmatter_block(content):
    """The frontmatter block of a file's bytes, compared byte for byte; b""
    when the file has none; None when its start is unclear (fail closed).

    The block runs from line 1, exactly `---`, to the next line that is
    exactly `---` (a trailing CR is cut before comparing). Claude Code reads
    frontmatter more loosely (it cuts a BOM, opens on `---` with trailing
    spaces or tabs, and closes on the first `---` anywhere, even mid-line);
    its block always lies inside this one, so a byte compare of this block
    covers it. Any other start is unclear: a block that never closes; a file
    whose text, after an optional BOM and leading whitespace, starts with
    `---` without line 1 being exactly `---`; a file that starts with a BOM
    or a blank line; a file with `---` anywhere in its first 4 KiB or a line
    that is exactly `---` in its first 50 lines."""
    if content is None:
        return b""  # no file on this side
    if content == b"":
        return b""
    lines = content.split(b"\n")
    if lines[0].rstrip(b"\r") == DELIM:
        for k in range(1, len(lines)):
            if lines[k].rstrip(b"\r") == DELIM:
                return b"\n".join(lines[:k + 1])
        return None
    # (a BOM start is unclear below; this rule also holds past the 4 KiB scan)
    if content.lstrip().startswith(DELIM):
        return None
    if content.startswith(BOM) or lines[0].strip() == b"":
        return None
    if DELIM in content[:SCAN_BYTES]:
        return None
    if any(line.rstrip(b"\r") == DELIM for line in lines[:SCAN_LINES]):
        return None
    return b""


def gh_fetch(path, sha):
    """The bytes of `path` at commit `sha` (GitHub contents API, raw), or
    None when they cannot be read."""
    if not SHA_RE.match(sha or ""):
        return None
    url = "repos/%s/contents/%s?ref=%s" % (REPO, urllib.parse.quote(path, safe="/"), sha)
    try:
        r = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw", url],
                           capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


class _Unreadable(Exception):
    pass


def _side(fetch, path, sha):
    data = fetch(path, sha)
    if data is None:
        raise _Unreadable(path)
    return data


def _frontmatter_changed(row, bases, head, fetch):
    """True when a changed `.md` file under `.claude/` may change what an
    agent may run: its frontmatter block at the head differs from the block
    at any of `bases` (the merge base and the base branch tip), is unclear,
    or cannot be read."""
    f, old, status = row.get("filename"), row.get("previous_filename"), row.get("status")
    old = old if isinstance(old, str) and old else None
    try:
        # head: the new name, unless the file is gone or moved out of .claude/
        if status == "removed" or not _is_claude_md(f):
            head_data = None
        else:
            head_data = _side(fetch, f, head)
        # base: the old name of a rename, else the name; empty for an added
        # file or one renamed in from outside .claude/
        base_path = old if old is not None else f
        if status == "added" or not _is_claude_md(base_path):
            base_data = [None]
        else:
            base_data = [_side(fetch, base_path, sha) for sha in bases]
    except _Unreadable:
        return True
    b = frontmatter_block(head_data)
    if b is None:
        return True
    for data in base_data:
        a = frontmatter_block(data)
        if a is None or a != b:
            return True
    return False


def classify(paths, approval=()):
    """(class, first path of that class) for `paths`, or (None, None) when
    there is none. Paths in `approval` (a `.md` file whose frontmatter
    changed or could not be read) are approval whatever their path."""
    paths = sorted(set(p for p in paths if p is not None))
    if not paths:
        return None, None
    if all(is_dependency_path(p) for p in paths):
        return DEPENDENCY, paths[0]
    classes = {p: (APPROVAL if p in approval and path_class(p) != PRODUCT else path_class(p))
               for p in paths}
    best = max(classes.values(), key=_RANK.get)
    return best, next(p for p in paths if classes[p] == best)


def check(changed_files, lines, base=None, head=None, fetch=gh_fetch, merge_base=None):
    """The lines `check` prints, from the tree and the file rows (see the
    module text). Fails closed: "unknown" for anything it cannot read."""
    try:
        count = int(changed_files)
        tree = json.loads(lines[0])
        rows = [json.loads(line) for line in lines[1:] if line.strip()]
    except (ValueError, IndexError, TypeError):
        return ["unknown"]
    if (not rows or count != len(rows) or count >= MAX_LISTED
            or not isinstance(tree, dict)
            or tree.get("truncated") is not False or not isinstance(tree.get("tree"), list)):
        return ["unknown"]
    modes = {e.get("path"): e.get("mode") for e in tree["tree"] if isinstance(e, dict)}
    names, touches, md_rows = [], False, []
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
        if _is_claude_md(f) or _is_claude_md(old):
            md_rows.append(r)
        if r.get("status") == "removed":
            continue
        mode = modes.get(f)
        if mode == SYMLINK or (f == TOOLING_GITLINK) != (mode == GITLINK):
            return ["bad_mode %s" % f, "tooling=%s" % ("yes" if touches else "no")]
    changed = set()
    for r in md_rows:
        if len(md_rows) > MAX_MD_READS or _frontmatter_changed(r, (merge_base, base), head, fetch):
            changed.update(x for x in (r.get("filename"), r.get("previous_filename"))
                           if isinstance(x, str) and x)
    cls, first = classify(names, changed)
    return ["%s %s" % (cls, first), "tooling=%s" % ("yes" if touches else "no")]


def is_adr_path(path):
    """A path under docs/architecture/decisions/ (compared as path_class
    compares: no case, trailing dots and spaces cut), or a path that is not a
    plain relative path (fail closed)."""
    parts = path.split("/")
    if not path or path.startswith("/") or any(p in ("", ".", "..") for p in parts):
        return True
    segs = [_norm(p) for p in parts[:-1]]
    return len(parts) > 3 and segs[:3] == ["docs", "architecture", "decisions"]


def adr_answer(lines, changed_files):
    """"yes" when a file row (JSON, as `check` reads them) names an ADR path
    as its name or its old name, "no" when none does, "unknown" for a row
    that cannot be read, or when the rows are not the whole list: their count
    is not `changed_files`, or `changed_files` is not a number below
    MAX_LISTED."""
    try:
        count = int(changed_files)
    except (TypeError, ValueError):
        return "unknown"
    if count < 0 or count >= MAX_LISTED:
        return "unknown"
    names, rows = [], 0
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return "unknown"
        if not isinstance(row, dict) or not isinstance(row.get("filename"), str) or not row["filename"]:
            return "unknown"
        rows += 1
        names.append(row["filename"])
        old = row.get("previous_filename")
        if isinstance(old, str) and old:
            names.append(old)
    if rows != count:
        return "unknown"
    return "yes" if any(is_adr_path(n) for n in names) else "no"


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "adr":
        print(adr_answer(sys.stdin.read().split("\n"), sys.argv[2]))
        return
    if len(sys.argv) in (3, 6) and sys.argv[1] == "check":
        base, head, mb = sys.argv[3:6] if len(sys.argv) == 6 else (None, None, None)
        print("\n".join(check(sys.argv[2], sys.stdin.read().split("\n"), base, head, merge_base=mb)))
        return
    paths = [line.rstrip("\n") for line in sys.stdin if line.rstrip("\n")]
    cls, first = classify(paths)
    print("unknown" if cls is None else "%s %s" % (cls, first))


if __name__ == "__main__":
    main()
