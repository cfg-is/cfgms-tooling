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
  deploy failed or was rolled back). The reference value is the median of the
  reference revision's last REFERENCE_SAMPLES (12) usable values.
- Regression: a change in the query's worse direction of more than
  max(tolerance.absolute, tolerance.ratio * |reference|, noise), where noise
  is the larger of two parts: the reference revision's spread (the larger of
  2 x the median absolute deviation and the interquartile range of those
  values, quartiles by linear interpolation at p x (n - 1)) and, for a query with buckets, the
  width of the histogram bucket holding the reference value, capped at
  BUCKET_CAP (0.5) times |reference|. noise itself is capped at NOISE_CAP
  (0.9 for worse "higher", 0.45 for "lower") times |reference|, so a
  doubling or a halving always regresses. The reference's PromQL, at and ts
  are its newest record's; a report line names a median as one. Exactly the allowance is not a regression (compared with a small relative epsilon, so float
  rounding does not turn the edge into a regression). A non-finite current
  value in the worse direction is a regression.
- No reference: no_baseline. Query error: error. Kill switch engaged:
  kill_switch. No current value: data_lost when the series had a usable value
  within the last `lost_within` revisions recorded for it (default 3), the
  current one and no-retry revisions included (so a rerun at the same
  revision, or a rollback to the only revision with data, is data_lost too),
  and evaluated within the last `lost_days` days (default 7); no_data
  otherwise, also for a series that stopped longer ago than either bound.

The store is read in one streamed pass per compare (index()); memory grows
with series x revisions, not with lines. `testcell baseline repair` moves
damaged lines to <store>.damaged.jsonl; `testcell baseline prune` drops old
records but keeps, per series and revision, the newest record of any kind, the
newest usable one and the newest flagged one; `testcell baseline accept` clears
a regression flag. All three rewrite the store atomically under its lock.

Verdict (verdict()): regression when any series regressed (and the kill
switch is released); otherwise insufficient when the kill switch is engaged,
the store has damaged lines, a query failed, a series lost its data, or no
series could be compared (every series no_data or no_baseline); otherwise ok.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alerts import AlertSink, utcnow
from cellstate import append_jsonl, exclusive_lock, read_jsonl
from prom import Prometheus, PromError
from queries import CatalogError, Query

STATUSES = ("ok", "regression", "no_baseline", "no_data", "data_lost", "error", "kill_switch",
            "not_mature")
_DURATION_RE = re.compile(r"([0-9]+)(ms|s|m|h|d|w|y)")
_DURATION_UNIT = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}


def duration_seconds(text: str) -> float:
    """A Prometheus duration ("15m", "1h30m") in seconds."""
    parts = _DURATION_RE.findall(str(text))
    if not parts or "".join(n + u for n, u in parts) != str(text):
        raise CatalogError("window must be a Prometheus duration such as 15m")
    return sum(int(n) * _DURATION_UNIT[u] for n, u in parts)
OK, REGRESSION, INSUFFICIENT = "ok", "regression", "insufficient"
FULL_REVISION_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
# Relative slack for the tolerance edge: 1.2 -> 1.5 with an allowance of 0.3
# gives a delta of 0.30000000000000004 in binary floating point.
EDGE_EPSILON = 1e-9
# The reference value of a series is the median of the reference revision's last
# REFERENCE_SAMPLES usable values (one per load cycle), not its newest one alone.
REFERENCE_SAMPLES = 12
# The noise part of the allowance never exceeds this share of the reference, so
# a doubling (worse "higher": delta = reference) or a halving (worse "lower":
# delta = reference / 2) is always more than the allowance.
NOISE_CAP = {"higher": 0.9, "lower": 0.45}
# The bucket part of the noise allowance never exceeds this share of the
# reference: adjacent bucket bounds differ 2-3x, so an uncapped bucket width
# would reach NOISE_CAP every time and nothing below about 1.9x would regress.
BUCKET_CAP = 0.5
# A rewrite's temp file older than this is left over from a crash.
STALE_TMP_SECONDS = 3600


def series_key(q: Query, params: dict) -> str:
    used = {p: str(params[p]) for p in sorted(q.params()) if p != "revision"}
    return json.dumps({"query": q.ref, "params": used}, sort_keys=True, separators=(",", ":"))


def _valid_record(ev: dict) -> bool:
    v = ev.get("value")
    return (ev.get("type") == "baseline"
            and isinstance(ev.get("key"), str) and isinstance(ev.get("revision"), str)
            and isinstance(ev.get("query"), str)
            and isinstance(ev.get("regression", False), bool)
            and (v is None or (isinstance(v, (int, float)) and not isinstance(v, bool))))


