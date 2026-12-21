#!/usr/bin/env python3
"""
protected_approval: the host's record that one issue body with a
`## Protected Paths` section was approved, by an independent judge or by a
person (EPIC-DESIGN.md section 7).

An owner run may change a protected path only when its issue body unlocks it
(`epic.protected_allowlist`). Agents and the founder use one GitHub account,
and several prompt-free helpers write issue bodies, so GitHub cannot show who
wrote a `## Protected Paths` section. The control is at the reader: the
section unlocks something only when this host holds an approval record for
that issue whose hash equals the body hash (`approval_hash`) of the body
that the owner start reads now.

The hash
    The whole body except each `## Founder Notes` section (heading to the
    next `## ` heading), normalised (`normalise`). Any other edit after the
    approval voids it. A record without `"format": 2` (the old
    section-only hash) is OLD_FORMAT: it needs a new judgement.

The record
    One JSON file for each issue, `<dir>/<issue>.json`:
    `{"format": 2, "issue": <n>, "repo": "<owner>/<name>", "sha256": "<hex>",
    "paths": [...], "approved_at": "<UTC>"}`. `repo` is the repository of
    the issue; the reader refuses a record of another repository. Every
    path is printable ASCII.
    `<dir>` is `<home of the user>/.local/state/cfgms/protected-approvals`,
    beside the trusted state of notes-sync (`~/.local/state/cfgms/memory-git`,
    `memory-sync`). The home comes from the password database, not from
    `$HOME`. No container mounts it (owner, helper, review, investigator and
    Reeve mounts are listed in EPIC-DESIGN.md section 7), but Reeve and live
    containers mount the host's `~/.claude` read-write and can add an allow
    rule or a hook there: until cut-over part 3 the record guards only
    against mistakes. Directory mode 700,
    file mode 600, written atomically (a temp file in the same directory, then
    one rename).

Writers
    Both go through `lib/protected-approval.py write`, and both refuse when
    CFGMS_AUTONOMOUS is set. `write` takes the full body hash (64
    lowercase hex characters; a shorter prefix can be forced to collide)
    and refuses when it does not equal the hash of the body it reads
    (`hmac.compare_digest`).
    `pipeline-helper.sh protected-judge <n>` (`lib/protected-judge.py`):
    one fresh judge session (the FSM agent-session launcher, a fixed
    prompt, input only as data, no GitHub credential) judges the live
    body; on its approve the record is written with the hash of the
    body the judge saw, so a body that changed meanwhile is not
    approved. One judge run per body hash; every verdict goes to
    `~/.local/state/cfgms/protected-judge.log`.
    `pipeline-helper.sh approve-protected <n> <sha256>`: a person's manual
    override (no settings allow rule may cover it; a person answers a
    prompt). `protected-status <n>` prints the hash with the paths, so a
    person sees what `approve-protected <n> <sha256>` approves.
    `file-fix-protected` writes no record.

Reader
    `epic.protected_allowlist` at the owner start, through `check`. Every
    error is a refusal: the section unlocks nothing.

Test seam
    `CFGMS_TEST_PROTECTED_APPROVAL_DIR` names another directory only when
    `CFGMS_TEST_SEAMS=1` is set too (the capacity gate's seam flag). Setting
    both needs an environment prefix or an export on the command line that
    starts the supervisor, which no allow rule of the product repository
    matches, and no container starts the supervisor. A run that reads a seam
    directory says so in its log and in its state (`protected_approval_seam`).
    The directory and file checks below apply to a seam directory too.
"""

import datetime
import hashlib
import hmac
import json
import os
import re
import stat
import tempfile

SECTION = "Protected Paths"
NOTES_SECTION = "Founder Notes"
#: The record format: 2 is the body hash. A record without it is OLD_FORMAT.
FORMAT = 2
RECORD_SUBDIR = (".local", "state", "cfgms", "protected-approvals")
SEAM_FLAG = "CFGMS_TEST_SEAMS"
SEAM_DIR_ENV = "CFGMS_TEST_PROTECTED_APPROVAL_DIR"
MAX_RECORD_BYTES = 64 * 1024
_HEX64 = re.compile(r"[0-9a-f]{64}")
_REPO = re.compile(r"[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}")

#: check() states
APPROVED = "approved"
NO_SECTION = "no_section"
NO_RECORD = "no_record"
CHANGED = "changed"
OLD_FORMAT = "old_format"
INVALID = "invalid"

NOT_APPROVED_TEXT = ("Protected Paths section is not approved: run "
                     "`pipeline-helper.sh protected-status {issue}`, check the paths, then "
                     "`pipeline-helper.sh approve-protected {issue} <sha256>`")


