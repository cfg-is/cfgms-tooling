#!/usr/bin/env python3
"""The PR and base-branch validator (scripts/fsm/prvalidate.py,
agent-dispatch.sh validate-pr / validate-develop / cleanup-stale; DESIGN.md
§7.1). Fake podman and fake gh on PATH (scripts/tests/fsm_fakes): no real
container runs and no status reaches GitHub."""
import json
import os
import subprocess
import sys
import time
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib as L  # noqa: E402

import prvalidate  # noqa: E402
import validator  # noqa: E402

PRV = L.FSM / "prvalidate.py"
DISPATCH = L.TOOLING / "scripts" / "agent-dispatch.sh"
IMAGE = "sha256:" + "ab" * 32


class Base(unittest.TestCase):
    def setUp(self):
        self.f = L.Fixture("prv")
        self.vhome = self.f.root / "vhome"
        self.tooling = self.f.root / "tooling-src"
        self.tooling.mkdir()
        L.git(self.tooling, "init", "-q", "-b", "main")
        (self.tooling / "TOOLING_MARK").write_text("tooling\n")
        L.git(self.tooling, "add", "TOOLING_MARK")
        L.git(self.tooling, "commit", "-qm", "tooling")
        self.tsha = L.git(self.tooling, "rev-parse", "HEAD")
        # the checkout whose build inputs the image gate would compare
        self.img = self.f.root / "img-repo"
        (self.img / ".claude" / "tooling" / "devcontainer").mkdir(parents=True)
        (self.img / ".claude" / "tooling" / "devcontainer" / "Dockerfile").write_text("FROM x\n")
        L.git(self.img, "init", "-q", "-b", "develop")
        L.git(self.img, "add", "-A")
        L.git(self.img, "commit", "-qm", "img")

    def tearDown(self):
        self.f.cleanup()

    # --- fixture helpers ---------------------------------------------------
    def commit(self, files, tooling=None, parent="origin/develop", ref=None, branch="work"):
        """A commit on `parent` with `files` and the .claude/tooling gitlink
        at `tooling` (default: the fixture tooling commit), pushed to `ref`."""
        s = self.f.seed
        L.git(s, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
        L.git(s, "checkout", "-q", "-B", branch, parent)
        for path, content in files.items():
            p = s / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
            L.git(s, "add", path)
        L.git(s, "update-index", "--add", "--cacheinfo",
              f"160000,{tooling or self.tsha},.claude/tooling")
        L.git(s, "commit", "-qm", "change")
        sha = L.git(s, "rev-parse", "HEAD")
        if ref:
            L.git(s, "push", "-q", "-f", "origin", f"{sha}:{ref}")
        return sha

    def pr(self, n, files=None, **kw):
        return self.commit(files or {"src/new.go": "package src\n"}, ref=f"refs/pull/{n}/head",
                           branch=f"pr-{n}", **kw)

    def env(self, **extra):
        e = self.f.env(CFGMS_VALIDATOR_HOME=str(self.vhome), FSM_FAKE_LEASE="free",
                       FSM_FAKE_IMAGE_ID=IMAGE, CFGMS_PRV_FOREGROUND="1",
                       CFGMS_PR_VALIDATE_TIMEOUT_MIN="5",
                       # never the public tooling repository from a suite
                       CFGMS_TOOLING_URL=str(self.tooling))
        e.update(extra)
        return e

    def start(self, *args, **extra):
        p = subprocess.run([sys.executable, str(PRV), "start", "--tooling-src", str(self.tooling),
                            *args], capture_output=True, text=True, env=self.env(**extra),
                           timeout=120, cwd=str(self.f.root))
        return p.returncode, p.stdout.strip(), p.stderr

    def statuses(self, sha=None):
        return [s for s in self.f.gh().get("statuses", []) if sha is None or s["sha"] == sha]

    def helper(self, verb):
        return [r["argv"] for r in self.f.records("pipeline-helper") if r["argv"][0] == verb]

    def validations(self):
        return self.f.records("docker-validate")

    def seed_containers(self, containers):
        st = self.f.docker_state
        st.mkdir(parents=True, exist_ok=True)
        (st / "containers.json").write_text(json.dumps(containers))


class TestStartPR(Base):
    def test_internal_pr_runs_once_and_posts_pending_then_success(self):
        head = self.pr(7)
        develop = self.f.remote_head("develop")
        rc, out, err = self.start("--pr", "7", "--head", head)
        self.assertEqual((rc, out), (0, f"VALIDATE_DISPATCHED:pr-7:{head[:7]}"), err)
        v = self.validations()
        self.assertEqual(len(v), 1)
        v = v[0]
        # clone shape: HEAD = merge base, index = the head's tree, origin/<base> = base tip
        self.assertEqual(v["head"], develop)
        self.assertEqual(v["validated_tree"], self.f.remote_tree(head))
        self.assertEqual(v["origin_develop"], develop)
        self.assertEqual(v["tooling_files"], ["TOOLING_MARK"], "tooling at the head's pointer")
        self.assertEqual(v["name"], "cfg-validate-pr-7")
        self.assertEqual((v["labels"]["kind"], v["labels"]["mode"], v["labels"]["pr"]),
                         ("validate", "pr", "7"))
        # the validator-only shared cache, never a named agent volume
        shared = [h for h in v["mounts"].values() if "/shared/" in h]
        self.assertEqual(len(shared), 3, v["mounts"])
        for sub in ("go-build", "golangci-lint", "staticcheck"):
            self.assertTrue(v["mounts"][f"/home/agent/.cache/{sub}"].startswith(
                str(self.vhome / "shared")), sub)
        sts = self.statuses(head)
        self.assertEqual([s["state"] for s in sts], ["pending", "success"])
        for s in sts:
            self.assertEqual(s["context"], "validator")
            self.assertLessEqual(len(s["description"]), 140)
            self.assertNotIn("target_url", s)
        self.assertEqual(self.helper("lease-acquire")[0][1], "val-pr-7")
        self.assertEqual(self.helper("lease-release"), [["lease-release", "val-pr-7"]])
        self.assertTrue((self.vhome / "logs" / f"pr-7-{head[:7]}.log").is_file())
        self.assertEqual(list((self.vhome / "clones").iterdir()), [], "clone removed")
        self.assertEqual(list((self.vhome / "caches").iterdir()), [], "per-run cache removed")
        rec = json.loads((self.vhome / "heads" / f"{head}.json").read_text())
        self.assertEqual((rec["attempts"], rec["last"]), (1, "pass"))
        # every gh call carried the host token; no docker call did
        self.assertTrue(all(r["gh_token_env"] for r in self.f.records("gh")))
        self.assertTrue(all(not r["gh_env"] for r in self.f.records("docker")))

    def test_same_key_is_cached(self):
        head = self.pr(7)
        self.assertEqual(self.start("--pr", "7", "--head", head)[0], 0)
        rc, out, _ = self.start("--pr", "7", "--head", head)
        self.assertEqual((rc, out), (0, f"VALIDATE_CACHED:pr-7:{head[:7]}"))
        self.assertEqual(len(self.validations()), 1, "no second run")
        self.assertEqual([s["state"] for s in self.statuses(head)], ["pending", "success", "success"])
        # another image is another validator: no cache hit
        rc, out, _ = self.start("--pr", "7", "--head", head, FSM_FAKE_IMAGE_ID="sha256:" + "cd" * 32)
        self.assertEqual(out, f"VALIDATE_DISPATCHED:pr-7:{head[:7]}")
        self.assertEqual(len(self.validations()), 2)

    def test_unknown_image_runs_without_cache_or_shared_mounts(self):
        head = self.pr(7)
        rc, out, _ = self.start("--pr", "7", "--head", head, FSM_FAKE_IMAGE_ID="")
        self.assertEqual(out, f"VALIDATE_DISPATCHED:pr-7:{head[:7]}")
        mounts = self.validations()[0]["mounts"]
        self.assertNotIn("/home/agent/.cache/golangci-lint", mounts)
        self.assertIn(str(self.vhome / "caches"), mounts["/home/agent/.cache/go-build"])
        rc, out, _ = self.start("--pr", "7", "--head", head, FSM_FAKE_IMAGE_ID="")
        self.assertTrue(out.startswith("VALIDATE_DISPATCHED"), "no key without an image id")

    def test_moved_head_is_refused_and_posts_nothing(self):
        self.pr(7)
        rc, out, _ = self.start("--pr", "7", "--head", "f" * 40)
        self.assertEqual((rc, out), (3, "VALIDATE_REFUSED:head_moved"))
        self.assertEqual(self.statuses(), [])
        self.assertEqual(self.helper("lease-acquire"), [])
        self.assertEqual(self.validations(), [])

    def test_failure_posts_failure_without_log_text_and_is_not_cached(self):
        head = self.pr(7, {"src/new.go": "package src\n// FAIL_VALIDATION\n"})
        rc, out, _ = self.start("--pr", "7", "--head", head)
        self.assertEqual(rc, 0)
        final = self.statuses(head)[-1]
        self.assertEqual(final["state"], "failure")
        self.assertIn("exit 2", final["description"])
        self.assertNotIn("FAIL", final["description"], "no log text in the status")
        self.assertIn("FAIL: marker", (self.vhome / "logs" / f"pr-7-{head[:7]}.log").read_text())
        rc, out, _ = self.start("--pr", "7", "--head", head)
        self.assertTrue(out.startswith("VALIDATE_DISPATCHED"), "a failure is never cached")

    def test_infrastructure_exit_posts_error(self):
        head = self.pr(7)
        self.f.plan({"validate": [137]})
        self.start("--pr", "7", "--head", head)
        final = self.statuses(head)[-1]
        self.assertEqual(final["state"], "error")
        self.assertIn("137", final["description"])

    def test_missing_tooling_commit_is_an_error_not_a_failure(self):
        head = self.pr(7, tooling="2" * 40)
        rc, out, _ = self.start("--pr", "7", "--head", head,
                                CFGMS_TOOLING_URL=str(self.f.root / "no-such-repo"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.validations(), [], "no container without the tooling")
        self.assertEqual([s["state"] for s in self.statuses(head)], ["pending", "error"])
        self.assertEqual(self.helper("lease-release"), [["lease-release", "val-pr-7"]])

    def test_throwaway_cache_mounts_only_run_folders(self):
        head = self.pr(7)
        self.start("--pr", "7", "--head", head, "--cache", "throwaway")
        mounts = self.validations()[0]["mounts"]
        self.assertNotIn("/home/agent/.cache/golangci-lint", mounts)
        self.assertNotIn("/shared/", mounts["/home/agent/.cache/go-build"])
        self.assertFalse((self.vhome / "shared").exists(), "the shared cache is not touched")

    def test_capacity_and_validator_limit_defer(self):
        head = self.pr(7)
        rc, out, _ = self.start("--pr", "7", "--head", head,
                                FSM_FAKE_CAPACITY="CAPACITY_FULL:memory:slots=0")
        self.assertEqual((rc, out[:35]), (0, "VALIDATE_DEFERRED:resources (CAPACI"))
        self.seed_containers({"cfg-validate-pr-9": {"status": "running", "exit_code": 0,
                                                    "labels": {"cfg-agent": "true"}, "logs": ""}})
        rc, out, _ = self.start("--pr", "7", "--head", head, CFGMS_PR_VALIDATE_MAX="1")
        self.assertEqual(out, "VALIDATE_DEFERRED:resources (validators 1/1)")
        # the default is 2: the capacity gate, not the count, is the limit
        rc, out, _ = self.start("--pr", "7", "--head", head)
        self.assertTrue(out.startswith("VALIDATE_DISPATCHED"), out)
        self.assertEqual([s["state"] for s in self.statuses(head)], ["pending", "success"],
                         "nothing posted while deferred")

    def test_lease_of_another_host_defers_and_own_old_run_is_taken_over(self):
        head = self.pr(7)
        rc, out, _ = self.start("--pr", "7", "--head", head, FSM_FAKE_ACQUIRE="held")
        self.assertEqual(out, "VALIDATE_DEFERRED:lease_held")
        rc, out, _ = self.start("--pr", "7", "--head", head, FSM_FAKE_LEASE="held")
        self.assertTrue(out.startswith("VALIDATE_DISPATCHED"), out)
        self.assertEqual(self.helper("lease-renew")[0][1], "val-pr-7")
        rms = [r["argv"] for r in self.f.records("docker") if r["argv"][:2] == ["rm", "-f"]]
        self.assertIn(["rm", "-f", "cfg-validate-pr-7"], rms, "an older container is removed")

    def test_base_branch_knob_is_used(self):
        L.git(self.f.seed, "push", "-q", "origin", "develop:main")
        head = self.commit({"src/x.go": "package src\n"}, parent="origin/main", ref="refs/pull/8/head")
        rc, out, _ = self.start("--pr", "8", "--head", head, CFGMS_BASE_BRANCH="main")
        self.assertTrue(out.startswith("VALIDATE_DISPATCHED"), out)
        v = self.validations()[0]
        self.assertIn("refs/remotes/origin/main", v["origin_refs"])

    def test_bad_arguments_are_refused(self):
        self.assertEqual(self.start("--pr", "7", "--head", "abc")[:2], (3, "VALIDATE_REFUSED:bad_head_argument"))
        self.assertEqual(self.start("--pr", "7", "--head", "a" * 40, CFGMS_BASE_BRANCH="a..b")[:2],
                         (3, "VALIDATE_REFUSED:bad_base_branch"))


class TestSupersede(Base):
    def test_superseded_run_posts_nothing_and_keeps_the_lease(self):
        head = self.pr(7)
        old = dict(os.environ)
        os.environ.update(self.env())
        try:
            home = prvalidate.Home()
            t = prvalidate.Target(pr=7, head=head)
            info = prvalidate.prepare(home, t)
            posted, released = [], []

            class Docker:
                def image_id(self, image): return ""
                def rm_force(self, n): pass
                def running_names(self, prefix): return []
                def run_detached(self, argv):
                    # a newer run of the same PR takes over while this one runs
                    home.set_owner("pr-7", {"token": "newer"})
                def wait(self, n, t): return 0
                def logs_tail(self, n, lines): return "ok"
                def kill(self, n): pass

            class Gh:
                def post_status(self, sha, state, desc, ctx): posted.append(state); return True

            class Helper:
                def lease_release(self, key): released.append(key)

            svc = prvalidate.Services(Docker(), Gh(), Helper())
            home.set_owner("pr-7", {"token": "mine"})
            job = {"target": t.to_dict(), "token": "mine", "cache": "throwaway", "image": "",
                   "key": None, "tooling_src": str(self.tooling), **info}
            jf = home.p("jobs", "j.json")
            jf.write_text(json.dumps(job))
            res = prvalidate.execute(home, svc, jf)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(res["verdict"], "pass")
        self.assertEqual(posted, [], "the newer run posts")
        self.assertEqual(released, [], "the newer run holds the lease")


class TestDevelop(Base):
    def test_develop_tip_is_validated_and_recorded(self):
        tip = self.commit({"src/d.go": "package src\n"}, ref="refs/heads/develop", branch="d")
        parent = L.git(self.f.seed, "rev-parse", f"{tip}^1")
        rc, out, _ = self.start("--develop", tip)
        self.assertEqual((rc, out), (0, f"VALIDATE_DISPATCHED:develop:{tip[:7]}"))
        v = self.validations()[0]
        self.assertEqual((v["name"], v["head"], v["origin_develop"]),
                         ("cfg-validate-develop", parent, parent))
        self.assertEqual(v["validated_tree"], self.f.remote_tree(tip))
        self.assertEqual([s["state"] for s in self.statuses(tip)], ["pending", "success"])
        rec = json.loads((self.vhome / "develop.json").read_text())
        self.assertEqual((rec["sha"], rec["verdict"]), (tip, "pass"))
        self.assertEqual(self.helper("lease-acquire")[0][1], "val-develop")

    def test_develop_failure_is_recorded_and_moved_tip_refused(self):
        tip = self.commit({"src/d.go": "// FAIL_VALIDATION\n"}, ref="refs/heads/develop", branch="d")
        self.start("--develop", tip)
        self.assertEqual(json.loads((self.vhome / "develop.json").read_text())["verdict"], "fail")
        self.assertEqual(self.statuses(tip)[-1]["state"], "failure")
        rc, out, _ = self.start("--develop", "e" * 40)
        self.assertEqual((rc, out), (3, "VALIDATE_REFUSED:head_moved"))


class TestSharedCache(unittest.TestCase):
    def test_generation_per_day_and_image_old_ones_pruned(self):
        import tempfile
        import shutil
        root = Path(tempfile.mkdtemp(prefix="prv-cache-"))
        try:
            day = 1_800_000_000
            g1 = validator.shared_cache("sha256:" + "1" * 64, now=day, root=root)
            self.assertEqual(sorted(p.name for p in g1.iterdir()),
                             [".last-used", "go-build", "golangci-lint", "staticcheck"])
            (g1 / "go-build" / "x").write_text("x")
            self.assertEqual(validator.shared_cache("sha256:" + "1" * 64, now=day + 60, root=root), g1)
            self.assertTrue((g1 / "go-build" / "x").exists(), "same day, same image: kept")
            g2 = validator.shared_cache("sha256:" + "2" * 64, now=day + 120, root=root)
            self.assertNotEqual(g1, g2)
            self.assertTrue(g1.exists(), "a generation used minutes ago is kept")
            g3 = validator.shared_cache("sha256:" + "2" * 64, now=day + 86400 + 7 * 3600, root=root)
            self.assertNotEqual(g2, g3, "a new day is a new generation")
            self.assertFalse(g1.exists())
            self.assertFalse(g2.exists())
            self.assertIsNone(validator.shared_cache("", root=root))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_a_timeout_status_names_the_time_it_ran(self):
        for secs, want in ((4502, 75), (6303, 105), (0, 75)):
            state, text = prvalidate.describe({"verdict": "infra_error", "timed_out": True,
                                               "duration_seconds": secs}, 75)
            self.assertEqual(state, "error")
            self.assertIn(f"timed out after {want} min", text)

    def test_docker_argv_mounts(self):
        a = validator.docker_argv("n", "r", 1, "pr", "pr=1", "/c/repo", Path("/c/cache"),
                                  base_branch="develop", shared_cache=Path("/v/shared/g"))
        vols = [a[i + 1] for i, x in enumerate(a) if x == "-v"]
        self.assertEqual(vols, ["/c/repo:/fsm/candidate:ro",
                                "/v/shared/g/go-build:/home/agent/.cache/go-build",
                                "/v/shared/g/golangci-lint:/home/agent/.cache/golangci-lint",
                                "/v/shared/g/staticcheck:/home/agent/.cache/staticcheck",
                                "/c/cache/tmp:/home/agent/.cache/fsm-tmp"])
        a = validator.docker_argv("n", "r", 1, "pr", "", "/c/repo", Path("/c/cache"),
                                  base_branch="develop")
        vols = [a[i + 1] for i, x in enumerate(a) if x == "-v"]
        self.assertEqual(vols[1:], ["/c/cache/go-build:/home/agent/.cache/go-build",
                                    "/c/cache/tmp:/home/agent/.cache/fsm-tmp"])


class DispatchBase(Base):
    """Helpers for agent-dispatch.sh validate-pr; no tests of its own, so a
    suite built on it does not run another suite's tests again."""

    def dispatch(self, *args, **extra):
        env = self.env(**{"CFGMS_TEST_REPO_ROOT": str(self.img), "CFGMS_AGENT_CAPACITY_GATE": "off",
                          "CFGMS_TEST_COLLAB_PERM": "admin", **extra})
        p = subprocess.run(["bash", str(DISPATCH), *args], capture_output=True, text=True,
                           env=env, timeout=120, cwd=str(self.f.root))
        return p.returncode, p.stdout.strip().splitlines()[-1:] and p.stdout.strip().splitlines()[-1], p

    def add(self, n, head, **fields):
        s = self.f.gh()
        pr = {"number": n, "headRefName": f"pr-{n}", "headRefOid": head, "title": "t", "body": "",
              "isDraft": False, "state": "OPEN", "author": {"login": "dev"}, "labels": [],
              "headRepositoryOwner": {"login": "cfg-is"}, "isCrossRepository": False,
              "baseRefName": "develop"}
        pr.update(fields)
        s["prs"].append(pr)
        self.f.gh(s)

    def owner(self, target, sha, **fields):
        home = self.vhome / "owners"
        home.mkdir(parents=True, exist_ok=True)
        rec = {"token": "t-" + target, "sha": sha, "started_epoch": time.time(), "pid": os.getpid()}
        rec.update(fields)
        (home / f"{target}.json").write_text(json.dumps(rec))


class TestDispatchGates(DispatchBase):
    """agent-dispatch.sh validate-pr: the GitHub checks before prvalidate."""

    def test_internal_pr_dispatches_with_the_shared_cache(self):
        head = self.pr(7)
        self.add(7, head)
        rc, line, p = self.dispatch("validate-pr", "7", "--head", head)
        self.assertEqual((rc, line), (0, f"VALIDATE_DISPATCHED:pr-7:{head[:7]}"), p.stdout + p.stderr)
        self.assertIn("/shared/", self.validations()[0]["mounts"]["/home/agent/.cache/go-build"])

    def test_refusals(self):
        head = self.pr(7)
        cases = [
            ({"isDraft": True}, {}, "VALIDATE_REFUSED:draft"),
            ({"baseRefName": "release/1"}, {}, "VALIDATE_REFUSED:base_not_develop"),
            ({"state": "CLOSED"}, {}, "VALIDATE_REFUSED:pr_state_CLOSED"),
            ({"headRefOid": "d" * 40}, {}, "VALIDATE_REFUSED:head_moved"),
            ({}, {"CFGMS_TEST_COLLAB_PERM": "read"}, "VALIDATE_REFUSED:external_unreleased"),
            ({"isCrossRepository": True, "headRepositoryOwner": {"login": "someone"}}, {},
             "VALIDATE_REFUSED:external_unreleased"),
        ]
        for n, (fields, env, want) in enumerate(cases, start=20):
            self.add(n, head, **fields)
            rc, line, p = self.dispatch("validate-pr", str(n), "--head", head, **env)
            self.assertEqual((rc, line), (3, want), (fields, p.stdout + p.stderr))
        self.assertEqual(self.statuses(), [])
        self.assertEqual(self.validations(), [])
        rc, line, _ = self.dispatch("validate-pr", "7", "--head", "xyz")
        self.assertEqual((rc, line), (3, "VALIDATE_REFUSED:bad_head_argument"))

    def test_released_fork_pr_runs_with_throwaway_caches(self):
        head = self.pr(9)
        self.add(9, head, isCrossRepository=True, headRepositoryOwner={"login": "someone"},
                 author={"login": "someone"}, labels=[{"name": "human-reviewed:ok"}])
        rc, line, p = self.dispatch("validate-pr", "9", "--head", head,
                                    CFGMS_TEST_COLLAB_PERM="read", CFGMS_TEST_ACTOR_LOGIN="maint",
                                    CFGMS_TEST_ACTOR_PERM="admin", CFGMS_TEST_HEAD_OID=head,
                                    CFGMS_TEST_APPROVALS=f"maint {head}")
        self.assertEqual((rc, line), (0, f"VALIDATE_DISPATCHED:pr-9:{head[:7]}"), p.stdout + p.stderr)
        self.assertNotIn("/shared/", self.validations()[0]["mounts"]["/home/agent/.cache/go-build"])
        # the approval of another commit is no release
        rc, line, _ = self.dispatch("validate-pr", "9", "--head", head,
                                    CFGMS_TEST_COLLAB_PERM="read", CFGMS_TEST_ACTOR_LOGIN="maint",
                                    CFGMS_TEST_ACTOR_PERM="admin", CFGMS_TEST_HEAD_OID=head,
                                    CFGMS_TEST_APPROVALS="maint " + "0" * 40)
        self.assertEqual((rc, line), (3, "VALIDATE_REFUSED:external_unreleased"))

    def test_validate_develop(self):
        tip = self.commit({"src/d.go": "package src\n"}, ref="refs/heads/develop", branch="d")
        rc, line, p = self.dispatch("validate-develop", "--sha", tip)
        self.assertEqual((rc, line), (0, f"VALIDATE_DISPATCHED:develop:{tip[:7]}"), p.stdout + p.stderr)

    def test_cleanup_keys_pr_validators_on_the_lease(self):
        exited = {"status": "exited", "exit_code": 0, "logs": "",
                  "labels": {"cfg-agent": "true", "run_id": "prv-pr-5-abc", "state": "validate"}}
        self.seed_containers({
            "cfg-validate-pr-5": exited,
            "cfg-validate-pr-6": dict(exited, status="running"),
        })
        env = dict(CFGMS_TEST_PROJECT_QUEUE=str(L.FAKES / "project-queue.sh"),
                   CFGMS_TEST_WORKTREE_BASE=str(self.f.root / "worktrees"))
        rc, _, p = self.dispatch("cleanup-stale", FSM_FAKE_LEASE="held", **env)
        self.assertIn("KEPT:validator:cfg-validate-pr-5:lease_HELD", p.stdout, p.stderr)
        self.assertNotIn("cfg-validate-pr-6", p.stdout)
        rc, _, p = self.dispatch("cleanup-stale", FSM_FAKE_LEASE="free", **env)
        self.assertIn("CLEANED:validator:cfg-validate-pr-5", p.stdout, p.stderr)
        self.assertNotIn("cfg-validate-pr-6", p.stdout, "a running validator is never removed")
        removed = [r["argv"][-1] for r in self.f.records("docker") if r["argv"][:1] == ["rm"]]
        self.assertNotIn("cfg-validate-pr-6", removed)
        leases = [a[1] for a in self.helper("lease-status")]
        self.assertIn("val-pr-5", leases)


class TestReviewFixes(DispatchBase):
    """The adversarial review of the PR validator (B2, S1-S4, S6, N1)."""

    def test_live_runs_count_against_the_limit_not_only_containers(self):
        # B2: another PR's run has an owner record and a living process, but
        # its container has not started yet
        head = self.pr(7)
        self.owner("pr-9", "c" * 40)
        rc, out, _ = self.start("--pr", "7", "--head", head, CFGMS_PR_VALIDATE_MAX="1")
        self.assertEqual(out, "VALIDATE_DEFERRED:resources (validators 1/1)")
        self.assertEqual(self.statuses(), [])
        # a dead process's record does not hold the slot
        self.owner("pr-9", "c" * 40, pid=2 ** 22 + 12345)
        rc, out, _ = self.start("--pr", "7", "--head", head)
        self.assertTrue(out.startswith("VALIDATE_DISPATCHED"), out)

    def test_the_capacity_check_and_owner_record_are_one_locked_step(self):
        head = self.pr(7)
        import fcntl
        self.vhome.mkdir(parents=True, exist_ok=True)
        fh = open(self.vhome / "capacity.lock", "w")
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            rc, out, _ = self.start("--pr", "7", "--head", head, CFGMS_PRV_LOCK_WAIT_SECS="0.5")
        finally:
            fh.close()
        self.assertEqual((rc, out), (0, "VALIDATE_DEFERRED:busy"), "S2: no blocking wait")
        self.assertEqual(self.statuses(), [])

    def test_a_held_repository_lock_defers_busy(self):
        head = self.pr(7)
        import fcntl
        self.vhome.mkdir(parents=True, exist_ok=True)
        fh = open(self.vhome / "repo.lock", "w")
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            rc, out, _ = self.start("--pr", "7", "--head", head, CFGMS_PRV_LOCK_WAIT_SECS="0.5")
        finally:
            fh.close()
        self.assertEqual(out, "VALIDATE_DEFERRED:busy")

    def test_a_living_run_of_the_same_head_is_left_alone(self):
        # S1: no takeover, no container removal, no second pending
        head = self.pr(7)
        self.owner("pr-7", head)
        rc, out, _ = self.start("--pr", "7", "--head", head)
        self.assertEqual((rc, out), (0, f"VALIDATE_DISPATCHED:pr-7:{head[:7]} (already_running)"))
        rms = [r["argv"] for r in self.f.records("docker") if r["argv"][:2] == ["rm", "-f"]]
        self.assertEqual(rms, [])
        self.assertEqual(self.statuses(), [])
        self.assertEqual(self.validations(), [])
        # another head of the same PR takes over
        self.owner("pr-7", "e" * 40)
        rc, out, _ = self.start("--pr", "7", "--head", head)
        self.assertEqual(out, f"VALIDATE_DISPATCHED:pr-7:{head[:7]}")

    def test_a_run_superseded_before_its_container_starts_runs_nothing(self):
        head = self.pr(7)
        old = dict(os.environ)
        os.environ.update(self.env())
        try:
            home = prvalidate.Home()
            t = prvalidate.Target(pr=7, head=head)
            info = prvalidate.prepare(home, t)
            ran = []

            class Docker:
                def image_id(self, image): return ""
                def rm_force(self, n): ran.append(("rm", n))
                def run_detached(self, argv): ran.append(("run", argv))
                def wait(self, n, t): return 0
                def logs_tail(self, n, lines): return ""
                def kill(self, n): pass

            class Gh:
                def post_status(self, *a): ran.append(("status",)); return True

            class Helper:
                def lease_release(self, key): ran.append(("release", key))

            home.set_owner("pr-7", {"token": "newer", "started_epoch": time.time()})
            job = {"target": t.to_dict(), "token": "mine", "cache": "throwaway", "image": "",
                   "key": None, "tooling_src": str(self.tooling), **info}
            jf = home.p("jobs", "pr-7-mine.json")
            jf.write_text(json.dumps(job))
            res = prvalidate.execute(home, prvalidate.Services(Docker(), Gh(), Helper()), jf)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(res["verdict"], "superseded")
        self.assertEqual(ran, [], "no rm -f of the newer run's container, no status, no release")

    def test_a_head_published_by_the_fsm_posts_nothing(self):
        # B1: the publish `status` step marked the head; no pending over its success
        head = self.pr(7)
        (self.vhome / "heads").mkdir(parents=True, exist_ok=True)
        (self.vhome / "heads" / f"{head}.json").write_text(json.dumps({"published_by_fsm": True}))
        rc, out, _ = self.start("--pr", "7", "--head", head)
        self.assertEqual((rc, out), (0, f"VALIDATE_CACHED:pr-7:{head[:7]} (published_by_fsm)"))
        self.assertEqual(self.statuses(), [])
        self.assertEqual(self.validations(), [])

    def test_refusals_are_recorded_for_the_preflight(self):
        # S3
        head = self.pr(7)
        self.start("--pr", "7", "--head", "f" * 40)
        rec = json.loads((self.vhome / "heads" / f"{'f' * 40}.json").read_text())
        self.assertEqual(rec["refused"], "head_moved")
        self.add(21, head, baseRefName="release/1")
        rc, line, _ = self.dispatch("validate-pr", "21", "--head", head)
        self.assertEqual(line, "VALIDATE_REFUSED:base_not_develop")
        rec = json.loads((self.vhome / "heads" / f"{head}.json").read_text())
        self.assertEqual((rec["refused"], rec["target"]), ("base_not_develop", "pr-21"))

    def test_a_stale_image_defers_and_never_rebuilds(self):
        # S4: IMAGE_STALE on stderr, VALIDATE_DEFERRED:image_stale on stdout, exit 0
        head = self.pr(7)
        self.add(7, head)
        rc, line, p = self.dispatch("validate-pr", "7", "--head", head,
                                    CFGMS_TEST_IMAGE_STALENESS_CHECK="1", FSM_FAKE_IMAGE_LABEL="0" * 40)
        self.assertEqual((rc, p.stdout.strip()), (0, "VALIDATE_DEFERRED:image_stale"), p.stderr)
        self.assertIn("IMAGE_STALE:", p.stderr)
        builds = [r["argv"] for r in self.f.records("docker") if r["argv"][:1] in (["build"], ["buildx"])]
        self.assertEqual(builds, [])
        self.assertEqual(self.validations(), [])

    def test_leftovers_of_dead_runs_are_pruned(self):
        # S6
        head = self.pr(7)
        old = time.time() - (5 + 30) * 60 - 16 * 60
        for sub, name in (("clones", "pr-3-deadbeef"), ("caches", "pr-3-deadbeef")):
            d = self.vhome / sub / name
            d.mkdir(parents=True)
            os.utime(d, (old, old))
        (self.vhome / "jobs").mkdir(parents=True, exist_ok=True)
        job = self.vhome / "jobs" / "pr-3-deadbeef.json"
        job.write_text("{}")
        os.utime(job, (old, old))
        self.owner("pr-3", "c" * 40, token="deadbeef", started_epoch=old, pid=2 ** 22 + 12345)
        fresh = self.vhome / "clones" / "pr-4-fresh"
        fresh.mkdir(parents=True)
        self.start("--pr", "7", "--head", head)
        for gone in ("clones/pr-3-deadbeef", "caches/pr-3-deadbeef", "jobs/pr-3-deadbeef.json",
                     "owners/pr-3.json"):
            self.assertFalse((self.vhome / gone).exists(), gone)
        self.assertTrue(fresh.exists(), "a fresh folder is kept")

    def test_the_run_uses_the_image_id(self):
        # N1
        head = self.pr(7)
        self.start("--pr", "7", "--head", head)
        run = [r["argv"] for r in self.f.records("docker") if r["argv"][:1] == ["run"]][0]
        self.assertIn(IMAGE, run)



class TestReReview(DispatchBase):
    """The re-review of the PR validator (should-fix 2, nits 3-5)."""

    def test_prune_keeps_the_folders_of_a_live_run_however_old(self):
        # nit 3: the live-token clause of prune_leftovers
        head = self.pr(7)
        old = time.time() - (5 + 30) * 60 - 16 * 60
        self.owner("pr-9", "c" * 40, token="livetok")
        dirs = {}
        for sub, name in (("clones", "pr-9-livetok"), ("caches", "pr-9-livetok"),
                          ("clones", "pr-3-deadtok")):
            d = self.vhome / sub / name
            d.mkdir(parents=True)
            os.utime(d, (old, old))
            dirs[f"{sub}/{name}"] = d
        (self.vhome / "jobs").mkdir(parents=True, exist_ok=True)
        job = self.vhome / "jobs" / "pr-9-livetok.json"
        job.write_text("{}")
        os.utime(job, (old, old))
        rc, out, _ = self.start("--pr", "7", "--head", head, CFGMS_PR_VALIDATE_MAX="1")
        self.assertEqual(out, "VALIDATE_DEFERRED:resources (validators 1/1)", "the live run holds the slot")
        self.assertTrue(dirs["clones/pr-9-livetok"].exists())
        self.assertTrue(dirs["caches/pr-9-livetok"].exists())
        self.assertTrue(job.exists())
        self.assertTrue((self.vhome / "owners" / "pr-9.json").exists())
        self.assertFalse(dirs["clones/pr-3-deadtok"].exists(), "no live owner: pruned")
        # the same token once its process is gone: pruned
        self.owner("pr-9", "c" * 40, token="livetok", pid=2 ** 22 + 12345, started_epoch=old)
        self.start("--pr", "7", "--head", head)
        self.assertFalse(dirs["clones/pr-9-livetok"].exists())
        self.assertFalse(job.exists())

    def test_busy_locks_in_the_detached_run_still_post_and_release(self):
        # should-fix 2: owners and heads locks held by someone else for the
        # whole run: the verdict is posted and the lease released anyway
        import fcntl
        head = self.pr(7)
        old = dict(os.environ)
        os.environ.update(self.env())
        wait = prvalidate.DETACHED_LOCK_WAIT_SECS
        prvalidate.DETACHED_LOCK_WAIT_SECS = 0.4
        held = []
        try:
            home = prvalidate.Home()
            t = prvalidate.Target(pr=7, head=head)
            info = prvalidate.prepare(home, t)
            posted, released = [], []

            class Docker:
                def image_id(self, image): return ""
                def rm_force(self, n): pass
                def running_names(self, prefix): return []
                def run_detached(self, argv): pass
                def wait(self, n, t): return 0
                def logs_tail(self, n, lines): return "ok"
                def kill(self, n): pass

            class Gh:
                def post_status(self, sha, state, desc, ctx): posted.append(state); return True

            class Helper:
                def lease_release(self, key): released.append(key)

            home.set_owner("pr-7", {"token": "mine", "started_epoch": time.time()})
            for name in ("owners", "heads"):
                fh = open(home.p(f"{name}.lock"), "w")
                fcntl.flock(fh, fcntl.LOCK_EX)
                held.append(fh)
            job = {"target": t.to_dict(), "token": "mine", "cache": "throwaway", "image": "",
                   "key": None, "tooling_src": str(self.tooling), **info}
            jf = home.p("jobs", "pr-7-mine.json")
            jf.write_text(json.dumps(job))
            res = prvalidate.execute(home, prvalidate.Services(Docker(), Gh(), Helper()), jf)
        finally:
            for fh in held:
                fh.close()
            prvalidate.DETACHED_LOCK_WAIT_SECS = wait
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(res["verdict"], "pass")
        self.assertEqual(posted, ["success"])
        self.assertEqual(released, [t.lease_key])

    def test_the_detached_run_waits_out_a_short_lock(self):
        # the detached run's default lock wait is the long one
        old = dict(os.environ)
        os.environ.update(self.env())
        try:
            home = prvalidate.Home()
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertGreaterEqual(prvalidate.DETACHED_LOCK_WAIT_SECS, 300)
        self.assertIsNone(home.lock_wait, "start() keeps the short wait")

    def test_an_image_stale_deferral_is_recorded_with_its_first_time(self):
        # nit 4
        head = self.pr(7)
        self.add(7, head)
        stale = {"CFGMS_TEST_IMAGE_STALENESS_CHECK": "1", "FSM_FAKE_IMAGE_LABEL": "0" * 40}
        rc, line, p = self.dispatch("validate-pr", "7", "--head", head, **stale)
        self.assertEqual(line, "VALIDATE_DEFERRED:image_stale")
        rec = json.loads((self.vhome / "heads" / f"{head}.json").read_text())
        self.assertEqual((rec["deferred"], rec["target"]), ("image_stale", "pr-7"))
        first = rec["deferred_since"]
        rec["deferred_since"] = "2020-01-01T00:00:00Z"
        (self.vhome / "heads" / f"{head}.json").write_text(json.dumps(rec))
        self.dispatch("validate-pr", "7", "--head", head, **stale)
        rec = json.loads((self.vhome / "heads" / f"{head}.json").read_text())
        self.assertEqual(rec["deferred_since"], "2020-01-01T00:00:00Z", "the first time is kept")
        self.assertTrue(first.endswith("Z"))
        # a run that gets past every check clears the deferral and old refusals
        rec.update(refused="base_not_develop", refused_base="release/1")
        (self.vhome / "heads" / f"{head}.json").write_text(json.dumps(rec))
        rc, line, p = self.dispatch("validate-pr", "7", "--head", head)
        self.assertTrue(line.startswith("VALIDATE_DISPATCHED"), p.stdout + p.stderr)
        rec = json.loads((self.vhome / "heads" / f"{head}.json").read_text())
        for k in ("deferred", "deferred_since", "refused", "refused_base"):
            self.assertNotIn(k, rec)

    def test_a_refusal_records_the_base(self):
        # nit 5: a later base change clears it for the preflight
        head = self.pr(7)
        self.add(21, head, baseRefName="release/1")
        self.dispatch("validate-pr", "21", "--head", head)
        rec = json.loads((self.vhome / "heads" / f"{head}.json").read_text())
        self.assertEqual((rec["refused"], rec["refused_base"]), ("base_not_develop", "release/1"))

    def test_the_liveness_rule_is_the_shared_one(self):
        # should-fix 1: prvalidate and the preflight use validatorowners.py
        import validatorowners
        self.assertIs(prvalidate.owner_live, validatorowners.owner_live)
        now = time.time()
        live = validatorowners.owner_live
        self.assertTrue(live({"token": "x", "started_epoch": now, "pid": os.getpid()}, now))
        self.assertFalse(live({"token": "x", "started_epoch": now, "pid": 2 ** 22 + 12345}, now))
        self.assertTrue(live({"token": "x", "started_epoch": now - 60}, now), "no pid yet: 10 minutes")
        self.assertFalse(live({"token": "x", "started_epoch": now - 601}, now))
        self.assertFalse(live({"started_epoch": now, "pid": os.getpid()}, now), "no token")
        self.assertFalse(live({"token": "x", "started_epoch": now, "pid": True}, now))


class TestDeferralIsNoAttempt(Base):
    """A run deferred before its container started (the recheck under the
    host capacity lock found the slot taken) is no attempt: it must not use
    up the preflight's error-retry budget (VALIDATOR_ERROR_RETRIES)."""

    DEFERRALS = 3

    def setUp(self):
        super().setUp()
        # capacity --kind review: start() is admitted (odd calls), the run's
        # recheck right before docker run -d finds the slot taken (even calls)
        # until the `open` file exists
        self.counter = self.f.root / "cap-calls"
        self.open = self.f.root / "cap-open"
        stub = self.f.root / "agent-dispatch-cap.sh"
        stub.write_text(
            '#!/usr/bin/env bash\n'
            '[[ "$1" == "capacity" ]] || exit 0\n'
            'n=$(( $(cat "$CAP_COUNTER" 2>/dev/null || echo 0) + 1 ))\n'
            'echo "$n" > "$CAP_COUNTER"\n'
            'if (( n % 2 == 0 )) && [[ ! -e "$CAP_OPEN" ]]; then\n'
            '  echo "CAPACITY_FULL:memory:slots=0"\n'
            'else\n'
            '  echo "CAPACITY_OK:slots=1"\n'
            'fi\n')
        stub.chmod(0o755)
        self.cap_env = {"CFGMS_FSM_AGENT_DISPATCH": str(stub), "CAP_COUNTER": str(self.counter),
                        "CAP_OPEN": str(self.open), "CFGMS_AGENT_CAPACITY_GATE": "on"}

    def preflight(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "preflight_prv", str(L.TOOLING / "scripts" / "po-cycle-preflight.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def defer_then_error(self, *args, sha):
        for i in range(self.DEFERRALS):
            rc, out, err = self.start(*args, **self.cap_env)
            self.assertEqual(rc, 0, out + err)
            rec = json.loads((self.vhome / "heads" / f"{sha}.json").read_text())
            self.assertEqual(rec.get("last"), "deferred", f"run {i + 1}: {rec}")
            self.assertEqual(rec.get("attempts"), 0, f"a deferral is no attempt (run {i + 1})")
        self.assertEqual(self.validations(), [], "no container while deferred")
        self.open.write_text("")
        self.f.plan({"validate": [137]})
        self.start(*args, **self.cap_env)
        self.assertEqual(self.statuses(sha)[-1]["state"], "error")
        rec = json.loads((self.vhome / "heads" / f"{sha}.json").read_text())
        self.assertEqual(rec.get("attempts"), 1, rec)

    def with_home(self, fn):
        """fn() with the preflight reading this fixture's validator home."""
        old = os.environ.get("CFGMS_VALIDATOR_HOME")
        os.environ["CFGMS_VALIDATOR_HOME"] = str(self.vhome)
        try:
            return fn()
        finally:
            if old is None:
                os.environ.pop("CFGMS_VALIDATOR_HOME", None)
            else:
                os.environ["CFGMS_VALIDATOR_HOME"] = old

    def test_deferrals_then_an_infra_error_still_retry_the_head(self):
        head = self.pr(7)
        self.defer_then_error("--pr", "7", "--head", head, sha=head)
        pf = self.preflight()
        summary = {"pr": 7, "head_oid": head, "is_draft": False, "base_ref": "develop",
                   "validator_status": {"state": "error", "at": "2026-12-05T11:00:00Z"}}
        recs = self.with_home(lambda: pf.compute_validator_recommendations(
            [summary], set(), pf.datetime.now(pf.timezone.utc), set()))
        self.assertEqual([(r["action"], r["pr"]) for r in recs], [("validate_head", 7)], recs)
        self.assertIn("retry 1/", recs[0]["reason"])

    def test_deferrals_then_an_infra_error_still_retry_the_develop_tip(self):
        tip = self.commit({"src/d.go": "package src\n"}, ref="refs/heads/develop", branch="d")
        self.defer_then_error("--develop", tip, sha=tip)
        pf = self.preflight()
        dev = self.with_home(pf.validator_develop_record)
        self.assertEqual((dev["sha"], dev["verdict"]), (tip, "infra_error"))
        rec = self.with_home(lambda: pf.compute_validate_develop(
            tip, dev, [], {"available": True}, set()))
        self.assertIsNotNone(rec, "the develop tip's infra_error is retried")
        self.assertEqual((rec["action"], rec["sha"]), ("validate_develop", tip))


class TestAttemptsAndOwnerRaces(Base):
    """start() counts its attempt with the read and the write under the heads
    lock, and defer_run compares its token and gives back its attempt and its
    lease under the owners lock that start() holds while it takes over."""

    def in_env(self):
        old = dict(os.environ)
        os.environ.update(self.env(CFGMS_AGENT_CAPACITY_GATE="off"))
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))

    def test_a_give_back_while_start_counts_its_attempt_is_not_lost(self):
        import threading
        from unittest import mock
        head = self.pr(7)
        self.in_env()
        home = prvalidate.Home()
        home.update_head(head, target="pr-7", attempts=2, last="deferred")
        armed, giver = [], []
        real_head_record = prvalidate.Home.head_record

        def head_record(self_, sha):
            rec = real_head_record(self_, sha)
            if armed and threading.current_thread() is threading.main_thread():
                armed.clear()
                # a deferring run gives its attempt back after start() read
                # `attempts` and before it writes it
                th = threading.Thread(target=lambda: prvalidate.Home().give_back_attempt(sha))
                th.start()
                th.join(0.5)
                giver.append(th)
            return rec

        class Docker:
            def image_id(self, image): return ""
            def rm_force(self, n): armed.append(1)      # the step right before the count
            def running_names(self, prefix): return []

        class Gh:
            def post_status(self, sha, state, desc, ctx): return True

        class Helper:
            def lease_status(self, key): return "free", ""
            def lease_acquire(self, key, ttl): return True, ""
            def lease_release(self, key): pass

        svc = prvalidate.Services(Docker(), Gh(), Helper())
        t = prvalidate.Target(pr=7, head=head)
        with mock.patch.object(prvalidate.Home, "head_record", head_record), \
                mock.patch.object(prvalidate, "execute", lambda *a, **k: None):
            line, code = prvalidate.start(home, svc, t, foreground=True)
        giver[0].join(30)
        self.assertEqual(code, 0, line)
        self.assertEqual(home.head_record(head)["attempts"], 2,
                         "2 + 1 (start) - 1 (give back): neither update is lost")

    def test_a_stale_deferral_does_not_release_a_newer_runs_lease(self):
        import threading
        from unittest import mock
        head = self.pr(7)
        self.in_env()
        home = prvalidate.Home()
        home.lock_wait = 10
        t = prvalidate.Target(pr=7, head=head)
        home.set_owner(t.name, {"token": "stale", "sha": head})
        home.update_head(head, target=t.name, attempts=1, last="running")
        events, takers = [], []

        def take_over():
            # what start() does when it takes over: under the owners lock it
            # takes the lease and writes its owner record
            with home.lock("owners"):
                events.append("newer: lease acquired")
                home.set_owner(t.name, {"token": "newer", "sha": head})
                home.count_attempt(head, target=t.name, last="running")

        real_give_back = prvalidate.Home.give_back_attempt

        def give_back(self_, sha, **fields):
            # a newer start() comes in between the token check and the release
            th = threading.Thread(target=take_over)
            th.start()
            th.join(0.5)
            takers.append(th)
            return real_give_back(self_, sha, **fields)

        class Helper:
            def lease_release(self, key): events.append("stale: lease released")

        svc = types.SimpleNamespace(helper=Helper())
        with mock.patch.object(prvalidate.Home, "give_back_attempt", give_back):
            prvalidate.defer_run(home, svc, t, "stale", "busy", lambda m: None)
        takers[0].join(30)
        self.assertEqual(events, ["stale: lease released", "newer: lease acquired"],
                         "the stale run releases before the newer run takes the lease, never after")
        self.assertEqual(home.owner(t.name).get("token"), "newer")
        self.assertEqual(home.head_record(head)["attempts"], 1,
                         "the stale give-back comes before the newer count: 1 - 1 + 1")

    def test_a_deferral_after_a_takeover_gives_nothing_back(self):
        head = self.pr(7)
        self.in_env()
        home = prvalidate.Home()
        t = prvalidate.Target(pr=7, head=head)
        home.set_owner(t.name, {"token": "newer", "sha": head})
        home.update_head(head, target=t.name, attempts=1, last="running")
        released = []
        svc = types.SimpleNamespace(helper=types.SimpleNamespace(lease_release=released.append))
        prvalidate.defer_run(home, svc, t, "stale", "busy", lambda m: None)
        self.assertEqual(released, [])
        self.assertEqual(home.head_record(head)["attempts"], 1)
        self.assertEqual(home.owner(t.name).get("token"), "newer")

if __name__ == "__main__":
    unittest.main(verbosity=1)
