"""Pin-only check for `.github/workflows/` changes in an FSM run.

A pipeline run (an owner slice or a story run) may change a GitHub Actions
workflow file only on pin lines. Every other workflow change is built in an
interactive session (canon: 2026-12-20 "the pipeline never waits for the
founder's button" and 2026-12-11 "version and digest only edits to protected
files need no per-issue approval": the tooling checks the diff and proves
that the edit changes nothing else). The protected-path judge sees only the
path list and the base content, never a diff, and its approval record
unlocks a whole file, so this check is what keeps such an edit pin-only. It
runs on every snapshot (`snapshot.filter_entries`), whatever the allowlist
or any approval record says, and it fails closed: a diff it cannot get or
read refuses the file.

A changed workflow file passes only when:

- it is a modification of a regular file (mode 100644 or 100755, the same
  mode before and after): a new, deleted, renamed (`--no-renames`: a delete
  plus an add), mode-changed, symlink or gitlink entry fails;
- both versions are UTF-8 text without NUL, under `MAX_BLOB_BYTES`;
- `git diff -U0` of the two blobs parses, and applying the parsed hunks to
  the old text gives the new text exactly;
- in every hunk the removed and the added lines are the same in number, and
  each removed line paired in order with the added line at the same
  position is a pin pair (`classify_pair`).

`classify_pair(old, new)` accepts exactly these line changes (the indent,
the key, the quotes and every other character of the line stay the same):

1. `uses: <owner>/<repo>[/<path>]@<ref>`: only `<ref>` changes, to a full
   40-hex commit SHA or a version tag (`v4`, `v4.1.1`); the action name is
   the same. A trailing comment may change only when both the old and the
   new comment are absent or a bare version (`# v4.1.1`).
2. `<key>: <value>`: the key is the same and is a pin key (one of its
   `-`/`_`/`.` parts is version, sha, sha1, sha256, sha384, sha512, digest,
   checksum, hash or tag); the new value is a version (`1.2.3`, `v1.62.0`,
   `1.25.x`, `3.19-alpine`) or a hex digest (7 to 128 lowercase hex
   characters, optionally `sha256:`); the old value is one plain token. The
   same comment rule applies.
3. An image reference `<name>:<tag>`, `<name>@sha256:<digest>` or both, on a
   line with an `image:` or `container:` key, `docker://`, or the word
   `docker` or `podman`: only the tag or digest changes (the same image
   name, the same number of references, the rest of the line the same); the
   new tag is a version, the new digest 64 lowercase hex.

Anything else fails: an added or removed line with no pair, a changed
action or image name, a `run:`, `env:`, `with:` or `if:` change, a value
that is not a version or digest, a changed line end (CRLF on one side
only), a control character, an unchanged pair.
"""
import re

#: The text every refusal ends with (rejected.md, read by the owner).
INTERACTIVE = "workflow changes other than pins are built in an interactive session"

WORKFLOW_PREFIX = ".github/workflows/"
MAX_BLOB_BYTES = 1024 * 1024
MAX_REPORTED = 20
REGULAR_MODES = ("100644", "100755")

_VERSION = r"v?\d+(?:\.(?:\d+|x))*(?:[-+][0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)*"
_VERSION_RE = re.compile(rf"^{_VERSION}$")
_HEX_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{7,128}$")
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMENT_PIN_RE = re.compile(rf"^[ \t]*{_VERSION}[ \t]*$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._+:/-]+$")

PIN_KEY_PARTS = frozenset(("version", "sha", "sha1", "sha256", "sha384", "sha512",
                           "digest", "checksum", "hash", "tag"))

_LEAD = r"(?P<lead>[ \t]*(?:-[ \t]+)?)"
_TAIL = r"(?P<tail>(?P<csp>[ \t]+)#(?P<comment>.*)|[ \t]*)"
_USES_RE = re.compile(
    rf"^{_LEAD}uses:(?P<sp>[ \t]+)(?P<q>[\"']?)"
    r"(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?)"
    rf"@(?P<ref>[A-Za-z0-9._/-]+)(?P=q){_TAIL}$")
_KV_RE = re.compile(
    rf"^{_LEAD}(?P<key>[A-Za-z_][A-Za-z0-9_.-]*):(?P<sp>[ \t]+)(?P<q>[\"']?)"
    rf"(?P<val>[^\s\"'#]+)(?P=q){_TAIL}$")
_IMG_RE = re.compile(
    r"(?<![A-Za-z0-9_.:@-])"
    r"(?P<name>[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*)"
    r"(?P<pin>:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}(?:@sha256:[0-9a-f]{64})?"
    r"|@sha256:[0-9a-f]{64})"
    r"(?![A-Za-z0-9_.:@-])")
_IMG_CONTEXT_RE = re.compile(
    r"(?:^|[\s\"'-])(?:image|container):|docker://|\b(?:docker|podman)\b")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")


class Unreadable(Exception):
    """The diff could not be got or read: the check fails closed."""