class ApprovalError(Exception):
    """A record or its directory cannot be trusted or written."""


class OldFormat(ApprovalError):
    """A record of the old section-only hash: it needs a new judgement."""


def safe(text):
    """`text` with every character that is not printable ASCII, and the
    backslash, escaped (`\\x1b`, `\\u202e`, `\\\\`): output that a terminal
    shows as written."""
    out = []
    for c in str(text):
        if c == "\\":
            out.append("\\\\")
        elif " " <= c <= "~":
            out.append(c)
        else:
            out.append(ascii(c)[1:-1])
    return "".join(out)


def ascii_path(p):
    """True for a non-empty path of printable ASCII only."""
    return isinstance(p, str) and bool(p) and all(" " <= c <= "~" for c in p)


def valid_repo(repo):
    return isinstance(repo, str) and bool(_REPO.fullmatch(repo))


def valid_sha256(h):
    """True for a full sha256: exactly 64 lowercase hex characters."""
    return isinstance(h, str) and bool(_HEX64.fullmatch(h))


def same_hash(a, b):
    """True when two valid full sha256 values are equal, compared with
    hmac.compare_digest. Anything that is not a full hash is not equal."""
    return valid_sha256(a) and valid_sha256(b) and hmac.compare_digest(a, b)


# --- the hash ---------------------------------------------------------------

