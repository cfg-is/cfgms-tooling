#!/usr/bin/env python3
"""testcell: operate a cfgms test cell (deploy agent, signals, alerts).

    testcell alerts list [--all] [--json]
    testcell alerts show <id> [--json]
    testcell alerts ack <id> --by <who> [--note <text>]
    testcell alerts raise --key K --severity S --source SRC --title T [--revision R]... [--evidence JSON]
    testcell queries list | check | lock
    testcell queries eval <name>... [--revision R] [--param k=v]... [--alert]
    testcell queries isolation [--json]
    testcell baseline list [--revision R] [--json]
    testcell baseline repair
    testcell baseline accept --query <name@version> --revision <full revision>
    testcell baseline prune --keep-days N
    testcell kill on --by <who> --reason <why> | off | status
    testcell deploy plan [--json]
    testcell deploy running set --component controller --revision <40-hex commit>
    testcell deploy running show [--json]
    testcell deploy begin --revision <40-hex commit> --by <who>
    testcell deploy end
    testcell deploy stewards --composition FILE [--revision R] [--alert] [--json]
                             [--max-heartbeat-age S]

`deploy running set` stamps the running revision (and its start time, which the
load maturity guard reads) only after gate.revision_converged confirms through
Prometheus that every controller node runs it. `deploy stewards` names each real
steward of the composition that is not connected or whose state cannot be read.
`deploy begin` and `deploy end` write and remove the deploy marker
(<state_dir>/DEPLOYING); the unattended load cycle skips while it is present.

The cell config comes from --config, $TESTCELL_CONFIG or
/etc/cfgms-testcell/cell.json. Exit codes: 0 ok, 1 a check failed, a gate
blocked or GitHub/Prometheus could not be read, 2 usage or configuration
error, 3 the kill switch is engaged.

The load compare (Prometheus load queries and the driver's step results, one
verdict) is `load/driver.py compare`; `baseline list` only reads the store.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# load/: the cell composition (cell.py) and its steward-ID fence (fence.py).
sys.path.append(str(Path(__file__).resolve().parent / "load"))

from alerts import AlertError, AlertSink  # noqa: E402
from baseline import BaselineStore  # noqa: E402
from cellstate import DeployMarker, DeployState, KillSwitch  # noqa: E402
from config import ConfigError  # noqa: E402
from config import load_config as _load_config  # noqa: E402
from prom import Prometheus, PromError  # noqa: E402
from queries import (CatalogError, alert_severity, cap_severity, evaluate,  # noqa: E402
                     isolation_report, load_catalog, update_lock)
from selector import GitHubSource, SourceError, select_revision  # noqa: E402

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_KILLED = 0, 1, 2, 3

# The runner for controller CLI calls (`deploy stewards`); tests replace it.
CLI_RUNNER = subprocess.run
FULL_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
CONVERGED_QUERY = "gate.revision_converged"


def load_config(path=None):
    cfg = _load_config(path)
    for w in cfg.warnings:
        print(f"testcell: warning: {w}", file=sys.stderr)
    return cfg


def _print_json(obj) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True))


def _sink(args) -> AlertSink:
    if args.sink:
        return AlertSink(args.sink)
    return AlertSink(load_config(args.config).alerts_path)


# -- alerts -----------------------------------------------------------------

def cmd_alerts_list(args) -> int:
    sink = _sink(args)
    items = sink.alerts() if args.all else sink.unacknowledged()
    if args.json:
        _print_json([a.to_dict() for a in items])
    else:
        if not items:
            print("No unacknowledged alerts." if not args.all else "No alerts.")
        for a in items:
            state = "acked" if a.acknowledged else "open"
            revs = ",".join(r[:12] for r in a.revisions) or "-"
            print(f"{a.id}  {a.ts}  {a.severity:<7}  {state:<5}  {a.source}  rev={revs}  {a.title}")
    if sink.damaged_lines:
        print(f"warning: {len(sink.damaged_lines)} damaged line(s) skipped in {sink.path}: "
              f"{sink.damaged_lines}", file=sys.stderr)
    return EXIT_OK


def cmd_alerts_show(args) -> int:
    a = _sink(args).get(args.id)
    if args.json:
        _print_json(a.to_dict())
        return EXIT_OK
    d = a.to_dict()
    for k in ("id", "key", "ts", "cell", "severity", "source", "title", "revisions", "acknowledged"):
        print(f"{k:<12} {d[k]}")
    print("evidence:")
    print(json.dumps(a.evidence, indent=2, sort_keys=True))
    for ack in a.acks:
        print(f"acked {ack['ts']} by {ack['by']}: {ack.get('note') or ''}")
    return EXIT_OK


def cmd_alerts_ack(args) -> int:
    a = _sink(args).ack(args.id, by=args.by, note=args.note or "")
    print(f"acknowledged {a.id}")
    return EXIT_OK


def cmd_alerts_raise(args) -> int:
    try:
        evidence = json.loads(args.evidence) if args.evidence else {}
    except json.JSONDecodeError as e:
        raise AlertError(f"--evidence is not valid JSON: {e}") from e
    cell = args.cell
    if not cell and not args.sink:
        cell = load_config(args.config).cell
    a, created = _sink(args).raise_alert(key=args.key, cell=cell or "", severity=args.severity,
                                         source=args.source, title=args.title,
                                         revisions=args.revision or [], evidence=evidence)
    print(f"{'raised' if created else 'already open'} {a.id}")
    return EXIT_OK


# -- queries ----------------------------------------------------------------

def cmd_queries_list(args) -> int:
    for q in load_catalog().values():
        print(f"{q.ref:<40} {q.kind:<6} {q.op} {q.threshold:g}  {q.description}")
    return EXIT_OK


def cmd_queries_check(args) -> int:
    cat = load_catalog()
    print(f"catalog ok: {len(cat)} queries")
    return EXIT_OK


def cmd_queries_lock(args) -> int:
    added = update_lock()
    print("locked: " + (", ".join(added) if added else "nothing new"))
    return EXIT_OK


def _params(cfg, args) -> dict:
    params = dict(cfg.query_params)
    if args.revision:
        params["revision"] = args.revision
    for kv in args.param or []:
        k, sep, v = kv.partition("=")
        if not sep:
            raise ConfigError(f"--param {kv!r} must be key=value")
        params[k] = v
    return params


def cmd_queries_eval(args) -> int:
    cfg = load_config(args.config)
    catalog = load_catalog()
    unknown = [n for n in args.names if n not in catalog]
    if unknown:
        raise CatalogError(f"unknown queries: {unknown}")
    prom = Prometheus(cfg.prometheus_url)
    params = _params(cfg, args)
    sink = AlertSink(cfg.alerts_path) if args.alert else None
    verdicts, blocked = [], False
    for name in args.names:
        v = evaluate(catalog[name], prom, params, cfg.mode)
        verdicts.append(v.to_dict())
        blocked = blocked or v.blocking
        if sink and not v.passed:
            revs = [params["revision"]] if params.get("revision") else []
            sink.raise_alert(
                key=f"{cfg.cell}:{v.query}:{params.get('revision', '')}", cell=cfg.cell,
                severity=alert_severity(v, "page" if v.kind == "gate" else "warning"),
                source=f"query:{v.query}", title=f"{v.query} failed ({cfg.mode} mode)",
                revisions=revs, evidence=v.to_dict())
    if args.json:
        _print_json(verdicts)
    else:
        for v in verdicts:
            mark = "PASS" if v["passed"] else ("BLOCK" if v["blocking"] else "FAIL")
            val = "no data" if v["value"] is None else f"{v['value']:g}"
            extra = f"  error: {v['error']}" if v["error"] else ""
            print(f"{mark:<5} {v['query']:<40} value={val} {v['op']} {v['threshold']:g}  [{v['mode']}]{extra}")
    return EXIT_FAIL if blocked else EXIT_OK


def cmd_queries_isolation(args) -> int:
    rows = isolation_report(load_catalog())
    if args.json:
        _print_json(rows)
        return EXIT_OK
    text = {"controller": "controller only, no tenant share",
            "filtered": "load tenant filtered",
            "mixed": "MIXED: no tenant label, real and synthetic load counted together"}
    for r in rows:
        print(f"{r['query']:<40} {r['kind']:<6} {text[r['isolation']]}  ({', '.join(r['metrics'])})")
    return EXIT_OK


# -- load baselines ---------------------------------------------------------

def cmd_baseline_list(args) -> int:
    store = BaselineStore(load_config(args.config).baselines_path)
    items = [r for r in store.records() if not args.revision or r["revision"] == args.revision]
    if args.json:
        _print_json(items)
    else:
        if not items:
            print("No baselines.")
        for r in items:
            series = ",".join(f"{k}={v}" for k, v in sorted((r.get("series") or {}).items()))
            val = "no data" if r["value"] is None else f"{r['value']:g}"
            flags = " ".join(f for f, on in (("kill-switch", r.get("kill_switch")),
                                             ("error", r.get("error"))) if on)
            print(f"{r.get('ts', '')}  {r['revision'][:12]}  {r['query']}"
                  f"{'[' + series + ']' if series else ''}  {val}  {flags}".rstrip())
    if store.damaged_lines:
        print(f"warning: {len(store.damaged_lines)} damaged line(s) skipped in {store.path}: "
              f"{store.damaged_lines}", file=sys.stderr)
    return EXIT_OK


def _store_rewrite_allowed(cfg) -> bool:
    """A rewrite of the store is refused while the kill switch is engaged."""
    reason = KillSwitch(cfg.kill_switch_path).probe()
    if reason:
        print(f"testcell: {reason}; the baseline store is not rewritten", file=sys.stderr)
        return False
    return True


def cmd_baseline_repair(args) -> int:
    cfg = load_config(args.config)
    if not _store_rewrite_allowed(cfg):
        return EXIT_KILLED
    store = BaselineStore(cfg.baselines_path)
    moved = store.repair()
    if moved:
        print(f"moved {len(moved)} damaged line(s) {moved} from {store.path} to {store.damaged_path}")
    else:
        print(f"no damaged lines in {store.path}")
    return EXIT_OK


def cmd_baseline_accept(args) -> int:
    cfg = load_config(args.config)
    if not _store_rewrite_allowed(cfg):
        return EXIT_KILLED
    store = BaselineStore(cfg.baselines_path)
    n = store.accept(args.query, args.revision)
    if n:
        print(f"accepted {n} regressed record(s) of {args.query} at {args.revision}: "
              "they can now be the reference of later revisions")
        return EXIT_OK
    print(f"no regressed record of {args.query} at {args.revision}; nothing changed", file=sys.stderr)
    return EXIT_FAIL


def cmd_baseline_prune(args) -> int:
    cfg = load_config(args.config)
    if not _store_rewrite_allowed(cfg):
        return EXIT_KILLED
    store = BaselineStore(cfg.baselines_path)
    try:
        dropped = store.prune(args.keep_days)
    except ValueError as e:
        print(f"testcell: {e}", file=sys.stderr)
        return EXIT_FAIL
    print(f"dropped {dropped} record(s) older than {args.keep_days} day(s) from {store.path}; "
          "the newest usable record of each series and revision is kept")
    return EXIT_OK


# -- kill switch ------------------------------------------------------------

def cmd_kill(args) -> int:
    ks = KillSwitch(load_config(args.config).kill_switch_path)
    if args.action == "on":
        ks.engage(args.by, args.reason)
        print("kill switch ENGAGED: the deploy agent stops before its next step")
    elif args.action == "off":
        ks.release()
        print("kill switch released")
    else:
        if ks.engaged():
            print("ENGAGED " + json.dumps(ks.reason(), sort_keys=True))
            return EXIT_KILLED
        print("released")
    return EXIT_OK


# -- deploy -----------------------------------------------------------------

def cmd_deploy_plan(args) -> int:
    cfg = load_config(args.config)
    ks = KillSwitch(cfg.kill_switch_path)
    # Read the switch before GitHub: an engaged switch exits 3 even when GitHub
    # cannot be read.
    killed = ks.engaged()
    kill_reason = ks.reason() if killed else None
    if killed and not args.json:
        print(f"KILL SWITCH ENGAGED: {kill_reason}")
    state = DeployState(cfg.state_path).load()
    running = state["running"].get("controller", {}).get("revision")
    src = GitHubSource(cfg.repo, cfg.branch, cfg.history_window)
    try:
        commits = src.commits()
        states = src.states(commits, cfg.required_contexts, running=running, no_retry=state["no_retry"])
        sel = select_revision(commits, states, running, state["no_retry"], is_ahead=src.is_ahead)
    except SourceError:
        if killed:
            if args.json:
                _print_json({"cell": cfg.cell, "kill_switch": kill_reason, "selected": None,
                             "reason": "GitHub could not be read"})
            return EXIT_KILLED
        raise
    plan = {"cell": cfg.cell, "running": running, "selected": sel.revision, "reason": sel.reason,
            "skipped": sel.skipped, "kill_switch": kill_reason, "mode": cfg.mode}
    if args.json:
        _print_json(plan)
    else:
        print(f"cell {cfg.cell} ({cfg.mode} mode)")
        print(f"running:  {running or 'unknown'}")
        print(f"selected: {sel.revision or 'nothing'}  ({sel.reason})")
        if sel.skipped:
            print(f"skipped:  {len(sel.skipped)} newer commit(s) not green or marked no-retry")
    return EXIT_KILLED if killed else EXIT_OK


def _full_revision(value) -> bool:
    return isinstance(value, str) and FULL_REVISION_RE.fullmatch(value) is not None


def cmd_deploy_running_set(args) -> int:
    """Stamp the running revision only once every controller node runs it."""
    if not _full_revision(args.revision):
        print("testcell: --revision must be a full 40-character lowercase hex commit id",
              file=sys.stderr)
        return EXIT_USAGE
    cfg = load_config(args.config)
    reason = KillSwitch(cfg.kill_switch_path).probe()
    if reason:
        print(f"testcell: {reason}; the running revision is not changed", file=sys.stderr)
        return EXIT_KILLED
    query = load_catalog()[CONVERGED_QUERY]
    params = dict(cfg.query_params)
    params["revision"] = args.revision
    # With expected_controllers 0 the query is 0 when no node reports at all (a
    # wrong job label, a scrape that stopped), and the stamp would go through.
    try:
        expected = int(str(params.get("expected_controllers", "")))
    except ValueError:
        expected = 0
    if expected < 1:
        print("testcell: query_params.expected_controllers must be an integer of at least 1 "
              "for deploy running set; with 0, a cell where no controller node reports would "
              "read as converged", file=sys.stderr)
        return EXIT_USAGE
    # The guard holds in every mode: a running revision stamped before the
    # rollout converged would make load windows that still hold the previous
    # revision's traffic count as mature (load/driver.py).
    v = evaluate(query, Prometheus(cfg.prometheus_url), params, cfg.mode)
    refused = f"refused: the {args.component} running revision is not changed"
    if v.error:
        print(f"testcell: {refused}; Prometheus could not be read for {v.query}: {v.error}",
              file=sys.stderr)
        return EXIT_FAIL
    if v.value is None:
        print(f"testcell: {refused}; Prometheus returned no data for {v.query}", file=sys.stderr)
        return EXIT_FAIL
    if not v.passed:
        print(f"testcell: {refused}; controller nodes have not converged on {args.revision}: "
              f"{v.query} value={v.value:g} (controller nodes off the revision plus nodes "
              f"missing short of expected_controllers={params.get('expected_controllers')}; "
              "0 is converged)", file=sys.stderr)
        return EXIT_FAIL
    # Read the switch again right before the write: it may have been engaged while
    # Prometheus was read.
    reason = KillSwitch(cfg.kill_switch_path).probe()
    if reason:
        print(f"testcell: {reason}; the running revision is not changed", file=sys.stderr)
        return EXIT_KILLED
    state = DeployState(cfg.state_path)
    state.set_running(args.component, args.revision)
    since = state.load()["running"][args.component]["since"]
    print(f"{args.component} running {args.revision} since {since} "
          f"({v.query} confirmed every controller node runs it)")
    return EXIT_OK


def cmd_deploy_running_show(args) -> int:
    running = DeployState(load_config(args.config).state_path).load()["running"]
    if args.json:
        _print_json(running)
        return EXIT_OK
    if not running:
        print("No running revision recorded.")
    for component, r in sorted(running.items()):
        print(f"{component:<12} {r.get('revision') or 'unknown'}  since {r.get('since') or 'unknown'}")
    return EXIT_OK


def cmd_deploy_begin(args) -> int:
    """Write the deploy marker: the unattended load cycle skips until deploy end."""
    if not _full_revision(args.revision):
        print("testcell: --revision must be a full 40-character lowercase hex commit id",
              file=sys.stderr)
        return EXIT_USAGE
    cfg = load_config(args.config)
    marker = DeployMarker(cfg.deploy_marker_path)
    # The generation first: a load cycle that reads the state between the two
    # writes already sees the change.
    generation = DeployState(cfg.state_path).begin_deploy()
    marker.begin(args.revision, args.by, generation)
    print(f"deploy {generation} marked for {args.revision} by {args.by} ({marker.path}); "
          "unattended load cycles skip until 'testcell deploy end'")
    return EXIT_OK


def cmd_deploy_end(args) -> int:
    """Remove the deploy marker, after a deploy that succeeded or failed."""
    marker = DeployMarker(load_config(args.config).deploy_marker_path)
    if marker.end():
        print(f"deploy marker removed ({marker.path})")
    else:
        print(f"no deploy marker was set ({marker.path})")
    return EXIT_OK


def cmd_deploy_stewards(args) -> int:
    """Name the composition's real stewards that are not back after a deploy."""
    import cell as composition  # load/cell.py
    import realstewards

    if args.revision and not _full_revision(args.revision):
        print("testcell: --revision must be a full 40-character lowercase hex commit id",
              file=sys.stderr)
        return EXIT_USAGE
    problem = realstewards.heartbeat_age_problem(args.max_heartbeat_age)
    if problem:
        print(f"testcell: {problem}", file=sys.stderr)
        return EXIT_USAGE
    cfg = load_config(args.config)
    # Read before the composition or the controller: an engaged switch makes no call.
    reason = KillSwitch(cfg.kill_switch_path).probe()
    if reason:
        print(f"testcell: {reason}; the controller is not asked", file=sys.stderr)
        return EXIT_KILLED
    try:
        comp = composition.load_composition(args.composition)
    except composition.CompositionError as e:
        raise ConfigError(str(e)) from e
    revision = args.revision or DeployState(cfg.state_path).load()["running"].get(
        "controller", {}).get("revision")
    res = realstewards.check(comp, CLI_RUNNER, max_age=args.max_heartbeat_age)
    passed = res["passed"]
    blocking = not passed and cfg.mode == "enforce"
    report = {"check": "deploy.real_stewards", "cell": cfg.cell, "mode": cfg.mode,
              "revision": revision, "passed": passed, "blocking": blocking,
              "declared": res["declared"], "down": res["down"], "error": res["error"],
              "detail": res["detail"]}
    if args.alert and not passed:
        # No controller text in the alert: res["error"] and the reasons are fixed
        # text, and alert_rows drops each row's "detail".
        down = [d["steward_id"] for d in res["down"]]
        title = ("real stewards not connected after deploy: " + ", ".join(down) if down
                 else f"real steward check failed: {res['error']}")
        AlertSink(cfg.alerts_path).raise_alert(
            key=f"{cfg.cell}:deploy.real_stewards:{revision or ''}", cell=cfg.cell,
            severity=cap_severity(cfg.mode, "page"), source="check:deploy.real_stewards",
            title=title[:400], revisions=[revision] if revision else [],
            evidence={"down": realstewards.alert_rows(res["down"]), "error": res["error"],
                      "mode": cfg.mode, "revision": revision})
    if args.json:
        _print_json(report)
    else:
        rev = revision[:12] if revision else "unknown"
        if not res["declared"]:
            print(f"PASS  real stewards: no real stewards are declared in the composition  [{cfg.mode}]")
        elif passed:
            print(f"PASS  real stewards: every declared real steward is connected: "
                  f"{', '.join(res['declared'])}  revision={rev}  [{cfg.mode}]")
        else:
            mark = "BLOCK" if blocking else "FAIL"
            print(f"{mark:<5} real stewards not back  revision={rev}  [{cfg.mode}]")
            if res["error"]:
                print(f"error: {res['error']}")
            if res["detail"]:
                print(f"controller said: {res['detail']}")
            for row in res["down"]:
                print("DOWN  " + realstewards.describe(row))
    return EXIT_FAIL if blocking else EXIT_OK


