#!/usr/bin/env python3
"""
Tests: content-derived file times in the validator clone (scripts/fsm/stablemtime.py).

  - the time of a git object id is fixed, old (2000-2009), distinct per id
    and has sub-second digits;
  - validator.build_clone gives every tracked file the time of its blob id and
    every tracked directory the time of its tree id; two clones of the same
    tree have the same times at different moments;
  - a content change of equal size gives a different time;
  - untracked files (the tooling checkout) keep their real times;
  - the index stays clean and the clone's tree is the candidate tree;
  - CFGMS_FSM_STABLE_MTIMES=off leaves the real times;
  - a test file that starts a process and is not on the reviewed list
    (stablemtime-exec-sites.txt), or has more calls than listed, leaves the real
    times (fail closed); the list as shipped covers the fixture tree.

Run: python3 .claude/tooling/scripts/tests/test-fsm-stablemtime.py
"""
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib as L  # noqa: E402

import gitops  # noqa: E402
import snapshot  # noqa: E402
import stablemtime  # noqa: E402
import validator  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)

Y2000 = 946684800
Y2010 = 1262304000


class TestStableNs(unittest.TestCase):
    def test_fixed_old_and_in_range(self):
        for oid in ("0" * 40, "f" * 40, "0123456789abcdef" * 4, "deadbeef" * 5):
            ns = stablemtime.stable_ns(oid)
            self.assertEqual(ns, stablemtime.stable_ns(oid))
            self.assertGreaterEqual(ns, Y2000 * 10**9)
            self.assertLess(ns, Y2010 * 10**9)
            self.assertLess(ns, time.time_ns() - 365 * 24 * 3600 * 10**9)

    def test_distinct_ids_give_distinct_times_with_subsecond_digits(self):
        ids = [f"{i:08x}{(i * 2654435761) % 2**32:08x}" + "0" * 24 for i in range(5000)]
        times = {stablemtime.stable_ns(i) for i in ids}
        self.assertEqual(len(times), len(ids))
        self.assertTrue(any(t % 10**9 for t in times))

    def test_sha256_ids_work(self):
        self.assertEqual(stablemtime.stable_ns("ab" * 32), stablemtime.stable_ns("ab" * 16 + "00" * 16))

    def test_short_id_refused(self):
        with self.assertRaises(ValueError):
            stablemtime.stable_ns("abc")

    def test_switch(self):
        self.assertTrue(stablemtime.enabled({}))
        self.assertTrue(stablemtime.enabled({"CFGMS_FSM_STABLE_MTIMES": "1"}))
        for off in ("0", "off", "OFF", "false", "no"):
            self.assertFalse(stablemtime.enabled({"CFGMS_FSM_STABLE_MTIMES": off}))


class _Base(unittest.TestCase):
    def setUp(self):
        self.f = L.Fixture("fsm-stablemtime")
        self.run = self.f.root / "run"
        self.run.mkdir()
        self.R = gitops.init_bare(self.run / "R", self.run, self.run / "gitconfig")
        self.R.git("fetch", "-q", str(self.f.remote), "+refs/heads/develop:refs/fsm/base")
        self.base = self.R.rev("refs/fsm/base")
        self.A = self.run / "A"
        snapshot.materialize_workspace(self.R, self.run, self.A, self.base, self.base,
                                       "feature/story-1-agent", "https://example.invalid/x.git",
                                       base_branch="develop")
        self._env = os.environ.get("CFGMS_FSM_STABLE_MTIMES")
        os.environ.pop("CFGMS_FSM_STABLE_MTIMES", None)

    def tearDown(self):
        if self._env is None:
            os.environ.pop("CFGMS_FSM_STABLE_MTIMES", None)
        else:
            os.environ["CFGMS_FSM_STABLE_MTIMES"] = self._env
        self.f.cleanup()

    def tree_of_workspace(self):
        return snapshot.snapshot(self.R, self.run, self.A, self.R.tree_of(self.base)).tree

    def clone(self, name, tree, populate=None):
        dest = self.run / name / "repo"
        validator.build_clone(self.R, dest, self.base, self.base, tree, "https://x.invalid/r.git",
                              populate=populate, base_branch="develop")
        return dest

    def tracked(self, tree):
        out = self.R.git("ls-tree", "-r", "-t", "-z", "--full-tree", tree).stdout
        rows = []
        for rec in out.split(b"\0"):
            if rec:
                meta, _, path = rec.partition(b"\t")
                mode, kind, oid = meta.decode().split()
                rows.append((kind, oid, os.fsdecode(path)))
        return rows

