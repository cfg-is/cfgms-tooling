"""SIGTERM handling shared by the load driver and its scenarios (cfg-is/cfgms#5981).

The load unit (deploy/systemd/cfgms-testcell-load.service) stops a cycle with
SIGTERM, at its TimeoutStartSec or on "systemctl stop", and sends SIGKILL
TimeoutStopSec later. While sigterm_raises() is active, SIGTERM raises Terminated in
the main thread, so the finally blocks that undo a scenario's change (the drift
restore, the grant run's end) run and the cycle still writes the rows it has.
sigterm_deferred() is for those finally blocks: a SIGTERM there is only noted, so it
cannot abort the cleanup, and the caller raises Terminated afterwards.
"""

import contextlib
import signal


class Terminated(BaseException):
    """SIGTERM arrived (the unit's stop or timeout). A BaseException, so no
    "except Exception" swallows it; cleanup in finally blocks still runs and the
    unattended cycle still writes the rows it has."""


def _raise_terminated(signum, frame):
    raise Terminated(f"signal {signum}")


def terminated():
    return Terminated(f"signal {int(signal.SIGTERM)}")


@contextlib.contextmanager
def sigterm_raises():
    """While active, SIGTERM raises Terminated in the main thread, so a finally
    runs before the process ends. Outside the main thread (no signal handlers
    there) or where SIGTERM does not exist, nothing changes."""
    try:
        old = signal.signal(signal.SIGTERM, _raise_terminated)
    except (ValueError, AttributeError, OSError):
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if old is None else old)


class _SigtermNote:
    hit = False


@contextlib.contextmanager
def sigterm_deferred():
    """While active, SIGTERM only sets .hit on the yielded note, so it cannot abort
    a cleanup; the caller raises Terminated afterwards if .hit is set and none is
    already propagating. The previous handler is put back afterwards."""
    note = _SigtermNote()

    def noted(signum, frame):
        note.hit = True
    try:
        old = signal.signal(signal.SIGTERM, noted)
    except (ValueError, AttributeError, OSError):
        yield note
        return
    try:
        yield note
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if old is None else old)


def cleanup(work, propagating):
    """Run work() (a scenario's undo: one call, then one result row) so that SIGTERM
    cannot abort it, and return.

    work runs under sigterm_deferred. A SIGTERM that lands just before the deferral is
    installed (the handler of an outer sigterm_raises raises Terminated there) does not
    skip the cleanup: work runs again under the deferral, unless it already finished.
    A SIGTERM noted during work raises Terminated afterwards, also when work itself
    raised (the original error is chained as its cause), unless another exception
    (propagating=True: Terminated, KeyboardInterrupt) is already ending the cycle, in
    which case that one is kept and nothing is raised here."""
    state = {"done": False, "err": None, "hit": False}

    def once():
        with sigterm_deferred() as note:
            if not state["done"]:
                state["done"] = True
                try:
                    work()
                except BaseException as e:  # noqa: BLE001  (re-raised below, after the deferral)
                    state["err"] = e
        # Read after the deferral is removed: a SIGTERM handled while the previous
        # handler is put back (signal.signal runs pending handlers) still sets note.hit.
        state["hit"] = state["hit"] or note.hit

    for _ in range(3):
        try:
            once()
            break
        except Terminated:
            # The outer handler raised outside the deferral (just before it was
            # installed or just after it was removed): note it; the cleanup runs, or
            # has run, under the deferral.
            state["hit"] = True
    if propagating:
        return
    if state["hit"]:
        raise terminated() from state["err"]
    if state["err"] is not None:
        raise state["err"]