def _usable(r: dict) -> bool:
    v = r.get("value")
    return (not r.get("kill_switch") and not r.get("error") and not r.get("regression")
            and v is not None and math.isfinite(v))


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

    @property
    def damaged_path(self) -> Path:
        return self.path.with_name(self.path.stem + ".damaged.jsonl")

    def _scan(self):
        """(line number, raw bytes, record or None) for every non-empty line,
        streamed: None marks a damaged line (torn, undecodable, not a valid
        record)."""
        if not self.path.exists():
            return
        with self.path.open("rb") as f:
            for lineno, raw in enumerate(f, 1):
                s = raw.strip()
                if not s:
                    continue
                try:
                    ev = json.loads(s.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    ev = None
                yield lineno, s, (ev if isinstance(ev, dict) and _valid_record(ev) else None)

    def index(self) -> dict[str, "SeriesHistory"]:
        """One streamed pass over the store, keeping only what the compare
        needs: per series key, the newest usable record of each revision and
        the position of each revision's newest record. Memory grows with
        series x revisions, not with the number of lines. Damaged lines are
        listed in damaged_lines."""
        out: dict[str, SeriesHistory] = {}
        damaged = []
        for pos, (lineno, _, r) in enumerate(self._scan()):
            if r is None:
                damaged.append(lineno)
                continue
            h = out.setdefault(r["key"], SeriesHistory())
            h.last_seen[r["revision"]] = pos
            if _usable(r):
                h.usable[r["revision"]] = (pos, {k: r.get(k) for k in _REF_FIELDS})
                vals = h.recent.setdefault(r["revision"], [])
                vals.append(float(r["value"]))
                if len(vals) > REFERENCE_SAMPLES:
                    del vals[0]
        self.damaged_lines = damaged
        return out

    def reference(self, key: str, current: str, excluded: set[str] | frozenset = frozenset(),
                  index: dict | None = None) -> dict | None:
        """The newest usable record of another revision for key. Pass index
        (from one index() call) to look up many series with one read."""
        h = (self.index() if index is None else index).get(key)
        return h.reference(current, excluded) if h else None

    def _rewrite(self, lines: list[bytes]) -> None:
        """Replace the store atomically: temp file in the same directory,
        fsync, os.replace. The caller holds the store's lock. A temp file of
        this pattern older than an hour is left over from a crash between
        write and replace, and is removed first."""
        prefix = f".{self.path.name}."
        for old in self.path.parent.glob(prefix + "*.tmp"):
            with contextlib.suppress(OSError):
                if time.time() - old.lstat().st_mtime > STALE_TMP_SECONDS:
                    old.unlink()
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                for line in lines:
                    f.write(line + b"\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
        _fsync_dir(self.path.parent)

    def repair(self) -> list[int]:
        """Move every damaged line to <store>.damaged.jsonl (appended, each as
        a JSON record holding the original line number and text) and rewrite
        the store without them. Returns the moved line numbers."""
        with exclusive_lock(self.lock_path):
            keep, moved = [], []
            for lineno, raw, r in self._scan():
                (keep.append(raw) if r is not None else moved.append((lineno, raw)))
            if not moved:
                return []
            # Quarantine first: a crash before the rewrite leaves the lines in
            # both files, never in neither.
            for lineno, raw in moved:
                append_jsonl(self.damaged_path, {"ts": utcnow(), "store": self.path.name, "line": lineno,
                                                 "raw": raw.decode("utf-8", "backslashreplace")})
            self._rewrite(keep)
            return [n for n, _ in moved]

    def prune(self, keep_days: int, now: datetime | None = None) -> int:
        """Drop records older than keep_days, except, for each (series,
        revision), its newest record of any kind, its newest usable record and
        its newest flagged (regression) record. So every reference, the
        revision history the data-lost bound counts, and every flag survive,
        and a compare gives the same verdict before and after. Refuses a store with damaged lines (repair it first).
        Returns the number of records dropped."""
        if keep_days < 1:
            raise ValueError("keep-days must be at least 1")
        cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=keep_days)).strftime("%Y-%m-%dT%H:%M:%S")
        with exclusive_lock(self.lock_path):
            rows = list(self._scan())
            damaged = [n for n, _, r in rows if r is None]
            if damaged:
                raise ValueError(f"{len(damaged)} damaged line(s) (lines {damaged}); run 'testcell baseline repair' first")
            newest = {}
            for i, (_, _, r) in enumerate(rows):
                k = (r["key"], r["revision"])
                newest[("any",) + k] = i
                if _usable(r):
                    newest[("usable",) + k] = i
                if r.get("regression"):
                    newest[("flagged",) + k] = i
            protected = set(newest.values())
            keep = [raw for i, (_, raw, r) in enumerate(rows)
                    if i in protected or str(r.get("ts", "")) >= cutoff]
            dropped = len(rows) - len(keep)
            if dropped:
                self._rewrite(keep)
            return dropped


    def accept(self, query: str, revision: str) -> int:
        """Clear the regression flag of every record of `query` (name@version)
        at `revision` (a full commit id), so those values can be a reference:
        an operator accepts the new level. Atomic rewrite under the store's
        lock. Returns the number of records changed. A bare query name or a
        short revision is refused (ValueError), so one command never accepts
        more than one version or one revision."""
        if not FULL_REVISION_RE.match(revision or ""):
            raise ValueError("--revision must be the full lowercase hex commit id (40 or 64 digits)")
        if "@" not in query:
            found = sorted({r["query"] for _, _, r in self._scan()
                            if r is not None and r["query"].split("@")[0] == query})
            raise ValueError(f"--query must be name@version; versions of {query} in the store: "
                             f"{', '.join(found) or 'none'}")

        def matches(r):
            return r["revision"] == revision and r["query"] == query

        with exclusive_lock(self.lock_path):
            rows, changed = [], 0
            for _, raw, r in self._scan():
                if r is not None and r.get("regression") and matches(r):
                    r = {**r, "regression": False, "accepted": utcnow()}
                    raw = json.dumps(r, sort_keys=True, separators=(",", ":")).encode("utf-8")
                    changed += 1
                rows.append(raw)
            if changed:
                self._rewrite(rows)
            return changed