class TestCloneTimes(_Base):
    def test_every_tracked_path_has_the_time_of_its_object_id(self):
        tree = self.R.tree_of(self.base)
        dest = self.clone("v1", tree)
        rows = self.tracked(tree)
        self.assertTrue(rows)
        for kind, oid, rel in rows:
            if kind not in ("blob", "tree"):
                continue
            got = os.lstat(dest / rel).st_mtime_ns
            self.assertEqual(got, stablemtime.stable_ns(oid), rel)
        self.assertEqual(os.lstat(dest).st_mtime_ns, stablemtime.stable_ns(tree))

    def test_two_clones_have_the_same_times_at_different_moments(self):
        tree = self.R.tree_of(self.base)
        a = self.clone("v1", tree)
        time.sleep(0.05)
        b = self.clone("v2", tree)
        for kind, oid, rel in self.tracked(tree):
            if kind in ("blob", "tree"):
                self.assertEqual(os.lstat(a / rel).st_mtime_ns, os.lstat(b / rel).st_mtime_ns, rel)

    def test_equal_size_change_gives_another_time(self):
        before = self.R.tree_of(self.base)
        a = self.clone("v1", before)
        target = next(rel for kind, oid, rel in self.tracked(before) if kind == "blob" and not rel.startswith("."))
        data = (self.A / target).read_bytes()
        self.assertTrue(data)
        flipped = bytes([data[0] ^ 1]) + data[1:]            # same size, one bit
        (self.A / target).write_bytes(flipped)
        after = snapshot.snapshot(self.R, self.run, self.A, before).tree
        self.assertNotEqual(after, before)
        b = self.clone("v2", after)
        self.assertEqual(os.lstat(a / target).st_size, os.lstat(b / target).st_size)
        self.assertNotEqual(os.lstat(a / target).st_mtime_ns, os.lstat(b / target).st_mtime_ns)
        # a file that did not change keeps its time
        other = next(rel for kind, oid, rel in self.tracked(before) if kind == "blob" and rel != target)
        self.assertEqual(os.lstat(a / other).st_mtime_ns, os.lstat(b / other).st_mtime_ns)

    def test_untracked_files_keep_their_real_times_and_parents_follow_the_tree(self):
        tree = self.R.tree_of(self.base)
        marker = {}

        def populate(dest):
            d = Path(dest) / "generated"
            d.mkdir()
            (d / "tool.txt").write_text("written by the checkout\n")
            marker["t"] = time.time()
        dest = self.clone("v1", tree, populate=populate)
        got = os.lstat(dest / "generated" / "tool.txt").st_mtime
        self.assertGreaterEqual(got, marker["t"] - 5)
        self.assertGreater(got, time.time() - 3600)
        # the directory the populate created is not tracked: it keeps its real time too
        self.assertGreater(os.lstat(dest / "generated").st_mtime, time.time() - 3600)
        # the root directory is tracked: its time comes from the tree id, not from the new entry
        self.assertEqual(os.lstat(dest).st_mtime_ns, stablemtime.stable_ns(tree))

    def test_index_and_tree_are_unchanged(self):
        tree = self.R.tree_of(self.base)
        dest = self.clone("v1", tree)
        v = gitops.Repo(dest / ".git", self.run, self.run / "gitconfig")
        self.assertEqual(v.out("write-tree", work_tree=dest), tree)
        self.assertEqual(v.out("status", "--porcelain", work_tree=dest), "")
        self.assertEqual(v.rev("HEAD"), self.base)

    def test_off_leaves_real_times(self):
        os.environ["CFGMS_FSM_STABLE_MTIMES"] = "off"
        tree = self.R.tree_of(self.base)
        dest = self.clone("v1", tree)
        rel = next(r for kind, oid, r in self.tracked(tree) if kind == "blob")
        self.assertGreater(os.lstat(dest / rel).st_mtime, time.time() - 3600)

    def test_symlink_time_is_set_without_following_it(self):
        (self.A / "ln-to-readme").symlink_to("outside-target")
        tree = snapshot.snapshot(self.R, self.run, self.A, self.R.tree_of(self.base)).tree
        dest = self.clone("v1", tree)
        oid = next(o for kind, o, rel in self.tracked(tree) if rel == "ln-to-readme")
        self.assertTrue(os.path.islink(dest / "ln-to-readme"))
        self.assertEqual(os.lstat(dest / "ln-to-readme").st_mtime_ns, stablemtime.stable_ns(oid))


