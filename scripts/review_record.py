#!/usr/bin/env python3
"""Host records of agent review runs, for a slice PR and for every no-story PR.

Agents and people share one GitHub account, so a PASS comment or a label on
the PR proves nothing: every agent container holds the token that wrote it.
This file keeps the proof on the host instead, in a folder that no container
mounts. <base> is CFGMS_REVIEW_RECORD_DIR, default
${XDG_STATE_HOME:-~/.local/state}/cfgms/review-verdicts:

  <base>/pending/<run_id>.json  written by the host when `agent-dispatch.sh
                                review-pr` starts a review container for a
                                slice PR or a no-story PR (any class): {"repo",
                                "pr", "head", "body", "run_id", "started_at"}.
                                "body" is the body hash (body_sha256) of the PR
                                body the run was started with.
  <base>/outbox/<run_id>/       made by the host at the same time. For a
                                claude_dir or dependency PR it is mounted
                                read-write into THAT review container only
                                (at /review-verdict). The reviewer writes its
                                verdict there as `verdict.json`:
                                {"pr", "head", "verdict": "PASS"|"FAIL",
                                "findings": <count>}. The count is the number
                                of findings that CAN HURT (canon 2026-12-23-only-
                                findings-that-can-hurt-stop-a-merge): a PASS has 0.
                                A finding that cannot hurt is listed under
                                `### Findings to repair` in the comment, not here.
  <base>/runs/<run_id>.json     the COUNTED record. Only the host writes it
                                (`collect`), after the review container is
                                gone: {"repo", "pr", "head", "body", "run_id",
                                "started_at", "verdict": "PASS"|"FAIL"|"NONE",
                                "findings", "collected_at"}. The PR, head,
                                body hash and start time come from the host's
                                pending record, never from the container. No
                                container mounts runs/ or pending/. A run of a
                                slice PR or of a no-story PR of another class
                                has no outbox mount, so it is closed as NONE:
                                its verdict is the review comment, and the
                                record only says which body the run saw.

  <base>/private/<run_id>.md    the PRIVATE findings of a review of a keyed
                                slice (a slice of a private run): the file
                                `private-findings.md` that the reviewer wrote
                                in its outbox, copied by `collect` before the
                                outbox is removed. The folder is made 0700,
                                is never mounted into a container, and is read
                                only by this user: the copy refuses (the run
                                stays pending) when the folder is a link, not
                                this user's, or open to group or others. The
                                file is read without following a link, at most
                                PRIVATE_MAX bytes, valid UTF-8 with no NUL; one
                                that is not is dropped (the counted verdict
                                still stands) and nothing is copied. A copy
                                is never replaced. Its name is the run id; the
                                counted record of the same run id says which PR
                                and head it is for. Nothing in a log or a
                                counted record holds its text. Only a run that
                                was STARTED as keyed (`start-keyed`, the
                                pending record says `"keyed": true`) is copied,
                                and its counted record says what happened to
                                the file: `"private_findings"`: `copied`,
                                `dropped` (a file was there and a rule refused
                                it) or `none` (no file). A run that is not keyed
                                has no such field and nothing is copied. A
                                private folder that cannot be trusted stops only
                                its own run (it stays pending); the other runs
                                of the collect go on.

`collect` turns each pending run whose container is gone (docker shows no
running container with label review_run=<run_id>; with no container at all,
only after a grace time, so a run that is still being launched is not closed)
into a counted record. A verdict is counted only when the review container
exited with code 0: PASS only when the outbox verdict names the same PR and
head with verdict PASS and 0 findings; FAIL when it says FAIL, or PASS with
findings. NONE for anything else (a non-zero or unknown exit code, no
container left to read the exit code from, no file, a link, too big, bad
JSON, another PR or head). A run whose docker state cannot be read stays
pending.

One collect runs at a time: collect holds an exclusive lock on
<base>/.collect.lock for its whole run. A counted record is published with a
hard link, so an existing record is never replaced (a run is closed once; a
later NONE never replaces a PASS or a FAIL).

`count` collects first, then counts, for one PR and head (and, given a body
hash, only the runs started with that body; a record without a body hash
never matches one): a run is counted once, by its run id, which must equal
the record's file name.

`body-changed` reads the newest record (pending or counted, newest by
started_at) of one PR and head and says whether the PR body changed since
that run: "yes" when its body hash differs from the given one, "no" when it
is the same, "unknown" when there is no record for that PR and head, the
newest one has no body hash, or the folders cannot be trusted. A caller
treats "unknown" as "not changed".

The body hash (body_sha256) is the lowercase hex sha256 of the PR body in
UTF-8, with NUL characters and trailing newlines removed and a lone
surrogate (or an invalid UTF-8 byte) read as U+FFFD. It has one
implementation, body_sha256 here: the bash callers pipe the body into
`review_record.py hash`.

Fail closed:

  - <base>, runs/, pending/ and outbox/ must be directories (not links) owned
    by this user and not writable by group or others; else "unknown";
  - a record must be a regular file (opened without following a link), owned
    by this user, with no group or other permission bits, at most 4 KiB;
    anything else is not counted;
  - the verdict file is read without following a link, at most 64 KiB; its
    owner is the container's user and is not checked.

Command line:
  review_record.py start <pr> <head> <body_sha256>
                                       make the pending record and the outbox;
                                       prints "<run_id> <outbox dir>"; exit 1
                                       when <base> is not trusted.
  review_record.py count <pr> <head> [<body_sha256>]
                                       collect, then print "pass=<n> fail=<m>"
                                       for that head (and body), or "unknown".
  review_record.py body-changed <pr> <head> <body_sha256>
                                       print "yes", "no" or "unknown".
  review_record.py cancel <run_id>     drop the pending record and the outbox of
                                       a run whose container never started.
  review_record.py hash                print the body hash of the PR body read
                                       on stdin.
  review_record.py collect             collect only; prints the number of runs
                                       it closed, or "unknown".
"""
import datetime
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time

