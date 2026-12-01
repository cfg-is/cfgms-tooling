"""Named, versioned queries over the test cell's service-level signals.

Every deploy gate, load regression check and chaos steady-state hypothesis is a
query in this catalog: one JSON file per query under queries/, with

    name        dotted name, e.g. "gate.storage_connected"
    version     integer; bump it whenever anything below changes
    kind        "gate" | "load" | "chaos"
    description what a pass means
    promql      an instant query that aggregates to at most one value;
                ${param} placeholders are filled from the cell config and the
                run (revision, window)
    op          one of < <= == >= >
    threshold   the number the value is compared with
    no_data     "fail" (default) or "pass": the verdict when the query matches
                nothing

kind "load" queries also carry the fields of the per-revision baseline compare
(baseline.py):

    worse       "higher" or "lower": the direction in which the value regresses
    tolerance   {"ratio": r, "absolute": a}: with the noise allowance, sets
                how large a change in the worse direction is a regression
                (baseline.py, "Compare rules"); exactly the allowance is not
    each        optional {"<param>": [values...]}: the compare step runs the
                query once per value, filling ${<param>}, and keeps a separate
                baseline for each (one value per series, as the catalog needs)
    buckets     optional [upper bounds...]: for a histogram_quantile query, the
                histogram's finite bucket upper bounds, ascending, as the
                product registers them. The width of the bucket holding the
                value is part of the noise allowance (baseline.py)

queries/catalog.lock.json records the content hash of every name@version. A
query whose content changes without a version bump fails the catalog check, so
a verdict that names name@version always means the same query.

Modes: in "measure" mode a verdict is recorded and alerts are capped below page
severity, but nothing is blocked. In "enforce" mode a failing gate blocks.
"""

from __future__ import annotations

import hashlib
import json
import math
import operator
import re
import time
from dataclasses import dataclass
from pathlib import Path

from cellstate import atomic_write_json
from prom import Prometheus, PromError

KINDS = ("gate", "load", "chaos")
MODES = ("measure", "enforce")
OPS = {"<": operator.lt, "<=": operator.le, "==": operator.eq, ">=": operator.ge, ">": operator.gt}
REQUIRED = ("name", "version", "kind", "description", "promql", "op", "threshold")
LOAD_FIELDS = ("worse", "tolerance", "each", "buckets")
WORSE = ("higher", "lower")
NAME_RE = re.compile(r"^(gate|load|chaos)\.[a-z0-9_]+$")
PARAM_RE = re.compile(r"\$\{([a-z_][a-z0-9_]*)\}")

# Parameter values are substituted into PromQL text, so each must match a
# strict shape: a value that could close a string or a selector is refused.
# revision is a lowercase hex commit id, exactly as the controller build embeds
# it in cfgms_build_info.
PARAM_RULES = {
    "revision": re.compile(r"^[0-9a-f]{7,64}$"),
    "window": re.compile(r"^[0-9]+(ms|s|m|h|d|w|y)$"),
    "job": re.compile(r"^[A-Za-z_][A-Za-z0-9_:.-]*$"),
    "min_stewards": re.compile(r"^[0-9]+$"),
    "expected_controllers": re.compile(r"^[0-9]+$"),
}
DEFAULT_PARAM_RULE = re.compile(r"^[A-Za-z0-9_.:-]+$")

QUERIES_DIR = Path(__file__).resolve().parent / "queries"
LOCK_FILE = "catalog.lock.json"


class CatalogError(Exception):
    pass


@dataclass(frozen=True)
class Query:
    name: str
    version: int
    kind: str
    description: str
    promql: str
    op: str
    threshold: float
    no_data: str = "fail"
    worse: str = ""                      # load only
    tolerance_ratio: float = 0.0         # load only
    tolerance_absolute: float = 0.0      # load only
    each: tuple = ()                     # load only: (param, (value, ...)) or ()
    buckets: tuple = ()                  # load only: the histogram's finite upper bounds, ascending, or ()

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"

    def bindings(self) -> list[dict]:
        """The parameter bindings the compare step runs: one per series."""
        if not self.each:
            return [{}]
        param, values = self.each
        return [{param: v} for v in values]

    def params(self) -> set[str]:
        return set(PARAM_RE.findall(self.promql))

    def render(self, params: dict) -> str:
        missing = self.params() - set(params)
        if missing:
            raise CatalogError(f"{self.ref}: missing parameters {sorted(missing)}")
        for name in self.params():
            value = str(params[name])
            # fullmatch: "$" in the rules would accept a trailing newline.
            if not PARAM_RULES.get(name, DEFAULT_PARAM_RULE).fullmatch(value):
                raise CatalogError(f"{self.ref}: parameter {name}={value!r} has an invalid form")
        return PARAM_RE.sub(lambda m: str(params[m.group(1)]), self.promql)