class TestExecAudit(_Base):
    def tree_with(self, rel, text):
        (self.A / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.A / rel).write_text(text)
        return snapshot.snapshot(self.R, self.run, self.A, self.R.tree_of(self.base)).tree

    def vgit(self, dest=None):
        return lambda *a, check=True: self.R.git(*a, check=check).stdout

    def test_plain_tree_has_no_unlisted_sites(self):
        tree = self.R.tree_of(self.base)
        dest = self.clone("v1", tree)
        self.assertEqual(stablemtime.audit(self.vgit(dest), tree), [])

    def test_new_unlisted_exec_test_turns_the_times_off(self):
        tree = self.tree_with("x/run_test.go", 'package x\nfunc f() { exec.Command("bash", "s.sh") }\n')
        info = validator.build_clone(self.R, self.run / "v1" / "repo", self.base, self.base, tree,
                                     "https://x.invalid/r.git", base_branch="develop")
        self.assertTrue(info["stable_mtimes"].startswith("off: unlisted subprocess tests x/run_test.go"))
        dest = self.run / "v1" / "repo"
        self.assertGreater(os.lstat(dest / "x" / "run_test.go").st_mtime, time.time() - 3600)

    def test_listed_tree_gets_stable_times(self):
        tree = self.R.tree_of(self.base)
        info = validator.build_clone(self.R, self.run / "v1" / "repo", self.base, self.base, tree,
                                     "https://x.invalid/r.git", base_branch="develop")
        self.assertEqual(info["stable_mtimes"], "on")

    def test_more_calls_than_listed_is_unlisted(self):
        allow = self.run / "allow.txt"
        allow.write_text("# reviewed\n1 x/run_test.go  # one call\n")
        one = self.tree_with("x/run_test.go", 'package x\nfunc f() { exec.Command("a") }\n')
        dest = self.clone("v1", one)
        self.assertEqual(stablemtime.audit(self.vgit(dest), one, allow), [])
        two = self.tree_with("x/run_test.go",
                             'package x\nfunc f() { exec.Command("a"); exec.CommandContext(ctx, "b") }\n')
        dest2 = self.clone("v2", two)
        self.assertEqual(stablemtime.audit(self.vgit(dest2), two, allow), [("x/run_test.go", 2, 1)])

    def test_other_ways_to_start_a_process_count(self):
        tree = self.tree_with("y/p_test.go", 'package y\nfunc f() { os.StartProcess("a", nil, nil); syscall.Exec("a", nil, nil) }\n')
        dest = self.clone("v1", tree)
        self.assertEqual(stablemtime.audit(self.vgit(dest), tree)[0][:2], ("y/p_test.go", 2))

    def test_exec_sites_lists_the_calls_per_file(self):
        tree = self.tree_with("z/a_test.go", 'package z\nfunc f() { exec.Command("a"); exec.Command("b") }\n')
        dest = self.clone("v1", tree)
        self.assertEqual(stablemtime.exec_sites(self.vgit(dest), tree).get("z/a_test.go"), 2)


if __name__ == "__main__":
    unittest.main()
