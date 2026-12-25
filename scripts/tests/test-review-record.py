#!/usr/bin/env python3
"""
Tests: scripts/review_record.py, the host's records of agent review runs for
a no-story PR of class claude_dir (two clean reviews of one head merge it).

The host writes a pending record when a review container starts and gives
that container one outbox folder. Only the host writes the counted record in
runs/, after the container is gone, with the PR and head from its own pending
record. count: distinct runs, this PR and head only, a FAIL blocks, fail
closed on any folder that cannot be trusted.

Hermetic: CFGMS_REVIEW_RECORD_DIR is a temporary folder; docker is a stand-in
script that exits FAKE_DOCKER_RC, or shows one container per word of
FAKE_DOCKER_STATES ("<state>" or "<state>:<exit code>", code 0 when left
out). The default is one container that exited with code 0.

Run: python3 scripts/tests/test-review-record.py
"""
import fcntl
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(SCRIPT_DIR, "..", "review_record.py")
DISPATCH = os.path.join(SCRIPT_DIR, "..", "agent-dispatch.sh")
spec = importlib.util.spec_from_file_location("review_record", PATH)
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)

HEAD_A = "a" * 40
HEAD_B = "b" * 40
# Two body hashes (review_record.body_sha256 of two PR bodies).
B1 = rr.body_sha256("the claim: one file changes")
B2 = rr.body_sha256("the claim: two files change")

