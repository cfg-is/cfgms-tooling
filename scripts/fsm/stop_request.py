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

CLI:
    stop_request.py request --run-id ID --run-dir DIR (--reason TEXT | --reason-file PATH)
        FSM_STOP_QUEUED:<ID> (exit 0) or FSM_STOP_REFUSED:<ID>:<reason> (exit 3)
"""

import argparse
import json
import os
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
        write_request(run_dir, reason)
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
