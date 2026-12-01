#!/usr/bin/env python3
"""Tests for the load baseline store, the regression compare step, its alerts,
the load-query schema and the load-tenant isolation rule.
Run: python3 testcell/tests/baseline_test.py"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import testcell  # noqa: E402
from alerts import AlertSink  # noqa: E402
from baseline import (INSUFFICIENT, OK, REGRESSION, BaselineStore, alert_key,  # noqa: E402
                      findings, is_regression, raise_load_alerts, series_key, verdict)
from cellstate import KillSwitch  # noqa: E402
from config import ConfigError, load_config  # noqa: E402
from prom import Prometheus, PromError  # noqa: E402
from queries import (QUERIES_DIR, SIGNAL_TENANT_LABEL, CatalogError, Query,  # noqa: E402
                     _known, check_isolation, load_catalog, metrics_of)
from queries_test import PromServer  # noqa: E402
import baseline  # noqa: E402


def compare(*args, **kw):
    """baseline.compare with a revision that started long ago (mature), unless
    the test sets running_since."""
    kw.setdefault("running_since", 0.0)
    return baseline.compare(*args, **kw)


R0 = "0" * 39 + "a"
R1 = "1" * 39 + "b"
R2 = "2" * 39 + "c"
RD = "3" * 39 + "d"

PROMQL = 'histogram_quantile(0.95, sum by (le) (rate(cfgms_x_bucket{job="${job}"}[${window}])))'
RENDERED = 'histogram_quantile(0.95, sum by (le) (rate(cfgms_x_bucket{job="j"}[5m])))'


def lq(**kw) -> Query:
    base = dict(name="load.x", version=1, kind="load", description="d", promql=PROMQL, op="<=",
                threshold=100.0, no_data="pass", worse="higher", tolerance_ratio=0.25,
                tolerance_absolute=1.0)
    base.update(kw)
    return Query(**base)


PARAMS = {"job": "j", "window": "5m"}


class Base(unittest.TestCase):
    def setUp(self):
        self.srv = PromServer()
        self.addCleanup(self.srv.close)
        self.prom = Prometheus(self.srv.url, timeout=5)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.dir = Path(d)
        self.store = BaselineStore(self.dir / "baselines.jsonl")
        self.sink = AlertSink(self.dir / "alerts.jsonl")
        self.last = None

    def run_q(self, revision, q=None, params=PARAMS, store=None, **kw):
        kw.setdefault("at", 1700000000)
        self.last = compare([q or lq()], self.prom, params, revision=revision, store=store or self.store,
                            cell="c", **kw)
        return self.last

    def run_at(self, revision, value, q=None, **kw):
        if value is None:
            self.srv.vector(RENDERED)
        else:
            self.srv.vector(RENDERED, value)
        return self.run_q(revision, q, **kw).comparisons[0]

    def alert(self, run=None):
        return [(aid, created) for _, aid, created in
                raise_load_alerts(self.sink, "c", findings(run or self.last))]


class RegressionRuleTest(unittest.TestCase):
    def test_tolerance_edge_is_not_a_regression(self):
        q = lq(tolerance_ratio=0.25, tolerance_absolute=1.0)
        # allowance = max(1, 0.25 * 10) = 2.5
        self.assertEqual(is_regression(q, 10, 12.5), (False, 2.5, 2.5))
        self.assertTrue(is_regression(q, 10, 12.5001)[0])
        # small baseline: the absolute floor applies, max(1, 0.25 * 2) = 1
        self.assertFalse(is_regression(q, 2, 3)[0])
        self.assertTrue(is_regression(q, 2, 3.01)[0])
        # better is never a regression
        self.assertFalse(is_regression(q, 10, 0)[0])

    def test_lower_is_worse(self):
        q = lq(worse="lower", tolerance_ratio=0.05, tolerance_absolute=1.0)
        self.assertFalse(is_regression(q, 100, 95)[0], "exactly the allowance")
        self.assertTrue(is_regression(q, 100, 94.9)[0])
        self.assertFalse(is_regression(q, 100, 500)[0])

    def test_float_rounding_at_the_edge_is_not_a_regression(self):
        q = lq(tolerance_ratio=0.25, tolerance_absolute=0.0)
        # 1.5 - 1.2 is 0.30000000000000004 in binary floating point
        self.assertGreater(1.5 - 1.2, 0.25 * 1.2)
        self.assertFalse(is_regression(q, 1.2, 1.5)[0])
        self.assertTrue(is_regression(q, 1.2, 1.5001)[0])
        low = lq(worse="lower", tolerance_ratio=0.1, tolerance_absolute=0.0)
        self.assertFalse(is_regression(low, 0.3, 0.27)[0])  # 0.3 - 0.27 = 0.030000000000000027

    def test_infinite_current_value_is_a_regression(self):
        self.assertTrue(is_regression(lq(), 10, math.inf)[0])
        self.assertTrue(is_regression(lq(worse="lower"), 10, -math.inf)[0])
        self.assertFalse(is_regression(lq(worse="lower"), 10, math.inf)[0])

    def test_zero_baseline_uses_the_absolute_floor(self):
        q = lq(tolerance_ratio=0.5, tolerance_absolute=0.005)
        self.assertFalse(is_regression(q, 0, 0.005)[0])
        self.assertTrue(is_regression(q, 0, 0.006)[0])


class CompareTest(Base):
    def test_no_previous_baseline_records_and_does_not_alert(self):
        c = self.run_at(R0, 5)
        self.assertEqual(c.status, "no_baseline")
        self.assertEqual(self.alert(), [])
        recs = self.store.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]["revision"], recs[0]["value"], recs[0]["promql"]), (R0, 5, RENDERED))

    def test_regression_against_previous_revision(self):
        self.run_at(R0, 10)
        c = self.run_at(R1, 20)
        self.assertEqual(c.status, "regression")
        self.assertEqual((c.previous_revision, c.previous_value), (R0, 10))
        self.assertEqual((c.delta, c.allowed), (10, 2.5))
        self.assertTrue(self.store.records()[-1]["regression"], "the regressed value is flagged")
        c = self.run_at(R2, 21)
        self.assertEqual((c.status, c.previous_revision), ("regression", R0),
                         "a regressed revision is never the next reference: one more deploy does not clear it")

    def test_accept_makes_a_regressed_level_the_reference(self):
        self.run_at(R0, 10)
        self.run_at(R1, 1000)
        with self.assertRaisesRegex(ValueError, "name@version; versions of load.x in the store: load.x@1"):
            self.store.accept("load.x", R1)
        with self.assertRaisesRegex(ValueError, "full lowercase hex"):
            self.store.accept("load.x@1", R1[:12])
        self.assertEqual(self.store.accept("load.x@2", R1), 0, "another version")
        self.assertEqual(self.store.accept("load.x@1", R2), 0, "nothing flagged at R2")
        self.assertEqual(self.store.accept("load.x@1", R1), 1)
        self.assertEqual(self.store.accept("load.x@1", R1), 0, "already accepted")
        rec = self.store.records()[-1]
        self.assertFalse(rec["regression"])
        self.assertIn("accepted", rec)
        c = self.run_at(R2, 1001)
        self.assertEqual((c.status, c.previous_revision), ("ok", R1))

    def test_same_revision_twice_never_compares_with_itself(self):
        self.run_at(R0, 10)
        self.assertEqual(self.run_at(R1, 11).previous_revision, R0)
        c = self.run_at(R1, 30)
        self.assertEqual((c.previous_revision, c.status), (R0, "regression"))
        self.assertEqual(len(self.store.records()), 3, "every run is recorded")

    def test_reference_value_is_the_median_of_the_reference_revisions_recent_values(self):
        for v in (10, 20, 12):
            self.run_at(R0, v)
        c = self.run_at(R1, 12)
        # median 12; deviations 2, 8, 0 -> 2 x MAD 4; quartiles 11 and 16 -> IQR 5: spread 5
        self.assertEqual((c.previous_revision, c.previous_value, c.previous_samples, c.noise_spread),
                         (R0, 12, 3, 5))
        self.assertEqual(c.status, "ok")

    def test_median_uses_only_the_last_reference_samples(self):
        # 20 records: only the last REFERENCE_SAMPLES (12) count.
        for i in range(20):
            self.run_at(R0, 100 if i < 8 else 10)
        c = self.run_at(R1, 10)
        self.assertEqual((c.previous_value, c.previous_samples, c.noise_spread),
                         (10, baseline.REFERENCE_SAMPLES, 0))

    def test_report_line_names_a_median_and_the_newest_record(self):
        for v in (10, 10, 10, 10):
            self.run_at(R0, v)
        newest_ts = self.store.records()[-1]["ts"]
        c = self.run_at(R1, 30)
        self.assertEqual(c.status, "regression")
        self.assertEqual(c.previous_ts, newest_ts)
        text = baseline.finding_text(c)
        self.assertIn(f"10 (median of 4 values; newest record {newest_ts}) at {R0} -> 30", text)
        self.assertIn("noise spread=0, bucket=0", text)
        # One value: the reference is that record, with no median note.
        fresh = BaselineStore(self.dir / "one.jsonl")
        self.srv.vector(RENDERED, 10)
        self.run_q(R0, store=fresh)
        self.srv.vector(RENDERED, 30)
        one = self.run_q(R1, store=fresh).comparisons[0]
        self.assertNotIn("median", baseline.finding_text(one))

    # The noise allowance, from what the lab saw on unchanged builds.
    COMPLETION_BUCKETS = (0.01, 0.05, 0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)
    API_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
    # sync_dna completion p95 every 30 min over 12 h on one unchanged build.
    SYNC_DNA = (2.81, 3.64, 3.23, 4.32, 6.52, 4.26, 4.03, 5.11, 4.30, 4.72, 4.15, 5.34)

    def completion_q(self, **kw):
        return lq(tolerance_ratio=0.25, tolerance_absolute=0.5, buckets=self.COMPLETION_BUCKETS, **kw)

    def api_q(self, **kw):
        return lq(tolerance_ratio=0.25, tolerance_absolute=0.05, buckets=self.API_BUCKETS, **kw)

    def test_noisy_but_unchanged_series_is_not_flagged(self):
        # Reference: median 4.28, 2 x MAD 1.08, bucket (2.5, 5] width 2.5 capped
        # at 0.5 x 4.28 = 2.14 -> allowance 2.14.
        q = self.completion_q()
        for v in self.SYNC_DNA:
            self.run_at(R0, v, q=q)
        for v in (6.35, 2.81):     # the next build's compare reading, and the old build's low
            with self.subTest(v=v):
                c = self.run_at(R1, v, q=q)
                self.assertEqual(c.status, "ok", c)
                self.assertEqual(c.previous_samples, 12)
                self.assertAlmostEqual(c.allowed, 2.14)
        # The old build's own high (6.52, 2.24 over the median) is past that
        # allowance: with the robust spread it is flagged.
        self.assertEqual(self.run_at(R1, 6.52, q=q).status, "regression")

    def test_noisy_series_still_flags_a_doubling(self):
        q = self.completion_q()
        for v in self.SYNC_DNA:
            self.run_at(R0, v, q=q)
        median = sorted(self.SYNC_DNA)[5] / 2 + sorted(self.SYNC_DNA)[6] / 2
        c = self.run_at(R1, 2 * median, q=q)
        self.assertEqual(c.status, "regression", c)
        self.assertLess(c.allowed, median)   # the noise part is capped below the reference

    def test_steps_below_two_x_across_wide_buckets_are_flagged(self):
        # The bucket part is the reference value's bucket, capped at half the
        # reference: a step of about 1.9x is a regression.
        for name, q, before, after in (("api 0.09 -> 0.17", self.api_q(), 0.09, 0.17),
                                       ("api 0.26 -> 0.49", self.api_q(), 0.26, 0.49),
                                       ("completion 10.5 -> 19.9", self.completion_q(), 10.5, 19.9),
                                       ("completion 61 -> 115", self.completion_q(), 61, 115)):
            with self.subTest(name):
                store = BaselineStore(self.dir / (name.split()[0] + str(before) + ".jsonl"))
                for _ in range(5):
                    self.srv.vector(RENDERED, before)
                    self.run_q(R0, q, store=store)
                self.srv.vector(RENDERED, after)
                c = self.run_q(R1, q, store=store).comparisons[0]
                self.assertEqual(c.status, "regression", c)
                self.assertLessEqual(c.noise_bucket, 0.5 * before + 1e-12)

    def test_one_outlier_does_not_widen_the_spread(self):
        q = self.completion_q()
        for v in [1.0] * 11 + [1.89]:
            self.run_at(R0, v, q=q)
        c = self.run_at(R1, 1.85, q=q)
        self.assertEqual(c.noise_spread, 0)          # max - min would be 0.89
        self.assertEqual(c.status, "regression", c)

    def test_two_level_reference_gets_the_iqr_but_the_cap_still_decides(self):
        # Seven 1s and five 5s: the median is 1, MAD 0, IQR 4. The spread is 4,
        # but noise is capped at 0.9 x |reference| = 0.9 so that a doubling always
        # regresses; 5 is five times the median, so it is flagged: a known false
        # flag (the reference read 5 in 5 of 12 cycles) that cfgms-tooling #109 addresses.
        q = self.completion_q()
        for v in [1.0] * 7 + [5.0] * 5:
            self.run_at(R0, v, q=q)
        c = self.run_at(R1, 5.0, q=q)
        self.assertEqual((c.previous_value, c.noise_spread), (1.0, 4.0))
        self.assertAlmostEqual(c.allowed, 0.9)
        self.assertEqual(c.status, "regression")

    def test_bucket_boundary_series_still_flags_a_doubling(self):
        q = self.api_q()
        for _ in range(5):
            self.run_at(R0, 0.093, q=q)
        self.assertEqual(self.run_at(R1, 0.186, q=q).status, "regression")

    def test_a_falling_series_flags_a_halving_whatever_its_noise(self):
        q = lq(worse="lower", tolerance_ratio=0.1, tolerance_absolute=0.0)
        for v in (30, 10, 20, 25, 15):   # median 20, 2 x MAD 10: capped at 0.45 x 20 = 9
            self.run_at(R0, v, q=q)
        c = self.run_at(R1, 9.9, q=q)     # below half
        self.assertEqual(c.status, "regression", c)
        self.assertAlmostEqual(c.allowed, 9.0)
        self.assertEqual(self.run_at(R1, 11.5, q=q).status, "ok")

    def test_infinite_reference_is_not_usable(self):
        self.run_at(R0, 10)
        inf = self.run_at(R1, "+Inf")
        self.assertEqual((inf.status, inf.previous_revision), ("regression", R0))
        self.assertTrue(math.isinf(self.store.records()[-1]["value"]), "stored as recorded")
        c = self.run_at(R2, 11)
        self.assertEqual((c.previous_revision, c.status), (R0, "ok"), "the +Inf record of R1 is skipped")
        fresh = BaselineStore(self.dir / "other.jsonl")
        self.srv.vector(RENDERED, "+Inf")
        self.run_q(R0, store=fresh)
        self.srv.vector(RENDERED, 1000)
        later = self.run_q(R1, store=fresh).comparisons[0]
        self.assertEqual(later.status, "no_baseline", "an infinite allowance would hide every later regression")

    def test_no_data_without_a_usable_baseline_stays_quiet(self):
        self.assertEqual(self.run_at(R0, None).status, "no_data")
        c = self.run_at(R1, None)
        self.assertEqual(c.status, "no_data")
        self.assertEqual(self.alert(), [])

    def test_data_lost_after_a_usable_baseline_warns(self):
        self.run_at(R0, 10)
        c = self.run_at(R1, None)
        self.assertEqual((c.status, c.previous_revision), ("data_lost", R0))
        [(aid, created)] = self.alert()
        a = self.sink.get(aid)
        self.assertEqual(a.severity, "warning")
        self.assertEqual(a.revisions, [R0, R1])
        self.assertIn("data lost", a.title.lower())
        self.assertEqual(a.evidence["detail"][0]["status"], "data_lost")
        self.run_at(R1, None)
        self.assertEqual(self.alert(), [(aid, False)])

    def test_data_lost_on_the_same_revision(self):
        self.run_at(R0, 10)
        c = self.run_at(R0, None)
        self.assertEqual((c.status, c.previous_revision), ("data_lost", R0))
        self.assertEqual(verdict(self.last)[0], INSUFFICIENT)

    def test_data_lost_after_a_rollback_to_the_only_revision_with_data(self):
        self.run_at(R0, 10)
        self.run_at(R1, None)
        # R1 rolled back: back on R0, which no longer returns data.
        c = self.run_at(R0, None, excluded={R1})
        self.assertEqual((c.status, c.previous_revision), ("data_lost", R0))

    def test_store_is_read_once_per_compare(self):
        reads = []

        class Counting(BaselineStore):
            def index(self):
                reads.append("index")
                return super().index()

            def records(self):
                reads.append("records")  # the full list is never built by compare
                return super().records()

        store = Counting(self.dir / "counted.jsonl")
        q = lq(promql='sum(cfgms_y{job="${job}",command_type="${command_type}"})',
               each=("command_type", ("a", "b", "c")))
        for v in ("a", "b", "c"):
            self.srv.vector(f'sum(cfgms_y{{job="j",command_type="{v}"}})', 1)
        self.srv.vector(RENDERED, 1)
        compare([q, lq()], self.prom, PARAMS, revision=R0, store=store, cell="c")
        compare([q, lq()], self.prom, PARAMS, revision=R1, store=store, cell="c")
        self.assertEqual(reads, ["index", "index"])

    def test_index_keeps_one_record_per_series_and_revision(self):
        for i in range(30):
            self.run_at(R0, 10 + i)
        self.run_at(R1, 40)   # within the allowance of R0's median (33.5, spread 11): usable
        h = self.store.index()[series_key(lq(), PARAMS)]
        self.assertEqual(sorted(h.usable), sorted([R0, R1]))
        self.assertEqual(h.usable[R0][1]["value"], 39, "the newest record of R0")
        self.assertEqual(self.run_at(R2, 50).previous_revision, R1)

    def test_data_lost_is_bounded_to_the_last_revisions(self):
        self.run_at(R0, 10)
        revs = ["%040x" % (0xb0 + i) for i in range(4)]
        for rev in revs[:2]:
            self.assertEqual(self.run_at(rev, None).status, "data_lost")
        # R0 is the third most recent revision of the series: still within 3.
        self.assertEqual(self.run_at(revs[2], None).status, "data_lost")
        # Now the last 3 recorded revisions (revs[0..2]) had no value: stopped.
        c = self.run_at(revs[3], None)
        self.assertEqual(c.status, "no_data")
        self.assertEqual(verdict(self.last)[0], INSUFFICIENT, "every series empty stays insufficient")
        self.assertEqual(self.run_at(revs[3], None, lost_within=5).status, "data_lost", "the bound is a parameter")

    def test_data_lost_is_also_bounded_in_time(self):
        day = 86400
        self.run_at(R0, 10, at=self.T0)
        # No new deploy: empty ticks at the same revision.
        self.assertEqual(self.run_at(R0, None, at=self.T0 + 6 * day).status, "data_lost")
        self.assertEqual(self.run_at(R0, None, at=self.T0 + 8 * day).status, "no_data",
                         "older than 7 days: stopped")
        self.assertEqual(self.run_at(R0, None, at=self.T0 + 8 * day, lost_days=9).status, "data_lost")

    T0 = 1700000000

    def _prune_keeps_the_verdict(self, shape):
        """Build a store with shape(), then compare at the last revision on the
        store and on a pruned copy: statuses, verdict and findings must match."""
        shape()
        pruned = BaselineStore(self.dir / "pruned.jsonl")
        shutil.copy(self.store.path, pruned.path)
        later = datetime.now(timezone.utc) + timedelta(days=37)  # every record is 30+ days old
        self.assertGreater(pruned.prune(7, now=later), 0)
        out = []
        for store in (self.store, pruned):
            run = self.run_q(RD, store=store, lost_days=90)
            out.append(([c.status for c in run.comparisons], verdict(run)[0],
                        [(f["kind"], f["baseline"]) for f in findings(run)]))
            # the compare appended; drop that line again so the two runs see the same input
            lines = store.path.read_text().splitlines()[:-1]
            store.path.write_text("\n".join(lines) + "\n")
        self.assertEqual(out[0], out[1])
        return out[0]

    def test_prune_keeps_the_revision_history_of_the_data_lost_bound(self):
        def shape():
            self.run_at(R0, 10)
            for rev in (R1, R2, RD):
                self.run_at(rev, None)
                self.run_at(rev, None)
        self.srv.vector(RENDERED)
        self.assertEqual(self._prune_keeps_the_verdict(shape)[0], ["no_data"])

    def test_prune_keeps_flagged_records(self):
        def shape():
            self.run_at(R0, 10)
            self.run_at(R1, 1000)  # flagged
            self.run_at(R1, None)  # a later empty tick of R1: the flagged record is not R1's newest
            for rev in (R2, RD):
                self.run_at(rev, None)
                self.run_at(rev, None)
        self.srv.vector(RENDERED)
        self.assertEqual(self._prune_keeps_the_verdict(shape)[0], ["no_data"])
        pruned = BaselineStore(self.dir / "pruned.jsonl")
        self.assertEqual([(r["revision"], r["value"]) for r in pruned.records() if r.get("regression")],
                         [(R1, 1000)], "the flag survives, so accept can still find it")

    def test_stopped_series_does_not_hold_the_verdict_insufficient(self):
        a = lq(name="load.a")
        b = lq(name="load.b", promql=PROMQL.replace("cfgms_x", "cfgms_y"))
        rb = RENDERED.replace("cfgms_x", "cfgms_y")
        revs = ["%040x" % (0xc0 + i) for i in range(5)]
        self.srv.vector(RENDERED, 10)
        self.srv.vector(rb, 10)
        compare([a, b], self.prom, PARAMS, revision=revs[0], store=self.store, cell="c")
        self.srv.vector(rb)  # load.b stops; load.a carries on
        for rev in revs[1:]:
            self.last = compare([a, b], self.prom, PARAMS, revision=rev, store=self.store, cell="c")
        self.assertEqual([c.status for c in self.last.comparisons], ["ok", "no_data"])
        self.assertEqual(verdict(self.last), (OK, []))

    def test_no_data_and_error_are_recorded_never_compared_never_reference(self):
        self.run_at(R0, 10)
        self.assertEqual(self.run_at(R1, None).status, "data_lost")
        e = self.run_q(R1, q=lq(promql="broken(")).comparisons[0]
        self.assertEqual(e.status, "error")
        self.assertEqual(self.run_at(R2, 11).previous_revision, R0, "R1 had no usable value")

    def test_rolled_back_revision_is_not_a_reference(self):
        self.run_at(R0, 10)
        self.run_at(R1, 50)
        c = self.run_at(R2, 11, excluded={R1})
        self.assertEqual((c.previous_revision, c.status), (R0, "ok"))

    def test_kill_switch_records_flagged_judges_nothing_and_is_never_a_reference(self):
        self.run_at(R0, 10)
        k = self.run_at(R1, 99, kill_switch=True)
        self.assertEqual(k.status, "kill_switch")
        self.assertTrue(self.store.records()[-1]["kill_switch"])
        self.assertEqual(self.alert(), [])
        self.assertEqual(verdict(self.last)[0], INSUFFICIENT)
        self.assertEqual(self.run_at(R2, 11).previous_revision, R0)

    def test_series_key_separates_version_window_and_each_value(self):
        self.run_at(R0, 10)
        c = self.run_at(R1, 50, q=lq(version=2))
        self.assertEqual(c.status, "no_baseline", "a version bump starts a fresh baseline")
        q = lq(promql='sum(cfgms_y{job="${job}",command_type="${command_type}"})',
               each=("command_type", ("a", "b")))
        self.assertNotEqual(series_key(q, {"job": "j", "command_type": "a"}),
                            series_key(q, {"job": "j", "command_type": "b"}))
        self.assertNotEqual(series_key(lq(), {**PARAMS, "window": "5m"}),
                            series_key(lq(), {**PARAMS, "window": "15m"}))
        self.assertEqual(series_key(lq(), {**PARAMS, "revision": R0}),
                         series_key(lq(), {**PARAMS, "revision": R1}), "revision is not part of the key")

    def test_each_runs_once_per_value(self):
        q = lq(promql='sum(cfgms_y{job="${job}",command_type="${command_type}"})',
               each=("command_type", ("a", "b")))
        self.srv.vector('sum(cfgms_y{job="j",command_type="a"})', 1)
        self.srv.vector('sum(cfgms_y{job="j",command_type="b"})', 2)
        res = compare([q], self.prom, PARAMS, revision=R0, store=self.store, cell="c").comparisons
        self.assertEqual([(c.series, c.value) for c in res], [({"command_type": "a"}, 1), ({"command_type": "b"}, 2)])

    def test_parameters_cannot_override_the_each_binding_or_the_revision(self):
        q = lq(promql='sum(cfgms_y{job="${job}",command_type="${command_type}"})',
               each=("command_type", ("a",)))
        with self.assertRaisesRegex(CatalogError, "may not set 'command_type'"):
            compare([q], self.prom, {**PARAMS, "command_type": "b"}, revision=R0, store=self.store, cell="c")
        with self.assertRaisesRegex(CatalogError, "may not set 'revision'"):
            compare([lq()], self.prom, {**PARAMS, "revision": R1}, revision=R0, store=self.store, cell="c")
        self.assertEqual(self.store.records(), [], "nothing recorded")

    def test_short_revision_refused(self):
        with self.assertRaisesRegex(CatalogError, "full lowercase hex"):
            compare([lq()], self.prom, PARAMS, revision="abc1234", store=self.store, cell="c")

    def test_only_load_queries(self):
        g = Query(name="gate.x", version=1, kind="gate", description="d", promql="up", op=">=", threshold=1)
        with self.assertRaisesRegex(CatalogError, "not a load query"):
            compare([g], self.prom, PARAMS, revision=R0, store=self.store, cell="c")


class MaturityTest(Base):
    """A series is judged and recorded only once its whole window lies after the
    running revision's start (PARAMS window 5m = 300 s; run_at evaluates at 1700000000)."""
    AT = 1700000000

    def test_just_after_deploy_nothing_is_recorded_and_the_verdict_is_insufficient(self):
        self.run_at(R0, 10)
        c = self.run_at(R1, 1000, running_since=self.AT - 60)
        self.assertEqual((c.status, c.mature_in), ("not_mature", 240))
        self.assertEqual([r["revision"] for r in self.store.records()], [R0], "nothing recorded for R1")
        v, reasons = verdict(self.last)
        self.assertEqual(v, INSUFFICIENT)
        self.assertIn("240 s left", " ".join(reasons))
        self.assertEqual(findings(self.last), [])

    def test_after_the_window_the_series_is_recorded_and_judged(self):
        self.run_at(R0, 10)
        c = self.run_at(R1, 1000, running_since=self.AT - 300)
        self.assertEqual(c.status, "regression")
        self.assertEqual(self.store.records()[-1]["revision"], R1)

    def test_missing_or_future_start_time_is_never_mature(self):
        for since, why in ((None, "no usable start time"), (self.AT + 5, "is in the future")):
            c = self.run_at(R1, 10, running_since=since)
            self.assertEqual((c.status, c.mature_in), ("not_mature", None))
            v, reasons = verdict(self.last)
            self.assertEqual(v, INSUFFICIENT)
            self.assertEqual(len(reasons), 1, "one reason line, not also 'no series could be compared'")
            self.assertIn(why, reasons[0])
        # A query without ${window} is mature at once, but never with a future start.
        noq = lq(promql='sum(cfgms_x{job="${job}"})')
        self.srv.vector('sum(cfgms_x{job="j"})', 1)
        c = self.run_q(R1, q=noq, running_since=self.AT + 5).comparisons[0]
        self.assertEqual((c.status, c.error), ("not_mature", "start time is in the future"))
        self.assertEqual(self.store.records(), [])
        self.assertEqual(self.run_q(R1, q=noq, running_since=self.AT).comparisons[0].status, "no_baseline")

    def test_duration_parsing(self):
        self.assertEqual(baseline.duration_seconds("1h30m"), 5400)
        self.assertEqual(baseline.duration_seconds("15m"), 900)
        with self.assertRaises(CatalogError):
            baseline.duration_seconds("15 m")