# `ps -a -q ...` prints one id per container; `inspect` prints
# "<state> <exit code>" per container.
FAKE_DOCKER = r'''#!/usr/bin/env bash
[[ -n "${FAKE_DOCKER_RC:-}" ]] && exit "$FAKE_DOCKER_RC"
n=0
for s in ${FAKE_DOCKER_STATES:-}; do
  n=$((n + 1))
  case "$1" in
    ps) echo "c$n" ;;
    inspect) st="${s%%:*}"; code=0; [[ "$s" == *:* ]] && code="${s#*:}"; echo "$st $code" ;;
  esac
done
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.chmod(self.tmp.name, 0o700)
        self.base = os.path.join(self.tmp.name, "review-verdicts")
        self.docker = os.path.join(self.tmp.name, "docker")
        with open(self.docker, "w") as fh:
            fh.write(FAKE_DOCKER)
        os.chmod(self.docker, 0o700)
        self.env = {}
        for k in ("CFGMS_REVIEW_RECORD_DIR", "CFGMS_REVIEW_RECORD_DOCKER", "FAKE_DOCKER_STATES",
                  "FAKE_DOCKER_RC", "CFGMS_TEST_REVIEW_RECORD_NOW", "CFGMS_TEST_REVIEW_RECORD_UID"):
            self.env[k] = os.environ.pop(k, None)
        os.environ["CFGMS_REVIEW_RECORD_DIR"] = self.base
        os.environ["CFGMS_REVIEW_RECORD_DOCKER"] = self.docker
        os.environ["FAKE_DOCKER_STATES"] = "exited:0"

    def tearDown(self):
        for k, v in self.env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        self.tmp.cleanup()

    def later(self, seconds=3600):
        os.environ["CFGMS_TEST_REVIEW_RECORD_NOW"] = str(time.time() + seconds)

    def run_review(self, pr, head, verdict=None, raw=None, body=None, keyed=False):
        """start a run and leave a verdict in its outbox, as the container would."""
        run_id, box = rr.start(str(pr), head, body, keyed=keyed)
        if verdict is not None or raw is not None:
            with open(os.path.join(box, rr.VERDICT_FILE), "w") as fh:
                fh.write(raw if raw is not None else json.dumps(verdict))
        return run_id, box

    def passed(self, pr=7, head=HEAD_A, body=None):
        return self.run_review(pr, head, {"pr": pr, "head": head, "verdict": "PASS", "findings": 0}, body=body)

    def failed(self, pr=7, head=HEAD_A, findings=2, body=None):
        return self.run_review(pr, head, {"pr": pr, "head": head, "verdict": "FAIL", "findings": findings},
                               body=body)

    def set_started(self, run_id, stamp):
        """Set the start time of a pending run (to order runs of one second)."""
        path = os.path.join(self.base, "pending", run_id + ".json")
        with open(path) as fh:
            rec = json.load(fh)
        rec["started_at"] = stamp
        with open(path, "w") as fh:
            json.dump(rec, fh)

    def record(self, run_id):
        with open(os.path.join(self.base, "runs", run_id + ".json")) as fh:
            return json.load(fh)


class Start(Base):
    def test_start_makes_private_folders_and_a_pending_record(self):
        run_id, box = rr.start("7", HEAD_A)
        self.assertRegex(run_id, rr.RUN_ID_RE)
        for d in ("", "runs", "pending", "outbox"):
            self.assertEqual(stat.S_IMODE(os.lstat(os.path.join(self.base, d)).st_mode), 0o700, d)
        pend = os.path.join(self.base, "pending", run_id + ".json")
        self.assertEqual(stat.S_IMODE(os.lstat(pend).st_mode), 0o600)
        with open(pend) as fh:
            rec = json.load(fh)
        self.assertEqual((rec["pr"], rec["head"], rec["run_id"], rec["repo"]), (7, HEAD_A, run_id, rr.REPO))
        self.assertEqual(box, os.path.join(self.base, "outbox", run_id))
        self.assertEqual(stat.S_IMODE(os.lstat(box).st_mode), 0o700)
        # nothing is counted from a start alone
        self.assertEqual(os.listdir(os.path.join(self.base, "runs")), [])

    def test_two_starts_are_two_runs(self):
        a, _ = rr.start("7", HEAD_A)
        b, _ = rr.start("7", HEAD_A)
        self.assertNotEqual(a, b)

    def test_start_refuses_an_untrusted_base(self):
        os.mkdir(self.base, 0o700)
        os.chmod(self.base, 0o770)
        with self.assertRaises(rr.Untrusted):
            rr.start("7", HEAD_A)
        os.chmod(self.base, 0o700)
        real = self.base + "-real"
        os.rename(self.base, real)
        os.symlink(real, self.base)
        with self.assertRaises(rr.Untrusted):
            rr.start("7", HEAD_A)


class ContainerReach(Base):
    """The container gets only its outbox: never runs/ or pending/."""

    def test_outbox_is_outside_the_record_folders(self):
        _, box = rr.start("7", HEAD_A)
        real = os.path.realpath(box)
        for d in ("runs", "pending"):
            top = os.path.realpath(os.path.join(self.base, d))
            self.assertFalse(real == top or real.startswith(top + os.sep), d)
            self.assertFalse(top.startswith(real + os.sep), d)

    def test_a_verdict_in_the_outbox_is_not_counted_while_the_container_runs(self):
        self.passed()
        self.passed()
        self.later()
        os.environ["FAKE_DOCKER_STATES"] = "running"
        self.assertEqual(rr.count("7", HEAD_A), (0, 0))
        os.environ["FAKE_DOCKER_STATES"] = "exited"
        self.assertEqual(rr.count("7", HEAD_A), (2, 0))

    def test_review_pr_mounts_only_the_outbox(self):
        with open(DISPATCH) as fh:
            src = fh.read()
        # the mount is built from `review_record.py start` output, checked to be <base>/outbox/<run_id>
        self.assertIn('review_record.py" "$review_start_verb" "$pr_num" "$pr_head_review"', src)
        self.assertIn('$is_keyed && review_start_verb=start-keyed', src)
        self.assertIn('[[ "${BASH_REMATCH[2]}" != */outbox/"${BASH_REMATCH[1]}" ]]', src)
        self.assertIn('review_outbox_mount=(-v "${review_outbox}:/review-verdict"', src)
        # no other mount names the record folder or its parts
        mounts = [ln for ln in src.splitlines() if re.search(r"-v\s+\"[^\"]*(review-verdicts|REVIEW_RECORD|/runs|/pending)", ln)]
        self.assertEqual(mounts, [])

    def test_the_host_takes_pr_and_head_from_its_own_record(self):
        # the container claims another PR or head: not counted for either
        a, _ = self.run_review(7, HEAD_A, {"pr": 8, "head": HEAD_A, "verdict": "PASS", "findings": 0})
        b, _ = self.run_review(7, HEAD_A, {"pr": 7, "head": HEAD_B, "verdict": "PASS", "findings": 0})
        self.later()
        self.assertEqual(rr.count("7", HEAD_A), (0, 0))
        self.assertEqual(rr.count("8", HEAD_A), (0, 0))
        self.assertEqual(rr.count("7", HEAD_B), (0, 0))
        self.assertEqual(self.record(a)["verdict"], "NONE")
        self.assertEqual(self.record(b)["verdict"], "NONE")

    def test_a_forged_counted_record_is_ignored(self):
        # a record the host did not write: wrong owner, or mode open to others
        p1, _ = self.passed()
        self.later()
        self.assertEqual(rr.count("7", HEAD_A), (1, 0))
        rec = os.path.join(self.base, "runs", p1 + ".json")
        os.chmod(rec, 0o644)
        self.assertEqual(rr.count("7", HEAD_A), (0, 0))
        os.chmod(rec, 0o600)
        os.environ["CFGMS_TEST_REVIEW_RECORD_UID"] = str(os.geteuid() + 1)
        with self.assertRaises(rr.Untrusted):  # the folders are not "ours" either
            rr.count("7", HEAD_A)


class Counting(Base):
    def test_zero_one_two_passes(self):
        self.later()
        self.assertEqual(rr.count("7", HEAD_A), (0, 0))
        self.passed()
        self.assertEqual(rr.count("7", HEAD_A), (1, 0))
        self.passed()
        self.assertEqual(rr.count("7", HEAD_A), (2, 0))

    def test_a_fail_is_counted_and_a_pass_with_findings_is_a_fail(self):
        self.later()
        self.passed()
        self.passed()
        self.failed()
        self.assertEqual(rr.count("7", HEAD_A), (2, 1))
        self.run_review(7, HEAD_A, {"pr": 7, "head": HEAD_A, "verdict": "PASS", "findings": 3})
        self.assertEqual(rr.count("7", HEAD_A), (2, 2))

    def test_stale_head_records_are_ignored(self):
        self.later()
        self.passed(head=HEAD_B)
        self.passed(head=HEAD_B)
        self.failed(head=HEAD_B)
        self.passed(head=HEAD_A)
        self.assertEqual(rr.count("7", HEAD_A), (1, 0))
        self.assertEqual(rr.count("7", HEAD_B), (2, 1))

    def test_another_pr_is_ignored(self):
        self.later()
        self.passed(pr=8)
        self.assertEqual(rr.count("7", HEAD_A), (0, 0))

    def test_a_run_id_is_counted_once(self):
        self.later()
        p1, _ = self.passed()
        self.assertEqual(rr.count("7", HEAD_A), (1, 0))
        runs = os.path.join(self.base, "runs")
        # a copy of the record under another file name names the same run id: not counted
        other = "r20261201T000000Z-7-ffffffffffffffff"
        with open(os.path.join(runs, p1 + ".json")) as fh:
            data = fh.read()
        fd = os.open(os.path.join(runs, other + ".json"), os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(data)
        self.assertEqual(rr.count("7", HEAD_A), (1, 0))
        # collecting again does not add a second record for the same run
        self.assertEqual(rr.collect(), 0)
        self.assertEqual(rr.count("7", HEAD_A), (1, 0))

    def test_bad_verdict_files_count_nothing(self):
        self.later()
        self.run_review(7, HEAD_A, raw="not json")
        self.run_review(7, HEAD_A, raw="[1]")
        self.run_review(7, HEAD_A, raw=json.dumps({"pr": 7, "head": HEAD_A, "verdict": "pass", "findings": 0}))
        self.run_review(7, HEAD_A, raw=json.dumps({"pr": True, "head": HEAD_A, "verdict": "PASS", "findings": 0}))
        self.run_review(7, HEAD_A, raw=json.dumps({"pr": 7, "head": HEAD_A, "verdict": "PASS", "findings": "0"}))
        self.run_review(7, HEAD_A, raw=" " * (rr.VERDICT_MAX + 1))
        self.run_review(7, HEAD_A)  # no file at all
        _, box = rr.start("7", HEAD_A)
        target = os.path.join(self.tmp.name, "elsewhere.json")
        with open(target, "w") as fh:
            json.dump({"pr": 7, "head": HEAD_A, "verdict": "PASS", "findings": 0}, fh)
        os.symlink(target, os.path.join(box, rr.VERDICT_FILE))
        # a PASS whose findings are not the number 0 is not clean: it counts as a FAIL
        self.assertEqual(rr.count("7", HEAD_A), (0, 1))
        verdicts = sorted(json.load(open(os.path.join(self.base, "runs", n)))["verdict"]
                          for n in os.listdir(os.path.join(self.base, "runs")))
        self.assertEqual(verdicts, ["FAIL"] + ["NONE"] * 7)


class Collect(Base):
    def test_collect_writes_a_private_record_and_clears_the_run(self):
        run_id, box = self.passed()
        self.later()
        self.assertEqual(rr.collect(), 1)
        rec = os.path.join(self.base, "runs", run_id + ".json")
        self.assertEqual(stat.S_IMODE(os.lstat(rec).st_mode), 0o600)
        self.assertEqual(self.record(run_id)["verdict"], "PASS")
        self.assertFalse(os.path.lexists(os.path.join(self.base, "pending", run_id + ".json")))
        self.assertFalse(os.path.lexists(box))

    def test_a_run_without_a_container_waits_for_the_grace_time(self):
        run_id, _ = self.passed()
        os.environ["FAKE_DOCKER_STATES"] = ""
        os.environ["CFGMS_TEST_REVIEW_RECORD_NOW"] = str(time.time() + 10)
        self.assertEqual(rr.collect(), 0)
        self.later()
        self.assertEqual(rr.collect(), 1)
        # no container is left to show the exit code: the PASS is not counted
        self.assertEqual(self.record(run_id)["verdict"], "NONE")
        self.assertEqual(rr.count("7", HEAD_A), (0, 0))

    def test_a_verdict_counts_only_after_exit_code_0(self):
        p_ok, _ = self.passed()
        os.environ["FAKE_DOCKER_STATES"] = "exited:0"
        self.assertEqual(rr.collect(), 1)
        for states in ("exited:1", "exited:137", "exited:-1", "exited:x", "dead:0", "exited:0 exited:2"):
            p, _ = self.passed()
            f, _ = self.failed()
            os.environ["FAKE_DOCKER_STATES"] = states
            self.assertEqual(rr.collect(), 2, states)
            self.assertEqual(self.record(p)["verdict"], "NONE", states)
            self.assertEqual(self.record(f)["verdict"], "NONE", states)
        self.assertEqual(self.record(p_ok)["verdict"], "PASS")
        self.assertEqual(rr.count("7", HEAD_A), (1, 0))

    def test_an_exited_container_is_collected_at_once(self):
        self.passed()
        os.environ["FAKE_DOCKER_STATES"] = "exited"
        self.assertEqual(rr.collect(), 1)

    def test_docker_that_cannot_be_asked_leaves_the_run_pending(self):
        self.passed()
        self.later()
        os.environ["FAKE_DOCKER_RC"] = "1"
        self.assertEqual(rr.collect(), 0)
        os.environ["CFGMS_REVIEW_RECORD_DOCKER"] = os.path.join(self.tmp.name, "no-such-docker")
        self.assertEqual(rr.collect(), 0)
        self.assertEqual(rr.count("7", HEAD_A), (0, 0))

    def test_the_selected_runtime_is_asked_when_no_override_is_set(self):
        # With no CFGMS_REVIEW_RECORD_DOCKER, the program is the host's runtime
        # (scripts/fsm/runtime.py). Only a "podman" on PATH can answer here, so
        # a hard-coded "docker" leaves the run pending.
        bindir = os.path.join(self.tmp.name, "bin")
        os.mkdir(bindir)
        os.rename(self.docker, os.path.join(bindir, "podman"))
        os.environ.pop("CFGMS_REVIEW_RECORD_DOCKER")
        saved = {k: os.environ.get(k) for k in ("PATH", "CFGMS_CONTAINER_RUNTIME")}
        os.environ["PATH"] = bindir + os.pathsep + "/usr/bin" + os.pathsep + "/bin"
        os.environ["CFGMS_CONTAINER_RUNTIME"] = "podman"
        try:
            self.passed()
            self.assertEqual(rr.collect(), 1)
            self.passed()
            os.environ["CFGMS_CONTAINER_RUNTIME"] = "no-such-runtime"
            self.later()
            self.assertEqual(rr.collect(), 0)  # an unknown runtime cannot be asked
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v

    def test_live_states_leave_the_run_pending(self):
        self.passed()
        self.later()
        for s in ("created", "running", "restarting", "paused", "removing", "exited running"):
            os.environ["FAKE_DOCKER_STATES"] = s
            self.assertEqual(rr.collect(), 0, s)


class Concurrency(Base):
    def test_an_existing_record_is_never_replaced(self):
        run_id, _ = self.failed()
        self.assertEqual(rr.collect(), 1)
        runs = os.path.join(self.base, "runs")
        self.assertFalse(rr._publish_once(runs, run_id + ".json", {"verdict": "NONE"}))
        self.assertEqual(self.record(run_id)["verdict"], "FAIL")
        self.assertEqual(sorted(os.listdir(runs)), [run_id + ".json"])  # no temp file left

    def test_collect_waits_for_the_lock(self):
        self.passed()
        lock = os.open(os.path.join(self.base, rr.LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = subprocess.Popen([sys.executable, PATH, "collect"], stdout=subprocess.PIPE, text=True,
                                 env=dict(os.environ))
            time.sleep(1.5)
            self.assertIsNone(p.poll(), "collect ran while another collect held the lock")
        finally:
            os.close(lock)
        out, _ = p.communicate(timeout=60)
        self.assertEqual(out.strip(), "1")

    def test_a_slow_collect_cannot_replace_a_fail_with_none(self):
        # Two collects at once: the first (slow docker) reads the run, the
        # second (fast docker) closes it as FAIL and removes the outbox; the
        # first must not then write NONE over the FAIL.
        run_id, _ = self.failed()
        slow = os.path.join(self.tmp.name, "slow-docker")
        with open(slow, "w") as fh:
            fh.write(FAKE_DOCKER.replace("n=0\n", "sleep 2\nn=0\n", 1))
        os.chmod(slow, 0o700)
        env = dict(os.environ)
        p_slow = subprocess.Popen([sys.executable, PATH, "collect"], stdout=subprocess.PIPE, text=True,
                                  env=dict(env, CFGMS_REVIEW_RECORD_DOCKER=slow))
        time.sleep(0.7)
        r_fast = subprocess.run([sys.executable, PATH, "collect"], capture_output=True, text=True,
                                env=env, timeout=60)
        p_slow.communicate(timeout=60)
        self.assertEqual(r_fast.returncode, 0)
        self.assertEqual(self.record(run_id)["verdict"], "FAIL")
        self.assertEqual(rr.count("7", HEAD_A), (0, 1))


class FailClosed(Base):
    def test_untrusted_folders_are_unknown(self):
        self.passed()
        self.later()
        for d in ("", "runs", "pending", "outbox"):
            path = os.path.join(self.base, d)
            os.chmod(path, 0o777)
            with self.assertRaises(rr.Untrusted, msg=d):
                rr.count("7", HEAD_A)
            os.chmod(path, 0o700)
        self.assertEqual(rr.count("7", HEAD_A), (1, 0))

    def test_command_line(self):
        env = dict(os.environ)
        self.passed()
        self.passed()
        env["CFGMS_TEST_REVIEW_RECORD_NOW"] = str(time.time() + 3600)
        r = subprocess.run([sys.executable, PATH, "count", "7", HEAD_A], capture_output=True, text=True, env=env)
        self.assertEqual(r.stdout.strip(), "pass=2 fail=0")
        os.chmod(os.path.join(self.base, "runs"), 0o777)
        r = subprocess.run([sys.executable, PATH, "count", "7", HEAD_A], capture_output=True, text=True, env=env)
        self.assertEqual(r.stdout.strip(), "unknown")
        os.chmod(os.path.join(self.base, "runs"), 0o700)
        for args in (["count", "7", "abc"], ["count", "0", HEAD_A], ["count", "x", HEAD_A], ["count"]):
            r = subprocess.run([sys.executable, PATH] + args, capture_output=True, text=True, env=env)
            self.assertEqual(r.stdout.strip(), "unknown", args)
            self.assertNotEqual(r.returncode, 0, args)
        r = subprocess.run([sys.executable, PATH, "start", "7", HEAD_A, B1], capture_output=True, text=True, env=env)
        self.assertRegex(r.stdout.strip(), r"^r[0-9]{8}T[0-9]{6}Z-7-[0-9a-f]{16} /.+/outbox/r[0-9TZ-]+[0-9a-f]{16}$")
        # start needs the body hash, 64 lowercase hex characters
        for args in (["start", "7", HEAD_A], ["start", "7", HEAD_A, "ABC"], ["start", "7", HEAD_A, B1.upper()]):
            r = subprocess.run([sys.executable, PATH] + args, capture_output=True, text=True, env=env)
            self.assertEqual(r.stdout.strip(), "", args)
            self.assertNotEqual(r.returncode, 0, args)

    def test_no_folder_is_zero(self):
        self.assertEqual(rr.count("7", HEAD_A), (0, 0))


#: One PR body (trailing newlines, a CRLF and a non-ASCII character) and its
#: body hash, pinned: the Python helper and the bash form must both give it.
FIXED_BODY = "Fixes nothing.\n\nThe claim: one file — `a.md`.\r\n\n\n"
FIXED_BODY_SHA = "0c822d6ff47f8beef694cd161714e624fca8a3159fc73d14ba9c19ac7f47d588"

# gh stand-in for _slice_review_is_stale: prints the PR JSON in GH_FIXTURE.
FAKE_GH = '#!/usr/bin/env bash\ncat "$GH_FIXTURE"\n'


class BodyHash(unittest.TestCase):
    def test_one_body_one_hash_in_python_and_bash(self):
        self.assertEqual(rr.body_sha256(FIXED_BODY), FIXED_BODY_SHA)
        self.assertEqual(rr.body_sha256(FIXED_BODY.rstrip("\n")), FIXED_BODY_SHA)
        with tempfile.TemporaryDirectory() as tmp:
            body_file = os.path.join(tmp, "body")
            with open(body_file, "w", encoding="utf-8", newline="") as fh:
                fh.write(FIXED_BODY)
            meta_file = os.path.join(tmp, "meta.json")
            with open(meta_file, "w", encoding="utf-8") as fh:
                json.dump({"body": FIXED_BODY}, fh)
            # a plain sha256 of the body read through $(...): the same value
            r = subprocess.run(["bash", "-c", 'body=$(cat "$1"); printf \'%s\' "$body" | sha256sum | cut -d\' \' -f1',
                                "_", body_file], capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), FIXED_BODY_SHA)
            # agent-dispatch.sh _body_sha256, with the body read as review-pr reads it
            r = subprocess.run(["bash", "-c", 'source "$1" 2>/dev/null; body=$(jq -r \'.body // ""\' "$2"); '
                                '_body_sha256 "$body"', "_", DISPATCH, meta_file],
                               capture_output=True, text=True)
            self.assertEqual(r.stdout.strip().splitlines()[-1], FIXED_BODY_SHA)
            # the hash subcommand, the body on stdin
            r = subprocess.run([sys.executable, PATH, "hash"], input=FIXED_BODY.encode("utf-8"),
                               capture_output=True)
            self.assertEqual(r.stdout.decode().strip(), FIXED_BODY_SHA)

    def bash_hash(self, printf_format):
        """agent-dispatch.sh _body_sha256 of the body printf <format> makes,
        read through $(...) as review-pr and po-act.sh read a body."""
        r = subprocess.run(["bash", "-c", 'source "$1" 2>/dev/null; body=$(printf "$2" 2>/dev/null); '
                            '_body_sha256 "$body" 2>/dev/null', "_", DISPATCH, printf_format],
                           capture_output=True, text=True)
        return r.stdout.strip().splitlines()[-1]

    def test_a_nul_is_dropped_in_both_paths(self):
        want = rr.body_sha256("a\0b\n\n")
        self.assertEqual(want, rr.body_sha256("ab"))
        self.assertEqual(self.bash_hash("a\\0b\\n\\n"), want)
        r = subprocess.run([sys.executable, PATH, "hash"], input=b"a\0b\n", capture_output=True)
        self.assertEqual(r.stdout.decode().strip(), want)

    def test_a_lone_surrogate_never_raises_and_matches_the_bash_path(self):
        # GitHub's "\ud800" reaches bash through gh (Go JSON) as U+FFFD
        want = rr.body_sha256("x\ud800y")
        self.assertRegex(want, rr.BODY_RE)
        self.assertEqual(want, rr.body_sha256("x�y"))
        self.assertEqual(want, rr.body_sha256(json.loads('"x\\ud800y"')))
        self.assertEqual(self.bash_hash("x\\357\\277\\275y"), want)
        # an invalid UTF-8 byte on stdin is U+FFFD too
        r = subprocess.run([sys.executable, PATH, "hash"], input=b"x\xffy", capture_output=True)
        self.assertEqual(r.stdout.decode().strip(), want)
        # a valid surrogate pair is one character, not two U+FFFD
        self.assertEqual(rr.body_sha256("😀"), rr.body_sha256("\U0001F600"))
        self.assertNotEqual(rr.body_sha256("\U0001F600"), rr.body_sha256("��"))


class BodyRecords(Base):
    """The body hash of the PR body a run was started with (cfgms-tooling
    #205): in the pending and the counted record, a count filter, and
    body-changed."""

    def test_start_writes_the_body_and_collect_copies_it(self):
        run_id, _ = self.passed(body=B1)
        with open(os.path.join(self.base, "pending", run_id + ".json")) as fh:
            pend = json.load(fh)
        self.assertEqual(pend["body"], B1)
        self.later()
        rr.collect()
        rec = self.record(run_id)
        self.assertEqual((rec["body"], rec["started_at"], rec["verdict"]), (B1, pend["started_at"], "PASS"))
        with self.assertRaises(ValueError):
            rr.start("7", HEAD_A, "not a hash")

    def test_count_with_a_body_counts_only_runs_of_that_body(self):
        self.passed(body=B1)
        self.failed(body=B1)
        self.later()
        self.assertEqual(rr.count("7", HEAD_A), (1, 1))  # no body: as before
        self.assertEqual(rr.count("7", HEAD_A, B1), (1, 1))
        self.assertEqual(rr.count("7", HEAD_A, B2), (0, 0))
        self.passed(body=B2)
        self.assertEqual(rr.count("7", HEAD_A, B2), (1, 0))
        self.passed(body=B2)
        self.assertEqual(rr.count("7", HEAD_A, B2), (2, 0))
        env = dict(os.environ)
        r = subprocess.run([sys.executable, PATH, "count", "7", HEAD_A, B2], capture_output=True, text=True, env=env)
        self.assertEqual(r.stdout.strip(), "pass=2 fail=0")
        r = subprocess.run([sys.executable, PATH, "count", "7", HEAD_A, B1], capture_output=True, text=True, env=env)
        self.assertEqual(r.stdout.strip(), "pass=1 fail=1")

    def test_a_record_without_a_body_never_matches_one(self):
        self.passed()
        self.failed()
        self.later()
        self.assertEqual(rr.count("7", HEAD_A), (1, 1))
        for body in (B1, B2):
            self.assertEqual(rr.count("7", HEAD_A, body), (0, 0))
        self.assertEqual(rr.body_changed("7", HEAD_A, B1), "unknown")

    def test_body_changed_reads_the_newest_run_of_the_head(self):
        self.assertEqual(rr.body_changed("7", HEAD_A, B1), "unknown")  # no folder
        a, _ = self.failed(body=B1)
        # pending
        self.assertEqual(rr.body_changed("7", HEAD_A, B1), "no")
        self.assertEqual(rr.body_changed("7", HEAD_A, B2), "yes")
        # another head or PR: no record
        self.assertEqual(rr.body_changed("7", HEAD_B, B2), "unknown")
        self.assertEqual(rr.body_changed("8", HEAD_A, B2), "unknown")
        b, _ = self.failed(body=B2)
        self.set_started(a, "2026-12-01T00:00:00Z")
        self.set_started(b, "2026-12-01T00:00:01Z")
        self.assertEqual(rr.body_changed("7", HEAD_A, B2), "no")
        self.assertEqual(rr.body_changed("7", HEAD_A, B1), "yes")
        # counted: the same answer
        self.later()
        rr.collect()
        self.assertEqual(os.listdir(os.path.join(self.base, "pending")), [])
        self.assertEqual(rr.body_changed("7", HEAD_A, B2), "no")
        self.assertEqual(rr.body_changed("7", HEAD_A, B1), "yes")
        # a newer run with no body hash: unknown
        c, _ = self.failed()
        self.set_started(c, "2026-12-01T00:00:02Z")
        self.assertEqual(rr.body_changed("7", HEAD_A, B2), "unknown")

    def test_body_changed_command_line(self):
        env = dict(os.environ)
        self.failed(body=B1)
        for body, want in ((B1, "no"), (B2, "yes")):
            r = subprocess.run([sys.executable, PATH, "body-changed", "7", HEAD_A, body],
                               capture_output=True, text=True, env=env)
            self.assertEqual((r.stdout.strip(), r.returncode), (want, 0))
        for args in (["body-changed", "7", HEAD_A], ["body-changed", "7", HEAD_A, "xyz"],
                     ["body-changed", "7", "abc", B1]):
            r = subprocess.run([sys.executable, PATH] + args, capture_output=True, text=True, env=env)
            self.assertEqual(r.stdout.strip(), "unknown", args)
            self.assertNotEqual(r.returncode, 0, args)

    def test_cancel_drops_a_run_that_never_started(self):
        run_id, box = self.failed(body=B1)
        r = subprocess.run([sys.executable, PATH, "cancel", run_id], capture_output=True, text=True,
                           env=dict(os.environ))
        self.assertEqual(r.returncode, 0)
        self.assertFalse(os.path.lexists(os.path.join(self.base, "pending", run_id + ".json")))
        self.assertFalse(os.path.lexists(box))
        self.assertEqual(rr.body_changed("7", HEAD_A, B2), "unknown")


class BodyChangedFailsClosed(Base):
    """An untrusted record folder: body-changed prints "unknown", and both
    layers (agent-dispatch.sh _slice_review_is_stale and the preflight's
    _reviewed_head) refuse the re-review of a FAILed head."""

    def setUp(self):
        super().setUp()
        self.gh_dir = os.path.join(self.tmp.name, "bin")
        os.mkdir(self.gh_dir)
        with open(os.path.join(self.gh_dir, "gh"), "w") as fh:
            fh.write(FAKE_GH)
        os.chmod(os.path.join(self.gh_dir, "gh"), 0o700)
        self.fixture = os.path.join(self.tmp.name, "pr.json")
        body = ("<!-- cfgms-acceptance-review -->\n## Acceptance Review — FAIL\nReviewed head: %s\n\nthe body"
                % HEAD_A)
        with open(self.fixture, "w") as fh:
            json.dump({"comments": [{"createdAt": "2026-12-01T10:00:00Z", "author": {"login": "pipeline"},
                                     "body": body}]}, fh)
        # the head was reviewed with body B1; the body is now B2
        self.failed(body=B1)

    def dispatch_layer(self):
        """(exit code, output) of _slice_review_is_stale 7 HEAD_A B2."""
        env = dict(os.environ, GH_FIXTURE=self.fixture, PATH=self.gh_dir + os.pathsep + os.environ["PATH"])
        r = subprocess.run(["bash", "-c", 'source "$1" 2>/dev/null\n'
                            '_check_author_permission() { echo internal; }\n'
                            '_slice_review_is_stale 7 "$2" "$3"', "_", DISPATCH, HEAD_A, B2],
                           capture_output=True, text=True, env=env)
        return r.returncode, r.stdout.strip()

    def preflight_layer(self):
        """_reviewed_head of the preflight for the same PR."""
        pf_path = os.path.join(SCRIPT_DIR, "..", "po-cycle-preflight.py")
        spec_pf = importlib.util.spec_from_file_location("preflight_205", pf_path)
        pf = importlib.util.module_from_spec(spec_pf)
        spec_pf.loader.exec_module(pf)
        return pf._reviewed_head({"pr": 7, "head_oid": HEAD_A, "latest_review_verdict": "fail",
                                  "latest_review_head": HEAD_A, "body_sha256": B2})

    def test_a_trusted_folder_lets_both_layers_review_again(self):
        self.assertEqual(self.dispatch_layer()[0], 1)
        self.assertFalse(self.preflight_layer())

    def test_an_untrusted_folder_is_unknown_and_both_layers_refuse(self):
        os.chmod(self.base, 0o777)
        try:
            r = subprocess.run([sys.executable, PATH, "body-changed", "7", HEAD_A, B2],
                               capture_output=True, text=True, env=dict(os.environ))
            self.assertEqual(r.stdout.strip(), "unknown")
            with self.assertRaises(rr.Untrusted):
                rr.body_changed("7", HEAD_A, B2)
            self.assertEqual(self.dispatch_layer(), (0, "head_already_reviewed"))
            self.assertTrue(self.preflight_layer())
        finally:
            os.chmod(self.base, 0o700)


class PrivateFindings(Base):
    """The private findings of a review of a keyed slice: `collect` copies the
    reviewer's private-findings.md to <base>/private/<run_id>.md (no link
    followed, size cap, valid UTF-8; the folder is 0700 and never mounted)."""

    TEXT = "Finding 1: a plain note for the owner.\nFinding 2: another one é中.\n"

    def with_findings(self, data, verdict="PASS", findings=0, pr=7, head=HEAD_A, keyed=True):
        run_id, box = self.run_review(pr, head, {"pr": pr, "head": head, "verdict": verdict, "findings": findings},
                                      keyed=keyed)
        if data is not None:
            with open(os.path.join(box, rr.PRIVATE_FILE), "wb") as fh:
                fh.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return run_id, box

    def copy_path(self, run_id):
        return os.path.join(self.base, rr.PRIVATE_DIR, run_id + ".md")

    def test_a_findings_file_is_copied_private_and_the_outbox_is_cleared(self):
        run_id, box = self.with_findings(self.TEXT, "FAIL", 2)
        self.later()
        self.assertEqual(rr.collect(), 1)
        dest = self.copy_path(run_id)
        with open(dest, "rb") as fh:
            self.assertEqual(fh.read(), self.TEXT.encode("utf-8"))
        self.assertEqual(stat.S_IMODE(os.lstat(dest).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(os.path.join(self.base, rr.PRIVATE_DIR)).st_mode), 0o700)
        self.assertFalse(os.path.lexists(box))
        # the counted record holds the verdict, never the text
        self.assertEqual(self.record(run_id)["verdict"], "FAIL")
        with open(os.path.join(self.base, "runs", run_id + ".json")) as fh:
            self.assertNotIn("Finding", fh.read())

    def test_no_findings_file_makes_no_private_folder(self):
        run_id, _ = self.with_findings(None)
        self.later()
        self.assertEqual(rr.collect(), 1)
        self.assertFalse(os.path.lexists(os.path.join(self.base, rr.PRIVATE_DIR)))

    def test_a_link_is_not_followed(self):
        secret = os.path.join(self.tmp.name, "secret.txt")
        with open(secret, "w") as fh:
            fh.write("outside text\n")
        run_id, box = self.with_findings(None)
        os.symlink(secret, os.path.join(box, rr.PRIVATE_FILE))
        self.later()
        self.assertEqual(rr.collect(), 1)
        self.assertFalse(os.path.lexists(self.copy_path(run_id)))
        # the verdict is still counted
        self.assertEqual(self.record(run_id)["verdict"], "PASS")

    def test_a_file_over_the_cap_is_not_copied(self):
        run_id, _ = self.with_findings(b"a" * (rr.PRIVATE_MAX + 1))
        at_cap, _ = self.with_findings(b"b" * rr.PRIVATE_MAX, pr=8)
        self.later()
        self.assertEqual(rr.collect(), 2)
        self.assertFalse(os.path.lexists(self.copy_path(run_id)))
        self.assertTrue(os.path.isfile(self.copy_path(at_cap)))

    def test_bad_utf8_and_nul_are_not_copied(self):
        bad, _ = self.with_findings(b"ok text \xff\xfe broken\n")
        nul, _ = self.with_findings("ok text\0more\n", pr=8)
        self.later()
        self.assertEqual(rr.collect(), 2)
        self.assertFalse(os.path.lexists(self.copy_path(bad)))
        self.assertFalse(os.path.lexists(self.copy_path(nul)))

    def test_a_directory_in_place_of_the_file_is_not_copied(self):
        run_id, box = self.with_findings(None)
        os.mkdir(os.path.join(box, rr.PRIVATE_FILE))
        self.later()
        self.assertEqual(rr.collect(), 1)
        self.assertFalse(os.path.lexists(self.copy_path(run_id)))

    def test_an_open_private_folder_refuses_and_the_run_stays_pending(self):
        run_id, box = self.with_findings(self.TEXT)
        os.mkdir(os.path.join(self.base, rr.PRIVATE_DIR), 0o755)
        os.chmod(os.path.join(self.base, rr.PRIVATE_DIR), 0o755)
        self.later()
        self.assertEqual(rr.collect(), 0)
        # nothing was lost: the run is still pending and its outbox is there
        self.assertTrue(os.path.isfile(os.path.join(self.base, "pending", run_id + ".json")))
        self.assertTrue(os.path.isfile(os.path.join(box, rr.PRIVATE_FILE)))
        self.assertFalse(os.path.lexists(os.path.join(self.base, "runs", run_id + ".json")))
        self.assertEqual(os.listdir(os.path.join(self.base, rr.PRIVATE_DIR)), [])
        # a folder that others can only read is refused too (not readable by other users)
        os.chmod(os.path.join(self.base, rr.PRIVATE_DIR), 0o750)
        self.assertEqual(rr.collect(), 0)
        os.chmod(os.path.join(self.base, rr.PRIVATE_DIR), 0o700)
        self.assertEqual(rr.collect(), 1)
        self.assertTrue(os.path.isfile(self.copy_path(run_id)))

    def test_a_private_folder_that_is_a_link_refuses(self):
        run_id, _ = self.with_findings(self.TEXT)
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        os.mkdir(elsewhere, 0o700)
        os.symlink(elsewhere, os.path.join(self.base, rr.PRIVATE_DIR))
        self.later()
        self.assertEqual(rr.collect(), 0)
        self.assertEqual(os.listdir(elsewhere), [])

    def test_a_copy_is_never_replaced(self):
        run_id, _ = self.with_findings(self.TEXT)
        os.mkdir(os.path.join(self.base, rr.PRIVATE_DIR), 0o700)
        with open(self.copy_path(run_id), "w") as fh:
            fh.write("first copy\n")
        self.later()
        self.assertEqual(rr.collect(), 1)
        with open(self.copy_path(run_id)) as fh:
            self.assertEqual(fh.read(), "first copy\n")

    def test_the_findings_are_kept_when_the_reviewer_exited_with_an_error(self):
        # the verdict is NONE (not counted), but the owner still needs the notes
        run_id, _ = self.with_findings(self.TEXT)
        os.environ["FAKE_DOCKER_STATES"] = "exited:1"
        self.later()
        self.assertEqual(rr.collect(), 1)
        self.assertEqual(self.record(run_id)["verdict"], "NONE")
        self.assertTrue(os.path.isfile(self.copy_path(run_id)))

    # ---- keyed runs only, the field, and one bad folder stops one run only

    def test_a_run_that_is_not_keyed_copies_nothing_and_has_no_field(self):
        run_id, box = self.with_findings(self.TEXT, keyed=False)
        self.later()
        self.assertEqual(rr.collect(), 1)
        self.assertFalse(os.path.lexists(os.path.join(self.base, rr.PRIVATE_DIR)))
        self.assertNotIn("private_findings", self.record(run_id))

    def test_the_start_record_says_keyed_only_for_a_keyed_run(self):
        a, _ = rr.start("7", HEAD_A, keyed=True)
        b, _ = rr.start("8", HEAD_A)
        for rid, want in ((a, True), (b, None)):
            with open(os.path.join(self.base, "pending", rid + ".json")) as fh:
                self.assertEqual(json.load(fh).get("keyed"), want)

    def test_the_command_start_keyed_marks_the_run(self):
        r = subprocess.run([sys.executable, "-I", PATH, "start-keyed", "7", HEAD_A, "a" * 64],
                           capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual(r.returncode, 0, r.stderr)
        files = os.listdir(os.path.join(self.base, "pending"))
        self.assertEqual(len(files), 1, (r.stdout, files))
        with open(os.path.join(self.base, "pending", files[0])) as fh:
            self.assertIs(json.load(fh).get("keyed"), True)

    def test_the_field_says_copied_dropped_or_none(self):
        copied, _ = self.with_findings(self.TEXT, pr=7)
        dropped, _ = self.with_findings(b"bad \xff text", pr=8)
        none, _ = self.with_findings(None, pr=9)
        self.later()
        self.assertEqual(rr.collect(), 3)
        self.assertEqual(self.record(copied)["private_findings"], "copied")
        self.assertEqual(self.record(dropped)["private_findings"], "dropped")
        self.assertEqual(self.record(none)["private_findings"], "none")

    def test_one_untrusted_private_folder_stops_only_its_own_run(self):
        keyed, _ = self.with_findings(self.TEXT, pr=7)
        plain, _ = self.with_findings(None, pr=8, keyed=False)
        os.mkdir(os.path.join(self.base, rr.PRIVATE_DIR), 0o755)
        os.chmod(os.path.join(self.base, rr.PRIVATE_DIR), 0o755)
        self.later()
        self.assertEqual(rr.collect(), 1)
        self.assertTrue(os.path.isfile(os.path.join(self.base, "pending", keyed + ".json")))
        self.assertTrue(os.path.isfile(os.path.join(self.base, "runs", plain + ".json")))

    def test_the_private_folder_must_be_a_directory(self):
        run_id, _ = self.with_findings(self.TEXT)
        with open(os.path.join(self.base, rr.PRIVATE_DIR), "w") as fh:
            fh.write("a file")
        self.later()
        self.assertEqual(rr.collect(), 0)
        self.assertTrue(os.path.isfile(os.path.join(self.base, "pending", run_id + ".json")))

    def test_the_private_folder_must_belong_to_this_user(self):
        run_id, _ = self.with_findings(self.TEXT)
        os.mkdir(os.path.join(self.base, rr.PRIVATE_DIR), 0o700)
        # the other folders are trusted by name here: only the private folder is under test
        saved = rr._trusted_dir
        rr._trusted_dir = lambda path: None
        os.environ["CFGMS_TEST_REVIEW_RECORD_UID"] = str(os.geteuid() + 1)
        try:
            self.later()
            self.assertEqual(rr.collect(), 0)
            os.environ.pop("CFGMS_TEST_REVIEW_RECORD_UID")
            self.assertEqual(rr.collect(), 1)
        finally:
            rr._trusted_dir = saved

    def test_the_private_folder_mode_is_checked_for_group_and_other(self):
        for mode in (0o710, 0o701, 0o770, 0o707, 0o750, 0o705):
            run_id, _ = self.with_findings(self.TEXT, pr=int(mode))
            d = os.path.join(self.base, rr.PRIVATE_DIR)
            if not os.path.isdir(d):
                os.mkdir(d, 0o700)
            os.chmod(d, mode)
            self.later()
            self.assertEqual(rr.collect(), 0, oct(mode))
            os.chmod(d, 0o700)
            self.assertEqual(rr.collect(), 1, oct(mode))

    def test_the_size_limit_is_the_wake_note_cap_and_the_prompt_stays_under_it(self):
        spec2 = importlib.util.spec_from_file_location(
            "retry_rule_t", os.path.join(SCRIPT_DIR, "..", "fsm", "retry_rule.py"))
        rule = importlib.util.module_from_spec(spec2)
        spec2.loader.exec_module(rule)
        self.assertEqual(rr.PRIVATE_MAX, rule.NOTE_MAX_BYTES)
        with open(DISPATCH) as fh:
            src = fh.read()
        m = re.search(r"private-findings\.md\\`[^\n]*\n\s+(\d+) KiB", src)
        self.assertIsNotNone(m)
        self.assertLessEqual(int(m.group(1)) * 1024, rr.PRIVATE_MAX)

    def test_no_container_mount_names_the_private_folder(self):
        with open(DISPATCH) as fh:
            src = fh.read()
        mounts = [ln for ln in src.splitlines()
                  if re.search(r"-v\s+\"[^\"]*(/private|PRIVATE_DIR|review-verdicts)", ln)]
        self.assertEqual(mounts, [])
        # the only record-folder mount is the one outbox, at /review-verdict
        self.assertEqual(len([ln for ln in src.splitlines() if ":/review-verdict" in ln and "-v" in ln]), 1)


class Wiring(unittest.TestCase):
    def test_the_supervisor_snapshot_carries_the_module_the_preflight_imports(self):
        # po-cycle-preflight.py imports review_record.py at load time; an FSM
        # run executes the preflight from its tooling snapshot, so the
        # snapshot must hold this file too.
        with open(os.path.join(SCRIPT_DIR, "..", "po-cycle-preflight.py")) as fh:
            self.assertIn('"review_record.py"', fh.read())
        with open(os.path.join(SCRIPT_DIR, "..", "fsm", "supervisor.py")) as fh:
            src = fh.read()
        files = src[src.index("TOOLING_SNAPSHOT_FILES = ("):]
        files = files[:files.index("\n)")]
        self.assertIn('"scripts/review_record.py"', files)
        # lib/public-text-check.py imports these two; a keyed comment in a run needs them
        self.assertIn('"scripts/private_review.py"', files)
        self.assertIn('"scripts/keyed_branch.py"', files)
        for name in ("private_review.py", "keyed_branch.py"):
            self.assertTrue(os.path.isfile(os.path.join(SCRIPT_DIR, "..", name)), name)


if __name__ == "__main__":
    unittest.main()
