#!/usr/bin/env python3
"""
stop_request: orc ends a live epic run cleanly (`po-act.sh stop-run`).

`supervisor.py abandon` ends only a run that no supervisor holds (a crashed
run). A live run has a supervisor that holds its run lock and is the only
writer of state.jsonl, so nothing else may end it by writing its files. Orc
asks instead:

    po-act.sh stop-run <RUN_ID> (--reason TEXT | --reason-file PATH)

po-act.sh checks the run (a live epic run whose lease this host holds) and
calls `stop_request.py request`, which checks the reason and writes one file,
<run dir>/stop-request.json, atomically. That file is outside the folders the
owner container mounts (context/, out/), so the owner cannot write it.

The supervisor's epic loop (epic.py `stop_requested`) reads it on each pass.
It records the reason once (a `note` with `stopped_by_orc` and an `error`
text, so `po-act.sh run-failure` shows it) and ends the run as
FAILED(stopped_by_orc) through the normal end of a run: the owner container
and a running turn are stopped, the lease is released, and the epic's project
item is set to Blocked. So the epic's retry history is open, and the next
start needs a reason (`--retry`) or a person's start.

The file is not removed: a run that crashes before its FAILED transition
reads it again when it is resumed, and stops again. (A crash after that
transition and before the Blocked write leaves the item In Progress, as for
every FAILED end.) A slice pull request that is open stays open.

The reason is made one line (each run of white space one space), then must
be 20 to 2000 characters, at least 3 words, with no control characters
(retry_rule.text_problem, the rule of a retry diagnosis).

A run whose supervisor is too old. A run's supervisor runs the run's own
tooling snapshot (<run dir>/tooling/.claude/tooling), and a resume runs the
same snapshot again, so a run started before stop-run existed never reads
the file, and a resume does not change that. Such a run is known exactly:
its snapshot has no scripts/fsm/stop_request.py (snapshot files never
change after the run starts). A run with no snapshot, or whose snapshot has
the file, takes the request as above.

For an old run, `request` finds the supervisor process: the PID in the run
lock must be a process of this user, `<python> .../scripts/fsm/supervisor.py
...`, that holds the flock on that lock file (/proc/locks). When it cannot be
shown, the request is refused (FSM_STOP_REFUSED:<ID>:old_<why>) and nothing
is signalled. When it is, the file is written (it records the reason) and
that one process is sent SIGTERM through a pidfd, checked again with the
pidfd open, so a PID that was reused is never signalled. The old supervisor
handles SIGTERM as an interruption: it records it, releases the lock and
exits, as after a crash. A signal can land anywhere in its loop: in a step
that catches every exception it can be lost (the run stays live; stop-run
again), and a push or a pull request creation that it interrupts can leave
a branch or a pull request that the run did not record.

po-act.sh then waits for the run to leave "live", runs `supervisor.py
abandon <ID> --reason stopped_by_orc` (the owner container and a validator
container of the run are removed, the lease is released, the run ends
ABANDONED, which opens no --retry window) and sets the item Blocked. A
crashed old run that has a request file can be stopped again: po-act.sh
then runs the abandon only (`old-run` below says which runs those are).

CLI:
    stop_request.py request --run-id ID --run-dir DIR (--reason TEXT | --reason-file PATH)
        FSM_STOP_QUEUED:<ID> (exit 0), FSM_STOP_SIGNALLED:<ID>:<pid> (exit 0,
        an old supervisor was sent SIGTERM), FSM_STOP_REFUSED:<ID>:<reason>
        (exit 3), or FSM_STOP_SIGNAL_FAILED:<ID>:<why> (exit 3: the request
        was written, the signal could not be sent)
    stop_request.py old-run --run-dir DIR
        exit 0 when the run's snapshot has no stop support, 1 when it has
"""

import argparse
import errno
import fcntl
import json
import os
import signal
import stat
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import retry_rule                    # noqa: E402

REQUEST_NAME = "stop-request.json"
#: A request holds one reason of at most retry_rule.MAX_TEXT characters.
REQUEST_MAX_BYTES = 16384
#: The text recorded when the file is there but cannot be read as a request:
#: only po-act.sh writes this place, so the run still stops.
UNREADABLE = "(the stop request could not be read)"


class Refused(Exception):
    """A request that is not taken; str() is the reason."""


def check_reason(text):
    """The reason after retry_rule.clean_text; Refused when it is not taken."""
    problem = retry_rule.text_problem("reason", text)
    if problem:
        raise Refused(problem)
    return retry_rule.clean_text(text)


