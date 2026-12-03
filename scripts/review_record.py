#!/usr/bin/env python3
"""Host records of agent review runs, for a no-story PR of class claude_dir or dependency.

Agents and people share one GitHub account, so a PASS comment or a label on
the PR proves nothing: every agent container holds the token that wrote it.
This file keeps the proof on the host instead, in a folder that no container
mounts. <base> is CFGMS_REVIEW_RECORD_DIR, default
${XDG_STATE_HOME:-~/.local/state}/cfgms/review-verdicts:

  <base>/pending/<run_id>.json  written by the host when `agent-dispatch.sh
                                review-pr` starts a review container for a
                                claude_dir or dependency PR: {"repo", "pr", "head",
                                "run_id", "started_at"}.
  <base>/outbox/<run_id>/       made by the host at the same time and mounted
                                read-write into THAT review container only
                                (at /review-verdict). The reviewer writes its
                                verdict there as `verdict.json`:
                                {"pr", "head", "verdict": "PASS"|"FAIL",
                                "findings": <count>}.
  <base>/runs/<run_id>.json     the COUNTED record. Only the host writes it
                                (`collect`), after the review container is
                                gone: {"repo", "pr", "head", "run_id",
                                "verdict": "PASS"|"FAIL"|"NONE", "findings",
                                "collected_at"}. The PR and head come from the
                                host's pending record, never from the
                                container. No container mounts runs/ or
                                pending/.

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

`count` collects first, then counts, for one PR and head: a run is counted
once, by its run id, which must equal the record's file name. Fail closed:

  - <base>, runs/, pending/ and outbox/ must be directories (not links) owned
    by this user and not writable by group or others; else "unknown";
  - a record must be a regular file (opened without following a link), owned
    by this user, with no group or other permission bits, at most 4 KiB;
    anything else is not counted;
  - the verdict file is read without following a link, at most 64 KiB; its
    owner is the container's user and is not checked.

Command line:
  review_record.py start <pr> <head>   make the pending record and the outbox;
                                       prints "<run_id> <outbox dir>"; exit 1
                                       when <base> is not trusted.
  review_record.py count <pr> <head>   collect, then print "pass=<n> fail=<m>"
                                       for that head, or "unknown".
  review_record.py collect             collect only; prints the number of runs
                                       it closed, or "unknown".
"""
import datetime
import fcntl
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
GRACE_SECONDS = 300
LOCK_FILE = ".collect.lock"
RUN_ID_RE = re.compile(r"^r[0-9]{8}T[0-9]{6}Z-[1-9][0-9]{0,9}-[0-9a-f]{16}$")
HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
PR_RE = re.compile(r"^[1-9][0-9]{0,9}$")
_LIVE_STATES = ("created", "running", "restarting", "paused", "removing")


class Untrusted(Exception):
    pass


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


def _stamp(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def start(pr, head):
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
    _write_private(pending, run_id + ".json", {
        "repo": REPO, "pr": int(pr), "head": head, "run_id": run_id,
        "started_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")})
    return run_id, box


def _container_binary():
    """docker or podman, as selected by scripts/fsm/runtime.py (the host
    setting). The review containers run under that runtime, so their state
    must be read from the same one."""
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
        published = _publish_once(runs, name, {
            "repo": REPO, "pr": rec["pr"], "head": rec["head"], "run_id": run_id,
            "verdict": verdict, "findings": findings, "collected_at": _stamp(_now())})
        _remove(path)
        shutil.rmtree(box, ignore_errors=True)
        if published:
            closed += 1
    return closed


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def count(pr, head):
    """(passes, fails) of distinct counted runs for this PR and head; raises
    Untrusted when the folders cannot be trusted."""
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
        if rec.get("verdict") == "FAIL":
            fails.add(run_id)
        elif rec.get("verdict") == "PASS" and _is_int(rec.get("findings")) and rec["findings"] == 0:
            passes.add(run_id)
    return len(passes), len(fails)


def main(argv):
    if len(argv) == 2 and argv[1] == "collect":
        try:
            print(collect())
        except (OSError, Untrusted):
            print("unknown")
            return 1
        return 0
    if len(argv) == 2 and argv[1] == "base":
        print(base_dir())
        return 0
    if len(argv) != 4 or argv[1] not in ("start", "count") or not PR_RE.match(argv[2]) \
            or not HEAD_RE.match(argv[3]):
        sys.stderr.write("usage: review_record.py start|count <pr> <head sha> | collect | base\n")
        if len(argv) > 1 and argv[1] == "count":
            print("unknown")
        return 2
    cmd, pr, head = argv[1:]
    if cmd == "start":
        try:
            run_id, box = start(pr, head)
        except (OSError, Untrusted) as e:
            sys.stderr.write("review_record.py start: untrusted or unwritable record folder (%s)\n" % e)
            return 1
        print("%s %s" % (run_id, box))
        return 0
    try:
        p, f = count(pr, head)
    except (OSError, Untrusted):
        print("unknown")
        return 0
    print("pass=%d fail=%d" % (p, f))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
