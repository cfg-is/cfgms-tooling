"""Per-revision load baselines: the Prometheus half of the load compare.

This module is a library. The one compare entry point is
`load/driver.py compare`, which runs the driver's step comparison and, through
`compare()` and `verdict()` here, the Prometheus `load` queries, and folds both
into one verdict and one exit code (testcell/load/README.md). `testcell
baseline list` reads the store for inspection.

The store is one append-only JSON Lines file under the cell's state dir
(<state_dir>/baselines.jsonl). Each line records the value one load query gave
for one deployed revision:

    {"type": "baseline", "ts": ..., "cell": ..., "revision": ..., "query": "name@version",
     "series": {"command_type": "sync_config"} or {}, "key": ..., "value": float | null,
     "promql": <as run>, "at": <evaluation time>, "kill_switch": bool, "error": ""}

`key` names one comparable series: the query's name@version plus every
parameter it was run with except the revision (job, window, the `each` value).
Only records with the same key are ever compared, so a version bump, a
different window or a different job starts a fresh baseline.

Writes hold a lock on baselines.jsonl.lock and fsync each line; a torn line is
skipped and reported, never rewritten (the same rules as the alert sink). The
compare reads the store once per run and appends one line per series.

Compare rules (documented in the testcell README):

- The reference for a series is the most recent usable record of a revision
  other than the current one. Usable means: a finite value (not no data, not an
  error, not +Inf or -Inf), not recorded while the kill switch was engaged, and
  not of a revision in the deploy state's no-retry record (a revision whose
  deploy failed or was rolled back). When the reference revision has several
  records, the newest one is used.
- Regression: a change in the query's worse direction of more than
  max(tolerance.absolute, tolerance.ratio * |reference|). Exactly the allowance
  is not a regression (compared with a small relative epsilon, so float
  rounding does not turn the edge into a regression). A non-finite current
  value in the worse direction is a regression.
- No reference: no_baseline. Query error: error. Kill switch engaged:
  kill_switch. No current value: data_lost when the series ever had a usable
  value, at any revision, the current one and no-retry revisions included (so
  a rerun at the same revision, or a rollback to the only revision with data,
  is data_lost too); no_data when it never had one.

Verdict (verdict()): regression when any series regressed (and the kill
switch is released); otherwise insufficient when the kill switch is engaged,
the store has damaged lines, a query failed, a series lost its data, or no
series could be compared (every series no_data or no_baseline); otherwise ok.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from alerts import AlertSink, utcnow
from cellstate import append_jsonl, exclusive_lock, read_jsonl
from prom import Prometheus, PromError
from queries import CatalogError, Query

STATUSES = ("ok", "regression", "no_baseline", "no_data", "data_lost", "error", "kill_switch")
OK, REGRESSION, INSUFFICIENT = "ok", "regression", "insufficient"
FULL_REVISION_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
# Relative slack for the tolerance edge: 1.2 -> 1.5 with an allowance of 0.3
# gives a delta of 0.30000000000000004 in binary floating point.
EDGE_EPSILON = 1e-9


def series_key(q: Query, params: dict) -> str:
    used = {p: str(params[p]) for p in sorted(q.params()) if p != "revision"}
    return json.dumps({"query": q.ref, "params": used}, sort_keys=True, separators=(",", ":"))


def _valid_record(ev: dict) -> bool:
    v = ev.get("value")
    return (ev.get("type") == "baseline"
            and isinstance(ev.get("key"), str) and isinstance(ev.get("revision"), str)
            and isinstance(ev.get("query"), str)
            and (v is None or (isinstance(v, (int, float)) and not isinstance(v, bool))))


def _usable(r: dict) -> bool:
    v = r.get("value")
    return (not r.get("kill_switch") and not r.get("error") and v is not None
            and math.isfinite(v))


class BaselineStore:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.damaged_lines: list[int] = []

    def records(self) -> list[dict]:
        """Every valid record, oldest first. Torn or malformed lines are
        skipped and listed in damaged_lines."""
        events, damaged = read_jsonl(self.path)
        out = []
        for lineno, ev in events:
            if _valid_record(ev):
                out.append(ev)
            else:
                damaged.append(lineno)
        self.damaged_lines = sorted(damaged)
        return out

    def append(self, record: dict) -> dict:
        record = {"type": "baseline", **record}
        if not _valid_record(record):
            raise ValueError(f"not a valid baseline record: {record!r}")
        with exclusive_lock(self.lock_path):
            append_jsonl(self.path, record)
        return record

    def reference(self, key: str, current: str, excluded: set[str] | frozenset = frozenset(),
                  records: list[dict] | None = None) -> dict | None:
        """The newest usable record of another revision for key. Pass records
        (from one records() call) to look up many series with one read."""
        for r in reversed(self.records() if records is None else records):
            if r["key"] != key or r["revision"] == current or r["revision"] in excluded:
                continue
            if _usable(r):
                return r
        return None


def _last_usable(key: str, records: list[dict]) -> dict | None:
    """The newest usable record for key at any revision: the evidence that the
    series once had data."""
    for r in reversed(records):
        if r["key"] == key and _usable(r):
            return r
    return None


def is_regression(q: Query, previous: float, current: float) -> tuple[bool, float, float]:
    """(regressed, delta in the worse direction, allowance). previous must be
    finite (the store never offers another reference)."""
    allowed = max(q.tolerance_absolute, q.tolerance_ratio * abs(previous))
    delta = current - previous if q.worse == "higher" else previous - current
    slack = EDGE_EPSILON * max(1.0, abs(allowed), abs(previous))
    return delta > allowed + slack, delta, allowed


@dataclass
class Comparison:
    query: str                 # name@version
    series: dict
    key: str                   # series_key: query, version and every non-revision parameter
    revision: str
    status: str
    value: float | None
    promql: str
    at: float
    previous_revision: str | None = None
    previous_value: float | None = None
    previous_promql: str = ""
    previous_at: float | None = None
    previous_ts: str = ""
    worse: str = ""
    tolerance: dict = field(default_factory=dict)
    allowed: float | None = None
    delta: float | None = None
    error: str = ""

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    @property
    def series_label(self) -> str:
        return ",".join(f"{k}={v}" for k, v in sorted(self.series.items()))

    @property
    def name(self) -> str:
        return self.query + (f"[{self.series_label}]" if self.series else "")


@dataclass
class BaselineRun:
    revision: str
    kill_switch: bool
    comparisons: list[Comparison]
    damaged_lines: list[int]
    store_path: str


def compare(queries: list[Query], prom: Prometheus, params: dict, *, revision: str,
            store: BaselineStore, cell: str, excluded: set[str] | frozenset = frozenset(),
            kill_switch: bool = False, at: float | None = None) -> BaselineRun:
    """Evaluate each load query (once per `each` value) for `revision`, record
    the value in the store and compare it with the previous revision's
    baseline."""
    for q in queries:
        if q.kind != "load":
            raise CatalogError(f"{q.ref} is not a load query; only load queries have baselines")
        # An each value names the series; a parameter that also set it would
        # silently read another series under this one's key.
        if q.each and q.each[0] in params:
            raise CatalogError(f"query parameters may not set {q.each[0]!r}: {q.ref} varies it with each")
    if "revision" in params:
        raise CatalogError("query parameters may not set 'revision': the compare sets it")
    if not FULL_REVISION_RE.match(revision or ""):
        # The revision is the store's identity for a deploy: a short and a full
        # id of one commit would otherwise be two revisions.
        raise CatalogError("the revision must be a full lowercase hex commit id (40 or 64 digits)")
    at = time.time() if at is None else at
    # One read of the store per run. References are looked up in this
    # snapshot, taken before anything is recorded, so a run never compares
    # with itself.
    history = store.records()
    damaged = list(store.damaged_lines)
    results = []
    for q in queries:
        for binding in q.bindings():
            p = {**params, **binding, "revision": revision}
            promql = q.render(p)
            key = series_key(q, p)
            value, error = None, ""
            try:
                value = prom.query_value(promql, at=at)
            except PromError as e:
                error = str(e)
            ref = store.reference(key, revision, excluded, records=history)
            store.append({"ts": utcnow(), "cell": cell, "revision": revision, "query": q.ref,
                          "series": binding, "key": key, "value": value, "promql": promql,
                          "at": at, "kill_switch": kill_switch, "error": error})
            c = Comparison(query=q.ref, series=binding, key=key, revision=revision,
                           status="ok", value=value, promql=promql, at=at, worse=q.worse,
                           tolerance={"ratio": q.tolerance_ratio, "absolute": q.tolerance_absolute},
                           error=error)
            if value is None and not error and not kill_switch:
                # Lost data is judged against any usable record, the current
                # revision's and no-retry revisions' included: a rerun at the
                # same revision, or a rollback to the only revision with data,
                # still lost the signal.
                ref = _last_usable(key, history)
            if ref is not None:
                c.previous_revision, c.previous_value = ref["revision"], ref["value"]
                c.previous_promql, c.previous_at, c.previous_ts = ref.get("promql", ""), ref.get("at"), ref.get("ts", "")
            if kill_switch:
                c.status = "kill_switch"
            elif error:
                c.status = "error"
            elif value is None:
                # A series that never had a usable value (for example one the
                # product does not record yet) stays quiet; one that had a
                # value and lost it is reported.
                c.status = "data_lost" if ref is not None else "no_data"
            elif ref is None:
                c.status = "no_baseline"
            else:
                regressed, c.delta, c.allowed = is_regression(q, ref["value"], value)
                c.status = "regression" if regressed else "ok"
            results.append(c)
    return BaselineRun(revision=revision, kill_switch=kill_switch, comparisons=results,
                       damaged_lines=damaged, store_path=str(store.path))


def verdict(run: BaselineRun) -> tuple[str, list[str]]:
    """(OK | REGRESSION | INSUFFICIENT, reasons). Never OK unless at least one
    series was compared and nothing was hidden: a damaged store line may be the
    only reference of a series, so it makes the result insufficient."""
    by = {s: [c.name for c in run.comparisons if c.status == s] for s in STATUSES}
    reasons = []
    if run.kill_switch:
        return INSUFFICIENT, ["kill switch engaged: values recorded and flagged, nothing compared"]
    if run.damaged_lines:
        reasons.append(f"{len(run.damaged_lines)} damaged line(s) in {run.store_path} "
                       f"(lines {run.damaged_lines}); a reference may be missing")
    if by["error"]:
        reasons.append(f"query failed for {', '.join(by['error'])}")
    if by["data_lost"]:
        reasons.append(f"no data any more for {', '.join(by['data_lost'])}")
    if not by["ok"] and not by["regression"]:
        reasons.append("no series could be compared (every series had no data or no baseline)")
    if by["regression"]:
        return REGRESSION, reasons
    return (INSUFFICIENT, reasons) if reasons else (OK, [])


def finding_text(c: Comparison) -> str:
    if c.status == "regression":
        return (f"{c.name}: {c.previous_value:g} at {c.previous_revision} -> {c.value:g} "
                f"(allowance {c.allowed:g})")
    return f"{c.name}: no data; it had {c.previous_value:g} at {c.previous_revision}"


def alert_key(kind: str, candidate: str, baseline: str) -> str:
    """The one load alert key scheme, for driver steps and Prometheus series
    alike: load-<kind>:<candidate>:<baseline>, kind regression or data-lost.
    One alert per revision pair and kind; every finding of the pair is in its
    evidence."""
    if kind not in ("regression", "data-lost"):
        raise ValueError(f"unknown load alert kind {kind!r}")
    return f"load-{kind}:{candidate}:{baseline}"


def raise_load_alerts(sink: AlertSink, cell: str, findings: list[dict]) -> list[tuple[str, str, bool]]:
    """Raise one warning per (kind, candidate, baseline) over findings, each a
    dict with kind, candidate, baseline, text and detail. While an alert with
    the same key is open, raising it again returns the open one. Load alerts
    are measure-only: never above warning. Returns [(key, alert id, created)]."""
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for f in findings:
        groups.setdefault((f["kind"], f["candidate"], f["baseline"]), []).append(f)
    out = []
    for (kind, cand, base), fs in groups.items():
        key = alert_key(kind, cand, base)
        what = "Load regression" if kind == "regression" else "Load data lost"
        a, created = sink.raise_alert(
            key=key, cell=cell, severity="warning", source="load",
            title=f"{what} on {cand} against {base}: {len(fs)} finding(s)",
            revisions=[r for r in dict.fromkeys((base, cand)) if r],
            evidence={"findings": [f["text"] for f in fs], "detail": [f["detail"] for f in fs]})
        out.append((key, a.id, created))
    return out


def findings(run: BaselineRun) -> list[dict]:
    """The alertable comparisons of a run as load alert findings."""
    out = []
    for c in run.comparisons:
        if c.status not in ("regression", "data_lost"):
            continue
        out.append({"kind": "regression" if c.status == "regression" else "data-lost",
                    "candidate": c.revision, "baseline": c.previous_revision,
                    "text": finding_text(c), "detail": c.to_dict()})
    return out