def content_hash(raw: dict) -> str:
    canon = json.dumps(raw, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _parse(raw: dict, origin: str) -> Query:
    missing = [k for k in REQUIRED if k not in raw]
    if missing:
        raise CatalogError(f"{origin}: missing fields {missing}")
    unknown = set(raw) - set(REQUIRED) - {"no_data"} - set(LOAD_FIELDS)
    if unknown:
        raise CatalogError(f"{origin}: unknown fields {sorted(unknown)}")
    if not NAME_RE.match(raw["name"]):
        raise CatalogError(f"{origin}: name {raw['name']!r} must look like <kind>.<snake_case>")
    if raw["kind"] not in KINDS or not raw["name"].startswith(raw["kind"] + "."):
        raise CatalogError(f"{origin}: kind {raw['kind']!r} must be one of {KINDS} and prefix the name")
    if not isinstance(raw["version"], int) or isinstance(raw["version"], bool) or raw["version"] < 1:
        raise CatalogError(f"{origin}: version must be a positive integer")
    if raw["op"] not in OPS:
        raise CatalogError(f"{origin}: op must be one of {sorted(OPS)}")
    if not isinstance(raw["threshold"], (int, float)) or isinstance(raw["threshold"], bool):
        raise CatalogError(f"{origin}: threshold must be a number")
    no_data = raw.get("no_data", "fail")
    if no_data not in ("fail", "pass"):
        raise CatalogError(f"{origin}: no_data must be 'fail' or 'pass'")
    load = _parse_load_fields(raw, origin)
    return Query(name=raw["name"], version=raw["version"], kind=raw["kind"],
                 description=raw["description"], promql=raw["promql"], op=raw["op"],
                 threshold=float(raw["threshold"]), no_data=no_data, **load)


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _parse_load_fields(raw: dict, origin: str) -> dict:
    present = [k for k in LOAD_FIELDS if k in raw]
    if raw["kind"] != "load":
        if present:
            raise CatalogError(f"{origin}: {present} apply to kind 'load' only")
        return {}
    for k in ("worse", "tolerance"):
        if k not in raw:
            raise CatalogError(f"{origin}: a load query needs '{k}' for the baseline compare")
    if raw["worse"] not in WORSE:
        raise CatalogError(f"{origin}: worse must be one of {WORSE}")
    tol = raw["tolerance"]
    if not isinstance(tol, dict) or set(tol) != {"ratio", "absolute"}:
        raise CatalogError(f"{origin}: tolerance must be {{\"ratio\": r, \"absolute\": a}}")
    if not all(_number(tol[k]) and tol[k] >= 0 for k in tol):
        raise CatalogError(f"{origin}: tolerance ratio and absolute must be numbers >= 0")
    each: tuple = ()
    if "each" in raw:
        e = raw["each"]
        if not isinstance(e, dict) or len(e) != 1:
            raise CatalogError(f"{origin}: each must name exactly one parameter")
        (param, values), = e.items()
        if param not in PARAM_RE.findall(raw["promql"]):
            raise CatalogError(f"{origin}: each parameter {param!r} is not used in promql")
        if param == "revision":
            raise CatalogError(f"{origin}: each cannot vary the revision")
        rule = PARAM_RULES.get(param, DEFAULT_PARAM_RULE)
        if (not isinstance(values, list) or not values or len(set(map(str, values))) != len(values)
                or not all(isinstance(v, str) and rule.fullmatch(v) for v in values)):
            raise CatalogError(f"{origin}: each {param!r} must be a non-empty list of distinct valid values")
        each = (param, tuple(values))
    buckets: tuple = ()
    if "buckets" in raw:
        b = raw["buckets"]
        if (not isinstance(b, list) or not b or not all(_number(x) and math.isfinite(x) and x > 0 for x in b)
                or any(b[i] >= b[i + 1] for i in range(len(b) - 1))):
            raise CatalogError(f"{origin}: buckets must be a non-empty list of finite positive numbers in "
                               "ascending order (the histogram's finite upper bounds)")
        buckets = tuple(float(x) for x in b)
    return {"worse": raw["worse"], "tolerance_ratio": float(tol["ratio"]),
            "tolerance_absolute": float(tol["absolute"]), "each": each, "buckets": buckets}


def load_catalog(directory: str | Path = QUERIES_DIR, *, check_lock: bool = True) -> dict[str, Query]:
    d = Path(directory)
    lock = json.loads((d / LOCK_FILE).read_text(encoding="utf-8")) if check_lock else {}
    catalog: dict[str, Query] = {}
    for f in sorted(d.glob("*.json")):
        if f.name == LOCK_FILE:
            continue
        raw = json.loads(f.read_text(encoding="utf-8"))
        q = _parse(raw, f.name)
        if f.stem != q.name:
            raise CatalogError(f"{f.name}: file name must be {q.name}.json")
        if q.name in catalog:
            raise CatalogError(f"{f.name}: duplicate query {q.name}")
        if check_lock:
            want = lock.get(q.ref)
            if want is None:
                raise CatalogError(f"{q.ref} is not in {LOCK_FILE}; record it with 'testcell queries lock'")
            if want != content_hash(raw):
                raise CatalogError(f"{q.ref} changed without a version bump (content hash differs from {LOCK_FILE})")
        catalog[q.name] = q
    check_isolation(catalog.values())
    return catalog


# -- isolation from the synthetic load tenant ---------------------------------
#
# Every query that speaks for the real fleet (gate, chaos) must leave the
# synthetic load tenant out, and every load query must keep only it, wherever
# the signal carries a tenant label. SIGNAL_TENANT_LABEL records, for every
# metric a catalog query reads, the name of its tenant label, or None when the
# product exports no tenant label on it. Source: cfgms
# docs/operations/service-level-signals.md ("No signal carries a tenant,
# steward, command or path identifier") and the registering code named in the
# testcell README. A query that reads a metric missing from this table fails
# the catalog check, so a new signal forces the isolation decision.
#
# Where a label exists the selector must carry  <label>!="${load_tenant}"
# (gate, chaos) or  <label>="${load_tenant}"  (load) on every use.

SIGNAL_TENANT_LABEL: dict[str, str | None] = {
    "up": None,  # Prometheus scrape health, one series per controller target
    "cfgms_api_request_duration_seconds": None,
    "cfgms_api_requests_total": None,
    "cfgms_build_info": None,
    "cfgms_command_completion_seconds": None,
    "cfgms_command_send_total": None,
    "cfgms_config_apply_failed_total": None,
    "cfgms_config_convergence_seconds": None,
    "cfgms_leadership_changes_total": None,
    "cfgms_process_start_time_seconds": None,
    "cfgms_stewards_heartbeat_fresh": None,
    "cfgms_storage_connected": None,
    "cfgms_storage_probe_failures_total": None,
    "cfgms_transport_delivery_failures_total": None,
}

# PromQL words that are not metric names. A word followed by "(" is a
# function call; the aggregation operators may also be followed by
# "by"/"without" before their "(". Grouping keywords take a label list in
# parentheses, which holds label names, not metrics.
_AGGREGATORS = frozenset({
    "sum", "min", "max", "avg", "group", "stddev", "stdvar", "count", "count_values",
    "bottomk", "topk", "quantile", "limitk", "limit_ratio",
})
_GROUPING = frozenset({"by", "without", "on", "ignoring", "group_left", "group_right"})
_KEYWORDS = frozenset({"and", "or", "unless", "bool", "offset", "atan2", "inf", "nan"})
_HISTOGRAM_SUFFIXES = ("_bucket", "_sum", "_count")
_IDENT_RE = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
_NUMBER_RE = re.compile(r"[0-9][0-9A-Za-z_.]*(?:[eE][+-][0-9]+)?")


def _skip_string(s: str, i: int) -> int:
    quote, i = s[i], i + 1
    while i < len(s) and s[i] != quote:
        i += 2 if s[i] == "\\" and quote != "`" else 1
    return i + 1


def _skip_placeholder(s: str, i: int) -> int:
    end = s.find("}", i)
    return len(s) if end < 0 else end + 1


def _skip_group(s: str, i: int, open_: str, close: str) -> int:
    """Index after the bracket that closes the one at s[i]. Strings and
    ${param} placeholders inside do not count."""
    depth = 0
    while i < len(s):
        ch = s[i]
        if ch in "\"'`":
            i = _skip_string(s, i)
            continue
        if s.startswith("${", i):
            i = _skip_placeholder(s, i)
            continue
        if ch == open_:
            depth += 1
        elif ch == close:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise CatalogError(f"unbalanced {open_}{close} in PromQL")


def metrics_of(promql: str) -> list[tuple[str, str]]:
    """(metric name as written, selector) for every metric use in promql;
    selector is the {...} text, or "" when the metric is used bare.

    Any metric name counts, not only known prefixes. A matcher on __name__,
    and a selector with no metric name in front of it, are refused: either can
    read any metric, so no table can vouch for it."""
    if "__name__" in promql:
        raise CatalogError("a __name__ matcher is not allowed: name every metric")
    s, i, out = promql, 0, []
    while i < len(s):
        ch = s[i]
        ident = _IDENT_RE.match(s, i)
        if ch.isspace():
            i += 1
        elif ch in "\"'`":
            i = _skip_string(s, i)
        elif s.startswith("${", i):
            i = _skip_placeholder(s, i)
        elif ch == "{":
            raise CatalogError("a selector without a metric name is not allowed: name every metric")
        elif ch == "[":
            i = _skip_group(s, i, "[", "]")
        elif ch.isdigit():
            i = _NUMBER_RE.match(s, i).end()
        elif ident:
            word = ident.group(0)
            i = ident.end()
            j = i
            while j < len(s) and s[j].isspace():
                j += 1
            nxt = s[j] if j < len(s) else ""
            if word in _GROUPING:
                if nxt == "(":
                    i = _skip_group(s, j, "(", ")")
            elif word in _AGGREGATORS or word in _KEYWORDS or nxt == "(":
                pass  # an operator or a function call
            else:
                selector = ""
                if nxt == "{":
                    end = _skip_group(s, j, "{", "}")
                    selector, i = s[j:end], end
                out.append((word, selector))
        else:
            i += 1
    return out


def _known(metric: str, table: dict) -> str | None:
    """The table name of a metric as written (a histogram series maps to its
    histogram), or None when the table does not know it."""
    if metric in table:
        return metric
    for suffix in _HISTOGRAM_SUFFIXES:
        if metric.endswith(suffix) and metric[: -len(suffix)] in table:
            return metric[: -len(suffix)]
    return None


_MATCHER_RE = re.compile(
    r'\s*([A-Za-z_][A-Za-z0-9_]*)\s*(=~|!~|!=|=)\s*("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|`[^`]*`)\s*(,|$)')


def label_matchers(selector: str) -> list[tuple[str, str, str]]:
    """(label, operator, value) for every matcher of a {...} selector, parsed
    whole: each label name is a complete name (so xtenant is not tenant) and
    any whitespace is allowed around the parts. A selector that does not
    parse is refused."""
    body = selector.strip()
    if not body:
        return []
    if not (body.startswith("{") and body.endswith("}")):
        raise CatalogError(f"cannot parse selector {selector!r}")
    body, out, i = body[1:-1], [], 0
    if not body.strip():
        return []
    while i < len(body):
        m = _MATCHER_RE.match(body, i)
        if not m or m.end() == i:
            raise CatalogError(f"cannot parse selector {selector!r}")
        out.append((m.group(1), m.group(2), m.group(3)[1:-1]))
        i = m.end()
        if m.group(4) == "" and i < len(body):
            raise CatalogError(f"cannot parse selector {selector!r}")
    return out


def check_isolation(queries, table: dict | None = None) -> None:
    table = SIGNAL_TENANT_LABEL if table is None else table
    for q in queries:
        try:
            uses = metrics_of(q.promql)
        except CatalogError as e:
            raise CatalogError(f"{q.ref}: {e}") from None
        for written, selector in uses:
            metric = _known(written, table)
            if metric is None:
                raise CatalogError(f"{q.ref}: metric {written} is not in SIGNAL_TENANT_LABEL; "
                                   "record whether the product exports a tenant label on it")
            label = table[metric]
            if label is None:
                continue
            op = "=" if q.kind == "load" else "!="
            want = f'{label}{op}"${{load_tenant}}"'
            try:
                matchers = label_matchers(selector)
            except CatalogError as e:
                raise CatalogError(f"{q.ref}: {e}") from None
            if (label, op, "${load_tenant}") not in matchers:
                side = "keep only" if q.kind == "load" else "exclude"
                raise CatalogError(f"{q.ref}: {metric} carries tenant label {label!r}; the query "
                                   f"must {side} the load tenant with {want}")


# Metrics that describe a controller node itself, not steward or API traffic:
# the synthetic load tenant has no share in them, so no tenant filter applies.
CONTROLLER_SCOPED = frozenset({
    "up", "cfgms_build_info", "cfgms_leadership_changes_total", "cfgms_process_start_time_seconds",
    "cfgms_storage_connected", "cfgms_storage_probe_failures_total",
})


def isolation_report(catalog: dict) -> list[dict]:
    """Per query: the metrics it reads and its isolation state:
    controller  every metric describes controller nodes; tenants do not apply
    filtered    every fleet metric carries a tenant label and the query filters it
    mixed       a fleet metric has no tenant label: real and synthetic load are
                counted together and cannot be told apart"""
    rows = []
    for q in catalog.values():
        metrics = sorted({_known(m, SIGNAL_TENANT_LABEL) or m for m, _ in metrics_of(q.promql)})
        fleet = [m for m in metrics if m not in CONTROLLER_SCOPED]
        if not fleet:
            state = "controller"
        elif all(SIGNAL_TENANT_LABEL.get(m) for m in fleet):
            state = "filtered"  # check_isolation has verified the filter is present
        else:
            state = "mixed"
        rows.append({"query": q.ref, "kind": q.kind, "metrics": metrics, "isolation": state,
                     "unfilterable": [m for m in fleet if not SIGNAL_TENANT_LABEL.get(m)]})
    return rows


def update_lock(directory: str | Path = QUERIES_DIR) -> list[str]:
    """Record the hash of every current name@version. Existing entries are never
    changed or removed: a changed query must take a new version."""
    d = Path(directory)
    lock_path = d / LOCK_FILE
    lock = json.loads(lock_path.read_text(encoding="utf-8")) if lock_path.exists() else {}
    added = []
    for q in load_catalog(d, check_lock=False).values():
        raw = json.loads((d / f"{q.name}.json").read_text(encoding="utf-8"))
        h = content_hash(raw)
        if q.ref in lock and lock[q.ref] != h:
            raise CatalogError(f"{q.ref} changed; bump its version instead of re-locking")
        if q.ref not in lock:
            lock[q.ref] = h
            added.append(q.ref)
    atomic_write_json(lock_path, lock)
    return added


@dataclass
class Verdict:
    query: str        # name@version
    kind: str
    mode: str
    passed: bool
    blocking: bool    # passed is False and mode is enforce
    value: float | None
    op: str
    threshold: float
    promql: str       # as run, parameters filled
    at: float
    error: str = ""

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def evaluate(q: Query, prom: Prometheus, params: dict, mode: str, at: float | None = None) -> Verdict:
    if mode not in MODES:
        raise CatalogError(f"mode must be one of {MODES}")
    at = time.time() if at is None else at
    promql = q.render(params)
    error = ""
    try:
        value = prom.query_value(promql, at=at)
    except PromError as e:
        value, error = None, str(e)
    if error:
        passed = False  # a query that cannot run never passes
    elif value is None:
        passed = q.no_data == "pass"
    else:
        passed = OPS[q.op](value, q.threshold)
    return Verdict(query=q.ref, kind=q.kind, mode=mode, passed=passed,
                   blocking=(not passed and mode == "enforce"), value=value, op=q.op,
                   threshold=q.threshold, promql=promql, at=at, error=error)


def cap_severity(mode: str, wanted: str) -> str:
    """Measure-only mode never raises a page."""
    if mode == "measure" and wanted == "page":
        return "warning"
    return wanted


def alert_severity(verdict: Verdict, wanted: str) -> str:
    return cap_severity(verdict.mode, wanted)
