"""An ended private run of this host (po_act_dispatch_private.test.sh): a run
dir in CFGMS_FSM_RUNS_DIR whose run.json names the item (FAKE_I) and the
public token (FAKE_T), and whose state ends DONE."""
import os
import sys

sys.path.insert(0, os.environ["FAKE_SUP_FSM_DIR"])
import state  # noqa: E402

t, item = os.environ["FAKE_T"], os.environ["FAKE_I"]
r = state.RunDir(f"w-{t}-old")
r.create({"mode": "epic", "item_id": item, "public_token": t, "private": True,
          "lease_key": f"w-{t}"})
r.append("transition", frm="PREPARE", event="gates_ok", to="OWNER", kind="", reason="")
r.append("transition", frm="OWNER", event="done", to="DONE", kind="", reason="")
r.append("terminal_done", state="DONE")