REPO = "cfg-is/cfgms"
RECORD_MAX = 4096
VERDICT_MAX = 65536
VERDICT_FILE = "verdict.json"
PRIVATE_FILE = "private-findings.md"
PRIVATE_DIR = "private"


def _wake_note_cap():
    """The largest wake note (fsm/retry_rule.py NOTE_MAX_BYTES): the findings
    file travels to the owner as a wake note, so a file over it cannot be
    delivered and is dropped. One constant, read from where wake.py reads it."""
    try:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "fsm", "retry_rule.py")
        spec = importlib.util.spec_from_file_location("fsm_retry_rule_cap", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return int(mod.NOTE_MAX_BYTES)
    except Exception:  # cannot read it: the value it has today
        return 16384


PRIVATE_MAX = _wake_note_cap()
GRACE_SECONDS = 300
LOCK_FILE = ".collect.lock"
RUN_ID_RE = re.compile(r"^r[0-9]{8}T[0-9]{6}Z-[1-9][0-9]{0,9}-[0-9a-f]{16}$")
HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
PR_RE = re.compile(r"^[1-9][0-9]{0,9}$")
BODY_RE = re.compile(r"^[0-9a-f]{64}$")
STARTED_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
_LIVE_STATES = ("created", "running", "restarting", "paused", "removing")


class Untrusted(Exception):
    pass


def _normal_body(body):
    """The PR body as every caller sees it: a str in which a lone surrogate
    (a "\\ud800" escape in JSON) is U+FFFD, as gh and other Go JSON readers
    decode it; bytes are read as UTF-8 with each invalid byte as U+FFFD.
    NUL characters are removed (bash drops them from a $(...) value), then
    trailing newlines."""
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    body = body or ""
    # A valid surrogate pair stays one character; a lone one becomes U+FFFD.
    body = body.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return body.replace("\0", "").rstrip("\n")


def body_sha256(body):
    """The body hash: lowercase hex sha256 of the PR body (str or bytes) in
    UTF-8, NUL characters removed, trailing newlines removed. Never raises.
    The only implementation: the bash callers pipe the body into
    `review_record.py hash`."""
    return hashlib.sha256(_normal_body(body).encode("utf-8")).hexdigest()


def _body_of(rec):
    """The record's body hash, or None when it has none (a record from before
    body hashes, or a bad value)."""
    b = rec.get("body")
    return b if isinstance(b, str) and BODY_RE.match(b) else None


def base_dir():
    base = os.environ.get("CFGMS_REVIEW_RECORD_DIR")
    if base:
        return base
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "cfgms", "review-verdicts")


