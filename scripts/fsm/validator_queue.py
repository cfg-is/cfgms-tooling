#!/usr/bin/env python3
"""
validator_queue: the validator that waits longest starts first, over all
epic runs and PR/develop validators of this host.

`agent-dispatch.sh capacity --kind review` asks here after it counted the free
slots, when the caller says who it is:
  - an epic run: CFGMS_FSM_RUN_ID (supervisor.cmd_drive sets it);
  - a PR or develop validator: CFGMS_CAPACITY_WAITER=<target>@<head sha>
    (prvalidate.capacity_gate sets it).
A caller with no name (an acceptance reviewer) does not queue.

Each ask writes the caller's ticket <validator home>/queue/<name>.json
{"first": epoch, "last": epoch, "head": sha}. A ticket counts for TICKET_SECS
(5 minutes) after its last ask, so a waiter that is gone blocks nobody for
longer. With n free slots the n waiters that wait longest are admitted.

How long a waiter waits:
  - an epic run: since its oldest slice in VALIDATE with no validator went
    there (runindex, from state.jsonl). A run that is not live, or that waits
    for no validator (a flake rerun asks too), is not in the queue. A run that
    has a validator running comes after every waiter that has none;
  - a PR or develop validator: since its first ask for this head, while no
    two asks are more than TICKET_SECS apart.

The queue only orders: the slot count is the gate's. It fails open: an error
here admits, as the gate did before the queue.

  validator_queue.py ask <free slots>    QUEUE_OK | QUEUE_WAIT:<n ahead>:<first name>
  (exit 0 both)
"""

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import runindex                                                # noqa: E402

WAITER_ENV = "CFGMS_CAPACITY_WAITER"
TICKET_SECS = 300
_PR_RE = re.compile(r"(pr-[0-9]{1,12}|develop)@([0-9a-f]{40})")
_RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,150}")


def queue_dir():
    home = os.environ.get("CFGMS_VALIDATOR_HOME") or Path.home() / ".cache" / "cfgms-validator"
    return Path(home) / "queue"


def caller():
    """(ticket name, head) of the asking process, or None."""
    m = _PR_RE.fullmatch(os.environ.get(WAITER_ENV, ""))
    if m:
        return m.group(1), m.group(2)
    run_id = os.environ.get("CFGMS_FSM_RUN_ID", "")
    if _RUN_RE.fullmatch(run_id):
        return "run-" + run_id, ""
    return None


def read_tickets(qdir, now):
    """{name: ticket} of the tickets that count now."""
    out = {}
    for p in qdir.glob("*.json"):
        try:
            t = json.loads(p.read_text())
            first, last, head = float(t["first"]), float(t["last"]), t.get("head") or ""
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
        if now - TICKET_SECS <= last <= now + 5:
            out[p.stem] = {"first": first, "last": last, "head": head}
    return out


def prune(qdir, now):
    """Remove tickets nobody renewed for a day. Not at once when they stop
    counting: a waiter could write its ticket again between the read and the
    removal."""
    for p in qdir.iterdir():
        try:
            if now - p.stat().st_mtime > 86400:
                p.unlink()
        except OSError:
            pass


def write_ticket(qdir, name, ticket):
    fd, tmp = tempfile.mkstemp(dir=qdir, prefix=".ticket-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(ticket, f)
        os.replace(tmp, qdir / f"{name}.json")
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def drop(name):
    """The waiter starts, or waits for something else than a slot: its ticket
    must not hold the slot. Never raises."""
    try:
        (queue_dir() / f"{name}.json").unlink(missing_ok=True)
    except OSError:
        pass


def place(name, ticket):
    """The sort key of a waiter (lower goes first), or None when it does not
    wait for a validator."""
    if not name.startswith("run-"):
        return (0, ticket["first"], name)
    run = runindex.describe(name[len("run-"):])
    if not run or run.get("mode") != "epic" or not run.get("validate_waiting"):
        return None
    since = run.get("validate_waiting_since")
    return (1 if run.get("validators_running") else 0,
            ticket["first"] if since is None else since, name)


def ask(slots, now=None):
    """(names ahead of the caller, True when it may start)."""
    now = time.time() if now is None else now
    who = caller()
    if who is None:
        return [], True
    name, head = who
    qdir = queue_dir()
    qdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    prune(qdir, now)
    tickets = read_tickets(qdir, now)
    old = tickets.pop(name, None)
    first = old["first"] if old and old["head"] == head else now
    mine = {"first": first, "last": now, "head": head}
    my_place = place(name, mine)
    if my_place is None:
        drop(name)
        return [], True
    write_ticket(qdir, name, mine)
    places = [p for p in (place(n, t) for n, t in tickets.items()) if p is not None]
    ahead = [p[2] for p in sorted(places) if p < my_place]
    return ahead, len(ahead) < max(1, slots)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or argv[0] != "ask" or not re.fullmatch(r"[0-9]{1,6}", argv[1]):
        print("usage: validator_queue.py ask <free slots>", file=sys.stderr)
        return 2
    try:
        ahead, ok = ask(int(argv[1]))
    except Exception as exc:
        print(f"validator queue: {type(exc).__name__}: no order kept", file=sys.stderr)
        ahead, ok = [], True
    print("QUEUE_OK" if ok else f"QUEUE_WAIT:{len(ahead)}:{ahead[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
