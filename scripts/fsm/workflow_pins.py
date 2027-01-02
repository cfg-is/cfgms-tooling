"""Pin-only check for CI file changes in an FSM run.

The CI paths (`is_ci_path`) are what GitHub Actions runs with the
repository's secrets: `.github/workflows/**` (workflows, reusable ones
included), `.github/actions/**` (composite actions), `.github/scripts/**`
(scripts that `run:` steps call) and `.github/ci-images.yml` (the image list
a workflow with `packages: write` mirrors). "Workflow file" below means any
of them.

A pipeline run (an owner slice or a story run) may change a CI file only on
pin lines. Every other change is built in an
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
   new comment are absent or a bare version (`# v4.1.1`). A new SHA ref
   carries a `# <version>` comment, and a ref that was a SHA stays a SHA (a
   SHA turned into a tag is a movable pin). The version never goes down:
   the old version (the old comment of a SHA ref, else the old tag) and the
   new one (likewise) are both plain versions (`v4`, `4.2.2`: ASCII digits
   and dots) and the new one is not lower; a ref or comment that is not
   comparable is refused. A tag may become a SHA. The new ref must
   also be verifiable (`verify_uses`): a version tag must be a tag of that
   same `<owner>/<repo>`, and a SHA needs a trailing `# <tag>` comment whose
   tag in `<owner>/<repo>` resolves (annotated tags peeled) to exactly that
   SHA. A commit that exists only in a fork can be named through the parent
   repository, so a bare SHA proves nothing. The check asks GitHub through
   a resolver the caller passes (`gh_tag_resolver`); with no resolver, or on
   any error or mismatch, the line is refused.
2. `<key>: <value>`: the key is the same and is a pin key. A hash key (one
   of its `-`/`_`/`.` parts is sha, sha1, sha256, sha384, sha512, digest,
   checksum or hash) takes only a hex value (7 to 128 lowercase hex
   characters, optionally `sha256:`) of the same form and length as the old
   hex value. A version key (a part is version or tag) takes only a version
   (`1.2.3`, `v1.62.0`, `1.25.x`, `3.19-alpine`) over an old version; `0`,
   `1`, `true` and `false` are never versions here (switches). The version
   does not go down: the numbers are compared, the suffix (`-alpine`) stays
   the same, and a pair that does not compare is refused. The same
   comment rule applies.
3. An image reference `[<registry>[:<port>]/]<name>:<tag>`,
   `...@sha256:<digest>` or both, only at an image position: the value of an
   `image:`, `container:` or `upstream:` key or of `uses: docker://`, the
   image argument of `docker|podman run|create|pull` at the start of a
   command (the first argument after known options and their values; an
   unknown option refuses the line), or the `--from` value of
   `docker|podman build`. Only the tag or digest changes (the same image
   name and registry, the rest of the line the same); a changed tag must be
   a version that does not go down (as for a version value), a digest is 64
   lowercase hex and a reference that had a digest keeps one. An option value (`--user app:0`, `-p 80:80`,
   `--add-host`), a registry port or a URL is never an image position.

Anything else fails: an added or removed line with no pair, a changed
action or image name, a `run:`, `env:`, `with:` or `if:` change, a value
that is not a version or digest, a changed line end (CRLF on one side
only), a control character, an unchanged pair.
"""
import re

#: The text every refusal ends with (rejected.md, read by the owner).
INTERACTIVE = "workflow changes other than pins are built in an interactive session"

#: The CI paths (lower case): every path under one of the prefixes, and the
#: exact files.
CI_PREFIXES = (".github/workflows/", ".github/actions/", ".github/scripts/")
CI_FILES = (".github/ci-images.yml",)
MAX_BLOB_BYTES = 1024 * 1024
MAX_REPORTED = 20
REGULAR_MODES = ("100644", "100755")

