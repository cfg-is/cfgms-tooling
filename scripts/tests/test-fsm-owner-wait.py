#!/usr/bin/env python3
"""
Tests: devcontainer/fsm/owner-wait, the one long wait of an owner.

Run: python3 .claude/tooling/scripts/tests/test-fsm-owner-wait.py
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fsm_testlib  # noqa: E402,F401  (puts scripts/fsm on sys.path)

import owner_session  # noqa: E402
import slices  # noqa: E402

TOOLING = Path(__file__).resolve().parents[2]
TOOL = TOOLING / "devcontainer" / "fsm" / "owner-wait"
SHORT = "0.02"  # minutes: a wait that is expected to run out
LONG = "2"      # minutes: a wait that is expected to end early


def load():
    """The command as a module, to take its looks one by one."""
    loader = importlib.machinery.SourceFileLoader("owner_wait", str(TOOL))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("owner_wait", loader))
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = keep
    return module


class OwnerWait(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.context = self.tmp / "context"
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        (self.context / "slices").mkdir(parents=True)
        self.env = dict(os.environ, CFGMS_FSM_CONTEXT=str(self.context),
                        CFGMS_FSM_WORKSPACE=str(self.ws), CFGMS_OWNER_WAIT_POLL_SECS="0.05",
                        GIT_CEILING_DIRECTORIES=str(self.tmp))

    def start(self, *args):
        p = subprocess.Popen([sys.executable, str(TOOL), *args], env=self.env, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.end, p)
        return p

    @staticmethod
    def end(p):
        if p.poll() is None:
            p.kill()
        p.communicate()

    def result(self, p):
        out, err = p.communicate(timeout=60)
        return p.returncode, out, err

    def run_tool(self, *args):
        return self.result(self.start(*args))

    def still_waits(self, p):
        # The line comes after the tool has read what it compares with.
        self.assertIn("owner-wait: waiting", p.stdout.readline())
        time.sleep(0.5)
        self.assertIsNone(p.poll(), "the command returned before anything happened")

    def status(self, n, state, **more):
        d = self.context / "slices" / str(n)
        d.mkdir(exist_ok=True)
        new = d / "new"
        new.write_text(json.dumps(dict(slice=n, round=2, state=state, **more)), encoding="utf-8")
        new.replace(d / "status.json")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.ws), "-c", "user.name=t", "-c", "user.email=t@example.com",
                               "-c", "commit.gpgsign=false", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def test_slice_returns_when_the_state_changes(self):
        self.status(4, "VALIDATE")
        p = self.start("--slice", "4", "--minutes", LONG)
        self.still_waits(p)
        self.status(4, "REJECTED", reason="validate_failed")
        rc, out, _ = self.result(p)
        self.assertEqual(rc, 0)
        self.assertIn("slice 4 round 2: REJECTED validate_failed", out)

    def test_every_state_returns_or_waits_as_the_supervisor_means_it(self):
        want = set(slices.OWNER_TURN | slices.TERMINAL)
        src = TOOL.read_text(encoding="utf-8")
        listed = set(re.findall(r'"([A-Z_]+)"', re.search(r"RETURN_STATES = frozenset\(\{(.*?)\}\)", src, re.S)[1]))
        self.assertEqual(listed, want)
        self.status(1, "MERGED")
        self.assertEqual(self.run_tool("--slice", "1", "--minutes", LONG)[0], 0)
        self.status(1, "LANDING")
        rc, out, _ = self.run_tool("--slice", "1", "--minutes", SHORT)
        self.assertEqual(rc, 3)
        self.assertIn("nothing happened", out)

    def test_a_status_file_that_cannot_be_read_does_not_end_the_wait(self):
        self.status(1, "VALIDATE")
        (self.context / "slices" / "1" / "status.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.run_tool("--slice", "1", "--minutes", SHORT)[0], 3)

    def test_a_branch_that_moves(self):
        self.git("init", "-q", "-b", "work")
        self.git("commit", "-q", "--allow-empty", "-m", "one")
        first = self.git("rev-parse", "HEAD")
        p = self.start("--branch", "work", "--minutes", LONG)
        self.still_waits(p)
        self.git("commit", "-q", "--allow-empty", "-m", "two")
        rc, out, _ = self.result(p)
        self.assertEqual(rc, 0)
        self.assertIn(self.git("rev-parse", "HEAD")[:12], out)
        # moved before the command started: a named start sha sees it
        self.assertEqual(self.run_tool("--branch", f"work={first[:12]}", "--minutes", LONG)[0], 0)
        self.assertEqual(self.run_tool("--branch", "work", "--minutes", SHORT)[0], 3)

    def test_a_log_line_that_comes_in_two_parts_and_a_file_that_comes_later(self):
        log = self.tmp / "t.log"
        p = self.start("--file", str(log), "--match", r"^exit=\d+$", "--minutes", LONG)
        self.still_waits(p)
        with open(log, "w", encoding="utf-8") as f:
            f.write("not this exit=1\nex")
            f.flush()
            time.sleep(0.4)
            self.assertIsNone(p.poll())
            f.write("it=0\n")
        rc, out, _ = self.result(p)
        self.assertEqual(rc, 0)
        self.assertIn("exit=0", out)
        self.assertEqual(self.run_tool("--file", str(log), "--match", "^exit=0$", "--minutes", LONG)[0], 0)

    def test_a_line_that_still_grows_does_not_match(self):
        log = self.tmp / "t.log"
        look = load().file_check(str(log), re.compile("^exit=1$"))
        log.write_text("go\nexit=1", encoding="utf-8")
        self.assertIsNone(look())
        log.write_text("go\nexit=127\n", encoding="utf-8")
        self.assertIsNone(look())
        self.assertIsNone(look())
        with open(log, "a", encoding="utf-8") as f:
            f.write("exit=1")
        for _ in range(6):
            self.assertIsNone(look())
        self.assertIn("exit=1", look())  # it did not change for 6 looks

    def test_the_start_time_of_a_process_is_read_from_the_right_field(self):
        tool = load()
        job = subprocess.Popen(["sleep", "60"])
        self.addCleanup(job.wait)
        self.addCleanup(job.kill)
        ticks = int(tool.pid_start(job.pid)) / os.sysconf("SC_CLK_TCK")
        up = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
        self.assertLess(abs(up - ticks), 60)

    def test_another_process_with_the_same_number_ends_the_wait(self):
        tool = load()
        starts = iter(["100", "100", "200"])
        tool.pid_start = lambda pid: next(starts)
        look = tool.pid_check(7)
        self.assertIsNone(look())
        self.assertEqual(look(), "process 7 is gone")

    def test_a_last_line_without_a_line_end_matches(self):
        log = self.tmp / "t.log"
        log.write_text("go\nexit=0", encoding="utf-8")
        self.assertEqual(self.run_tool("--file", str(log), "--match", "^exit=0$", "--minutes", LONG)[0], 0)

    def test_a_log_that_is_written_again_with_more_bytes(self):
        log = self.tmp / "t.log"
        log.write_text("old words\n", encoding="utf-8")
        look = load().file_check(str(log), re.compile("^exit=0$"))
        self.assertIsNone(look())
        # in one step, so that no look sees an empty file
        new = self.tmp / "new"
        new.write_text("exit=0\n" + "z" * 40 + "\n", encoding="utf-8")
        new.replace(log)
        self.assertIn("exit=0", look())

    def test_a_git_error_is_not_a_branch_that_is_gone(self):
        self.git("init", "-q", "-b", "work")
        self.git("commit", "-q", "--allow-empty", "-m", "one")
        p = self.start("--branch", "work", "--minutes", LONG)
        self.still_waits(p)
        (self.ws / ".git").rename(self.ws / "away")
        time.sleep(0.5)
        self.assertIsNone(p.poll())
        self.assertIn("cannot read", self.run_tool("--branch", "work")[2])
        (self.ws / "away").rename(self.ws / ".git")
        self.git("checkout", "-q", "--detach")
        self.git("branch", "-q", "-D", "work")
        rc, out, _ = self.result(p)
        self.assertEqual(rc, 0)
        self.assertIn("gone", out)

    def test_a_process_that_ends_ends_the_wait_without_its_log_line(self):
        job = subprocess.Popen(["sleep", "60"])
        self.addCleanup(job.wait)
        self.addCleanup(job.kill)
        p = self.start("--file", str(self.tmp / "none"), "--match", "x", "--pid", str(job.pid), "--minutes", LONG)
        self.still_waits(p)
        job.kill()  # not collected: the process stays as a zombie
        rc, out, _ = self.result(p)
        self.assertEqual(rc, 0)
        self.assertIn(f"process {job.pid} is gone", out)

    def test_wrong_arguments_do_not_wait(self):
        self.git("init", "-q", "-b", "work")
        for args in ([], ["--slice", "9"], ["--branch", "none"], ["--file", "/x"], ["--match", "x"],
                     ["--file", "/x", "--match", "("], ["--pid", "1", "--minutes", "51"],
                     ["--pid", "1", "--minutes", "0"], ["--pid", "1", "--minutes", "nan"]):
            rc, _, err = self.run_tool(*args)
            self.assertEqual(rc, 2, args)
            self.assertTrue(err, args)

    def test_the_longest_wait_fits_in_one_command_and_in_the_prompt_cache(self):
        src = TOOL.read_text(encoding="utf-8")
        longest = int(re.search(r"^MAX_MINUTES = (\d+)$", src, re.M)[1]) * 60000
        self.assertLess(longest, owner_session.OWNER_BASH_MAX_TIMEOUT_MS)
        self.assertLess(owner_session.OWNER_BASH_MAX_TIMEOUT_MS, 3600000)
        self.assertIn(f"timeout: {owner_session.OWNER_BASH_MAX_TIMEOUT_MS}", src)

    def test_the_owner_container_and_the_image_have_it(self):
        argv = owner_session.docker_argv(
            epic=900, run_id="epic-900-x", workspace="/r/A", context_dir="/r/context", out_dir="/r/out",
            session_dir="/s/cfg-owner-900", trust="/t/.claude.json", canon_dir="/h/canon",
            memory_dir="/h/memory", cred_args=["-e", "CLAUDE_CODE_OAUTH_TOKEN"], base_branch="main")
        self.assertEqual(argv.count(f"BASH_MAX_TIMEOUT_MS={owner_session.OWNER_BASH_MAX_TIMEOUT_MS}"), 1)
        owner_session.assert_owner_argv(argv, "/h/canon", "/h/memory")
        docker = (TOOLING / "devcontainer" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY .claude/tooling/devcontainer/fsm/owner-wait /usr/local/bin/owner-wait\n", docker)
        chmod = [r for r in re.findall(r"^RUN chmod 0755(?:.*\\\n)*.*$", docker, re.M) if "/usr/local/bin/owner-wait" in r]
        self.assertEqual(len(chmod), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
