#!/usr/bin/env python3
"""validatorowners: whether a PR validator run is alive (DESIGN.md §7.1).

prvalidate.py writes one owner record per target under
<validator home>/owners/<target>.json: token, sha, started_epoch and, once
the detached run starts, its pid. prvalidate.py (capacity, takeover, prune)
and po-cycle-preflight.py (free slots) both decide liveness here, so they
never disagree about which runs hold a slot. No other imports: the preflight
loads this file on its own.
"""
import os
import time

NO_PID_GRACE_SECS = 600


def timeout_min():
    """The run timeout: CFGMS_PR_VALIDATE_TIMEOUT_MIN, else
    CFGMS_FSM_VALIDATE_TIMEOUT_MIN, else 75."""
    for name in ("CFGMS_PR_VALIDATE_TIMEOUT_MIN", "CFGMS_FSM_VALIDATE_TIMEOUT_MIN"):
        v = os.environ.get(name, "")
        if v.isdigit() and int(v) > 0:
            return int(v)
    return 75


def lease_ttl_secs():
    return (timeout_min() + 30) * 60


def pid_alive(pid):
    """True when process `pid` exists (signal 0 asks, sends nothing)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def owner_live(rec, now=None):
    """A run's owner record says the run is alive: a token, started (or
    renewed for a flake rerun: `renewed_epoch`, prvalidate.renew_for_rerun)
    within the lease TTL, and its process alive (a record without a pid yet
    counts for NO_PID_GRACE_SECS)."""
    if not isinstance(rec, dict):
        return False
    now = now or time.time()
    started = rec.get("started_epoch")
    if not rec.get("token") or not isinstance(started, (int, float)):
        return False
    renewed = rec.get("renewed_epoch")
    last = started
    if isinstance(renewed, (int, float)) and not isinstance(renewed, bool):
        last = max(started, renewed)
    if now - last > lease_ttl_secs():
        return False
    if "pid" in rec:
        return pid_alive(rec.get("pid"))
    return now - started < NO_PID_GRACE_SECS
