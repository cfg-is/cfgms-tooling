#!/usr/bin/env python3
"""audit-done.py <workflow output> [run id] [--repaired=<id>,...] [--listed=<id>,...] [--full]

Reads the result of the epic-completion-audit workflow. INCOMPLETE: prints the gaps. COMPLETE: writes
<state>/closeout-<N>.md and closes the epic with `po-act.sh audit-close`, which holds every gate.

--repaired, --listed  the findings to repair of the epic, checked by hand first (their ids are printed);
                      a closeout file that exists is then kept, because it holds the evidence.
--full                the workflow ran a full audit, but audit-context had recorded an incremental one.
                      audit-close refuses that COMPLETE and asks for a full audit; the next audit-context
                      then records a full one. Refused when the result itself is not a full audit;
                      audit-close still refuses when the audited base is not the recorded one."""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

PO_ACT = "./.claude/tooling/scripts/po-act.sh"


def find_result(text):
    """The first audit result in the output: {"results": [...]}, also inside "result", also as a string."""
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            o, _ = dec.raw_decode(text[m.start():])
            if not o.get("results"):
                o = o.get("result", o)
            if isinstance(o, str):
                o = json.loads(o)
        except ValueError:
            continue
        if isinstance(o, dict) and o.get("results"):
            return o["results"][0]
    return None


def run_act(*args):
    p = subprocess.run([PO_ACT, *args], capture_output=True, text=True)
    lines = (p.stdout + p.stderr).strip().splitlines()
    return p.returncode, lines


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("output")
    ap.add_argument("run", nargs="?", default="")
    ap.add_argument("--repaired", default="")
    ap.add_argument("--listed", default="")
    ap.add_argument("--full", action="store_true")
    a = ap.parse_args()
    text = Path(a.output).read_text()

    repo = Path(os.environ.get("CFGMS_ORC_REPO") or Path(__file__).resolve().parents[4])
    if not (repo / ".claude/tooling/scripts").is_dir():
        sys.exit("ERROR: no cfgms checkout with .claude/tooling found (set CFGMS_ORC_REPO)")
    os.chdir(repo)
    state = Path(os.environ.get("CFGMS_ORC_STATE_DIR") or ".pipeline-scratch/orc")

    res = find_result(text)
    if res is None:
        sys.exit("NO_RESULT " + a.output)
    n = str(int(res["epic"]))
    ctx = Path(f".pipeline-scratch/audit/context-{n}.md").read_text()
    print("EPIC", n, res["verdict"], "mode=" + res["mode"], "conf=" + str(res.get("confidence")),
          "| gaps", len(res["gaps"]), "| handoffs",
          [(h.get("kind"), h.get("to"), h.get("text", "")[:260]) for h in res.get("handoffs", [])])
    if res["verdict"] != "COMPLETE":
        for g in res["gaps"]:
            print("GAP", (g if isinstance(g, str) else json.dumps(g))[:900])
        print("SCOPE", res["gapScope"], "BASE", res["baseSha"])
        return
    if res["gaps"]:
        sys.exit("COMPLETE with gaps, look at it")
    if a.full and res["mode"] != "full":
        sys.exit("STOP: --full, but the audit ran in mode " + res["mode"])

    closeout = state / f"closeout-{n}.md"
    if not (closeout.exists() and (a.repaired or a.listed)):
        closeout.parent.mkdir(parents=True, exist_ok=True)
        closeout.write_text((res.get("closeoutComment") or "Epic completion audit: COMPLETE. All acceptance "
                             "criteria verified against origin/main.") + "\n")
    if re.search(r"repair(?:=|_)unknown", ctx):
        sys.exit("STOP: the list of findings to repair is unreadable, see orc.md 'An unreadable list'")
    ids = set(re.findall(r"\b\d{4,}-[0-9a-f]{8}\b", ctx))
    given = {i for i in (a.repaired + "," + a.listed).split(",") if i}
    if ids != given and ids:
        sys.exit("STOP: findings to repair " + ",".join(sorted(ids)) + ": check each repair on origin/main, put the "
                 f"evidence in {closeout}, then use --repaired=<ids> (--listed=<ids> for wording points)")
    run = re.search(r"\b(epic-%s-[0-9TZ]+-[0-9a-f]+|manual-[0-9TZ]+)\b" % n, a.run or ctx)
    if not run:
        sys.exit("STOP: no run id found, give it as the second argument")
    run = run.group(1)

    close = ["audit-close", n, "--verdict", "COMPLETE", "--expect-run", run, "--closeout-file", str(closeout)]
    if ids and a.repaired:
        close += ["--repaired", a.repaired]
    if ids and a.listed:
        close += ["--listed", a.listed]
    if a.full:
        _, out = run_act(*close, "--mode", "incremental")
        print(out[-1] if out else "")
        if not any("complete_needs_full_audit" in line for line in out):
            sys.exit("STOP: audit-close did not ask for a full audit; the record is not an incremental one")
        _, out = run_act("audit-context", n, *(["--run", run] if run.startswith("manual-") else []))
        last = out[-1] if out else ""
        print(last)
        if ":mode=full:" not in last:
            sys.exit("STOP: audit-context recorded no full audit")
    rc, out = run_act(*close, "--mode", res["mode"], "--base", res["baseSha"])
    print("\n".join(out[-3:])[:600])
    sys.exit(rc)


if __name__ == "__main__":
    main()