def normalise(text):
    """The one normalisation of the text that writer and reader hash:
    CRLF and CR made LF, trailing whitespace of each line removed, leading
    and trailing blank lines removed."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = [ln.rstrip() for ln in lines]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def section_text(body, pf):
    """The `## Protected Paths` section that the owner start reads, from the
    body with its line ends made LF (`pf` is po-cycle-preflight.py; its
    `extract_section` picks the section), or None when there is none."""
    lf = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    return pf.extract_section(lf, SECTION)


def strip_founder_notes(body, pf):
    """`body` (line ends LF) without each `## Founder Notes` section: from
    its heading (`pf.SECTION_RE`, exact name, any case) to the next heading.
    A decorated heading is not stripped (it stays in the hash)."""
    heads = list(pf.SECTION_RE.finditer(body))
    out, pos = [], 0
    for i, m in enumerate(heads):
        if m.group(1).strip().lower() != NOTES_SECTION.lower():
            continue
        end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
        out.append(body[pos:m.start()])
        pos = end
    out.append(body[pos:])
    return "".join(out)


def approval_hash(body, pf):
    """sha256 hex of the normalised body without its Founder Notes, or None
    when the body has no `## Protected Paths` section."""
    if section_text(body, pf) is None:
        return None
    lf = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    text = normalise(strip_founder_notes(lf, pf))
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


# --- the directory ----------------------------------------------------------

def host_home():
    """The home directory of this user from the password database (not
    `$HOME`, which a caller can set)."""
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, AttributeError, KeyError) as exc:
        raise ApprovalError(f"the home directory of this user cannot be read ({type(exc).__name__})")


def default_dir():
    return os.path.join(host_home(), *RECORD_SUBDIR)


def approval_dir(env=None):
    """(directory, seam) — the seam directory only with CFGMS_TEST_SEAMS=1."""
    env = os.environ if env is None else env
    seam = env.get(SEAM_DIR_ENV) or ""
    if env.get(SEAM_FLAG) == "1" and seam:
        return seam, True
    return default_dir(), False


def _check_dir(d):
    """The directory is a real directory (not a link) of this user with no
    group or other bits. Raises ApprovalError."""
    try:
        st = os.lstat(d)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ApprovalError(f"approval directory cannot be read ({type(exc).__name__})")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ApprovalError("approval directory is not a real directory")
    if st.st_uid != os.getuid():
        raise ApprovalError("approval directory is not owned by this user")
    if st.st_mode & 0o077:
        raise ApprovalError(f"approval directory mode is {oct(st.st_mode & 0o777)}, not 0o700")


def _record_name(issue):
    if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
        raise ApprovalError(f"invalid issue number {issue!r}")
    return f"{issue}.json"


# --- reading ----------------------------------------------------------------

def read_record(issue, directory):
    """The record of `issue` as a dict, or None when there is none. Raises
    ApprovalError for anything that is not a valid record of this user."""
    name = _record_name(issue)
    try:
        _check_dir(directory)
    except FileNotFoundError:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
    try:
        fd = os.open(os.path.join(directory, name), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ApprovalError(f"record cannot be opened ({type(exc).__name__})")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ApprovalError("record is not a regular file")
        if st.st_uid != os.getuid():
            raise ApprovalError("record is not owned by this user")
        if st.st_mode & 0o077:
            raise ApprovalError(f"record mode is {oct(st.st_mode & 0o777)}, not 0o600")
        if st.st_size > MAX_RECORD_BYTES:
            raise ApprovalError("record is too large")
        raw = os.read(fd, MAX_RECORD_BYTES + 1)
    finally:
        os.close(fd)
    try:
        rec = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ApprovalError("record is not JSON")
    if not isinstance(rec, dict):
        raise ApprovalError("record is not a JSON object")
    if rec.get("issue") != issue or isinstance(rec.get("issue"), bool):
        raise ApprovalError("record names another issue")
    if not valid_sha256(rec.get("sha256")):
        raise ApprovalError("record has no valid sha256")
    paths = rec.get("paths")
    if not isinstance(paths, list) or not paths or not all(ascii_path(p) for p in paths):
        raise ApprovalError("record has no valid paths list")
    if "repo" not in rec:
        raise ApprovalError("record has no repo field")
    if not valid_repo(rec["repo"]):
        raise ApprovalError("record has no valid repo")
    if not isinstance(rec.get("approved_at"), str):
        raise ApprovalError("record has no approved_at")
    if rec.get("format") != FORMAT or isinstance(rec.get("format"), bool):
        raise OldFormat("old record format (section hash): needs a new judgement")
    return rec


def check(issue, body, pf, directory, repo):
    """(state, record or None, detail) for `body` of issue `issue` in
    repository `repo`: APPROVED (a valid record of `issue` and `repo` with
    the same body hash), NO_SECTION, NO_RECORD, CHANGED (a record with
    another hash: the body changed), OLD_FORMAT (a section-hash record:
    needs a new judgement) or INVALID (any error; detail says why). Only
    APPROVED may unlock anything."""
    try:
        h = approval_hash(body, pf)
    except Exception as exc:                         # fail closed
        return INVALID, None, f"body cannot be read ({type(exc).__name__})"
    if h is None:
        return NO_SECTION, None, ""
    try:
        rec = read_record(issue, directory)
    except OldFormat as exc:
        return OLD_FORMAT, None, str(exc)
    except ApprovalError as exc:
        return INVALID, None, str(exc)
    except Exception as exc:                         # fail closed
        return INVALID, None, f"record cannot be read ({type(exc).__name__})"
    if rec is None:
        return NO_RECORD, None, ""
    if not valid_repo(repo) or rec["repo"] != repo:
        return INVALID, None, "record names another repository"
    if not same_hash(rec["sha256"], h):
        return CHANGED, rec, ""
    return APPROVED, rec, ""


# --- writing ----------------------------------------------------------------

def _ensure_dir(d):
    """Make the directory (mode 700) when missing; then the same checks as a
    read."""
    try:
        _check_dir(d)
        return
    except FileNotFoundError:
        pass
    parent = os.path.dirname(d.rstrip("/"))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    try:
        os.mkdir(d, 0o700)              # the umask can only remove bits
    except FileExistsError:
        pass
    _check_dir(d)


def write_record(issue, body, pf, paths, directory, *, repo, now=None):
    """Write the record of `issue` in repository `repo` for `body`
    (`approval_hash`), atomically
    (temp file mode 600 in the same directory, fsync, one rename, fsync of
    the directory). Returns the record. Raises ApprovalError."""
    name = _record_name(issue)
    h = approval_hash(body, pf)
    if h is None:
        raise ApprovalError("the body has no `## Protected Paths` section")
    paths = list(paths)
    if not paths or not all(isinstance(p, str) and p for p in paths):
        raise ApprovalError("no paths to approve")
    if not all(ascii_path(p) for p in paths):
        raise ApprovalError("a path is not printable ASCII")
    if not valid_repo(repo):
        raise ApprovalError("invalid repository name")
    now = now or datetime.datetime.now(datetime.timezone.utc)
    rec = {"format": FORMAT, "issue": issue, "repo": repo, "sha256": h, "paths": paths,
           "approved_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        _ensure_dir(directory)
    except FileNotFoundError:
        raise ApprovalError("approval directory cannot be made")
    except OSError as exc:
        raise ApprovalError(f"approval directory cannot be made ({type(exc).__name__})")
    data = (json.dumps(rec, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=f".{issue}.", suffix=".tmp", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, os.path.join(directory, name))
        tmp = None
        dfd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError as exc:
        raise ApprovalError(f"record cannot be written ({type(exc).__name__})")
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return rec
