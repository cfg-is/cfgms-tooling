"""Safety gates for the load driver (cfg-is/cfgms#5981): the kill switch and the
target fence.

- KillGuard reads the cell's kill switch (testcell cellstate.KillSwitch) before every
  action. Only a confirmed absence of the switch file means "go": a present file, or
  any failure to look (permission, a path component that is not a directory, a
  symlink loop), stops the action. It raises Stopped; the driver ends the cycle.
  A symlink whose target is missing reads as released, as it does for
  cellstate.KillSwitch.engaged() (Path.exists follows the link), which the deploy
  agent uses; the two readers of the one switch agree on that case.
- confirmed_targets is the only source of steward targets for every scenario. A
  steward is a target only when (1) the composition declares its container, (2) the
  steward's own identity names the load tenant, (3) the controller places it in the
  load tenant, and (4) it is not one of the composition's real stewards. A steward ID
  whose controller rows disagree on the tenant confirms nothing (cell.unique_tenants),
  and any failure to confirm gives an empty set: scenarios then skip, never guess.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if os.path.dirname(_HERE) not in sys.path:
    sys.path.insert(1, os.path.dirname(_HERE))
from cellstate import KillSwitch  # noqa: E402  (testcell's kill switch)


class Stopped(Exception):
    """The kill switch is engaged or its state cannot be read: nothing more is sent."""


class KillGuard:
    def __init__(self, path):
        self.switch = KillSwitch(path)

    def check(self, what):
        """Return when the switch file is confirmed absent; raise Stopped otherwise."""
        try:
            os.stat(self.switch.path)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            raise Stopped(f"kill switch state cannot be read ({type(e).__name__}); "
                          f"stopped before {what}") from None
        raise Stopped(f"kill switch engaged; stopped before {what}")


def target_selector(stewards):
    """The selector for exactly the fenced stewards: id:<a>,<b>,... The controller's
    selector grammar takes a comma list in its "id" term (cfgms
    features/controller/fleet/selector/selector.go), and job submit and steward
    status both resolve their selector with it (features/controller/api/
    handlers_jobs.go resolveJobTargets, handlers_stewards.go). No targets is an
    error: an empty fence must never become a selector."""
    if not stewards:
        raise ValueError("no fenced stewards: nothing may be targeted")
    return "id:" + ",".join(stewards)


def confirmed_targets(comp, rows, confirm):
    """(targets, error). rows are cell.status()["virtual"] rows; confirm(ids) returns
    {steward_id: tenant_id} as the controller reports those stewards. targets keep the
    rows' name order. error is a short reason when confirmation failed (targets is
    then empty), else None. Stopped from confirm propagates."""
    tenant = comp["load_tenant"]
    real = set(comp.get("real_stewards") or [])
    own = []
    for r in sorted(rows, key=lambda r: str(r.get("name", ""))):
        sid = r.get("steward_id")
        if (r.get("declared") is True and isinstance(sid, str) and sid
                and r.get("tenant_id") == tenant and sid not in real and sid not in own):
            own.append(sid)
    if not own:
        return [], None
    try:
        controller = confirm(own)
    except Stopped:
        raise
    except Exception as e:  # noqa: BLE001  (any failure to confirm fails closed)
        return [], f"cannot confirm targets with the controller: {type(e).__name__}: {e}"
    if not isinstance(controller, dict):
        return [], "cannot confirm targets with the controller: unexpected answer"
    return [s for s in own if controller.get(s) == tenant], None