def is_workflow_path(path):
    """True for a path under `.github/workflows/`, in any case (refusing more
    is the safe direction)."""
    p = (path or "").lower()
    return p.startswith(WORKFLOW_PREFIX) or p == WORKFLOW_PREFIX.rstrip("/")


def is_version(v):
    return bool(_VERSION_RE.match(v))


def is_pin_value(v):
    return is_version(v) or bool(_HEX_RE.match(v))


def is_pin_key(key):
    return any(part in PIN_KEY_PARTS for part in re.split(r"[-_.]", key.lower()) if part)


def _comment_ok(old, new):
    """Same trailing comment, or both absent-or-a-bare-version."""
    if old.group("tail") == new.group("tail"):
        return True
    for m in (old, new):
        c = m.group("comment")
        if c is not None and not _COMMENT_PIN_RE.match(c):
            return False
    return True


def _same(old, new, *names):
    return all(old.group(n) == new.group(n) for n in names)


def _uses(old, new):
    a, b = _USES_RE.match(old), _USES_RE.match(new)
    if not (a and b):
        return False, None
    if not _same(a, b, "lead", "sp", "q"):
        return True, "the `uses:` line changes more than its ref"
    if a.group("name") != b.group("name"):
        return True, f"the action changes ({a.group('name')} -> {b.group('name')})"
    ref = b.group("ref")
    if not (_FULL_SHA_RE.match(ref) or is_version(ref)):
        return True, "the new ref is not a full commit SHA or a version tag"
    if not _comment_ok(a, b):
        return True, "the trailing comment changes and is not a bare version"
    return True, None


def _kv(old, new):
    a, b = _KV_RE.match(old), _KV_RE.match(new)
    if not (a and b):
        return False, None
    if a.group("key") != b.group("key") or not _same(a, b, "lead", "sp", "q"):
        return False, None
    key = a.group("key")
    if key in ("uses", "image", "container"):
        return False, None
    if not is_pin_key(key):
        return True, f"`{key}` is not a version, checksum or digest key"
    if not _TOKEN_RE.match(a.group("val")):
        return True, f"the old `{key}` value is not a plain token"
    if not is_pin_value(b.group("val")):
        return True, f"the new `{key}` value is not a version or hex digest"
    if not _comment_ok(a, b):
        return True, "the trailing comment changes and is not a bare version"
    return True, None


def _img_skeleton(line):
    pins = []

    def sub(m):
        pins.append((m.group("name"), m.group("pin")))
        return m.group("name") + "\0"
    return _IMG_RE.sub(sub, line), pins


def _image(old, new):
    so, po = _img_skeleton(old)
    sn, pn = _img_skeleton(new)
    if not po or so != sn or len(po) != len(pn):
        return False, None
    if not _IMG_CONTEXT_RE.search(so.replace("\0", "")):
        return False, None
    for (_name, a), (_n2, b) in zip(po, pn):
        if a == b:
            continue
        tag, _, digest = b.partition("@sha256:")
        if tag:
            if not is_version(tag[1:]):
                return True, "the new image tag is not a version"
        if digest and not _DIGEST_RE.match(digest):
            return True, "the new image digest is not 64 hex"
    return True, None


def classify_pair(old, new):
    """None when `old` -> `new` changes only a pin (module docstring), else
    the reason it is not a pin change. Lines are given without their `\\n`."""
    if old.endswith("\r") != new.endswith("\r"):
        return "the line end changes (CRLF on one side only)"
    if old.endswith("\r"):
        old, new = old[:-1], new[:-1]
    for s in (old, new):
        if any((ord(c) < 32 and c != "\t") or ord(c) == 127 for c in s):
            return "the line has a control character"
    if old == new:
        return "the line pair does not change"
    for rule in (_uses, _kv, _image):
        applies, why = rule(old, new)
        if applies:
            return why
    return "not a pin line (only a `uses:` ref, an image tag or digest, or a version/checksum value may change)"


def _lines(data):
    """The text split into lines without their `\\n` (a `\\r` stays)."""
    if b"\0" in data:
        raise Unreadable("binary content")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Unreadable("not UTF-8 text")
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return text, parts


