#!/usr/bin/env python3
"""
wake: orc starts one owner turn in a live epic run, with an event that points
the owner at a note that orc wrote.

The owner cannot read CI job logs from its container (GitHub serves them
only to a signed-in request). The failed CI job logs are
copied for it at checks_failed (epic.py write_checks_log, cilog.py). When orc
finds more, it writes what it found as a note in the epic's own folder of the shared memory clone,
`<memory_dir>/areas/<area>/epics/<N>/orc-*.md`. Then

    po-act.sh wake <RUN_ID> --slice <N> --note-file <path>

asks the supervisor to give the note to the owner. po-act.sh checks the run
(its id, that it is a live epic run, that this host holds its lease) and then
calls `wake.py request`, which checks the note and writes one request file
into <run dir>/wake-requests/. That folder is outside the folders the owner
container mounts (context/, out/), so the owner cannot write a request. The
request records the slice, the round the slice was in (its status.json),
the note's path relative to memory_dir and its SHA-256.

Delivery is asynchronous. The supervisor is the only writer of state.jsonl.
Its epic owner loop (epic.py `handle_wakes`) takes the requests
(`take_requests`): it removes each file, and then delivers it or drops it.
Delivered: the checked bytes are copied to <run dir>/context/orc-notes/
<sha256>.md, which the owner container has read-only at
/fsm/context/orc-notes/, and one owner event points there
(owner.orc_note_text). Every owner container mounts the shared memory clone
read-write, so the owner reads the copy, never the memory file, which any
owner can change. The event text holds only numbers and the SHA-256, never
note text. Requests found when the loop starts (written before a restart)
and at the end of the run are dropped.

The note:
  - is a regular file below the run's `memory_dir` (run.json), reached with no
    symlink in any path part (each directory is opened with O_NOFOLLOW,
    retry_rule._open_dir_chain, and the file is read through that directory),
  - has a relative path of at most REL_MAX characters of [A-Za-z0-9._/-],
    with no `..` part, of the form areas/<area>/epics/<epic>/orc-*.md, where
    <epic> is the run's epic,
  - passes retry_rule._read_bounded: at most retry_rule.NOTE_MAX_BYTES, UTF-8,
    not empty, no control characters (O_NONBLOCK: a FIFO is not_a_file).

CLI:
    wake.py request --run-id ID --run-dir DIR --slice N --note-file PATH
        FSM_WAKE_QUEUED:<ID>:<N> (exit 0) or FSM_WAKE_REFUSED:<ID>:<reason>
        (exit 3)
"""

import argparse
import json
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import retry_rule                    # noqa: E402

