#!/usr/bin/env python3
"""
wake: orc starts one owner turn in a live epic run, with an event that points
the owner at a note that orc wrote in the run's memory folder.

The owner cannot read failed CI logs from its container. Orc can, and writes
what it found as a note below the run's memory folder, which the owner
container has mounted at /memory. `po-act.sh wake` asks the supervisor to tell
the owner the note is there:

    po-act.sh wake <RUN_ID> --slice <N> --note-file <path>

po-act.sh checks the run (its id, that it is a live epic run, that this host
holds its lease) and then calls `wake.py request`, which checks the note and
writes one request file into <run dir>/wake-requests/. That folder is outside
the folders the owner container mounts (context/, out/), so the owner cannot
write a request.

The supervisor is the only writer of state.jsonl. Its epic owner loop
(epic.py `handle_wakes`) takes the requests (`take_requests`): it removes each
file, and then delivers it (one owner event, epic.py ORC_WAKE_LIMIT per slice
and round) or drops it. The event text holds only numbers and the checked
relative path (owner.orc_note_text), never note text.

The note:
  - is a regular file below the run's `memory_dir` (run.json), reached with no
    symlink in any path part (each directory is opened with O_NOFOLLOW,
    retry_rule._open_dir_chain, and the file is read through that directory),
  - has a relative path of [A-Za-z0-9._/-] only, with no `..` part,
  - passes retry_rule._read_bounded: at most retry_rule.NOTE_MAX_BYTES, UTF-8,
    not empty, no control characters.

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
#: A request file is a few hundred bytes; a bigger one is not read.
REQUEST_MAX_BYTES = 4096
_REL_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_NAME_RE = re.compile(r"^[0-9]+-[0-9]+-[0-9a-f]{16}\.json$")


class Refused(Exception):
    """A request or a note that is not taken; str() is the reason."""


# --- the note ----------------------------------------------------------------------

def rel_path_ok(rel):
    """True for a relative path of [A-Za-z0-9._/-] with no empty, `.` or `..` part."""
    if not isinstance(rel, str) or not _REL_RE.match(rel):
        return False
    return all(part not in ("", ".", "..") for part in rel.split("/"))


def note_rel_path(memory_dir, note_file):
    """The path of `note_file` relative to `memory_dir`, checked by its text
    only (nothing is opened). Refused(note_path_invalid) for a `..` part or a
    character outside [A-Za-z0-9._/-]; Refused(note_not_in_memory) for a path
    that is not below memory_dir."""
    if any(part == ".." for part in str(note_file).split("/")):
        raise Refused("note_path_invalid")
    mem = os.path.abspath(str(memory_dir))
    path = os.path.abspath(str(note_file))
    if not path.startswith(mem.rstrip("/") + "/"):
        raise Refused("note_not_in_memory")
    rel = path[len(mem.rstrip("/")) + 1:]
    if not rel_path_ok(rel):
        raise Refused("note_path_invalid")
    return rel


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
        # O_NOFOLLOW, and the directories were checked above.
        try:
            return retry_rule._read_bounded(f"/proc/self/fd/{dfd}/{parts[-1]}", "note")
        except retry_rule.NoteError as exc:
            raise Refused(str(exc))
    finally:
        os.close(dfd)


# --- request files -------------------------------------------------------------------

def _request_dir_fd(run_dir, make=False):
    return retry_rule._open_dir_chain(run_dir, [REQUEST_DIR], make=make)


def write_request(run_dir, number, rel, sha256):
    """Write one request atomically (a temp file, then a rename) into
    <run_dir>/wake-requests/. Returns the file name."""
    data = json.dumps({"slice": int(number), "path": rel, "sha256": sha256,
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


def parse_request(data):
    """{"slice", "path", "sha256"} of a request file's bytes, or None when it
    is not a well-formed request."""
    try:
        d = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    n, rel, sha = d.get("slice"), d.get("path"), d.get("sha256")
    if not (isinstance(n, int) and not isinstance(n, bool) and n > 0):
        return None
    if not rel_path_ok(rel) or not (isinstance(sha, str) and _SHA_RE.match(sha)):
        return None
    return {"slice": n, "path": rel, "sha256": sha}


def take_requests(run_dir):
    """Every request in <run_dir>/wake-requests/, oldest first, each removed
    before it is returned: [(file name, request or None)]. None: the file was
    not a well-formed request. A temp file of a writer (a dot name) is left
    alone: it becomes a request only by its rename."""
    try:
        dfd = _request_dir_fd(run_dir)
    except FileNotFoundError:
        return []
    out = []
    try:
        for name in sorted(os.listdir(dfd)):
            if name.startswith("."):
                continue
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
            except OSError:
                continue            # a directory, or gone: nothing to take
            out.append((name, req))
    finally:
        os.close(dfd)
    return out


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
        memory_dir = params.get("memory_dir") if isinstance(params, dict) else None
    except (OSError, ValueError):
        memory_dir = None
    if not isinstance(memory_dir, str) or not memory_dir:
        return refuse("no_memory_dir")
    try:
        rel = note_rel_path(memory_dir, a.note_file)
        data = read_note(memory_dir, rel)
    except Refused as exc:
        return refuse(str(exc))
    write_request(a.run_dir, int(a.slice), rel, retry_rule.sha256_hex(data))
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