_VERSION = r"v?[0-9]+(?:\.(?:[0-9]+|x))*(?:[-+][0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)*"
_VERSION_RE = re.compile(rf"^{_VERSION}$")
_HEX_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{7,128}$")
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMENT_PIN_RE = re.compile(rf"^[ \t]*{_VERSION}[ \t]*$")
#: A version that orders: `v4`, `4.2.2` (ASCII digits and dots only).
_ORDERED_RE = re.compile(r"^v?([0-9]+(?:\.[0-9]+)*)$")
#: A version with an optional `.x` and suffix, for values and image tags.
_SUFFIXED_RE = re.compile(r"^(?P<num>v?[0-9]+(?:\.[0-9]+)*)(?:\.x)?"
                          r"(?P<suffix>[-+][0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?$")
#: Values that are switches, never versions, for a version key.
_NOT_VERSIONS = frozenset(("0", "1", "true", "false"))
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._+:/-]+$")

HASH_KEY_PARTS = frozenset(("sha", "sha1", "sha256", "sha384", "sha512",
                            "digest", "checksum", "hash"))
VERSION_KEY_PARTS = frozenset(("version", "tag"))
PIN_KEY_PARTS = HASH_KEY_PARTS | VERSION_KEY_PARTS

_LEAD = r"(?P<lead>[ \t]*(?:-[ \t]+)?)"
_TAIL = r"(?P<tail>(?P<csp>[ \t]+)#(?P<comment>.*)|[ \t]*)"
_USES_RE = re.compile(
    rf"^{_LEAD}uses:(?P<sp>[ \t]+)(?P<q>[\"']?)"
    r"(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?)"
    rf"@(?P<ref>[A-Za-z0-9._/-]+)(?P=q){_TAIL}$")
_KV_RE = re.compile(
    rf"^{_LEAD}(?P<key>[A-Za-z_][A-Za-z0-9_.-]*):(?P<sp>[ \t]+)(?P<q>[\"']?)"
    rf"(?P<val>[^\s\"'#]+)(?P=q){_TAIL}$")
#: One whole image reference: an optional registry (with an optional port),
#: the path, then a tag, a digest or both.
_IMG_REF_RE = re.compile(
    r"^(?P<name>(?:[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?/)?"
    r"[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*)"
    r"(?P<pin>:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}(?:@sha256:[0-9a-f]{64})?"
    r"|@sha256:[0-9a-f]{64})$")
#: An image key line: the value is the image position.
_IMG_KEY_RE = re.compile(
    rf"^{_LEAD}(?:(?:image|container|upstream):(?P<sp>[ \t]+)(?P<q>[\"']?)"
    r"|uses:[ \t]+(?P<q2>[\"']?)docker://)"
    rf"(?P<ref>[^\s\"'#]+)(?:(?P=q)|(?P=q2)){_TAIL}$")
#: A container command at the start of a command: the line start (after the
#: indent and a list `- `, or after a `run:` key), or after `&&`, `||`,
#: `;`, `|` or `(`. `echo docker run ...` is not one.
_IMG_CMD_RE = re.compile(
    r"(?:^[ \t]*(?:-[ \t]+)?(?:run:[ \t]+)?|(?:&&|\|\||[;|(])[ \t]*)"
    r"(?:docker|podman)[ \t]+(?P<sub>run|create|pull|build)(?=[ \t]|$)")
_SHELL_END = frozenset((";", "&&", "||", "|", "&", ")"))
#: The options known before the image, per subcommand: (options that take
#: no value, options that take one). Any other option refuses the line: the
#: image position is never guessed.
_RUN_OPTS = (frozenset(("--rm", "-d", "--detach", "-i", "--interactive", "-t", "--tty",
                        "-it", "-ti", "--init", "--read-only", "--privileged", "-P",
                        "--publish-all")),
             frozenset(("-a", "--attach", "-e", "--env", "--env-file", "-v", "--volume",
                        "-p", "--publish", "-u", "--user", "-w", "--workdir", "--name",
                        "--network", "--add-host", "--entrypoint", "--platform",
                        "--pull", "-m", "--memory", "--cpus", "--shm-size", "--label",
                        "-l", "--mount", "--tmpfs", "--cap-add", "--cap-drop",
                        "--security-opt", "--hostname", "-h", "--ulimit", "--gpus")))