REQUEST_DIR = "wake-requests"
#: The folder below the run's context dir with the delivered copies.
NOTES_DIR = "orc-notes"
#: A request file is a few hundred bytes; a bigger one is not read.
REQUEST_MAX_BYTES = 4096
STATUS_MAX_BYTES = 65536
#: The longest relative note path taken.
REL_MAX = 200
_REL_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_BASE_RE = re.compile(r"^orc-[A-Za-z0-9._-]*\.md$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_NAME_RE = re.compile(r"^[0-9]+-[0-9]+-[0-9a-f]{16}\.json$")


class Refused(Exception):
    """A request or a note that is not taken; str() is the reason."""


# --- the note ----------------------------------------------------------------------

def rel_path_ok(rel):
    """True for a relative path of at most REL_MAX characters of
    [A-Za-z0-9._/-], with no empty, `.` or `..` part, whose base name is
    orc-*.md."""
    if not isinstance(rel, str) or len(rel) > REL_MAX or not _REL_RE.match(rel):
        return False
    parts = rel.split("/")
    return all(p not in ("", ".", "..") for p in parts) and bool(_BASE_RE.match(parts[-1]))


def in_epic_folder(rel, epic):
    """True when `rel` is areas/<area>/epics/<epic>/<file>."""
    parts = rel.split("/")
    return (len(parts) == 5 and parts[0] == "areas" and parts[2] == "epics"
            and parts[3] == str(int(epic)))


def check_rel(rel, epic):
    """Refused(note_path_invalid) or Refused(note_not_in_epic_folder)."""
    if not rel_path_ok(rel):
        raise Refused("note_path_invalid")
    if not in_epic_folder(rel, epic):
        raise Refused("note_not_in_epic_folder")


def note_rel_path(memory_dir, note_file):
    """The path of `note_file` relative to `memory_dir`, checked by its text
    only (nothing is opened). Refused(note_path_invalid) for a `..` part;
    Refused(note_not_in_memory) for a path that is not below memory_dir. The
    form of the result is checked by check_rel."""
    if any(part == ".." for part in str(note_file).split("/")):
        raise Refused("note_path_invalid")
    mem = os.path.abspath(str(memory_dir))
    path = os.path.abspath(str(note_file))
    if not path.startswith(mem.rstrip("/") + "/"):
        raise Refused("note_not_in_memory")
    return path[len(mem.rstrip("/")) + 1:]


def read_note(memory_dir, rel):
    """The bytes of the note at `rel` below `memory_dir`. Every directory on the
    way is opened with O_NOFOLLOW (retry_rule._open_dir_chain) and the file is
    read through the last one, so a symlink in any part, put there before or
    during the read, is never followed. Refused(note_not_in_memory) when a
    part is a symlink or missing, or the file is not a regular file;
    Refused(note_<why>) for the reasons of retry_rule._read_bounded."""
    if not rel_path_ok(rel):
        raise Refused("note_path_invalid")
    parts = rel.split("/")
    try:
        dfd = retry_rule._open_dir_chain(memory_dir, parts[:-1])
    except OSError:
        raise Refused("note_not_in_memory")
    try:
        try:
            st = os.lstat(parts[-1], dir_fd=dfd)
        except OSError:
            raise Refused("note_not_in_memory")
        if not stat.S_ISREG(st.st_mode):
            raise Refused("note_not_in_memory")
        # Through the directory fd: _read_bounded opens the last part with
        # O_NOFOLLOW | O_NONBLOCK, and the directories were checked above.
        try:
            return retry_rule._read_bounded(f"/proc/self/fd/{dfd}/{parts[-1]}", "note")
        except retry_rule.NoteError as exc:
            raise Refused(str(exc))
    finally:
        os.close(dfd)


def copy_name(sha256):
    """The file name of the delivered copy in <context>/orc-notes/."""
    if not _SHA_RE.match(sha256 or ""):
        raise ValueError("not a SHA-256")
    return f"{sha256}.md"


# --- the slice's round --------------------------------------------------------------

def slice_round(run_dir, number):
    """The round of slice `number` from <run_dir>/context/slices/<n>/status.json
    (the supervisor writes it; the owner container has it read-only), or None
    when there is no such slice. Read with no symlink on the way."""
    try:
        dfd = retry_rule._open_dir_chain(run_dir, ["context", "slices", str(int(number))])
    except OSError:
        return None
    try:
        fd = os.open("status.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except OSError:
        os.close(dfd)
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, STATUS_MAX_BYTES)
    finally:
        os.close(fd)
        os.close(dfd)
    try:
        rnd = json.loads(data.decode("utf-8")).get("round")
    except (UnicodeDecodeError, ValueError, AttributeError):
        return None
    return rnd if isinstance(rnd, int) and not isinstance(rnd, bool) and rnd > 0 else None


# --- request files -------------------------------------------------------------------

def _request_dir_fd(run_dir, make=False):
    return retry_rule._open_dir_chain(run_dir, [REQUEST_DIR], make=make)


def request_time_ns(name):
    """When the request was written (time.time_ns), from its file name; 0 for
    a name that does not hold one."""
    if not _NAME_RE.match(name or ""):
        return 0
    return int(name.split("-", 1)[0])


def write_request(run_dir, number, rnd, rel, sha256):
    """Write one request atomically (a temp file, then a rename) into
    <run_dir>/wake-requests/. Returns the file name."""
    data = json.dumps({"slice": int(number), "round": int(rnd), "path": rel, "sha256": sha256,
                       "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                      sort_keys=True).encode("utf-8") + b"\n"
    name = f"{time.time_ns()}-{int(number)}-{secrets.token_hex(8)}.json"
    tmp = f".{name}.tmp"
    dfd = _request_dir_fd(run_dir, make=True)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        os.close(dfd)
    return name


def _positive(v):
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def parse_request(data):
    """{"slice", "round", "path", "sha256"} of a request file's bytes, or None
    when it is not a well-formed request."""
    try:
        d = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    n, rnd, rel, sha = d.get("slice"), d.get("round"), d.get("path"), d.get("sha256")
    if not (_positive(n) and _positive(rnd)):
        return None
    if not rel_path_ok(rel) or not (isinstance(sha, str) and _SHA_RE.match(sha)):
        return None
    return {"slice": n, "round": rnd, "path": rel, "sha256": sha}


def take_requests(run_dir, skip=frozenset()):
    """The requests in <run_dir>/wake-requests/, oldest first, one at a time:
    yields (file name, request or None, removed). A file is read and removed
    only when the caller asks for the next one, so a caller that stops (an
    error, an interrupt) leaves the rest on disk for a later call. `removed`
    is False when the file could not be removed (the caller must not act on
    it and passes its name in `skip` from then on). None: the file was not a
    well-formed request. A temp file of a writer (a dot name) is left alone:
    it becomes a request only by its rename. OSError when the folder is there
    and cannot be read; no folder: nothing."""
    try:
        dfd = _request_dir_fd(run_dir)
    except FileNotFoundError:
        return
    try:
        names = sorted(os.listdir(dfd))
    finally:
        os.close(dfd)
    for name in names:
        if name.startswith(".") or name in skip:
            continue
        try:
            dfd = _request_dir_fd(run_dir)
        except FileNotFoundError:
            return
        try:
            taken = _take_one(dfd, name)
        finally:
            os.close(dfd)
        if taken is not None:
            yield taken


def _take_one(dfd, name):
    """Read and remove one request file: (name, request or None, removed),
    or None when it is gone meanwhile."""
    req = None
    try:
        # O_NONBLOCK: a FIFO in the folder must not stop the loop
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except OSError:
        fd = None
    if fd is not None:
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode) and _NAME_RE.match(name):
                data = os.read(fd, REQUEST_MAX_BYTES + 1)
                if len(data) <= REQUEST_MAX_BYTES:
                    req = parse_request(data)
        finally:
            os.close(fd)
    try:
        os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        return None             # gone meanwhile: nothing to take
    except OSError:
        return (name, req, False)   # a directory, or no permission
    return (name, req, True)


# --- CLI -----------------------------------------------------------------------------

def cmd_request(a):
    label = a.run_id

    def refuse(reason):
        print(f"FSM_WAKE_REFUSED:{label}:{reason}")
        return 3

    if not re.fullmatch(r"[1-9][0-9]{0,8}", a.slice or ""):
        return refuse("invalid_slice")
    try:
        params = json.loads((Path(a.run_dir) / "run.json").read_text())
    except (OSError, ValueError):
        params = None
    params = params if isinstance(params, dict) else {}
    memory_dir, epic = params.get("memory_dir"), params.get("epic")
    if not isinstance(memory_dir, str) or not memory_dir or not _positive(epic):
        return refuse("no_memory_dir")
    try:
        rel = note_rel_path(memory_dir, a.note_file)
        check_rel(rel, epic)
        data = read_note(memory_dir, rel)
    except Refused as exc:
        return refuse(str(exc))
    rnd = slice_round(a.run_dir, int(a.slice))
    if rnd is None:
        return refuse("unknown_slice")
    write_request(a.run_dir, int(a.slice), rnd, rel, retry_rule.sha256_hex(data))
    print(f"FSM_WAKE_QUEUED:{label}:{int(a.slice)}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="wake.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("request")
    r.add_argument("--run-id", required=True)
    r.add_argument("--run-dir", required=True)
    r.add_argument("--slice", default="")
    r.add_argument("--note-file", required=True)
    a = ap.parse_args(argv)
    return {"request": cmd_request}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