def _fsync_dir(path: Path) -> None:
    """Make a rename in path durable. Windows cannot open a directory; there
    this is skipped."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


_REF_FIELDS = ("revision", "value", "promql", "at", "ts")


class SeriesHistory:
    """What one streamed read keeps of one series."""

    __slots__ = ("usable", "last_seen", "recent")

    def __init__(self):
        self.usable: dict[str, tuple[int, dict]] = {}   # revision -> (position, newest usable record)
        self.last_seen: dict[str, int] = {}              # revision -> position of its newest record
        self.recent: dict[str, list[float]] = {}         # revision -> its last REFERENCE_SAMPLES usable values

    def reference(self, current: str, excluded) -> dict | None:
        cands = [v for rev, v in self.usable.items() if rev != current and rev not in excluded]
        return max(cands, key=lambda v: v[0])[1] if cands else None

    def recent_usable(self, within: int, since: float | None = None) -> dict | None:
        """The newest usable record among the last `within` revisions recorded
        for this series (any revision: the current one and no-retry ones
        included), evaluated at or after `since` (epoch seconds), or None."""
        recent = sorted(self.last_seen, key=self.last_seen.get)[-within:]
        cands = [self.usable[rev] for rev in recent if rev in self.usable]
        if since is not None:
            cands = [c for c in cands if isinstance(c[1].get("at"), (int, float)) and c[1]["at"] >= since]
        return max(cands, key=lambda v: v[0])[1] if cands else None


def bucket_width(buckets: tuple, value: float) -> float:
    """The width of the histogram bucket that holds value: upper bound minus the
    bound below it (0 below the first). 0 without buckets, and above the last
    finite bound, where histogram_quantile returns that bound and no width is
    known."""
    lower = 0.0
    for upper in buckets:
        if value <= upper:
            return upper - lower
        lower = upper
    return 0.0


def reference_stats(values: list[float]) -> tuple[float, float]:
    """(median, spread) of a revision's recent usable values. The spread is the
    larger of 2 x the median absolute deviation from the median and the
    interquartile range (_iqr). One outlier among the values widens neither,
    as it would widen max - min. The IQR keeps a two-level series (seven 1s
    and five 5s: MAD 0) from having no spread at all."""
    median = _median(values)
    return median, max(2 * _median([abs(x - median) for x in values]), _iqr(values))


def _iqr(values: list[float]) -> float:
    """Q3 - Q1, each quartile by linear interpolation between the closest ranks
    of the sorted values: the quantile at p is at position p x (n - 1), counted
    from 0 (the "inclusive" method of Python's statistics.quantiles, and
    numpy's default). 0 for fewer than two values."""
    v = sorted(values)
    if len(v) < 2:
        return 0.0

    def q(p):
        pos = p * (len(v) - 1)
        lo = int(pos)
        hi = min(lo + 1, len(v) - 1)
        return v[lo] + (pos - lo) * (v[hi] - v[lo])
    return q(0.75) - q(0.25)


def _median(values: list[float]) -> float:
    v = sorted(values)
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def noise_parts(q: Query, previous: float, spread: float) -> tuple[float, float]:
    """(spread part, bucket part) of the noise allowance. The bucket part is the
    width of the histogram bucket that holds the reference value, capped at
    BUCKET_CAP * |previous| (0 for a query without buckets)."""
    return spread, min(bucket_width(q.buckets, previous), BUCKET_CAP * abs(previous))


def noise_allowance(q: Query, previous: float, spread: float) -> float:
    """The part of the allowance that measurement noise earns: the larger of the
    two noise parts, capped at NOISE_CAP[q.worse] * |previous| so a doubling
    (worse "higher") or a halving (worse "lower") always regresses."""
    return min(max(noise_parts(q, previous, spread)), NOISE_CAP[q.worse] * abs(previous))


def is_regression(q: Query, previous: float, current: float,
                  spread: float = 0.0) -> tuple[bool, float, float]:
    """(regressed, delta in the worse direction, allowance). previous must be
    finite (the store never offers another reference). spread is the reference
    revision's spread over its recent values (reference_stats; 0 for one value)."""
    allowed = max(q.tolerance_absolute, q.tolerance_ratio * abs(previous),
                  noise_allowance(q, previous, spread))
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
    mature_in: float | None = None   # not_mature: seconds until the window is all this revision's
    previous_samples: int = 0        # how many of the reference revision's values previous_value is the median of
    noise_spread: float | None = None   # noise part 1: 2 x MAD of those values (reference_stats)
    noise_bucket: float | None = None   # noise part 2: the reference value's bucket width, capped (noise_parts)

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
            kill_switch: bool = False, at: float | None = None,
            lost_within: int = 3, lost_days: float = 7, running_since: float | None) -> BaselineRun:
    """Evaluate each load query (once per `each` value) for `revision`, record
    the value in the store and compare it with the previous revision's
    baseline.

    running_since is when `revision` started running (epoch seconds, from the
    deploy state). A query is judged and recorded only once its whole
    ${window} lies after that: before, the window still holds the previous
    revision's traffic. Until then its series are not_mature and nothing is
    recorded; a missing or future start time is never mature."""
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
    if not isinstance(lost_within, int) or isinstance(lost_within, bool) or lost_within < 1:
        raise CatalogError("lost_within must be a positive number of revisions")
    if not isinstance(lost_days, (int, float)) or isinstance(lost_days, bool) or lost_days <= 0:
        raise CatalogError("lost_days must be a positive number of days")
    history = store.index()
    damaged = list(store.damaged_lines)
    results = []
    for q in queries:
        window = duration_seconds(params["window"]) if "window" in q.params() and "window" in params else 0
        for binding in q.bindings():
            p = {**params, **binding, "revision": revision}
            promql = q.render(p)
            key = series_key(q, p)
            unripe = None
            if running_since is None:
                unripe = (None, "no usable start time")
            elif running_since > at:
                unripe = (None, "start time is in the future")
            elif at - running_since < window:
                unripe = (window - (at - running_since), "")
            if unripe:
                results.append(Comparison(query=q.ref, series=binding, key=key, revision=revision,
                                          status="not_mature", value=None, promql=promql, at=at,
                                          worse=q.worse, mature_in=unripe[0], error=unripe[1]))
                continue
            value, error = None, ""
            try:
                value = prom.query_value(promql, at=at)
            except PromError as e:
                error = str(e)
            ref = store.reference(key, revision, excluded, index=history)
            c = Comparison(query=q.ref, series=binding, key=key, revision=revision,
                           status="ok", value=value, promql=promql, at=at, worse=q.worse,
                           tolerance={"ratio": q.tolerance_ratio, "absolute": q.tolerance_absolute},
                           error=error)
            if value is None and not error and not kill_switch:
                # Lost data is judged against the last `lost_within` revisions
                # recorded for the series, the current revision and no-retry
                # revisions included: a rerun at the same revision, or a
                # rollback to the only revision with data, still lost the
                # signal. A series with no usable value in that window has
                # stopped, not just lost data: no_data again.
                h = history.get(key)
                ref = h.recent_usable(lost_within, since=at - lost_days * 86400) if h else None
            spread = 0.0
            if ref is not None:
                c.previous_revision, c.previous_value = ref["revision"], ref["value"]
                c.previous_promql, c.previous_at, c.previous_ts = ref.get("promql", ""), ref.get("at"), ref.get("ts", "")
                recent = history[key].recent.get(ref["revision"]) if key in history else None
                if value is not None and recent:
                    # Compared with the median of the reference revision's recent
                    # values; their spread is part of the noise allowance.
                    # previous_promql, previous_at and previous_ts stay those of
                    # the reference revision's newest record, and the report line
                    # says the value is a median of previous_samples values.
                    c.previous_value, spread = reference_stats(recent)
                    c.previous_samples = len(recent)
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
                regressed, c.delta, c.allowed = is_regression(q, c.previous_value, value, spread)
                c.noise_spread, c.noise_bucket = noise_parts(q, c.previous_value, spread)
                c.status = "regression" if regressed else "ok"
            # A regressed value is recorded but flagged: it is never a
            # reference until an operator accepts it (testcell baseline accept),
            # so one more deploy cannot clear a regression.
            store.append({"ts": utcnow(), "cell": cell, "revision": revision, "query": q.ref,
                          "series": binding, "key": key, "value": value, "promql": promql,
                          "at": at, "kill_switch": kill_switch, "error": error,
                          "regression": c.status == "regression"})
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
    unripe = [c for c in run.comparisons if c.status == "not_mature"]
    if unripe:
        lefts = [c.mature_in for c in unripe if c.mature_in is not None]
        if any(c.error == "start time is in the future" for c in unripe):
            reasons.append(f"not mature: the start time of {run.revision} in the deploy state is in the "
                           "future (a clock went backwards?), so the query window cannot be shown to "
                           "hold only its traffic")
        elif len(lefts) < len(unripe):
            reasons.append(f"not mature: no usable start time for {run.revision} in the deploy state, "
                           "so the query window cannot be shown to hold only its traffic")
        else:
            reasons.append(f"not mature: {len(unripe)} series wait until the query window holds only "
                           f"{run.revision}'s traffic ({max(lefts):.0f} s left)")
    if run.damaged_lines:
        reasons.append(f"{len(run.damaged_lines)} damaged line(s) in {run.store_path} "
                       f"(lines {run.damaged_lines}); a reference may be missing")
    if by["error"]:
        reasons.append(f"query failed for {', '.join(by['error'])}")
    lost = [f"{c.name} (last value at {c.previous_revision})" for c in run.comparisons if c.status == "data_lost"]
    if lost:
        reasons.append(f"no data any more at {run.revision} for {', '.join(lost)}")
    if not by["ok"] and not by["regression"] and not unripe:
        # A not-mature run has said why already: one reason line.
        reasons.append("no series could be compared (every series had no data or no baseline)")
    if by["regression"]:
        return REGRESSION, reasons
    return (INSUFFICIENT, reasons) if reasons else (OK, [])