_FLAG_OPTS = {
    "run": _RUN_OPTS,
    "create": _RUN_OPTS,
    "pull": (frozenset(("-q", "--quiet", "-a", "--all-tags")), frozenset(("--platform",))),
}
_REPO_PART_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_TAG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_HUNK_RE = re.compile(r"^@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@(?: .*)?$")


class Unreadable(Exception):
    """The diff could not be got or read: the check fails closed."""


def is_ci_path(path):
    """True for a CI path (module docstring), in any case (refusing more is
    the safe direction)."""
    p = (path or "").lower()
    return (p in CI_FILES or any(p.startswith(x) or p == x.rstrip("/") for x in CI_PREFIXES))


def is_version(v):
    return bool(_VERSION_RE.match(v))


def version_key(v):
    """The order key of a plain version (`v4` -> (4,), `4.2.2` -> (4, 2, 2)),
    or None when `v` is not one."""
    m = _ORDERED_RE.match(v or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def _not_lower_value(old, new):
    """For a version value or an image tag: True when both are versions with
    the same suffix (`-alpine`, `-bookworm`; a trailing `.x` is dropped) and
    the numbers do not go down. A side that does not compare is False."""
    parts = []
    for v in (old, new):
        m = _SUFFIXED_RE.match(v or "")
        if not m:
            return False
        parts.append((m.group("num"), m.group("suffix") or ""))
    (a, sa), (b, sb) = parts
    return sa == sb and _not_lower(a, b)


def _not_lower(old, new):
    """True when both are plain versions and `new` is not lower (`v4` is 4.0.0)."""
    a, b = version_key(old), version_key(new)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    return b + (0,) * (n - len(b)) >= a + (0,) * (n - len(a))


def _key_parts(key):
    return {part for part in re.split(r"[-_.]", key.lower()) if part}


def is_pin_key(key):
    return bool(_key_parts(key) & PIN_KEY_PARTS)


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
    old_sha, new_sha = bool(_FULL_SHA_RE.match(a.group("ref"))), bool(_FULL_SHA_RE.match(ref))
    if old_sha and not new_sha:
        return True, "a SHA pin may change only to another SHA pin, not to a tag"
    new_comment = (b.group("comment") or "").strip()
    if new_sha and not new_comment:
        return True, "a SHA pin needs a trailing `# <version>` comment"
    old_v = (a.group("comment") or "").strip() if old_sha else a.group("ref")
    new_v = new_comment if new_sha else ref
    if version_key(old_v) is None or version_key(new_v) is None:
        return True, (f"the versions are not comparable ({old_v or 'none'} -> {new_v}): "
                      "each side needs a plain version")
    if not _not_lower(old_v, new_v):
        return True, f"the new version {new_v} is lower than {old_v}"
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
    old_v, new_v = a.group("val"), b.group("val")
    if not _TOKEN_RE.match(old_v):
        return True, f"the old `{key}` value is not a plain token"
    if _key_parts(key) & HASH_KEY_PARTS:
        if not _HEX_RE.match(old_v):
            return True, f"the old `{key}` value is not hex"
        if not (_HEX_RE.match(new_v) and len(new_v) == len(old_v)
                and new_v.startswith("sha256:") == old_v.startswith("sha256:")):
            return True, f"the new `{key}` value is not hex of the same form and same length as the old"
    else:
        if old_v in _NOT_VERSIONS or not is_version(old_v):
            return True, f"the old `{key}` value is not a version"
        if new_v in _NOT_VERSIONS or not is_version(new_v):
            return True, f"the new `{key}` value is not a version"
        if not _not_lower_value(old_v, new_v):
            return True, (f"the new `{key}` value {new_v} is lower than {old_v}, "
                          "or the two do not compare")
    if not _comment_ok(a, b):
        return True, "the trailing comment changes and is not a bare version"
    return True, None


def _image_positions(line):
    """[(start, end)] of the image references at an image position of the
    line (module docstring, rule 3)."""
    m = _IMG_KEY_RE.match(line)
    if m:
        return [m.span("ref")] if _IMG_REF_RE.match(m.group("ref")) else []
    spans = []
    for c in _IMG_CMD_RE.finditer(line):
        args = []
        for t in re.finditer(r"\S+", line[c.end():]):
            if t.group() in _SHELL_END:
                break
            args.append((t.group(), c.end() + t.start(), c.end() + t.end()))
        if c.group("sub") == "build":
            for i, (tok, s, e) in enumerate(args):
                if tok.startswith("--from="):
                    spans.append((s + len("--from="), e))
                elif tok == "--from" and i + 1 < len(args):
                    spans.append(args[i + 1][1:])
            continue
        flags, values = _FLAG_OPTS[c.group("sub")]
        i, known = 0, True
        while i < len(args):
            tok = args[i][0]
            if not tok.startswith("-"):
                break
            if tok in flags:
                i += 1
            elif tok in values:
                i += 2
            elif "=" in tok and tok.split("=", 1)[0] in values:
                i += 1
            else:
                known = False                  # never guess the position
                break
        if known and i < len(args):
            spans.append(args[i][1:])
    return [(s, e) for s, e in spans if _IMG_REF_RE.match(line[s:e])]


def _img_skeleton(line):
    """The line with the pin of each image reference at an image position
    replaced by NUL, and the [(name, pin)] taken out."""
    pins, out, pos = [], [], 0
    for s, e in sorted(set(_image_positions(line))):
        r = _IMG_REF_RE.match(line[s:e])
        cut = s + len(r.group("name"))
        out.append(line[pos:cut] + "\0")
        pins.append((r.group("name"), r.group("pin")))
        pos = e
    out.append(line[pos:])
    return "".join(out), pins


def _image(old, new):
    so, po = _img_skeleton(old)
    sn, pn = _img_skeleton(new)
    if not po or so != sn or len(po) != len(pn):
        return False, None
    for (_name, a), (_n2, b) in zip(po, pn):
        if a == b:
            continue
        old_tag, old_at, _old_digest = a.partition("@sha256:")
        tag, at, digest = b.partition("@sha256:")
        if tag != old_tag and not (tag and is_version(tag[1:])):
            return True, "the new image tag is not a version"
        if tag != old_tag and not _not_lower_value(old_tag[1:], tag[1:]):
            return True, (f"the new image tag {tag[1:]} is lower than {old_tag[1:] or 'none'}, "
                          "or the two do not compare")
        if old_at and not at:
            return True, "the image reference loses its digest"
        if at and not _DIGEST_RE.match(digest):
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
    for rule in (_uses, _image, _kv):
        applies, why = rule(old, new)
        if applies:
            return why
    return "not a pin line (only a `uses:` ref, an image tag or digest, or a version/checksum value may change)"


MAX_PEEL = 5


class Unverified(Exception):
    """A tag could not be resolved to a commit of the named repository."""


def gh_tag_resolver(api):
    """A resolver `(owner, repo, tag) -> commit SHA` over `api(path) ->
    parsed JSON` (the GitHub REST API with the caller's credential, e.g.
    `adapters.GhCLI.api_json`). It reads `repos/<o>/<r>/git/ref/tags/<tag>`
    (an exact ref) and peels annotated tags with `git/tags/<sha>`. Raises
    Unverified (or the api's own error) on anything else; results are
    cached per run."""
    cache = {}

    def resolve(owner, repo, tag):
        if not (_REPO_PART_RE.match(owner) and _REPO_PART_RE.match(repo)
                and _TAG_NAME_RE.match(tag)) or ".." in (owner + repo + tag):
            raise Unverified("not a plain owner, repository or tag name")
        key = (owner.lower(), repo.lower(), tag)
        if key in cache:
            return cache[key]
        ref = api(f"repos/{owner}/{repo}/git/ref/tags/{tag}")
        if not isinstance(ref, dict) or ref.get("ref") != f"refs/tags/{tag}":
            raise Unverified(f"no tag {tag} in {owner}/{repo}")
        obj = ref.get("object")
        for _ in range(MAX_PEEL):
            if not isinstance(obj, dict):
                raise Unverified("an unexpected answer")
            kind, sha = obj.get("type"), obj.get("sha")
            if not (isinstance(sha, str) and _FULL_SHA_RE.match(sha)):
                raise Unverified("an unexpected answer")
            if kind == "commit":
                cache[key] = sha
                return sha
            if kind != "tag":
                raise Unverified(f"tag {tag} names a {kind}")
            peeled = api(f"repos/{owner}/{repo}/git/tags/{sha}")
            obj = peeled.get("object") if isinstance(peeled, dict) else None
        raise Unverified("too many tag levels")
    return resolve


def uses_pin(line):
    """(owner, repo, ref, comment or None) of a `uses:` line, or None."""
    m = _USES_RE.match(line[:-1] if line.endswith("\r") else line)
    if not m:
        return None
    owner, repo = m.group("name").split("/")[:2]
    comment = (m.group("comment") or "").strip() or None
    return owner, repo, m.group("ref"), comment


def verify_uses(pins, resolver):
    """[(line, reason)] for the accepted `uses:` pairs `pins` ([(line,
    owner, repo, ref, comment)]) whose new ref cannot be verified as a tag of
    that repository (module docstring, rule 1). Fails closed."""
    bad = []
    for n, owner, repo, ref, comment in pins:
        where = f"{owner}/{repo}"
        if resolver is None:
            bad.append((n, f"the `uses:` ref of {where} cannot be verified here "
                           "(no GitHub tag resolver on this path)"))
            continue
        sha = bool(_FULL_SHA_RE.match(ref))
        if sha and not (comment and _COMMENT_PIN_RE.match(comment)):
            bad.append((n, f"a SHA pin of {where} needs a trailing `# <tag>` comment naming "
                           "the tag it is"))
            continue
        if not sha and comment and comment != ref:
            bad.append((n, f"the comment `# {comment}` names another tag than the ref {ref}"))
            continue
        tag = comment if sha else ref
        try:
            got = resolver(owner, repo, tag)
        except Exception as exc:                       # fail closed
            why = str(exc) if isinstance(exc, Unverified) else type(exc).__name__
            bad.append((n, f"tag {tag} of {where} could not be verified ({why})"))
            continue
        if sha and got != ref:
            bad.append((n, f"tag {tag} of {where} is {got}, not {ref}"))
    return bad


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


def check_texts(old_data, new_data, diff_text, pins=None):
    """[(new line number, reason)] for a modified workflow file: empty when
    every change is a pin pair. Each accepted `uses:` pair is appended to
    `pins` as (line, owner, repo, ref, comment) for `verify_uses`. Raises
    Unreadable."""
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
            elif pins is not None and uses_pin(b) is not None:
                pins.append((h["ns"] + k,) + uses_pin(b))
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


def entry_reasons(repo, e, resolver=None):
    """[reason] for one changed CI entry (`snapshot.Entry`): empty when the
    change is pin-only. `resolver` verifies `uses:` refs (`gh_tag_resolver`);
    None refuses every changed `uses:` line. Every failure, including a git
    or network error, is a reason: the check fails closed."""
    try:
        if e.status == "A":
            return ["a new CI file"]
        if e.status == "D":
            return ["a deleted CI file"]
        if e.status != "M":
            return [f"a CI file change of type {e.status}"]
        if e.old_mode != e.new_mode:
            return [f"a mode change ({e.old_mode} -> {e.new_mode})"]
        if e.new_mode not in REGULAR_MODES:
            return [f"not a regular file (mode {e.new_mode})"]
        old, new = _blob(repo, e.old_sha), _blob(repo, e.new_sha)
        _lines(old)                                # binary or not UTF-8: Unreadable
        _lines(new)
        pins = []
        bad = check_texts(old, new, git_diff(repo, e.old_sha, e.new_sha), pins)
        bad = sorted(bad + verify_uses(pins, resolver))
    except Unreadable as exc:
        return [f"the diff could not be checked ({exc})"]
    except Exception as exc:                       # fail closed
        return [f"the diff could not be checked ({type(exc).__name__})"]
    out = [f"line {n}: {why}" for n, why in bad[:MAX_REPORTED]]
    if len(bad) > MAX_REPORTED:
        out.append(f"and {len(bad) - MAX_REPORTED} more line(s)")
    return out


def violation_reason(reasons):
    """The one violation text for a CI file."""
    return "; ".join(reasons) + f". Not pin-only: {INTERACTIVE}"