def parse_diff(diff_text):
    """The hunks of a `git diff -U0` output, as dicts: `os`/`ol` and `ns`/`nl`
    (the header's start and length on each side), `rm` and `add` (the
    removed and the added lines). A `\\ No newline at end of file` line is
    skipped: `check_texts` compares the end of the file itself. Raises
    Unreadable."""
    hunks, cur, last = [], None, None
    lines = diff_text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    in_header = True
    for ln in lines:
        if in_header:
            if ln.startswith("@@"):
                in_header = False
            elif ln.startswith(("diff --git ", "index ", "--- ", "+++ ")):
                continue
            else:
                raise Unreadable(f"unexpected diff header line: {ln[:60]!r}")
        if ln.startswith("@@"):
            m = _HUNK_RE.match(ln)
            if not m:
                raise Unreadable(f"unparsable hunk header: {ln[:60]!r}")
            ostart, olen = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
            nstart, nlen = int(m.group(3)), int(m.group(4) if m.group(4) is not None else 1)
            cur = {"os": ostart, "ol": olen, "ns": nstart, "nl": nlen, "rm": [], "add": []}
            hunks.append(cur)
            last = None
        elif ln.startswith("-") and cur is not None:
            if cur["add"]:
                raise Unreadable("a removed line after an added line in one hunk")
            cur["rm"].append(ln[1:])
            last = "rm"
        elif ln.startswith("+") and cur is not None:
            cur["add"].append(ln[1:])
            last = "add"
        elif ln.startswith("\\") and cur is not None and last is not None:
            continue
        else:
            raise Unreadable(f"unexpected diff line: {ln[:60]!r}")
    for h in hunks:
        if len(h["rm"]) != h["ol"] or len(h["add"]) != h["nl"]:
            raise Unreadable("a hunk's line counts do not match its header")
    return hunks


def apply_hunks(old_lines, hunks):
    """The new lines from `old_lines` and the parsed hunks. Raises Unreadable
    when a hunk does not apply."""
    out, pos = [], 0
    for h in hunks:
        start = h["os"] - 1 if h["ol"] else h["os"]     # -U0: `-k,0` inserts after line k
        if start < pos or start + h["ol"] > len(old_lines):
            raise Unreadable("a hunk does not apply to the old text")
        out.extend(old_lines[pos:start])
        if old_lines[start:start + h["ol"]] != h["rm"]:
            raise Unreadable("a hunk's removed lines are not the old text")
        out.extend(h["add"])
        pos = start + h["ol"]
    out.extend(old_lines[pos:])
    return out


def check_texts(old_data, new_data, diff_text):
    """[(new line number, reason)] for a modified workflow file: empty when
    every change is a pin pair. Raises Unreadable."""
    old_text, old_lines = _lines(old_data)
    new_text, new_lines = _lines(new_data)
    hunks = parse_diff(diff_text)
    if apply_hunks(old_lines, hunks) != new_lines:
        raise Unreadable("the parsed diff does not give the new text")
    if old_text.endswith("\n") != new_text.endswith("\n"):
        return [(len(new_lines), "the newline at the end of the file changes")]
    bad = []
    for h in hunks:
        if len(h["rm"]) != len(h["add"]):
            kind = "added" if len(h["add"]) > len(h["rm"]) else "removed"
            bad.append((max(h["ns"], 1),
                        f"{abs(len(h['add']) - len(h['rm']))} {kind} line(s) with no pair"))
            continue
        for k, (a, b) in enumerate(zip(h["rm"], h["add"])):
            why = classify_pair(a, b)
            if why:
                bad.append((h["ns"] + k, why))
    return bad


def _blob(repo, sha):
    size = repo.out("cat-file", "-s", sha)
    if not size.isdigit():
        raise Unreadable("blob size unknown")
    if int(size) > MAX_BLOB_BYTES:
        raise Unreadable(f"the file is over {MAX_BLOB_BYTES} bytes")
    return repo.blob(sha)


def git_diff(repo, old_sha, new_sha):
    """`git diff -U0` of two blobs, with no driver, textconv or colour."""
    proc = repo.git("diff", "--no-color", "--no-ext-diff", "--no-textconv", "-U0",
                    "--diff-algorithm=myers", "--no-indent-heuristic", old_sha, new_sha)
    return proc.stdout.decode("utf-8", "strict")


def entry_reasons(repo, e):
    """[reason] for one changed workflow entry (`snapshot.Entry`): empty when
    the change is pin-only. Every failure, including a git error, is a
    reason: the check fails closed."""
    try:
        if e.status == "A":
            return ["a new workflow file"]
        if e.status == "D":
            return ["a deleted workflow file"]
        if e.status != "M":
            return [f"a workflow change of type {e.status}"]
        if e.old_mode != e.new_mode:
            return [f"a mode change ({e.old_mode} -> {e.new_mode})"]
        if e.new_mode not in REGULAR_MODES:
            return [f"not a regular file (mode {e.new_mode})"]
        old, new = _blob(repo, e.old_sha), _blob(repo, e.new_sha)
        _lines(old)                                # binary or not UTF-8: Unreadable
        _lines(new)
        bad = check_texts(old, new, git_diff(repo, e.old_sha, e.new_sha))
    except Unreadable as exc:
        return [f"the diff could not be checked ({exc})"]
    except Exception as exc:                       # fail closed
        return [f"the diff could not be checked ({type(exc).__name__})"]
    out = [f"line {n}: {why}" for n, why in bad[:MAX_REPORTED]]
    if len(bad) > MAX_REPORTED:
        out.append(f"and {len(bad) - MAX_REPORTED} more line(s)")
    return out


def violation_reason(reasons):
    """The one violation text for a workflow file."""
    return "; ".join(reasons) + f". Not pin-only: {INTERACTIVE}"