# -- parser -----------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="testcell", description=__doc__.split("\n\n")[0])
    p.add_argument("--config", help="cell config file")
    sub = p.add_subparsers(dest="group", required=True)

    al = sub.add_parser("alerts", help="the alert sink").add_subparsers(dest="cmd", required=True)
    for name, fn in (("list", cmd_alerts_list), ("show", cmd_alerts_show),
                     ("ack", cmd_alerts_ack), ("raise", cmd_alerts_raise)):
        sp = al.add_parser(name)
        sp.add_argument("--sink", help="alert sink file (default: from the cell config)")
        sp.set_defaults(fn=fn)
        if name == "list":
            sp.add_argument("--all", action="store_true", help="include acknowledged alerts")
            sp.add_argument("--json", action="store_true")
        if name in ("show", "ack"):
            sp.add_argument("id")
        if name == "show":
            sp.add_argument("--json", action="store_true")
        if name == "ack":
            sp.add_argument("--by", required=True)
            sp.add_argument("--note")
        if name == "raise":
            sp.add_argument("--key", required=True)
            sp.add_argument("--severity", required=True, choices=("info", "warning", "page"))
            sp.add_argument("--source", required=True)
            sp.add_argument("--title", required=True)
            sp.add_argument("--revision", action="append")
            sp.add_argument("--evidence", help="JSON object")
            sp.add_argument("--cell")

    qu = sub.add_parser("queries", help="the named query catalog").add_subparsers(dest="cmd", required=True)
    qu.add_parser("list").set_defaults(fn=cmd_queries_list)
    qu.add_parser("check").set_defaults(fn=cmd_queries_check)
    qu.add_parser("lock").set_defaults(fn=cmd_queries_lock)
    ev = qu.add_parser("eval")
    ev.add_argument("names", nargs="+")
    ev.add_argument("--revision")
    ev.add_argument("--param", action="append", help="key=value, overrides the cell config")
    ev.add_argument("--alert", action="store_true", help="raise an alert for each failing query")
    ev.add_argument("--json", action="store_true")
    ev.set_defaults(fn=cmd_queries_eval)
    iso = qu.add_parser("isolation", help="which queries can filter the synthetic load tenant")
    iso.add_argument("--json", action="store_true")
    iso.set_defaults(fn=cmd_queries_isolation)

    ba = sub.add_parser("baseline", help="per-revision load baselines").add_subparsers(dest="cmd", required=True)
    bl = ba.add_parser("list", help="recorded baselines, oldest first")
    bl.add_argument("--revision")
    bl.add_argument("--json", action="store_true")
    bl.set_defaults(fn=cmd_baseline_list)
    ba.add_parser("repair", help="move damaged lines to <store>.damaged.jsonl and rewrite the store"
                  ).set_defaults(fn=cmd_baseline_repair)
    bac = ba.add_parser("accept", help="accept a regressed level on purpose: it may be a reference again")
    bac.add_argument("--query", required=True, help="load query name@version")
    bac.add_argument("--revision", required=True, help="full commit id")
    bac.set_defaults(fn=cmd_baseline_accept)
    bp = ba.add_parser("prune", help="drop old records; keep each series' newest usable record per revision")
    bp.add_argument("--keep-days", type=int, required=True)
    bp.set_defaults(fn=cmd_baseline_prune)

    ki = sub.add_parser("kill", help="the deploy kill switch")
    ki.add_argument("action", choices=("on", "off", "status"))
    ki.add_argument("--by")
    ki.add_argument("--reason")
    ki.set_defaults(fn=cmd_kill)

    de = sub.add_parser("deploy", help="the deploy agent").add_subparsers(dest="cmd", required=True)
    pl = de.add_parser("plan", help="show what the next run would deploy, changing nothing")
    pl.add_argument("--json", action="store_true")
    pl.set_defaults(fn=cmd_deploy_plan)
    ru = de.add_parser("running", help="the running revision in the deploy state"
                       ).add_subparsers(dest="action", required=True)
    rs = ru.add_parser("set", help="stamp the running revision once every controller node runs it")
    rs.add_argument("--component", required=True, choices=("controller",))
    rs.add_argument("--revision", required=True, help="full 40-character commit id")
    rs.set_defaults(fn=cmd_deploy_running_set)
    rsh = ru.add_parser("show", help="print the running revisions and their start times")
    rsh.add_argument("--json", action="store_true")
    rsh.set_defaults(fn=cmd_deploy_running_show)
    be = de.add_parser("begin", help="mark a deploy as in progress: unattended load cycles skip")
    be.add_argument("--revision", required=True, help="full 40-character commit id being deployed")
    be.add_argument("--by", required=True, help="who or what started the deploy")
    be.set_defaults(fn=cmd_deploy_begin)
    de.add_parser("end", help="remove the deploy marker (after success or failure)"
                  ).set_defaults(fn=cmd_deploy_end)
    st = de.add_parser("stewards", help="name the composition's real stewards that are not connected")
    st.add_argument("--composition", required=True, help="cell composition file (load/cell.py)")
    st.add_argument("--revision", help="the deployed revision the alert names "
                    "(default: the running controller revision)")
    st.add_argument("--alert", action="store_true", help="raise an alert when the check fails")
    st.add_argument("--max-heartbeat-age", type=float, default=90,
                    help="seconds, at most 3600; an active steward attached to another controller "
                    "node counts as connected while its last heartbeat is this recent (default 90)")
    st.add_argument("--json", action="store_true")
    st.set_defaults(fn=cmd_deploy_stewards)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.group == "kill" and args.action == "on" and not (args.by and args.reason):
        print("testcell: kill on needs --by and --reason", file=sys.stderr)
        return EXIT_USAGE
    try:
        return args.fn(args)
    except (ConfigError, CatalogError, AlertError, ValueError) as e:
        print(f"testcell: {e}", file=sys.stderr)
        return EXIT_USAGE
    except (SourceError, PromError, OSError) as e:
        print(f"testcell: {e}", file=sys.stderr)
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
