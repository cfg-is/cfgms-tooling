#!/usr/bin/env python3
"""The size limit of the validator's shared go-build cache
(validator.trim_shared, safefs.trim_oldest, runindex.gc).

Every test works in a temporary folder with small limits; nothing reads or
writes the real ~/.cache/cfgms-validator. Modification times are set with
os.utime.

Run: python3 scripts/tests/test-validator-cache-size.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib  # noqa: E402,F401  (puts scripts/fsm on sys.path)

import runindex  # noqa: E402
import safefs  # noqa: E402
import validator  # noqa: E402

HOUR = 3600
DEFAULT = 60 * 1024 ** 3


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="vcs-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.now = 1_800_000_000

    def put(self, path, hours_ago, size=1000):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        t = self.now - hours_ago * HOUR
        os.utime(path, (t, t))
        return path

    def gen(self, name="20261201-aaaaaaaaaaaa"):
        g = self.root / "shared" / name
        (g / "go-build").mkdir(parents=True)
        (g / ".last-used").write_text(str(self.now))
        os.utime(g / ".last-used", (self.now, self.now))
        return g

    def names(self, d):
        return sorted(str(p.relative_to(d)) for p in Path(d).rglob("*") if p.is_file() and not p.is_symlink())


class KeepHours(Base):
    def test_an_idle_generation_goes_after_three_hours_by_default(self):
        self.assertEqual(validator.SHARED_KEEP_HOURS, 3.0)
        for name, idle in (("20261201-aaaaaaaaaaaa", 2.9), ("20261201-bbbbbbbbbbbb", 3.1)):
            t = self.now - idle * HOUR
            os.utime(self.gen(name) / ".last-used", (t, t))
        self.assertEqual([n for n, _ in validator.prune_shared(now=self.now, root=self.root)],
                         ["20261201-bbbbbbbbbbbb"])
        self.assertTrue((self.root / "shared" / "20261201-aaaaaaaaaaaa").is_dir())

    def test_a_longer_validator_timeout_keeps_a_generation_longer(self):
        for name in ("CFGMS_FSM_VALIDATE_TIMEOUT_MIN", "CFGMS_PR_VALIDATE_TIMEOUT_MIN"):
            env = {k: v for k, v in os.environ.items() if not k.startswith("CFGMS_")}
            env[name] = "120"
            out = subprocess.run([sys.executable, "-c", "import validator; print(validator.SHARED_KEEP_HOURS)"],
                                 env=env, cwd=os.path.dirname(validator.__file__), capture_output=True,
                                 text=True, check=True).stdout
            self.assertEqual(out.strip(), "4.5", name)


class TrimOldest(Base):
    def test_over_limit_deletes_oldest_first_and_stops_at_target(self):
        d = self.root / "c"
        for i in range(1, 7):  # f1 oldest (10 h) .. f6 newest (5 h), 1000 bytes each
            self.put(d / "ab" / f"f{i}", 11 - i)
        before, after, errors = safefs.trim_oldest(d, 4000, now=self.now)
        self.assertEqual((before, after, errors), (6000, 3000, []))
        self.assertEqual(self.names(d), ["ab/f4", "ab/f5", "ab/f6"])

    def test_at_or_under_the_limit_deletes_nothing(self):
        d = self.root / "c"
        for i in range(3):
            self.put(d / f"f{i}", 20 + i)
        self.assertEqual(safefs.trim_oldest(d, 3000, now=self.now), (3000, 3000, []))
        self.assertEqual(len(self.names(d)), 3)

    def test_recent_files_stay_even_when_over_the_limit(self):
        d = self.root / "c"
        self.put(d / "old", 3)
        for i in range(3):
            self.put(d / f"n{i}", 1)
        self.put(d / "edge", 1.9)
        safefs.trim_oldest(d, 1000, now=self.now)
        self.assertEqual(self.names(d), ["edge", "n0", "n1", "n2"])

    def test_a_file_just_over_two_hours_old_goes(self):
        d = self.root / "c"
        self.put(d / "a", 2.01)
        self.put(d / "b", 2.02)
        safefs.trim_oldest(d, 1500, now=self.now)
        self.assertEqual(self.names(d), ["a"])

    def test_zero_limit_is_off(self):
        d = self.root / "c"
        self.put(d / "a", 30)
        self.assertEqual(safefs.trim_oldest(d, 0, now=self.now), (1000, 1000, []))
        self.assertEqual(self.names(d), ["a"])

    def test_dry_run_deletes_nothing_and_reports_the_bytes(self):
        d = self.root / "c"
        for i in range(4):
            self.put(d / f"f{i}", 10 + i)
        before, after, _ = safefs.trim_oldest(d, 2000, now=self.now, dry_run=True)
        self.assertEqual((before, after), (4000, 1000))
        self.assertEqual(len(self.names(d)), 4)

    def test_a_symlink_is_never_followed_or_counted(self):
        outside = self.root / "outside"
        keep = self.put(outside / "big" / "f", 50, 5000)
        d = self.root / "c"
        self.put(d / "a", 40)
        self.put(d / "b", 30)
        os.symlink(outside, d / "dirlink")
        os.symlink(keep, d / "filelink")
        before, after, errors = safefs.trim_oldest(d, 1500, now=self.now)
        self.assertEqual((before, after, errors), (2000, 1000, []))
        self.assertEqual(self.names(outside), ["big/f"])
        self.assertTrue(os.path.islink(d / "dirlink"))
        self.assertTrue(os.path.islink(d / "filelink"))
        self.assertEqual(self.names(d), ["b"])

    def test_a_symlink_as_the_cache_dir_itself_is_refused(self):
        outside = self.root / "outside"
        self.put(outside / "f", 50, 5000)
        link = self.root / "link"
        os.symlink(outside, link)
        _b, _a, errors = safefs.trim_oldest(link, 1000, now=self.now)
        self.assertTrue(errors)
        self.assertEqual(self.names(outside), ["f"])

    def test_a_dir_swapped_for_a_link_after_the_scan_is_not_followed(self):
        outside = self.root / "outside"
        victim = self.put(outside / "f", 50)
        d = self.root / "c"
        self.put(d / "sub" / "f", 50)
        self.put(d / "z", 40)
        real = safefs._unlink_old
        swapped = []

        def swap(root_fd, parts, cutoff):
            # the candidate swaps `sub` for a link between the scan and the delete
            if not swapped:
                swapped.append(1)
                shutil.rmtree(d / "sub")
                os.symlink(outside, d / "sub")
            return real(root_fd, parts, cutoff)

        with mock.patch.object(safefs, "_unlink_old", swap):
            _b, _a, errors = safefs.trim_oldest(d, 500, now=self.now)
        self.assertTrue(swapped)
        self.assertTrue(victim.exists())
        self.assertTrue(errors)

    def test_a_file_that_becomes_recent_after_the_scan_stays(self):
        d = self.root / "c"
        a = self.put(d / "a", 30)
        self.put(d / "b", 20)
        self.put(d / "c", 10)
        real = safefs._scan_files

        def scan_then_use(dfd, parts, out, errors):
            real(dfd, parts, out, errors)
            if not parts:  # the build looks `a` up right after the listing
                os.utime(a, (self.now, self.now))

        with mock.patch.object(safefs, "_scan_files", scan_then_use):
            _b, after, _e = safefs.trim_oldest(d, 1500, now=self.now)
        self.assertTrue(a.exists())
        self.assertEqual(self.names(d), ["a"])
        self.assertEqual(after, 1000)

    def test_a_failing_delete_is_reported_not_raised(self):
        d = self.root / "c"
        for i in range(4):
            self.put(d / f"f{i}", 10 + i)
        with mock.patch.object(safefs.os, "unlink", side_effect=PermissionError(13, "denied")):
            before, after, errors = safefs.trim_oldest(d, 1000, now=self.now)
        self.assertEqual(before, after)
        self.assertTrue(errors)

    def test_a_missing_dir_is_not_an_error_that_raises(self):
        self.assertEqual(safefs.trim_oldest(self.root / "none", 1000, now=self.now)[:2], (0, 0))


class SharedLimit(Base):
    def setUp(self):
        super().setUp()
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        os.environ.pop("CFGMS_VALIDATOR_SHARED_MAX_GB", None)

    def test_default_is_60_gb(self):
        self.assertEqual(validator.shared_max_bytes(), DEFAULT)

    def test_env_sets_whole_gb_and_zero_is_off(self):
        os.environ["CFGMS_VALIDATOR_SHARED_MAX_GB"] = "2"
        self.assertEqual(validator.shared_max_bytes(), 2 * 1024 ** 3)
        os.environ["CFGMS_VALIDATOR_SHARED_MAX_GB"] = "0"
        self.assertEqual(validator.shared_max_bytes(), 0)

    def test_a_bad_value_falls_back_to_the_default(self):
        for bad in ("", "abc", "-5", "1.5", "5 ", "1;rm -rf /"):
            os.environ["CFGMS_VALIDATOR_SHARED_MAX_GB"] = bad
            self.assertEqual(validator.shared_max_bytes(), DEFAULT, repr(bad))

    def test_trim_shared_trims_every_generation_go_build_only(self):
        g1, g2 = self.gen("20261201-aaaaaaaaaaaa"), self.gen("20261202-bbbbbbbbbbbb")
        for g in (g1, g2):
            for i in range(4):
                self.put(g / "go-build" / f"f{i}", 10 + i)
            self.put(g / "staticcheck" / "s", 30, 5000)
        got = validator.trim_shared(now=self.now, root=self.root, limit=2000)
        self.assertEqual(sorted(got), sorted([(g1.name, 3000), (g2.name, 3000)]))
        for g in (g1, g2):
            self.assertEqual(self.names(g / "go-build"), ["f0"])
            self.assertEqual(self.names(g / "staticcheck"), ["s"])

    def test_limit_zero_trims_nothing(self):
        g = self.gen()
        self.put(g / "go-build" / "a", 30)
        self.assertEqual(validator.trim_shared(now=self.now, root=self.root, limit=0), [])
        self.assertEqual(self.names(g / "go-build"), ["a"])

    def test_dry_run_reports_and_keeps_files(self):
        g = self.gen()
        for i in range(4):
            self.put(g / "go-build" / f"f{i}", 10 + i)
        got = validator.trim_shared(now=self.now, root=self.root, limit=2000, dry_run=True)
        self.assertEqual(got, [(g.name, 3000)])
        self.assertEqual(len(self.names(g / "go-build")), 4)

    def test_symlinks_in_shared_are_not_followed(self):
        outside = self.root / "outside"
        self.put(outside / "go-build" / "f", 50, 5000)
        (self.root / "shared").mkdir()
        os.symlink(outside, self.root / "shared" / "20261201-cccccccccccc")
        g = self.gen()
        shutil.rmtree(g / "go-build")
        os.symlink(outside / "go-build", g / "go-build")
        self.assertEqual(validator.trim_shared(now=self.now, root=self.root, limit=1000), [])
        self.assertEqual(self.names(outside), ["go-build/f"])


class InGc(Base):
    def setUp(self):
        super().setUp()
        self.runs = self.root / "runs"
        self.runs.mkdir()
        self._env = mock.patch.dict(os.environ, {"CFGMS_VALIDATOR_SHARED_MAX_GB": "0"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def gc(self, **kw):
        return runindex.gc(self.runs, now=self.now, trust_base=self.root / "trust",
                           validator_root=self.root, **kw)

    def test_gc_trims_and_reports_in_the_cleaned_line_style(self):
        g = self.gen()
        for i in range(4):
            self.put(g / "go-build" / f"f{i}", 10 + i)
        with mock.patch.object(validator, "shared_max_bytes", return_value=2000):
            lines = self.gc()
        self.assertIn(f"CLEANED:validator-shared-size:{g.name}:3000", lines)
        self.assertEqual(self.names(g / "go-build"), ["f0"])

    def test_gc_dry_run_keeps_the_files(self):
        g = self.gen()
        for i in range(4):
            self.put(g / "go-build" / f"f{i}", 10 + i)
        with mock.patch.object(validator, "shared_max_bytes", return_value=2000):
            lines = self.gc(dry_run=True)
        self.assertIn(f"CLEANED:validator-shared-size:{g.name}:3000", lines)
        self.assertEqual(len(self.names(g / "go-build")), 4)

    def test_gc_with_the_limit_off_reports_nothing(self):
        g = self.gen()
        self.put(g / "go-build" / "a", 30)
        self.assertEqual([l for l in self.gc() if "validator-shared-size" in l], [])

    def test_a_trim_failure_never_fails_cleanup(self):
        g = self.gen()
        self.put(g / "go-build" / "a", 30)
        with mock.patch.object(validator, "shared_max_bytes", return_value=1), \
                mock.patch.object(validator.safefs, "trim_oldest", side_effect=RuntimeError("boom")):
            lines = self.gc()
        self.assertFalse([l for l in lines if "validator-shared-size" in l])

    def test_a_generation_pruned_for_age_is_not_trimmed_too(self):
        g = self.gen()
        old = time.time() - 30 * HOUR
        os.utime(g / ".last-used", (old, old))
        for i in range(4):
            self.put(g / "go-build" / f"f{i}", 10 + i)
        with mock.patch.object(validator, "shared_max_bytes", return_value=2000):
            lines = runindex.gc(self.runs, now=time.time(), trust_base=self.root / "trust",
                                validator_root=self.root)
        self.assertTrue([l for l in lines if l.startswith("CLEANED:validator-shared:")])
        self.assertFalse([l for l in lines if "validator-shared-size" in l])


if __name__ == "__main__":
    unittest.main()