def finding_text(c: Comparison) -> str:
    if c.status == "regression":
        return (f"{c.name}: {c.previous_value:g}{reference_note(c)} at {c.previous_revision} -> "
                f"{c.value:g} (allowance {c.allowed:g}; noise spread={c.noise_spread or 0:g}, "
                f"bucket={c.noise_bucket or 0:g})")
    return f"{c.name}: no data; it had {c.previous_value:g} at {c.previous_revision}"


def reference_note(c: Comparison) -> str:
    """The note after a reference value that is a median of more than one value:
    " (median of N values; newest record <ts>)"; the PromQL, at and ts kept with the comparison
    are the newest record's. Empty for a single value, which is that record's."""
    if c.previous_samples > 1:
        return f" (median of {c.previous_samples} values; newest record {c.previous_ts or 'unknown'})"
    return ""


def alert_key(kind: str, candidate: str, baseline: str) -> str:
    """The one load alert key scheme, for driver steps and Prometheus series
    alike: load-<kind>:<candidate>:<baseline>, kind regression or data-lost.
    One alert per revision pair and kind; every finding of the pair is in its
    evidence."""
    if kind not in ("regression", "data-lost"):
        raise ValueError(f"unknown load alert kind {kind!r}")
    return f"load-{kind}:{candidate}:{baseline}"


def raise_load_alerts(sink: AlertSink, cell: str, findings: list[dict],
                      out: list | None = None) -> list[tuple[str, str, bool]]:
    """Raise one warning per (kind, candidate, baseline) over findings, each a
    dict with kind, candidate, baseline, text and detail. While an alert with
    the same key is open, raising it again returns the open one. Load alerts
    are measure-only: never above warning. Returns [(key, alert id, created)].
    Pass `out` to see the alerts already written if a later write raises."""
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for f in findings:
        groups.setdefault((f["kind"], f["candidate"], f["baseline"]), []).append(f)
    out = [] if out is None else out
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