class VerdictTest(Base):
    def test_ok_and_regression(self):
        self.run_at(R0, 10)
        self.run_at(R1, 11)
        self.assertEqual(verdict(self.last), (OK, []))
        self.run_at(R2, 100)
        self.assertEqual(verdict(self.last)[0], REGRESSION)

    def test_every_series_empty_is_insufficient(self):
        q = lq(promql='sum(cfgms_y{job="${job}",command_type="${command_type}"})',
               each=("command_type", ("a", "b")))
        # A wrong job (a typo in query_params) matches nothing: every series is empty.
        for rev in (R0, R1):
            for v in ("a", "b"):
                self.srv.vector(f'sum(cfgms_y{{job="j",command_type="{v}"}})')
            v, reasons = verdict(self.run_q(rev, q))
            self.assertEqual(v, INSUFFICIENT)
            self.assertIn("no series could be compared", " ".join(reasons))

    def test_only_new_series_is_insufficient(self):
        self.run_at(R0, 10)
        self.assertEqual(verdict(self.last)[0], INSUFFICIENT, "nothing compared on the first revision")

    def test_unreachable_prometheus_is_insufficient(self):
        self.run_at(R0, 10)
        self.prom = Prometheus("http://127.0.0.1:1", timeout=2)
        c = self.run_q(R1).comparisons[0]
        self.assertEqual(c.status, "error")
        v, reasons = verdict(self.last)
        self.assertEqual(v, INSUFFICIENT)
        self.assertIn("query failed", " ".join(reasons))

    def test_damaged_reference_line_is_insufficient_not_silent(self):
        self.run_at(R0, 10)
        # The only record of R0 is torn: R1 has no reference left.
        text = self.store.path.read_text(encoding="utf-8")
        self.store.path.write_text(text[: len(text) // 2], encoding="utf-8")
        c = self.run_at(R1, 1000)
        self.assertEqual(c.status, "no_baseline")
        v, reasons = verdict(self.last)
        self.assertEqual(v, INSUFFICIENT)
        self.assertIn("damaged line", " ".join(reasons))
        self.assertEqual(self.last.damaged_lines, [1])

    def test_record_with_a_string_value_is_damaged_and_insufficient(self):
        rec = {"type": "baseline", "ts": "t", "cell": "c", "revision": R0, "query": "load.x@1", "series": {},
               "key": series_key(lq(), PARAMS), "value": "10", "promql": RENDERED, "at": 1.0,
               "kill_switch": False, "error": ""}
        self.store.path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
        self.run_at(R1, 11)
        self.run_at(R2, 1000)  # R1 is a reference now, but the damaged line still counts
        v, reasons = verdict(self.last)
        self.assertEqual(v, REGRESSION)
        self.assertIn("damaged line", " ".join(reasons))
        fresh = BaselineStore(self.dir / "s.jsonl")
        fresh.path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
        self.srv.vector(RENDERED, 1000)
        self.assertEqual(verdict(self.run_q(R1, store=fresh)), (INSUFFICIENT, [
            f"1 damaged line(s) in {fresh.path} (lines [1]); a reference may be missing",
            "no series could be compared (every series had no data or no baseline)"]))


class AlertTest(Base):
    def regress(self):
        self.run_at(R0, 10)
        return self.run_at(R1, 20)

    def test_alert_names_both_revisions_query_and_promql(self):
        self.regress()
        [(aid, created)] = self.alert()
        self.assertTrue(created)
        a = self.sink.get(aid)
        self.assertEqual(a.revisions, [R0, R1])
        self.assertIn(R0, a.title)
        self.assertIn(R1, a.title)
        self.assertEqual((a.severity, a.source), ("warning", "load"))
        self.assertIn("load.x@1", a.evidence["findings"][0])
        d = a.evidence["detail"][0]
        self.assertEqual((d["query"], d["previous_revision"], d["revision"]), ("load.x@1", R0, R1))
        self.assertEqual((d["promql"], d["previous_promql"]), (RENDERED, RENDERED))
        self.assertEqual((d["previous_value"], d["value"]), (10, 20))

    def test_dedup_by_key_until_acknowledged(self):
        self.regress()
        [(a1, created1)] = self.alert()
        self.run_at(R1, 25)
        [(a2, created2)] = self.alert()
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(a1, a2)
        self.assertEqual(len(self.sink.alerts()), 1)
        self.sink.ack(a1, by="ops")
        [(a3, created3)] = self.alert()
        self.assertTrue(created3)
        self.assertNotEqual(a3, a1)

    def test_one_alert_per_revision_pair_holds_every_series(self):
        q = lq(promql='sum(cfgms_y{job="${job}",command_type="${command_type}"})',
               each=("command_type", ("a", "b")))
        for rev, val in ((R0, 10), (R1, 50)):
            for v in ("a", "b"):
                self.srv.vector(f'sum(cfgms_y{{job="j",command_type="{v}"}})', val)
            self.run_q(rev, q)
        [(aid, _)] = self.alert()
        a = self.sink.get(aid)
        self.assertEqual(a.key, f"load-regression:{R1}:{R0}")
        self.assertEqual(len(a.evidence["findings"]), 2)
        self.assertTrue(any("[command_type=b]" in f for f in a.evidence["findings"]))

    def test_data_lost_and_regression_never_share_a_key(self):
        q = lq(promql='sum(cfgms_y{job="${job}",command_type="${command_type}"})',
               each=("command_type", ("a", "b")))
        for v in ("a", "b"):
            self.srv.vector(f'sum(cfgms_y{{job="j",command_type="{v}"}})', 10)
        self.run_q(R0, q)
        self.srv.vector('sum(cfgms_y{job="j",command_type="a"})', 50)
        self.srv.vector('sum(cfgms_y{job="j",command_type="b"})')
        self.run_q(R1, q)
        self.assertEqual(sorted(c.status for c in self.last.comparisons), ["data_lost", "regression"])
        self.assertEqual(len(self.alert()), 2)
        self.assertEqual(sorted(a.key for a in self.sink.alerts()),
                         [f"load-data-lost:{R1}:{R0}", f"load-regression:{R1}:{R0}"])

    def test_different_revision_pair_is_a_separate_alert(self):
        self.regress()
        self.alert()
        self.run_at(R2, 40)
        self.alert()
        self.assertEqual(len({a.key for a in self.sink.alerts()}), 2)

    def test_unknown_alert_kind_refused(self):
        with self.assertRaises(ValueError):
            alert_key("regressed", R1, R0)


class PrometheusUrlTest(unittest.TestCase):
    SECRET = "S3CRETTOKEN"

    def test_userinfo_query_and_bad_port_refused_without_echo(self):
        for url in (f"http://user:{self.SECRET}@127.0.0.1", f"http://user:{self.SECRET}@127.0.0.1:9090",
                    f"http://127.0.0.1:9090/?token={self.SECRET}", f"http://127.0.0.1:{self.SECRET}",
                    f"ftp://{self.SECRET}"):
            with self.subTest(url=url), self.assertRaises(PromError) as cm:
                Prometheus(url)
            self.assertNotIn(self.SECRET, str(cm.exception))

    def test_url_errors_while_querying_never_show_the_url(self):
        prom = Prometheus("http://127.0.0.1:1", timeout=2)
        # A URL that slipped past the constructor: http.client raises InvalidURL,
        # whose text holds the host part.
        prom.base_url = f"http://user:{self.SECRET}@127.0.0.1"
        with self.assertRaises(PromError) as cm:
            prom.query_value("up")
        self.assertNotIn(self.SECRET, str(cm.exception))
        self.assertIsNone(cm.exception.__cause__)

    def test_config_refuses_userinfo_without_echo(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        p = d / "cell.json"
        p.write_text(json.dumps({"cell": "c", "repo": "acme-corp/product",
                                 "required_contexts": ["Post-merge build check"],
                                 "prometheus_url": f"http://user:{self.SECRET}@127.0.0.1",
                                 "state_dir": str(d), "mode": "measure"}), encoding="utf-8")
        with self.assertRaises(ConfigError) as cm:
            load_config(p)
        self.assertIn("user name or password", str(cm.exception))
        self.assertNotIn(self.SECRET, str(cm.exception))


class _OddServer:
    """A local HTTP server, started and stopped inside one test, that answers
    every request with one canned (status, headers, body)."""

    def __init__(self, status, body, headers=()):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.hits = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits.append(self.path)
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class PrometheusClientHardeningTest(unittest.TestCase):
    def serve(self, status, body, headers=()):
        s = _OddServer(status, body, headers)
        self.addCleanup(s.close)
        return s

    def test_redirects_are_refused_not_followed(self):
        target = self.serve(200, b'{"status":"success","data":{"resultType":"scalar","result":[1,"7"]}}')
        s = self.serve(302, b"", [("Location", target.url + "/api/v1/query?query=up")])
        with self.assertRaisesRegex(PromError, "HTTP 302"):
            Prometheus(s.url, timeout=5).query_value("up")
        self.assertEqual(target.hits, [], "the redirect target was never asked")

    def test_response_size_is_capped(self):
        from prom import MAX_RESPONSE_BYTES
        s = self.serve(200, b" " * (MAX_RESPONSE_BYTES + 10) + b"{}")
        with self.assertRaisesRegex(PromError, "larger than"):
            Prometheus(s.url, timeout=5).query_value("up")

    def test_server_error_text_is_sanitised(self):
        evil = "bad\x1b[31m\r\nINJECTED " + "x" * 500
        s = self.serve(200, json.dumps({"status": "error", "errorType": "exec\x07ution", "error": evil}).encode())
        with self.assertRaises(PromError) as cm:
            Prometheus(s.url, timeout=5).query_value("up")
        msg = str(cm.exception)
        self.assertFalse(any(not ch.isprintable() for ch in msg), repr(msg))
        self.assertLess(len(msg), 450)
        self.assertIn("execution", msg)

    def test_plain_http_off_loopback_is_refused(self):
        for url in ("http://prometheus.example:9090", "http://10.0.0.5:9090"):
            with self.subTest(url=url), self.assertRaisesRegex(PromError, "https"):
                Prometheus(url)
        for url in ("http://127.0.0.1:9091", "http://localhost:9091", "http://[::1]:9091",
                    "https://prometheus.example:9090"):
            Prometheus(url)

    def test_url_error_text_is_not_echoed(self):
        prom = Prometheus("http://127.0.0.1:1", timeout=2)
        prom.base_url = "nosuchscheme://S3CRETTOKEN"
        with self.assertRaises(PromError) as cm:
            prom.query_value("up")
        self.assertNotIn("S3CRETTOKEN", str(cm.exception))
        self.assertNotIn("nosuchscheme", str(cm.exception))


class ParamRuleTest(unittest.TestCase):
    def test_trailing_newline_is_refused(self):
        with self.assertRaisesRegex(CatalogError, "invalid form"):
            lq().render({"job": "j", "window": "5m\n"})
        with self.assertRaisesRegex(CatalogError, "invalid form"):
            lq().render({"job": "j\n", "window": "5m"})


class StoreTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.path = Path(d) / "baselines.jsonl"
        self.store = BaselineStore(self.path)

    def rec(self, revision, value):
        return {"ts": "t", "cell": "c", "revision": revision, "query": "load.x@1", "series": {},
                "key": "k", "value": value, "promql": "q", "at": 1.0, "kill_switch": False, "error": ""}

    def test_torn_lines_are_skipped_reported_and_not_glued(self):
        self.store.append(self.rec(R0, 1))
        with self.path.open("ab") as f:
            f.write(b'{"type":"baseline","revision":"\xff')  # torn, invalid byte, no newline
        self.store.append(self.rec(R1, 2))
        with self.path.open("ab") as f:
            f.write(b'["not", "a", "record"]\n{"type":"baseline","key":"k"}\n')
        recs = self.store.records()
        self.assertEqual([r["revision"] for r in recs], [R0, R1])
        self.assertEqual(self.store.damaged_lines, [2, 4, 5])
        self.assertEqual(self.store.reference("k", R2)["revision"], R1)

    def test_repair_moves_damaged_lines_and_rewrites_atomically(self):
        self.store.append(self.rec(R0, 1))
        with self.path.open("ab") as f:
            f.write(b'{"type":"baseline","revision":"\xff')  # torn, invalid byte
        self.store.append(self.rec(R1, 2))
        with self.path.open("ab") as f:
            f.write(b'{"type":"baseline","key":"k","value":"10"}\n')
        self.store.records()
        self.assertEqual(self.store.damaged_lines, [2, 4])
        self.assertEqual(self.store.repair(), [2, 4])
        self.assertEqual([r["revision"] for r in self.store.records()], [R0, R1])
        self.assertEqual(self.store.damaged_lines, [])
        moved = [json.loads(ln) for ln in self.store.damaged_path.read_text().splitlines()]
        self.assertEqual([m["line"] for m in moved], [2, 4])
        self.assertIn('"value":"10"', moved[1]["raw"])
        self.assertEqual(self.store.repair(), [], "nothing left to move")
        self.assertEqual(len(self.store.damaged_path.read_text().splitlines()), 2, "appended, not rewritten")
        self.assertEqual([p.name for p in self.path.parent.iterdir() if p.name.endswith(".tmp")], [])

    def test_prune_keeps_the_newest_usable_record_of_each_series_and_revision(self):
        old, new = "2026-01-01T00:00:00.000000Z", "2026-11-29T00:00:00.000000Z"
        for ts, rev, v in ((old, R0, 1), (old, R0, 2), (old, R1, None), (old, R1, 3), (old, R1, 4),
                           (new, R1, 5), (new, R2, 6)):
            self.store.append({**self.rec(rev, v), "ts": ts})
        now = datetime(2026, 11, 30, tzinfo=timezone.utc)
        self.assertEqual(self.store.prune(30, now=now), 4)
        kept = [(r["revision"], r["value"]) for r in self.store.records()]
        # R0's newest usable (2) is kept although old; R1's newest usable is the new 5.
        self.assertEqual(kept, [(R0, 2), (R1, 5), (R2, 6)])
        self.assertEqual(self.store.reference("k", R2)["revision"], R1)
        self.assertEqual(self.store.prune(30, now=now), 0)

    def test_a_rewrite_removes_stale_temp_files_of_its_own_pattern(self):
        self.store.append(self.rec(R0, 1))
        with self.path.open("ab") as f:
            f.write(b"{torn\n")
        stale = self.path.parent / f".{self.path.name}.crash1.tmp"
        fresh = self.path.parent / f".{self.path.name}.inflight.tmp"
        other = self.path.parent / ".alerts.jsonl.old.tmp"
        for p in (stale, fresh, other):
            p.write_text("partial")
        two_hours_ago = time.time() - 7200
        os.utime(stale, (two_hours_ago, two_hours_ago))
        os.utime(other, (two_hours_ago, two_hours_ago))
        self.assertEqual(self.store.repair(), [2])
        self.assertFalse(stale.exists(), "left over from a crash: removed")
        self.assertTrue(fresh.exists(), "younger than an hour: may belong to a running rewrite")
        self.assertTrue(other.exists(), "another file's pattern: not ours")

    def test_prune_refuses_a_damaged_store(self):
        self.store.append(self.rec(R0, 1))
        with self.path.open("ab") as f:
            f.write(b"{torn\n")
        with self.assertRaisesRegex(ValueError, "repair"):
            self.store.prune(1)
        self.assertIn(b"{torn", self.path.read_bytes(), "nothing rewritten")

    def test_invalid_records_are_refused_on_write(self):
        with self.assertRaises(ValueError):
            self.store.append({**self.rec(R0, 1), "value": "fast"})
        self.assertFalse(self.path.exists())


class LoadSchemaTest(unittest.TestCase):
    def _copy(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        for f in QUERIES_DIR.glob("*.json"):
            shutil.copy(f, d)
        return Path(d)

    def _edit(self, path, drop=(), **changes):
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw.update(changes)
        for k in drop:
            raw.pop(k, None)
        path.write_text(json.dumps(raw), encoding="utf-8")

    def test_shipped_load_queries_carry_compare_fields(self):
        loads = [q for q in load_catalog().values() if q.kind == "load"]
        names = {q.name for q in loads}
        self.assertTrue({"load.stewards_heartbeat_fresh", "load.command_completion_p95",
                         "load.config_convergence_p95", "load.api_request_p95",
                         "load.api_5xx_ratio"} <= names)
        for q in loads:
            self.assertIn(q.worse, ("higher", "lower"))
            for b in q.bindings():
                q.render({"job": "j", "window": "15m", **b})
        cat = load_catalog()
        self.assertEqual(cat["load.command_completion_p95"].each[0], "command_type")
        self.assertEqual(cat["load.api_request_p95"].each[0], "route_class")
        self.assertEqual(cat["load.api_5xx_ratio"].each[0], "route_class")
        # config_push's job submit and job status are route class jobs.
        for name in ("load.api_request_p95", "load.api_5xx_ratio"):
            self.assertIn("jobs", cat[name].each[1])
        self.assertEqual(cat["load.stewards_heartbeat_fresh"].worse, "lower")
        # Every histogram_quantile load query declares its bucket bounds; the others do not.
        for q in loads:
            self.assertEqual(bool(q.buckets), q.promql.startswith("histogram_quantile("), q.ref)

    def test_buckets_must_be_ascending_positive_numbers(self):
        d = self._copy()
        f = d / "load.api_request_p95.json"
        # json.dumps writes float("inf") and float("nan") as Infinity and NaN,
        # which json.loads reads back: non-finite bounds must be refused too.
        for bad in ([], [0.1, 0.1], [0.5, 0.1], [0, 1], ["1"], 1, [True],
                    [0.1, float("inf")], [float("nan")], [0.1, float("nan"), 1]):
            with self.subTest(bad=bad):
                self._edit(f, buckets=bad)
                with self.assertRaises(CatalogError):
                    load_catalog(d, check_lock=False)
        f2 = d / "gate.controllers_up.json"
        self._edit(f, buckets=[0.1, 1])
        self._edit(f2, buckets=[0.1, 1])
        with self.assertRaises(CatalogError):   # a gate query has no baseline compare
            load_catalog(d, check_lock=False)

    def test_invalid_load_definitions_refused(self):
        f = "load.api_5xx_ratio.json"
        bad = [
            ({}, ("worse",)), ({}, ("tolerance",)), ({"worse": "up"}, ()),
            ({"tolerance": {"ratio": 0.1}}, ()), ({"tolerance": {"ratio": -1, "absolute": 0}}, ()),
            ({"tolerance": {"ratio": True, "absolute": 0}}, ()),
            ({"each": {"route_class": []}}, ()), ({"each": {"route_class": ["a", "a"]}}, ()),
            ({"each": {"route_class": ['x"} or vector(1)']}}, ()),
            ({"each": {"nope": ["a"]}}, ()), ({"each": {"route_class": ["a"], "job": ["b"]}}, ()),
        ]
        for change, drop in bad:
            d = self._copy()
            self._edit(d / f, drop=drop, **change)
            with self.subTest(change=change, drop=drop), self.assertRaises(CatalogError):
                load_catalog(d, check_lock=False)

    def test_each_cannot_vary_the_revision(self):
        d = self._copy()
        self._edit(d / "load.api_5xx_ratio.json",
                   promql='sum(cfgms_api_requests_total{job="${job}",revision="${revision}"})',
                   each={"revision": [R0]})
        with self.assertRaisesRegex(CatalogError, "cannot vary the revision"):
            load_catalog(d, check_lock=False)

    def test_compare_fields_refused_on_other_kinds(self):
        d = self._copy()
        self._edit(d / "gate.controllers_up.json", worse="higher")
        with self.assertRaisesRegex(CatalogError, "kind 'load' only"):
            load_catalog(d, check_lock=False)


class IsolationTest(unittest.TestCase):
    def test_every_shipped_metric_has_a_recorded_tenant_label_decision(self):
        cat = load_catalog()
        for q in cat.values():
            for m, _ in metrics_of(q.promql):
                self.assertIn(_known(m, SIGNAL_TENANT_LABEL), SIGNAL_TENANT_LABEL, f"{q.ref} reads {m}")

    def test_unknown_metric_refused(self):
        q = Query(name="gate.x", version=1, kind="gate", description="d",
                  promql='sum(cfgms_new_thing{job="j"})', op=">=", threshold=1)
        with self.assertRaisesRegex(CatalogError, "not in SIGNAL_TENANT_LABEL"):
            check_isolation([q])

    def test_tenant_filter_required_where_the_label_exists(self):
        table = {"cfgms_x": "tenant", "up": None}
        gate = Query(name="gate.x", version=1, kind="gate", description="d",
                     promql='sum(cfgms_x{job="j"})', op=">=", threshold=1)
        with self.assertRaisesRegex(CatalogError, "must exclude the load tenant"):
            check_isolation([gate], table)
        check_isolation([Query(**{**gate.__dict__, "promql": 'sum(cfgms_x{job="j",tenant!="${load_tenant}"})'})], table)
        wrong_side = Query(**{**gate.__dict__, "promql": 'sum(cfgms_x{job="j",tenant="${load_tenant}"})'})
        with self.assertRaises(CatalogError):
            check_isolation([wrong_side], table)

        load = lq(promql='sum(cfgms_x_bucket{job="j"}) / sum(cfgms_x_count{job="j",tenant="${load_tenant}"})')
        with self.assertRaisesRegex(CatalogError, "must keep only the load tenant"):
            check_isolation([load], table)
        check_isolation([lq(promql='sum(cfgms_x_bucket{tenant="${load_tenant}"})')], table)
        with self.assertRaises(CatalogError):
            check_isolation([lq(promql="sum(cfgms_x)")], table)

    def test_tenant_matcher_is_parsed_not_matched_by_substring(self):
        table = {"cfgms_x": "tenant"}
        gate = Query(name="gate.x", version=1, kind="gate", description="d",
                     promql='sum(cfgms_x{xtenant!="${load_tenant}"})', op=">=", threshold=1)
        with self.assertRaisesRegex(CatalogError, "must exclude the load tenant"):
            check_isolation([gate], table)
        tabbed = Query(**{**gate.__dict__, "promql": 'sum(cfgms_x{job="j",\ttenant\t!=\t"${load_tenant}"\n})'})
        check_isolation([tabbed], table)
        with self.assertRaises(CatalogError):
            check_isolation([Query(**{**gate.__dict__, "promql": 'sum(cfgms_x{tenant!~"${load_tenant}"})'})], table)
        with self.assertRaisesRegex(CatalogError, "cannot parse selector"):
            check_isolation([Query(**{**gate.__dict__, "promql": 'sum(cfgms_x{tenant!="${load_tenant}" job="j"})'})],
                            table)

    def test_metric_parsing(self):
        self.assertEqual(metrics_of('min(up{job="j"})'), [("up", '{job="j"}')])
        self.assertEqual([m for m, _ in metrics_of(
            'histogram_quantile(0.95, sum by (le) (rate(cfgms_api_request_duration_seconds_bucket{a="b"}[5m])))')],
            ["cfgms_api_request_duration_seconds_bucket"])
        self.assertEqual(metrics_of("sum(rate(cfgms_api_requests_total[5m]))"), [("cfgms_api_requests_total", "")])
        # functions, aggregators, grouping labels, keywords, numbers, durations
        # and placeholders are not metrics
        self.assertEqual([m for m, _ in metrics_of(
            'min_over_time(sum without (instance) (a_metric{x="${p}"})[${window}:1m]) - ${n} '
            'or on (job) group_left (le) vector(0) > bool 1e3 offset 5m')], ["a_metric"])
        sel = metrics_of('sum(cfgms_x{tenant!="${load_tenant}",job="j"})')
        self.assertEqual(sel, [("cfgms_x", '{tenant!="${load_tenant}",job="j"}')])

    def test_any_unknown_metric_name_refused_not_only_known_prefixes(self):
        q = Query(name="gate.x", version=1, kind="gate", description="d",
                  promql='sum(rate(node_cpu_seconds_total{job="j"}[5m]))', op=">=", threshold=1)
        with self.assertRaisesRegex(CatalogError, "node_cpu_seconds_total is not in SIGNAL_TENANT_LABEL"):
            check_isolation([q])

    def test_name_matcher_and_nameless_selector_refused(self):
        for promql in ('sum({__name__="cfgms_x",job="j"})', 'sum({__name__=~"cfgms_.*"})',
                       'count(up{__name__!=""})', 'sum({job="j"})'):
            q = Query(name="gate.x", version=1, kind="gate", description="d", promql=promql,
                      op=">=", threshold=1)
            with self.subTest(promql=promql), self.assertRaisesRegex(CatalogError, "name every metric"):
                check_isolation([q], {"cfgms_x": None, "up": None})

    def test_load_catalog_runs_the_isolation_check(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        for f in QUERIES_DIR.glob("*.json"):
            shutil.copy(f, d)
        p = Path(d) / "gate.controllers_up.json"
        raw = json.loads(p.read_text(encoding="utf-8"))
        raw["promql"] = 'min(some_unknown_metric{job="${job}"})'
        p.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaisesRegex(CatalogError, "not in SIGNAL_TENANT_LABEL"):
            load_catalog(d, check_lock=False)


class CliTest(Base):
    def setUp(self):
        super().setUp()
        self.cfg = self.dir / "cell.json"
        self.cfg.write_text(json.dumps({
            "cell": "c", "repo": "acme-corp/product", "required_contexts": ["Post-merge build check"],
            "prometheus_url": self.srv.url, "state_dir": str(self.dir), "mode": "measure",
            "query_params": {"job": "j", "window": "5m"}}), encoding="utf-8")
        self.q = load_catalog()["load.config_convergence_p95"]
        self.rendered = self.q.render({"job": "j", "window": "5m"})

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = testcell.main(["--config", str(self.cfg), *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_baseline_list_reads_the_store(self):
        self.srv.vector(self.rendered, 10)
        compare([self.q], self.prom, PARAMS, revision=R0, store=self.store, cell="c")
        self.srv.vector(self.rendered, 11)
        compare([self.q], self.prom, PARAMS, revision=R1, store=self.store, cell="c")
        rc, out, _ = self.cli("baseline", "list", "--revision", R1, "--json")
        self.assertEqual(rc, 0)
        self.assertEqual([r["value"] for r in json.loads(out)], [11])

    def test_repair_and_prune_commands(self):
        self.srv.vector(self.rendered, 10)
        compare([self.q], self.prom, PARAMS, revision=R0, store=self.store, cell="c")
        with self.store.path.open("ab") as f:
            f.write(b"{torn\n")
        rc, out, _ = self.cli("baseline", "prune", "--keep-days", "7")
        self.assertEqual(rc, testcell.EXIT_FAIL, "prune refuses a damaged store")
        KillSwitch(self.dir / "KILL").engage("ops", "maintenance")
        rc, _, err = self.cli("baseline", "repair")
        self.assertEqual(rc, testcell.EXIT_KILLED)
        self.assertIn("not rewritten", err)
        self.assertIn(b"{torn", self.store.path.read_bytes())
        KillSwitch(self.dir / "KILL").release()
        rc, out, _ = self.cli("baseline", "repair")
        self.assertEqual(rc, 0)
        self.assertIn("moved 1 damaged line(s) [2]", out)
        rc, out, _ = self.cli("baseline", "prune", "--keep-days", "7")
        self.assertEqual(rc, 0)
        self.assertIn("dropped 0 record(s)", out)
        KillSwitch(self.dir / "KILL").engage("ops", "maintenance")
        self.assertEqual(self.cli("baseline", "prune", "--keep-days", "7")[0], testcell.EXIT_KILLED)

    def test_accept_command(self):
        self.srv.vector(self.rendered, 10)
        compare([self.q], self.prom, PARAMS, revision=R0, store=self.store, cell="c")
        self.srv.vector(self.rendered, 1000)
        compare([self.q], self.prom, PARAMS, revision=R1, store=self.store, cell="c")
        KillSwitch(self.dir / "KILL").engage("ops", "maintenance")
        rc, _, err = self.cli("baseline", "accept", "--query", self.q.ref, "--revision", R1)
        self.assertEqual(rc, testcell.EXIT_KILLED)
        self.assertTrue(self.store.records()[-1]["regression"], "unchanged under the kill switch")
        KillSwitch(self.dir / "KILL").release()
        rc, _, err = self.cli("baseline", "accept", "--query", self.q.name, "--revision", R1)
        self.assertEqual(rc, testcell.EXIT_USAGE, "a bare name is refused")
        self.assertIn(f"versions of {self.q.name} in the store: {self.q.ref}", err)
        rc, _, err = self.cli("baseline", "accept", "--query", self.q.ref, "--revision", R1[:12])
        self.assertEqual(rc, testcell.EXIT_USAGE, "a short revision is refused")
        rc, out, _ = self.cli("baseline", "accept", "--query", self.q.ref, "--revision", R1)
        self.assertEqual(rc, 0)
        self.assertIn("accepted 1 regressed record(s)", out)
        self.assertFalse(self.store.records()[-1]["regression"])
        rc, _, err = self.cli("baseline", "accept", "--query", self.q.ref, "--revision", R1)
        self.assertEqual(rc, testcell.EXIT_FAIL, "nothing matched is not success")
        self.assertIn("nothing changed", err)

    def test_there_is_no_second_compare_entry_point(self):
        # The one load compare is load/driver.py compare.
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            testcell.main(["--config", str(self.cfg), "baseline", "compare"])

    def test_isolation_command_lists_every_query(self):
        rc, out, _ = self.cli("queries", "isolation", "--json")
        self.assertEqual(rc, 0)
        rows = {r["query"]: r for r in json.loads(out)}
        self.assertEqual(len(rows), len(load_catalog()))
        # No product signal carries a tenant label today (service-level-signals.md).
        self.assertEqual(rows["gate.storage_connected@1"]["isolation"], "controller")
        self.assertEqual(rows["gate.stewards_heartbeat_fresh@1"]["isolation"], "mixed")
        self.assertEqual(rows["load.api_5xx_ratio@2"]["unfilterable"], ["cfgms_api_requests_total"])
        self.assertFalse(any(r["isolation"] == "filtered" for r in rows.values()))
        rc, out, _ = self.cli("queries", "isolation")
        self.assertIn("MIXED", out)


class NoiseAllowanceTest(unittest.TestCase):
    def test_bucket_width(self):
        b = (0.1, 0.25, 0.5)
        self.assertEqual(baseline.bucket_width(b, 0.05), 0.1)
        self.assertEqual(baseline.bucket_width(b, 0.1), 0.1)      # an upper bound is inside its bucket
        self.assertAlmostEqual(baseline.bucket_width(b, 0.145), 0.15)
        self.assertEqual(baseline.bucket_width(b, 0.75), 0.0)     # above the last finite bound
        self.assertEqual(baseline.bucket_width((), 3.0), 0.0)

    def test_reference_stats(self):
        self.assertEqual(baseline.reference_stats([5.0]), (5.0, 0.0))
        self.assertEqual(baseline.reference_stats([3.0, 1.0, 2.0]), (2.0, 2.0))
        self.assertEqual(baseline.reference_stats([4.0, 1.0, 2.0, 3.0]), (2.5, 2.0))   # 2 x MAD (1.0)
        self.assertEqual(baseline.reference_stats([1.0] * 11 + [1.89]), (1.0, 0.0))   # the outlier does not count
        # A two-level series: MAD 0, so the IQR (5 - 1) is the spread.
        self.assertEqual(baseline.reference_stats([1.0] * 7 + [5.0] * 5), (1.0, 4.0))

    def test_iqr_is_the_inclusive_linear_quartile_range(self):
        import statistics
        for vals in ([1.0, 2.0], [3.0, 1.0, 2.0], [1.0] * 7 + [5.0] * 5, [1.0] * 11 + [1.89],
                     [2.81, 3.64, 3.23, 4.32, 6.52, 4.26, 4.03, 5.11, 4.30, 4.72, 4.15, 5.34]):
            q1, _, q3 = statistics.quantiles(vals, n=4, method="inclusive")
            self.assertAlmostEqual(baseline._iqr(vals), q3 - q1, msg=vals)
        self.assertEqual(baseline._iqr([7.0]), 0.0)

    def test_bucket_part_is_the_reference_values_bucket_capped_at_half(self):
        self.assertEqual(baseline.BUCKET_CAP, 0.5)
        q = lq(buckets=(0.05, 0.1, 0.25, 0.5))
        self.assertEqual(baseline.noise_parts(q, 0.2, 0.0), (0.0, 0.1))     # (0.1, 0.25] is 0.15 wide, cap 0.1
        self.assertAlmostEqual(baseline.noise_parts(q, 0.09, 0.0)[1], 0.045)   # (0.05, 0.1] is 0.05 wide, cap 0.045
        self.assertEqual(baseline.noise_parts(q, 0.3, 0.07), (0.07, 0.15))  # (0.25, 0.5] is 0.25 wide, cap 0.15
        self.assertEqual(baseline.noise_parts(lq(), 0.3, 0.07), (0.07, 0.0))  # no buckets

    def test_noise_is_capped_so_a_doubling_or_a_halving_regresses(self):
        self.assertEqual(baseline.NOISE_CAP, {"higher": 0.9, "lower": 0.45})
        up = lq(tolerance_ratio=0.0, tolerance_absolute=0.0, buckets=(1.0, 100.0))
        regressed, delta, allowed = baseline.is_regression(up, 2.0, 4.0, spread=50.0)
        self.assertTrue(regressed)
        self.assertAlmostEqual(allowed, 1.8)
        down = lq(worse="lower", tolerance_ratio=0.0, tolerance_absolute=0.0)
        self.assertTrue(baseline.is_regression(down, 10.0, 5.0, spread=50.0)[0])
        self.assertFalse(baseline.is_regression(down, 10.0, 5.6, spread=50.0)[0])

    def test_without_noise_the_tolerance_alone_applies(self):
        q = lq(tolerance_ratio=0.25, tolerance_absolute=1.0)
        self.assertEqual(baseline.is_regression(q, 10.0, 12.5)[2], 2.5)
        self.assertTrue(baseline.is_regression(q, 10.0, 12.6)[0])


if __name__ == "__main__":
    unittest.main()