def write_request(run_dir, reason):
    """Write <run_dir>/stop-request.json atomically (a temp file, then a
    rename). The reason must already be checked."""
    data = json.dumps({"reason": reason,
                       "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                      sort_keys=True).encode("utf-8") + b"\n"
    try:
        dfd = os.open(str(run_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Refused("run_dir_unusable")
    tmp = f".{REQUEST_NAME}.{os.getpid()}.tmp"
    try:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, REQUEST_NAME, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        os.close(dfd)


def read_request(run_path):
    """The reason of the stop request of a run, UNREADABLE when the file is
    there but is not a well-formed request, None when there is none."""
    try:
        fd = os.open(str(Path(run_path) / REQUEST_NAME), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        return UNREADABLE
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return UNREADABLE
        data = os.read(fd, REQUEST_MAX_BYTES + 1)
    finally:
        os.close(fd)
    try:
        if len(data) > REQUEST_MAX_BYTES:
            raise ValueError("too large")
        d = json.loads(data.decode("utf-8"))
        return check_reason(d["reason"])
    except (ValueError, KeyError, TypeError, Refused):
        return UNREADABLE


def _proc_argv(pid):
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
            raw = f.read(65536)
    except OSError:
        return None
    return [x.decode("utf-8", "replace") for x in raw.split(b"\0") if x]


def _proc_uid(pid):
    try:
        with open(f"/proc/{int(pid)}/status") as f:
            for line in f:
                if line.startswith("Uid:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def snapshot_too_old(run_dir):
    """True when the run's tooling snapshot has no stop support: it is there
    (scripts/fsm/supervisor.py) and has no scripts/fsm/stop_request.py."""
    fsm = Path(run_dir) / "tooling" / ".claude" / "tooling" / "scripts" / "fsm"

    def regular(path):
        try:
            return stat.S_ISREG(os.lstat(path).st_mode)
        except OSError:
            return False
    return regular(fsm / "supervisor.py") and not regular(fsm / "stop_request.py")


def holds_flock(pid, inode):
    """True when /proc/locks shows process `pid` holding an flock on the
    file with inode `inode`."""
    try:
        with open("/proc/locks") as f:
            for line in f:
                parts = line.split()
                if "->" in parts:
                    continue                   # a waiter, not a holder
                if len(parts) >= 6 and parts[1] == "FLOCK" and parts[4] == str(int(pid)):
                    if parts[5].rsplit(":", 1)[-1] == str(int(inode)):
                        return True
    except (OSError, ValueError):
        return False
    return False


def _is_supervisor(pid, inode):
    argv = _proc_argv(pid)
    return bool(argv and len(argv) > 1 and os.path.basename(argv[0]).startswith("python")
                and argv[1].endswith("/scripts/fsm/supervisor.py")
                and _proc_uid(pid) == os.getuid() and holds_flock(pid, inode))


def lock_holder(run_dir):
    """(pid, lock inode) of the supervisor that holds the run lock, checked:
    the lock is held, and the PID written in it is a process of this user,
    `<python> <path>/supervisor.py ...`, that holds the flock on that lock
    file. Refused otherwise."""
    lock = Path(run_dir) / "lock"
    try:
        fd = os.open(str(lock), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise Refused("no_lock")
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise Refused("lock_unreadable")
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            raise Refused("not_running")
        text = os.read(fd, 64).decode("ascii", "replace").strip()
        inode = os.fstat(fd).st_ino
    finally:
        os.close(fd)
    if not text.isdigit():
        raise Refused("lock_pid_unreadable")
    pid = int(text)
    if not _is_supervisor(pid, inode):
        raise Refused("supervisor_not_found")
    return pid, inode


def signal_old_supervisor(pid, inode):
    """SIGTERM to `pid` through a pidfd, after it is checked again with that
    pidfd open (so a PID that was reused in between is never signalled)."""
    if not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
        raise Refused("no_pidfd")
    try:
        pfd = os.pidfd_open(pid)
    except OSError:
        raise Refused("supervisor_not_found")
    try:
        if not _is_supervisor(pid, inode):
            raise Refused("supervisor_not_found")
        signal.pidfd_send_signal(pfd, signal.SIGTERM)
    finally:
        os.close(pfd)


def cmd_request(a, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    run_id = a.run_id
    try:
        if bool(a.reason) == bool(a.reason_file):
            raise Refused("reason_needs_one_of_reason_or_reason_file")
        if a.reason_file:
            try:
                text = retry_rule.read_text_file(a.reason_file, "reason")
            except retry_rule.NoteError as exc:
                raise Refused(str(exc))
        else:
            text = a.reason
        reason = check_reason(text)
        run_dir = Path(a.run_dir)
        if run_dir.name != run_id:
            raise Refused("run_dir_mismatch")
        old = snapshot_too_old(run_dir)
        if old:
            try:
                pid, inode = lock_holder(run_dir)
                if not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
                    raise Refused("no_pidfd")
            except Refused as exc:
                raise Refused(f"old_{exc}")
        write_request(run_dir, reason)
        if old:
            try:
                signal_old_supervisor(pid, inode)
            except (Refused, OSError) as exc:
                why = str(exc) if isinstance(exc, Refused) else errno.errorcode.get(exc.errno, "oserror")
                print(f"FSM_STOP_SIGNAL_FAILED:{run_id}:{why}", file=out, flush=True)
                return 3
            print(f"FSM_STOP_SIGNALLED:{run_id}:{pid}", file=out, flush=True)
            return 0
    except Refused as exc:
        print(f"FSM_STOP_REFUSED:{run_id}:{exc}", file=out, flush=True)
        return 3
    except OSError as exc:
        print(f"FSM_STOP_REFUSED:{run_id}:write_failed", file=out, flush=True)
        print(f"stop_request: {type(exc).__name__}", file=err)
        return 3
    print(f"FSM_STOP_QUEUED:{run_id}", file=out, flush=True)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="stop_request.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rq = sub.add_parser("request")
    rq.add_argument("--run-id", required=True)
    rq.add_argument("--run-dir", required=True)
    rq.add_argument("--reason", default="")
    rq.add_argument("--reason-file", default="")
    od = sub.add_parser("old-run")
    od.add_argument("--run-dir", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "old-run":
        return 0 if snapshot_too_old(a.run_dir) else 1
    return cmd_request(a)


if __name__ == "__main__":
    sys.exit(main())