def _paths(base):
    return (os.path.join(base, "runs"), os.path.join(base, "pending"), os.path.join(base, "outbox"))


def _uid():
    test = os.environ.get("CFGMS_TEST_REVIEW_RECORD_UID")
    return int(test) if test else os.geteuid()


def _now():
    test = os.environ.get("CFGMS_TEST_REVIEW_RECORD_NOW")
    return float(test) if test else time.time()


def _trusted_dir(path):
    try:
        st = os.lstat(path)
    except OSError as e:
        raise Untrusted("%s: %s" % (path, e.strerror))
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != _uid() or st.st_mode & 0o022:
        raise Untrusted(path)


def _read_bounded(path, limit, owner_checked):
    """The bytes of a regular file opened without following a link, or None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        if owner_checked and (st.st_uid != _uid() or st.st_mode & 0o077):
            return None
        data = os.read(fd, limit + 1)
        return data if len(data) <= limit else None
    except OSError:
        return None
    finally:
        os.close(fd)


def _json(data):
    try:
        obj = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, AttributeError):
        return None
    return obj if isinstance(obj, dict) else None


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _mkdir_trusted(path):
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    _trusted_dir(path)


def _write_private(folder, name, obj):
    """Write obj as JSON to folder/name, mode 600, atomically."""
    tmp = os.path.join(folder, ".%s.%s.tmp" % (name, secrets.token_hex(4)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(obj, fh)
    os.rename(tmp, os.path.join(folder, name))


def _publish_once(folder, name, obj):
    """Write obj as JSON to folder/name, mode 600, only when folder/name does
    not exist yet. Returns False when a record is already there (that run is
    already closed): an existing record is never replaced."""
    tmp = os.path.join(folder, ".%s.%s.tmp" % (name, secrets.token_hex(4)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(obj, fh)
        try:
            os.link(tmp, os.path.join(folder, name))
        except FileExistsError:
            return False
        return True
    finally:
        _remove(tmp)


def _publish_bytes_once(folder, name, data):
    """Write data to folder/name, mode 600, only when folder/name does not
    exist yet (never replaced). Returns False when it is already there."""
    tmp = os.path.join(folder, ".%s.%s.tmp" % (name, secrets.token_hex(4)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        try:
            os.link(tmp, os.path.join(folder, name))
        except FileExistsError:
            return False
        return True
    finally:
        _remove(tmp)


def _private_dir(base):
    """<base>/private, made 0700 when absent; raises Untrusted unless it is a
    directory (not a link) of this user that no group or other can read,
    write or enter."""
    path = os.path.join(base, PRIVATE_DIR)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError as e:
        raise Untrusted("%s: %s" % (path, e.strerror))
    try:
        st = os.lstat(path)
    except OSError as e:
        raise Untrusted("%s: %s" % (path, e.strerror))
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != _uid() or st.st_mode & 0o077:
        raise Untrusted(path)
    return path


def _copy_private_findings(base, box, run_id):
    """Copy the reviewer's private-findings.md from the run's outbox to
    <base>/private/<run_id>.md. Returns what happened: "none" (the reviewer
    wrote no such file), "dropped" (a file was there and it is not a regular
    file (no link followed), is over PRIVATE_MAX bytes, is not valid UTF-8, or
    has a NUL) or "copied" (also when the copy was made before). Raises
    Untrusted when there is a file to copy and the private folder cannot be
    trusted: the caller then leaves the run pending, so nothing is lost."""
    src = os.path.join(box, PRIVATE_FILE)
    if not os.path.lexists(src):
        return "none"
    dest_dir = _private_dir(base)
    data = _read_bounded(src, PRIVATE_MAX, False)
    if data is None:
        return "dropped"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "dropped"
    if b"\0" in data:
        return "dropped"
    _publish_bytes_once(dest_dir, run_id + ".md", data)
    return "copied"


def _stamp(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def start(pr, head, body=None, keyed=False):
    if body is not None and not BODY_RE.match(body):
        raise ValueError("body hash is not 64 lowercase hex characters")
    base = os.path.abspath(base_dir())
    os.makedirs(os.path.dirname(base), mode=0o700, exist_ok=True)
    _mkdir_trusted(base)
    runs, pending, outbox = _paths(base)
    for d in (runs, pending, outbox):
        _mkdir_trusted(d)
    now = datetime.datetime.now(datetime.timezone.utc)
    run_id = "r%s-%s-%s" % (now.strftime("%Y%m%dT%H%M%SZ"), pr, secrets.token_hex(8))
    box = os.path.join(outbox, run_id)
    os.mkdir(box, 0o700)
    rec = {"repo": REPO, "pr": int(pr), "head": head, "run_id": run_id,
           "started_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    if body is not None:
        rec["body"] = body
    if keyed:
        # a review of a keyed slice: collect copies its private findings
        rec["keyed"] = True
    _write_private(pending, run_id + ".json", rec)
    return run_id, box


def _container_binary():
    """podman (scripts/fsm/runtime.py), where the review containers run."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "fsm", "runtime.py")
    spec = importlib.util.spec_from_file_location("fsm_runtime", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.binary()


def _docker(args):
    try:
        docker = os.environ.get("CFGMS_REVIEW_RECORD_DOCKER") or _container_binary()
    except Exception:  # any failure to resolve the runtime: state unknown, run stays pending
        return None
    try:
        r = subprocess.run([docker] + args, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _docker_states(run_id):
    """[(state, exit code or None)] of the containers labelled
    review_run=<run_id>, or None when docker cannot be asked."""
    out = _docker(["ps", "-a", "-q", "--no-trunc", "--filter", "label=review_run=%s" % run_id])
    if out is None:
        return None
    ids = [i.strip() for i in out.splitlines() if i.strip()]
    if not ids:
        return []
    out = _docker(["inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}"] + ids)
    if out is None:
        return None
    states = []
    for line in out.splitlines():
        parts = line.strip().lower().split()
        if not parts:
            continue
        code = int(parts[1]) if len(parts) == 2 and re.match(r"^-?[0-9]{1,10}$", parts[1]) else None
        states.append((parts[0], code))
    return states if len(states) == len(ids) else None


def _exited_clean(states):
    """True only when every container of the run exited with code 0."""
    return bool(states) and all(s == "exited" and c == 0 for s, c in states)


def _verdict_of(box, pr, head):
    """(verdict, findings) from the run's outbox, judged against the host's
    PR and head."""
    try:
        st = os.lstat(box)
    except OSError:
        return "NONE", None
    if not stat.S_ISDIR(st.st_mode):
        return "NONE", None
    v = _json(_read_bounded(os.path.join(box, VERDICT_FILE), VERDICT_MAX, False))
    if v is None or not _is_int(v.get("pr")) or v["pr"] != pr or v.get("head") != head:
        return "NONE", None
    findings = v.get("findings")
    if not _is_int(findings) or findings < 0:
        findings = None
    if v.get("verdict") == "FAIL":
        return "FAIL", findings
    if v.get("verdict") == "PASS":
        # `findings` counts the findings that can hurt, so a PASS has 0: a PASS that
        # says more is a reviewer that contradicts itself, and it counts as a FAIL.
        # Findings that cannot hurt are not in this number (see the module text).
        return ("PASS", 0) if findings == 0 else ("FAIL", findings)
    return "NONE", None


def collect():
    """Close each pending run whose container is gone into a counted record.
    Returns the number closed; raises Untrusted when the folders cannot be
    trusted. One collect at a time: the lock is held for the whole run."""
    base = base_dir()
    if not os.path.lexists(base):
        return 0
    _trusted_dir(base)
    try:
        lock = os.open(os.path.join(base, LOCK_FILE),
                       os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NOCTTY, 0o600)
    except OSError as e:
        raise Untrusted("%s: %s" % (LOCK_FILE, e.strerror))
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _collect_locked(base)
    finally:
        os.close(lock)


def _collect_locked(base):
    runs, pending, outbox = _paths(base)
    for d in (runs, pending, outbox):
        if os.path.lexists(d):
            _trusted_dir(d)
    if not os.path.lexists(pending):
        return 0
    try:
        names = sorted(os.listdir(pending))
    except OSError as e:
        raise Untrusted("%s: %s" % (pending, e.strerror))
    closed = 0
    for name in names:
        run_id = name[:-len(".json")] if name.endswith(".json") else ""
        if not RUN_ID_RE.match(run_id):
            continue
        path = os.path.join(pending, name)
        data = _read_bounded(path, RECORD_MAX, True)
        rec = _json(data)
        if (rec is None or rec.get("repo") != REPO or rec.get("run_id") != run_id
                or not _is_int(rec.get("pr")) or not isinstance(rec.get("head"), str)
                or not HEAD_RE.match(rec["head"])):
            continue
        if os.path.lexists(os.path.join(runs, name)):
            _remove(path)
            continue
        states = _docker_states(run_id)
        if states is None or any(s in _LIVE_STATES for s, _ in states):
            continue
        if not states:
            try:
                age = _now() - os.lstat(path).st_mtime
            except OSError:
                continue
            if age < GRACE_SECONDS:
                continue
        _mkdir_trusted(runs)
        box = os.path.join(outbox, run_id)
        if _exited_clean(states):
            verdict, findings = _verdict_of(box, rec["pr"], rec["head"])
        else:
            verdict, findings = "NONE", None
        private_findings = None
        if rec.get("keyed") is True:
            try:
                private_findings = _copy_private_findings(base, box, run_id)
            except (OSError, Untrusted):
                # this run's private folder cannot be trusted: this run stays
                # pending (nothing lost); the other runs go on
                continue
        counted = {"repo": REPO, "pr": rec["pr"], "head": rec["head"], "run_id": run_id,
                   "verdict": verdict, "findings": findings, "collected_at": _stamp(_now())}
        if private_findings is not None:
            counted["private_findings"] = private_findings
        if _body_of(rec):
            counted["body"] = rec["body"]
        if isinstance(rec.get("started_at"), str) and STARTED_RE.match(rec["started_at"]):
            counted["started_at"] = rec["started_at"]
        published = _publish_once(runs, name, counted)
        _remove(path)
        shutil.rmtree(box, ignore_errors=True)
        if published:
            closed += 1
    return closed


def cancel(run_id):
    """Drop the pending record and the outbox of a run whose container never
    started. Raises Untrusted when the folders cannot be trusted. Holds the
    collect lock, so a collect never closes a run while it is dropped."""
    if not RUN_ID_RE.match(run_id):
        raise ValueError("bad run id")
    base = base_dir()
    _trusted_dir(base)
    runs, pending, outbox = _paths(base)
    for d in (pending, outbox):
        _trusted_dir(d)
    try:
        lock = os.open(os.path.join(base, LOCK_FILE),
                       os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NOCTTY, 0o600)
    except OSError as e:
        raise Untrusted("%s: %s" % (LOCK_FILE, e.strerror))
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _remove(os.path.join(pending, run_id + ".json"))
        shutil.rmtree(os.path.join(outbox, run_id), ignore_errors=True)
    finally:
        os.close(lock)


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def count(pr, head, body=None):
    """(passes, fails) of distinct counted runs for this PR and head, and,
    when body is given, started with that body hash; raises Untrusted when
    the folders cannot be trusted."""
    collect()
    base = base_dir()
    if not os.path.lexists(base):
        return 0, 0
    _trusted_dir(base)
    runs = _paths(base)[0]
    if not os.path.lexists(runs):
        return 0, 0
    _trusted_dir(runs)
    passes, fails = set(), set()
    try:
        names = sorted(os.listdir(runs))
    except OSError as e:
        raise Untrusted("%s: %s" % (runs, e.strerror))
    for name in names:
        run_id = name[:-len(".json")] if name.endswith(".json") else ""
        if not RUN_ID_RE.match(run_id):
            continue
        rec = _json(_read_bounded(os.path.join(runs, name), RECORD_MAX, True))
        if (rec is None or rec.get("repo") != REPO or rec.get("run_id") != run_id
                or not _is_int(rec.get("pr")) or rec["pr"] != int(pr) or rec.get("head") != head):
            continue
        if body is not None and _body_of(rec) != body:
            continue
        if rec.get("verdict") == "FAIL":
            fails.add(run_id)
        elif rec.get("verdict") == "PASS" and _is_int(rec.get("findings")) and rec["findings"] == 0:
            passes.add(run_id)
    return len(passes), len(fails)


def _records(folder, pr, head):
    """{run_id: record} of the records in folder for this PR and head."""
    out = {}
    if not os.path.lexists(folder):
        return out
    _trusted_dir(folder)
    try:
        names = sorted(os.listdir(folder))
    except OSError as e:
        raise Untrusted("%s: %s" % (folder, e.strerror))
    for name in names:
        run_id = name[:-len(".json")] if name.endswith(".json") else ""
        if not RUN_ID_RE.match(run_id):
            continue
        rec = _json(_read_bounded(os.path.join(folder, name), RECORD_MAX, True))
        if (rec is None or rec.get("repo") != REPO or rec.get("run_id") != run_id
                or not _is_int(rec.get("pr")) or rec["pr"] != int(pr) or rec.get("head") != head):
            continue
        out[run_id] = rec
    return out


def body_changed(pr, head, body):
    """"yes" when the newest run of this PR and head (pending or counted,
    newest by started_at) was started with another body hash, "no" when with
    this one, "unknown" when there is no such run or it has no body hash.
    Raises Untrusted when the folders cannot be trusted."""
    base = base_dir()
    if not os.path.lexists(base):
        return "unknown"
    _trusted_dir(base)
    runs, pending, _ = _paths(base)
    recs = _records(pending, pr, head)
    # A counted record is the same run, closed: it wins over its pending one.
    recs.update(_records(runs, pr, head))
    newest, newest_key = None, None
    for run_id, rec in recs.items():
        started = rec.get("started_at")
        if not (isinstance(started, str) and STARTED_RE.match(started)):
            started = ""
        key = (started, run_id)
        if newest_key is None or key > newest_key:
            newest, newest_key = rec, key
    if newest is None or _body_of(newest) is None:
        return "unknown"
    return "no" if _body_of(newest) == body else "yes"


def main(argv):
    if len(argv) == 2 and argv[1] == "collect":
        try:
            print(collect())
        except (OSError, Untrusted):
            print("unknown")
            return 1
        return 0
    if len(argv) == 3 and argv[1] == "cancel" and RUN_ID_RE.match(argv[2]):
        try:
            cancel(argv[2])
        except (OSError, Untrusted):
            return 1
        return 0
    if len(argv) == 2 and argv[1] == "hash":
        print(body_sha256(sys.stdin.buffer.read()))
        return 0
    if len(argv) == 2 and argv[1] == "base":
        print(base_dir())
        return 0
    sizes = {"start": (5,), "start-keyed": (5,), "count": (4, 5), "body-changed": (5,)}
    if len(argv) < 4 or argv[1] not in sizes or len(argv) not in sizes[argv[1]] \
            or not PR_RE.match(argv[2]) or not HEAD_RE.match(argv[3]) \
            or (len(argv) == 5 and not BODY_RE.match(argv[4])):
        sys.stderr.write("usage: review_record.py start|start-keyed <pr> <head sha> <body sha256>"
                         " | count <pr> <head sha> [<body sha256>]"
                         " | body-changed <pr> <head sha> <body sha256> | collect | base\n")
        if len(argv) > 1 and argv[1] in ("count", "body-changed"):
            print("unknown")
        return 2
    cmd, pr, head = argv[1:4]
    body = argv[4] if len(argv) == 5 else None
    if cmd == "body-changed":
        try:
            print(body_changed(pr, head, body))
        except (OSError, Untrusted):
            print("unknown")
        return 0
    if cmd in ("start", "start-keyed"):
        try:
            run_id, box = start(pr, head, body, keyed=(cmd == "start-keyed"))
        except (OSError, Untrusted) as e:
            sys.stderr.write("review_record.py start: untrusted or unwritable record folder (%s)\n" % e)
            return 1
        print("%s %s" % (run_id, box))
        return 0
    try:
        p, f = count(pr, head, body)
    except (OSError, Untrusted):
        print("unknown")
        return 0
    print("pass=%d fail=%d" % (p, f))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
