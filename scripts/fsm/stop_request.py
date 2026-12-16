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

A supervisor that is too old. A run's supervisor runs the tooling that was
there when the run started (its snapshot), and a resume runs the same
snapshot again. A supervisor whose code has no stop support never reads the
file. `request` finds this out from the process itself: the run lock names
its PID, and the process must be `<python> <dir>/supervisor.py ...` of
this user that holds the lock (the kernel's lock table, /proc/locks, says
so). Its code is new enough when <dir> has
stop_request.py and that file is older than the process. When it is not,
`request` still writes the file (it records the reason) and then sends that
one process SIGTERM (through a pidfd, so a PID that was reused is never
signalled). The supervisor handles SIGTERM as an interruption: it records
it, releases the lock and exits, as after a crash. po-act.sh then waits for
the lock to be free and runs `supervisor.py abandon <ID> --reason
stopped_by_orc`, which removes the owner container, releases the lease and
ends the run ABANDONED, and sets the item Blocked. An ABANDONED run does not
open the --retry window.

CLI:
    stop_request.py request --run-id ID --run-dir DIR (--reason TEXT | --reason-file PATH)
        FSM_STOP_QUEUED:<ID> (exit 0), FSM_STOP_SIGNALLED:<ID>:<pid> (exit 0,
        a supervisor too old was sent SIGTERM) or FSM_STOP_REFUSED:<ID>:<reason>
        (exit 3)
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


def _proc_start_epoch(pid):
    """The start time of a process as a Unix time, or None."""
    try:
        with open(f"/proc/{int(pid)}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        ticks = int(fields[19])                 # field 22: starttime, in clock ticks
        with open("/proc/stat") as f:
            btime = next(int(l.split()[1]) for l in f if l.startswith("btime "))
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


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


def lock_holder(run_dir, run_id):
    """(pid, script path, lock inode) of the supervisor that holds the run
    lock, checked: the lock is held, and the PID written in it is a process
    of this user, `<python> <path>/supervisor.py ...`, that holds the flock
    on that lock file. Refused otherwise."""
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
    return pid, Path(_proc_argv(pid)[1]), inode


def supports_stop(pid, script):
    """True when the supervisor process `pid` runs code that reads a stop
    request: stop_request.py is next to its supervisor.py and is older than
    the process (a process that started earlier loaded the code before it)."""
    sibling = script.parent / "stop_request.py"
    try:
        st = os.stat(sibling, follow_symlinks=False)
    except OSError:
        return False
    started = _proc_start_epoch(pid)
    return started is not None and stat.S_ISREG(st.st_mode) and st.st_mtime <= started


def signal_old_supervisor(pid, inode):
    """SIGTERM to `pid` through a pidfd, after it is checked again with that
    pidfd open (so a PID that was reused in between is never signalled)."""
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
        pid, script, inode = lock_holder(run_dir, run_id)
        old = not supports_stop(pid, script)
        write_request(run_dir, reason)
        if old:
            signal_old_supervisor(pid, inode)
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
    a = ap.parse_args(argv)
    return cmd_request(a)


if __name__ == "__main__":
    sys.exit(main())
