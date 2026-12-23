#!/usr/bin/env python3
"""
prvalidate: the validator for one pull request head, or for the base branch
tip (DESIGN.md §7.1). It reuses the FSM validator (validator.py): the same
clone shape, the same container, the same verdict rules.

  prvalidate.py start --pr N --head SHA [--cache shared|throwaway] [--foreground]
  prvalidate.py start --develop SHA [--foreground]

`agent-dispatch.sh validate-pr` and `validate-develop` call it after their own
checks (PR state, draft, base, author trust). `start` does, in order:

  1. fetch into a validator-owned bare mirror (<home>/repo.git):
     refs/pull/N/head and the base branch (a PR), or the base branch (develop);
     refuse when the fetched head is not --head (head_moved);
  2. the clone key: merge base (PR: merge-base(head, base tip); develop: the
     first parent), tree, image id; a passing key in <home>/verdicts.json
     posts `success` again and prints VALIDATE_CACHED;
  3. capacity, under the host capacity lock (<home>/capacity.lock) held up
     to the run's owner record, and checked again in the run (step 5): the
     host capacity gate (kind `review`: the validator may use the shared
     review reserve; the validator that waits longest on this host goes
     first, validator_queue.py) and CFGMS_PR_VALIDATE_MAX (default 2) live PR/develop
     runs (owner records of a living run, and running containers); full
     prints VALIDATE_DEFERRED:resources;
  4. the lease val-<target> (val-pr-N, val-develop); a living run of the same
     head is left alone (VALIDATE_DISPATCHED ... already_running), this
     host's older run of another head is taken over, another host's run
     defers;
  5. removes an older container of the same target, posts `pending` on the
     head, and starts the run as a detached host process (own session). The
     run builds the clone, takes the host capacity lock again, checks step 3
     again under it and starts the validator container (the lock is released
     once `docker run -d` returned), posts the final `success`, `failure` or
     `error`, and releases the lease. A full recheck defers the run: no
     verdict, the owner record and the lease are given back, and the head
     record says `deferred` (`resources`, or `busy` when the lock stays
     held), so the preflight dispatches the head again.

Clone shape (validator.build_clone): HEAD = the merge base, the index and work
tree = the head's tree (so `git diff --cached` is the PR's change),
refs/remotes/origin/<base> = the base tip, `.claude/tooling` = the tooling
commit the head points to.

Commit status: context `validator`, description of at most 140 characters, no
target_url, no log text. Logs stay on the host under <home>/logs/.

Caches: `shared` uses the validator-only shared build cache
(validator.shared_cache); `throwaway` uses folders made for this run and
removed after it (fork PRs, Dependabot PRs).

<home> is CFGMS_VALIDATOR_HOME, default ~/.cache/cfgms-validator.

Output (one line; exit 0 unless named):
  VALIDATE_DISPATCHED:<target>:<sha7>
  VALIDATE_CACHED:<target>:<sha7>
  VALIDATE_DEFERRED:resources (<why>) | lease_held | lease_error | busy | fetch_failed

A head the FSM publish already marked validated (publish `status` step,
heads/<sha>.json published_by_fsm) posts nothing: VALIDATE_CACHED. A refusal
is recorded in heads/<sha>.json (refused) for the preflight.
  VALIDATE_REFUSED:<reason>                      exit 3
  VALIDATE_ERROR:<reason>                        exit 1
"""

import argparse
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import adapters      # noqa: E402
import runtime       # noqa: E402
import basebranch    # noqa: E402
import gitops        # noqa: E402
import publish       # noqa: E402
import safefs        # noqa: E402
import validator     # noqa: E402
import validator_queue  # noqa: E402
import validatorowners  # noqa: E402

REPO = os.environ.get("CFGMS_REPO", "cfg-is/cfgms")
TOOLING_URL = os.environ.get("CFGMS_TOOLING_URL", "https://github.com/cfg-is/cfgms-tooling.git")
TOOLING_PATH = ".claude/tooling"
CONTEXT = "validator"
EXIT_REFUSED = 3
EXIT_ERROR = 1
#: How many error verdicts one head gets before the preflight stops asking
#: for another run (one run and two retries).
MAX_ERROR_ATTEMPTS = 3
LOG_KEEP_DAYS = 14
#: The synchronous path waits this long for a host lock, then defers (busy).
LOCK_WAIT_SECS = float(os.environ.get("CFGMS_PRV_LOCK_WAIT_SECS", "20"))
#: The detached run waits this long for the repository lock.
RUN_LOCK_WAIT_SECS = 3600
# every other lock the detached run takes (owners, heads, verdicts)
DETACHED_LOCK_WAIT_SECS = 600
#: Fetch timeout inside the repository lock.
FETCH_TIMEOUT_SECS = int(os.environ.get("CFGMS_PRV_FETCH_TIMEOUT_SECS", "300"))
#: Leftovers older than the lease TTL plus this are removed.
LEFTOVER_GRACE_SECS = 15 * 60
VERDICTS_MAX = 2000
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class Refused(Exception):
    pass


class Deferred(Exception):
    pass


# liveness is shared with the preflight (validatorowners.py)
lease_ttl_secs = validatorowners.lease_ttl_secs
pid_alive = validatorowners.pid_alive
owner_live = validatorowners.owner_live
timeout_min = validatorowners.timeout_min


def max_running():
    v = os.environ.get("CFGMS_PR_VALIDATE_MAX", "2")
    return int(v) if v.isdigit() else 2


def remote_url():
    return os.environ.get("CFGMS_PRV_REMOTE_URL") or publish.remote_url()


def now_iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t or time.time()))


# --- host folder ------------------------------------------------------------
class Home:
    """The validator's host folder (validator.validator_home())."""

    def __init__(self, root=None):
        # the default lock wait; the detached run raises it (execute)
        self.lock_wait = None
        self.root = Path(root or validator.validator_home())
        safefs.ensure_plain_dir(self.root)
        os.chmod(self.root, 0o700)
        for sub in ("logs", "clones", "caches", "heads", "owners", "jobs"):
            safefs.ensure_plain_dir(self.root / sub)
        self.gitconfig = self.root / "gitconfig"

    def p(self, *parts):
        return self.root.joinpath(*parts)

    @contextlib.contextmanager
    def lock(self, name="repo", wait=None):
        """A host lock. Tried without blocking for `wait` seconds (default
        self.lock_wait, else LOCK_WAIT_SECS); then Deferred("busy")."""
        if wait is None:
            wait = LOCK_WAIT_SECS if self.lock_wait is None else self.lock_wait
        fh = open(self.p(f"{name}.lock"), "w")
        try:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise Deferred("busy")
                    time.sleep(0.2)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()

    def _bare(self, name):
        path = self.p(name)
        if not (path / "HEAD").exists():
            return gitops.init_bare(path, self.root, self.gitconfig)
        return gitops.Repo(path, self.root, self.gitconfig)

    def repo(self):
        return self._bare("repo.git")

    def tooling_repo(self):
        return self._bare("tooling.git")

    # json files ---------------------------------------------------------
    def read_json(self, *parts, default=None):
        try:
            return json.loads(self.p(*parts).read_text())
        except (OSError, ValueError):
            return default

    def write_json(self, data, *parts):
        path = self.p(*parts)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.replace(tmp, path)

    # verdict cache --------------------------------------------------------
    @staticmethod
    def verdict_key(base_branch, merge_base, tree, image):
        return f"{base_branch}:{merge_base}:{tree}:{image}"

    def verdict(self, key):
        return (self.read_json("verdicts.json", default={}) or {}).get(key)

    def record_pass(self, key, info):
        with self.lock("verdicts"):
            data = self.read_json("verdicts.json", default={}) or {}
            data[key] = info
            if len(data) > VERDICTS_MAX:
                keep = sorted(data.items(), key=lambda kv: str(kv[1].get("at", "")))[-VERDICTS_MAX:]
                data = dict(keep)
            self.write_json(data, "verdicts.json")

    # per-head attempts (read by the preflight) ----------------------------
    def head_record(self, sha):
        return self.read_json("heads", f"{sha}.json", default={}) or {}

    def update_head(self, sha, **fields):
        """Set fields of heads/<sha>.json; a None value removes the field."""
        with self.lock("heads"):
            rec = self.head_record(sha)
            for k, v in fields.items():
                if v is None:
                    rec.pop(k, None)
                else:
                    rec[k] = v
            rec["updated"] = now_iso()
            self.write_json(rec, "heads", f"{sha}.json")
            return rec

    def count_attempt(self, sha, **fields):
        """update_head, and count one attempt (start()). The read and the
        write of `attempts` are one step under the heads lock, so a
        concurrent give_back_attempt is not lost."""
        return self._add_attempts(sha, 1, fields)

    def give_back_attempt(self, sha, **fields):
        """update_head, and take back the attempt start() counted: a run
        deferred before its container started was no attempt, so it must not
        use up the preflight's error-retry budget (VALIDATOR_ERROR_RETRIES)."""
        return self._add_attempts(sha, -1, fields)

    def _add_attempts(self, sha, delta, fields):
        with self.lock("heads"):
            rec = self.head_record(sha)
            n = rec.get("attempts", 0)
            rec["attempts"] = max(0, (n if isinstance(n, int) else 0) + delta)
            for k, v in fields.items():
                if v is None:
                    rec.pop(k, None)
                else:
                    rec[k] = v
            rec["updated"] = now_iso()
            self.write_json(rec, "heads", f"{sha}.json")
            return rec

    # run owner (who may post the final status and release the lease) ------
    def owner(self, target):
        return self.read_json("owners", f"{target}.json", default={}) or {}

    def set_owner(self, target, rec):
        self.write_json(rec, "owners", f"{target}.json")

    def owners(self):
        """{target: record} of every owner record."""
        out = {}
        for f in self.p("owners").glob("*.json"):
            rec = self.read_json("owners", f.name, default={}) or {}
            if isinstance(rec, dict):
                out[f.name[:-5]] = rec
        return out

    def prune_leftovers(self, now=None):
        """Remove clones, caches, job files and owner records of runs that
        are not alive and older than the lease TTL plus a grace (S6)."""
        now = now or time.time()
        limit = lease_ttl_secs() + LEFTOVER_GRACE_SECS
        owners = self.owners()
        live_tokens = {r.get("token") for r in owners.values() if owner_live(r, now)}
        for target, rec in owners.items():
            started = rec.get("started_epoch") or 0
            if not owner_live(rec, now) and now - started > limit:
                with contextlib.suppress(FileNotFoundError):
                    self.p("owners", f"{target}.json").unlink()
        for sub in ("clones", "caches", "jobs"):
            for f in self.p(sub).iterdir():
                token = f.name.rsplit("-", 1)[-1].removesuffix(".json")
                with contextlib.suppress(OSError):
                    if token in live_tokens or now - f.lstat().st_mtime <= limit:
                        continue
                    if f.is_dir() and not f.is_symlink():
                        safefs.remove_tree(f)
                    else:
                        f.unlink()

    def clear_owner(self, target, token):
        with self.lock("owners"):
            self.clear_owner_held(target, token)

    def clear_owner_held(self, target, token):
        """clear_owner, for a caller that holds the owners lock."""
        if self.owner(target).get("token") == token:
            with contextlib.suppress(FileNotFoundError):
                self.p("owners", f"{target}.json").unlink()

    def prune_logs(self, now=None):
        now = now or time.time()
        for f in self.p("logs").iterdir():
            with contextlib.suppress(OSError):
                if f.is_file() and now - f.stat().st_mtime > LOG_KEEP_DAYS * 86400:
                    f.unlink()


# --- services ---------------------------------------------------------------
class Services:
    def __init__(self, docker=None, gh=None, helper=None):
        self.docker = docker or adapters.DockerCLI()
        self.gh = gh or adapters.GhCLI(REPO)
        self.helper = helper or adapters.Helper()

    def post(self, sha, state, description, log=None):
        try:
            ok = self.gh.post_status(sha, state, description, CONTEXT)
        except Exception as exc:          # never let a GitHub fault crash the run
            ok = False
            if log:
                log(f"status {state} on {sha[:12]} failed: {adapters.one_line(exc)[:200]}")
        if log:
            log(f"status {state} on {sha[:12]}: {'posted' if ok else 'NOT posted'}")
        return ok


# --- target -----------------------------------------------------------------
class Target:
    """What is validated: a PR head, or the base branch tip."""

    def __init__(self, pr=None, head=None, develop=None, base_branch=None):
        self.base_branch = basebranch.check(base_branch or basebranch.name())
        if develop:
            self.kind, self.name, self.sha, self.pr = "develop", "develop", develop, None
        else:
            self.kind, self.name, self.sha, self.pr = "pr", f"pr-{int(pr)}", head, int(pr)
        if not SHA_RE.match(self.sha or ""):
            raise Refused("bad_head_argument")

    @property
    def container(self):
        return validator.container_name(self.name)

    @property
    def lease_key(self):
        return f"val-{self.name}"

    @property
    def sha7(self):
        return self.sha[:7]

    def to_dict(self):
        return {"kind": self.kind, "pr": self.pr, "sha": self.sha, "base_branch": self.base_branch}

    @classmethod
    def from_dict(cls, d):
        if d["kind"] == "develop":
            return cls(develop=d["sha"], base_branch=d["base_branch"])
        return cls(pr=d["pr"], head=d["sha"], base_branch=d["base_branch"])


# --- prepare: fetch, key ----------------------------------------------------
def rev(repo, ref):
    """The commit `ref` names, or "" when there is none."""
    out = repo.out("rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False)
    return out if SHA_RE.match(out) else ""


def prepare(home, t, seed=None):
    """Fetch and compute the clone key. Returns a dict with merge_base,
    base_tip (the clone's origin/<base>), tree. Refused on a moved head."""
    with home.lock():
        repo = home.repo()
        remote = publish.Remote(repo, remote_url())
        base_ref = "refs/prv/base"
        if seed and not rev(repo, base_ref):
            # first use: take the objects from the host checkout, so the
            # network fetch below brings only what is new
            repo.git("fetch", "-q", "--no-tags", "--no-write-fetch-head", str(seed),
                     f"+{basebranch.remote_ref(t.base_branch)}:refs/prv/seed", check=False,
                     timeout=FETCH_TIMEOUT_SECS)
        specs = [f"+{basebranch.heads_ref(t.base_branch)}:{base_ref}"]
        if t.kind == "pr":
            specs.append(f"+refs/pull/{t.pr}/head:refs/prv/{t.name}")
        try:
            remote.fetch(*specs, timeout=FETCH_TIMEOUT_SECS)
        except (gitops.GitError, subprocess.TimeoutExpired) as exc:
            raise Deferred(f"fetch_failed ({adapters.one_line(exc)[:120]})")
        base_tip = rev(repo, base_ref)
        if not base_tip:
            raise Refused(f"base_not_{t.base_branch}")
        if t.kind == "pr":
            got = rev(repo, f"refs/prv/{t.name}")
            if got != t.sha:
                raise Refused("head_moved")
            mb = repo.out("merge-base", t.sha, base_tip, check=False)
            if not SHA_RE.match(mb):
                raise Refused("no_merge_base")
            origin = base_tip
        else:
            if base_tip != t.sha:
                raise Refused("head_moved")
            mb = rev(repo, f"{t.sha}^1")
            if not mb:
                raise Refused("no_parent")
            origin = mb
        repo.update_ref(f"refs/prv/keep/{t.name}", t.sha)
        return {"merge_base": mb, "base_tip": origin, "tree": repo.tree_of(t.sha)}


# --- tooling at the head's pointer ------------------------------------------
def tooling_sha(repo, commit):
    parts = repo.out("ls-tree", commit, TOOLING_PATH).split()
    if len(parts) >= 3 and parts[1] == "commit" and SHA_RE.match(parts[2]):
        return parts[2]
    return None


def ensure_tooling(home, sha, src=None):
    """The tooling commit `sha` in <home>/tooling.git: from the host's tooling
    checkout first, then from the public tooling repository. False when it
    cannot be found."""
    trepo = home.tooling_repo()
    if trepo.has_object(f"{sha}^{{commit}}"):
        return True
    sources = []
    if src:
        sources.append((str(src), ["+refs/heads/*:refs/src/heads/*",
                                   "+refs/remotes/*:refs/src/remotes/*", "+HEAD:refs/src/HEAD"]))
    sources.append((TOOLING_URL, [sha]))
    for url, specs in sources:
        for spec in specs:
            trepo.git("fetch", "-q", "--no-tags", "--no-write-fetch-head", url, spec,
                      check=False, timeout=600, config=("credential.helper=",),
                      extra_env={"GIT_TERMINAL_PROMPT": "0"})
        if trepo.has_object(f"{sha}^{{commit}}"):
            trepo.update_ref(f"refs/keep/{sha}", sha)
            return True
    return False


def tooling_populate(home, sha):
    """populate(dest) for validator.build_clone: check out tooling commit
    `sha` at dest/.claude/tooling. Each path component is created without
    following a symlink; a component that is not a plain directory leaves
    the tooling out (the candidate chose that layout)."""
    trepo = home.tooling_repo()

    def populate(dest):
        target = Path(dest)
        for comp in TOOLING_PATH.split("/"):
            target = target / comp
            try:
                os.mkdir(target, 0o755)
            except FileExistsError:
                if os.path.islink(target) or not os.path.isdir(target):
                    return
        idx = home.p(f"tooling-{os.getpid()}.idx")
        try:
            trepo.git("read-tree", sha, index_file=idx)
            trepo.git("checkout-index", "-a", "-f", f"--prefix={target}/", index_file=idx,
                      work_tree=target)
        finally:
            with contextlib.suppress(FileNotFoundError):
                idx.unlink()
    return populate


# --- start ------------------------------------------------------------------
def live_targets(home, svc):
    """Targets with a live run on this host: living owner records and
    running PR/develop validator containers."""
    try:
        names = svc.docker.running_names("cfg-validate-")
    except Exception as exc:
        raise Deferred(f"resources (podman ps failed: {adapters.one_line(exc)[:80]})")
    live = {n.removeprefix("cfg-validate-") for n in names
            if re.fullmatch(r"cfg-validate-(pr-[0-9]+|develop)", n)}
    live |= {t for t, r in home.owners().items() if owner_live(r)}
    return live


def capacity_gate(home, svc, t):
    """Call with home.lock("capacity") held, up to the owner record. The
    limit of PR validators comes first: a PR that waits for another PR's
    validator asks for no slot, so it holds none in the validator queue."""
    others = live_targets(home, svc) - {t.name}
    limit = max_running()
    if len(others) >= limit:
        raise Deferred(f"resources (validators {len(others)}/{limit})")
    if os.environ.get("CFGMS_AGENT_CAPACITY_GATE", "on") != "off":
        # kind "review": a validator may use the shared review reserve. The
        # name puts it in the host's validator queue (validator_queue.py)
        os.environ[validator_queue.WAITER_ENV] = f"{t.name}@{t.sha}"
        try:
            ok, why = adapters.capacity_ok(kind="review")
        finally:
            os.environ.pop(validator_queue.WAITER_ENV, None)
        if not ok:
            raise Deferred(f"resources ({adapters.one_line(why)[:100]})")


def take_lease(svc, t):
    ttl = (timeout_min() + 30) * 60
    st, line = svc.helper.lease_status(t.lease_key)
    if st == "held_by_other":
        raise Deferred("lease_held")
    if st == "held_by_me":
        rs, _ = svc.helper.lease_renew(t.lease_key, ttl)
        if rs == "renewed":
            return
        raise Deferred("lease_held" if rs == "not_holder" else "lease_error")
    if st not in ("free", "expired"):
        raise Deferred("lease_error")
    ok, _ = svc.helper.lease_acquire(t.lease_key, ttl)
    if not ok:
        raise Deferred("lease_held")


def start(home, svc, t, cache_mode="shared", seed=None, tooling_src=None, foreground=False):
    """The `start` command. Returns (line, exit code)."""
    home.prune_logs()
    home.prune_leftovers()
    if home.head_record(t.sha).get("published_by_fsm"):
        # the FSM publish validated this tree and posted success: nothing to
        # run, and no `pending` may overwrite that success
        return f"VALIDATE_CACHED:{t.name}:{t.sha7} (published_by_fsm)", 0
    key_info = prepare(home, t, seed=seed)
    image = validator.image_id(svc.docker)
    key = home.verdict_key(t.base_branch, key_info["merge_base"], key_info["tree"], image) \
        if image else None
    hit = home.verdict(key) if key else None
    if hit:
        svc.post(t.sha, "success",
                 f"make test-agent-complete passed for this tree and merge base "
                 f"(cached, image {image.split(':')[-1][:12]})")
        home.update_head(t.sha, target=t.name, last="pass", cached=True)
        if t.kind == "develop":
            home.write_json({"sha": t.sha, "verdict": "pass", "at": now_iso(),
                             "base_branch": t.base_branch}, "develop.json")
        return f"VALIDATE_CACHED:{t.name}:{t.sha7}", 0
    token = uuid.uuid4().hex[:16]
    with home.lock("capacity"):
        cur = home.owner(t.name)
        if cur.get("sha") == t.sha and owner_live(cur):
            # this head already runs: leave it, it posts the verdict
            return f"VALIDATE_DISPATCHED:{t.name}:{t.sha7} (already_running)", 0
        capacity_gate(home, svc, t)
        # The lease and the owner record are taken under the owners lock: a
        # deferring older run (defer_run) compares its token and gives its
        # lease back under the same lock, so it cannot release this run's.
        with home.lock("owners"):
            try:
                take_lease(svc, t)
            except BaseException:
                validator_queue.pause(t.name)    # it waits for the lease, not for a slot
                raise
            try:
                home.set_owner(t.name, {"token": token, "sha": t.sha, "started": now_iso(),
                                        "started_epoch": time.time()})
            except BaseException:
                svc.helper.lease_release(t.lease_key)
                raise
    try:
        svc.docker.rm_force(t.container)          # an older run of another head
        home.count_attempt(t.sha, target=t.name, last="running", refused=None,
                           refused_base=None, deferred=None, deferred_since=None)
        if t.kind == "develop":
            home.write_json({"sha": t.sha, "verdict": "running", "at": now_iso(),
                             "base_branch": t.base_branch}, "develop.json")
        svc.post(t.sha, "pending", "make test-agent-complete is running on the validator host")
        job = {"target": t.to_dict(), "token": token, "cache": cache_mode, "image": image,
               "key": key, "tooling_src": str(tooling_src) if tooling_src else "",
               **key_info}
        job_file = home.p("jobs", f"{t.name}-{token}.json")
        home.write_json(job, "jobs", job_file.name)
        if not foreground:
            log = open(home.p("logs", f"{t.name}-{t.sha7}.run.log"), "a")
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_run", str(job_file)],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, close_fds=True, cwd=str(home.root))
            log.close()
    except BaseException:
        # nothing runs: give the lease back at once, not at its expiry
        home.clear_owner(t.name, token)
        svc.helper.lease_release(t.lease_key)
        raise
    if foreground:
        execute(home, svc, job_file)
    return f"VALIDATE_DISPATCHED:{t.name}:{t.sha7}", 0


# --- the detached run -------------------------------------------------------
def describe(res, minutes):
    v, code = res["verdict"], res.get("exit_code")
    if v == "pass":
        return "success", f"make test-agent-complete passed in {res.get('duration_seconds', 0)}s"
    if v == "fail":
        return "failure", (f"make test-agent-complete failed (exit {code}); "
                           "the log is on the validator host")
    if res.get("timed_out"):
        # the limit, or the limit and its extension (validator.extend_min)
        why = f"timed out after {max(minutes, res.get('duration_seconds', 0) // 60)} min"
    elif code is None:
        why = "the container did not start or could not be read"
    else:
        why = f"container exit {code}"
    return "error", f"validator infrastructure error: {why}"


def capacity_lock(home, wait):
    """The host capacity lock (validator.CapacityLock, the file start() and
    the slice validator take), polled without blocking for `wait` seconds;
    then Deferred("busy"). The caller releases it."""
    lock = validator.CapacityLock(home.p(validator.CAPACITY_LOCK_NAME))
    deadline = time.monotonic() + wait
    while not lock.try_acquire():
        if time.monotonic() >= deadline:
            raise Deferred("busy")
        time.sleep(0.2)
    return lock


def renew_for_rerun(home, svc, t, token):
    """Before a flake rerun, and before a run at its time limit goes on
    (validator.run_validator `before_rerun`): renew
    the lease val-<target> for a full TTL (timeout + 30 min, which covers the
    rerun's capacity wait, at most RERUN_GATE_WAIT_SECS = 10 min by default,
    and the rerun itself), and set `renewed_epoch` in this run's owner
    record, so owner_live and the leftover prune count the run alive for
    another TTL. False (no rerun) when the lease is not renewed, a newer run
    owns the target, or the owners lock is busy."""
    ttl = (timeout_min() + 30) * 60
    try:
        rs, _ = svc.helper.lease_renew(t.lease_key, ttl)
    except Exception:
        return False
    if rs != "renewed":
        return False
    try:
        with home.lock("owners"):
            cur = home.owner(t.name)
            if cur.get("token") != token:
                return False
            home.set_owner(t.name, dict(cur, renewed_epoch=time.time()))
    except (Deferred, OSError):
        return False
    return True


def start_container(home, svc, t, argv, minutes, token=None):
    """Check capacity again under the host capacity lock right before
    `docker run -d`, and hold the lock until the container exists.

    start() checked capacity under the same lock, but its run starts the
    container only here, after the clone build. A slice validator or a
    reviewer (kind `review` too) may have taken the last free slot since:
    the recheck defers this run then (Deferred), instead of both running at
    one free slot. The lock is released once `docker run -d` returned, or on
    any other exit.

    A flake rerun first renews the run's lease and owner record
    (renew_for_rerun with `token`; without a token there is no rerun)."""
    lock = capacity_lock(home, home.lock_wait if home.lock_wait is not None else LOCK_WAIT_SECS)
    try:
        capacity_gate(home, svc, t)
        validator_queue.drop(t.name)             # it starts
        return validator.run_validator(svc.docker, argv, t.container, minutes,
                                       home.p("logs", f"{t.name}-{t.sha7}.log"),
                                       on_started=lock.release,
                                       flakes=getattr(getattr(svc, "gh", None),
                                                      "open_flake_issues", None),
                                       before_rerun=lambda: token is not None
                                       and renew_for_rerun(home, svc, t, token))
    finally:
        lock.release()


def defer_run(home, svc, t, token, reason, log):
    """The run deferred before its container started: no verdict. The owner
    record and the lease are given back so the next cycle starts it again;
    the head record (and develop.json) say `deferred`, and the preflight
    dispatches the head again (po-cycle-preflight.py, VALIDATOR_RUN_DEFERRALS).
    The attempt start() counted is given back: a deferral is no attempt and
    does not use up the error-retry budget.
    The pending status stays: the next start posts pending again.

    Compare and release: the token check, the give-back, the owner record
    and the lease release are one step under the owners lock, which start()
    holds while it takes the lease and writes its owner record. A newer
    run cannot take over between the check and the release, so a stale run
    never gives back the newer run's attempt or releases its lease. If the
    owners lock cannot be had, nothing is given back and the lease stays
    (its TTL is the backstop)."""
    res = {"verdict": "deferred", "reason": reason, "exit_code": None, "timed_out": False,
           "duration_seconds": 0, "log_tail": ""}
    try:
        with home.lock("owners"):
            if home.owner(t.name).get("token") != token:
                log("superseded by a newer run: no deferral recorded, lease kept")
                return res
            try:
                for what, step in (
                        ("head record", lambda: home.give_back_attempt(t.sha, target=t.name,
                                                                       last="deferred")),
                        ("deferral", lambda: note_deferral(home, t.sha, t.name, reason)),
                        ("develop record", lambda: t.kind == "develop" and home.write_json(
                            {"sha": t.sha, "verdict": "deferred", "reason": reason,
                             "at": now_iso(), "base_branch": t.base_branch}, "develop.json")),
                        ("owner record", lambda: home.clear_owner_held(t.name, token))):
                    try:
                        step()
                    except (Deferred, OSError) as exc:
                        log(f"{what} not written: {type(exc).__name__}: "
                            f"{adapters.one_line(exc)[:120]}")
            finally:
                svc.helper.lease_release(t.lease_key)
    except Deferred:
        log("owners lock busy: no deferral recorded, lease kept (its TTL reclaims it)")
    return res


def execute(home, svc, job_file):
    """Build the clone, run the validator, post the verdict, release the lease."""
    job = json.loads(Path(job_file).read_text())
    t = Target.from_dict(job["target"])
    token = job["token"]

    def log(msg):
        print(f"{now_iso()} {t.name} {t.sha7}: {msg}", file=sys.stderr, flush=True)

    def still_owner():
        return home.owner(t.name).get("token") == token

    # nobody waits on the detached run: a busy lock is waited out, never a
    # reason to end without a verdict (start() uses the short wait)
    home.lock_wait = DETACHED_LOCK_WAIT_SECS
    try:
        with home.lock("owners"):
            cur = home.owner(t.name)
            if cur.get("token") == token:
                home.set_owner(t.name, dict(cur, pid=os.getpid()))
    except Deferred:
        log("owners lock busy: the pid is not recorded (the record counts for 10 minutes)")
    work = f"{t.name}-{token}"
    clone = home.p("clones", work)
    cache = home.p("caches", work)
    minutes = timeout_min()
    res = None
    deferred = None
    try:
        with home.lock(wait=RUN_LOCK_WAIT_SECS):
            repo = home.repo()
            populate = None
            tsha = tooling_sha(repo, t.sha)
            if tsha:
                if not ensure_tooling(home, tsha, job.get("tooling_src") or None):
                    res = {"verdict": "infra_error", "exit_code": None, "timed_out": False,
                           "duration_seconds": 0, "log_tail": ""}
                    log(f"tooling commit {tsha[:12]} not found on this host or upstream")
                else:
                    populate = tooling_populate(home, tsha)
            if res is None:
                validator.build_clone(repo, clone / "repo", job["merge_base"], job["base_tip"],
                                      job["tree"], publish.PUBLIC_URL, populate=populate,
                                      base_branch=t.base_branch)
        if res is None:
            safefs.ensure_plain_dir(cache)
            for sub in ("go-build", "tmp"):
                safefs.ensure_plain_dir(cache / sub)
            shared = validator.shared_cache(job.get("image")) if job.get("cache") == "shared" else None
            label = f"pr={t.pr}" if t.pr else "develop=1"
            argv = validator.docker_argv(t.container, f"prv-{t.name}-{t.sha7}", 1, t.kind, label,
                                         clone / "repo", cache, job.get("image") or validator.IMAGE,
                                         base_branch=t.base_branch, shared_cache=shared)
            if not still_owner():
                # a newer run took over: do not start a container under the
                # same name (run_validator removes that name first)
                log("superseded before the container started: no run")
                return {"verdict": "superseded", "exit_code": None, "timed_out": False,
                        "duration_seconds": 0, "log_tail": ""}
            log(f"validator starts ({'shared' if shared else 'throwaway'} cache)")
            res = start_container(home, svc, t, argv, minutes, token=token)
    except Deferred as exc:
        deferred = "busy" if str(exc) == "busy" else "resources"
        log(f"deferred before the container started: {adapters.one_line(exc)[:200]}")
    except Exception as exc:
        log(f"run error: {type(exc).__name__}: {adapters.one_line(exc)[:300]}")
        res = {"verdict": "infra_error", "exit_code": None, "timed_out": False,
               "duration_seconds": 0, "log_tail": ""}
    finally:
        safefs.remove_tree(clone)
        safefs.remove_tree(cache)
        with contextlib.suppress(FileNotFoundError):
            Path(job_file).unlink()
    if deferred:
        return defer_run(home, svc, t, token, deferred, log)
    log(f"verdict {res['verdict']} (exit {res.get('exit_code')})")
    if not still_owner():
        # a newer run of this target took over: it posts and releases
        log("superseded by a newer run: no status, lease kept")
        return res
    state, desc = describe(res, minutes)
    try:
        svc.post(t.sha, state, desc, log=log)
        for what, step in (
                ("verdict cache", lambda: res["verdict"] == "pass" and job.get("key") and home.record_pass(
                    job["key"], {"at": now_iso(), "target": t.name, "sha": t.sha,
                                 "duration_seconds": res.get("duration_seconds")})),
                ("head record", lambda: home.update_head(t.sha, target=t.name, last=res["verdict"])),
                ("develop record", lambda: t.kind == "develop" and home.write_json(
                    {"sha": t.sha, "verdict": res["verdict"], "at": now_iso(),
                     "base_branch": t.base_branch}, "develop.json")),
                ("owner record", lambda: home.clear_owner(t.name, token))):
            try:
                step()
            except (Deferred, OSError) as exc:
                log(f"{what} not written: {type(exc).__name__}: {adapters.one_line(exc)[:120]}")
    finally:
        svc.helper.lease_release(t.lease_key)
    return res


# --- CLI --------------------------------------------------------------------
def build_parser():
    ap = argparse.ArgumentParser(prog="prvalidate.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--pr", type=int)
    s.add_argument("--head")
    s.add_argument("--develop")
    s.add_argument("--base-branch")
    s.add_argument("--cache", choices=("shared", "throwaway"), default="shared")
    s.add_argument("--seed-repo")
    s.add_argument("--tooling-src")
    s.add_argument("--foreground", action="store_true")
    r = sub.add_parser("_run")
    r.add_argument("job")
    n = sub.add_parser("note-refusal")
    n.add_argument("--head", required=True)
    n.add_argument("--target", required=True)
    n.add_argument("--reason", required=True)
    n.add_argument("--base", default="")
    d = sub.add_parser("note-deferral")
    d.add_argument("--head", required=True)
    d.add_argument("--target", required=True)
    d.add_argument("--reason", required=True)
    return ap


def _note_ok(sha, target, reason):
    return bool(SHA_RE.match(sha or "") and re.fullmatch(r"[a-z0-9_.-]{1,80}", reason or "")
                and re.fullmatch(r"pr-[0-9]+|develop", target or ""))


def note_refusal(home, sha, target, reason, base=""):
    """Record a refusal in heads/<sha>.json for the preflight (S3), with the
    PR's base branch: a change of base clears it for the preflight."""
    if _note_ok(sha, target, reason):
        base = base if re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", base or "") else ""
        home.update_head(sha, target=target, refused=reason, refused_base=base or None)


def note_deferral(home, sha, target, reason, now=None):
    """Record a deferral (agent-dispatch.sh: image_stale) in heads/<sha>.json.
    deferred_since keeps the first time for the same reason: the preflight
    reports a head deferred for long."""
    if not _note_ok(sha, target, reason):
        return
    rec = home.head_record(sha)
    since = rec.get("deferred_since") if rec.get("deferred") == reason else None
    home.update_head(sha, target=target, deferred=reason, deferred_since=since or now_iso(now))


def main(argv=None):
    a = build_parser().parse_args(argv)
    runtime.exit_if_unsupported()
    home = Home()
    svc = Services()
    if a.cmd == "_run":
        execute(home, svc, a.job)
        return 0
    if a.cmd == "note-refusal":
        note_refusal(home, a.head, a.target, a.reason, a.base)
        return 0
    if a.cmd == "note-deferral":
        note_deferral(home, a.head, a.target, a.reason)
        return 0
    t = None
    try:
        if a.develop:
            if a.pr or a.head:
                raise Refused("develop_and_pr")
            t = Target(develop=a.develop, base_branch=a.base_branch)
        else:
            if not a.pr or a.pr < 1 or not a.head:
                raise Refused("needs_pr_and_head")
            t = Target(pr=a.pr, head=a.head, base_branch=a.base_branch)
        # CFGMS_PRV_FOREGROUND=1: the test seam that runs the validation in
        # this process (the suites wait for no detached process)
        line, rc = start(home, svc, t, cache_mode=a.cache, seed=a.seed_repo,
                         tooling_src=a.tooling_src,
                         foreground=a.foreground or os.environ.get("CFGMS_PRV_FOREGROUND") == "1")
    except Refused as exc:
        line, rc = f"VALIDATE_REFUSED:{exc}", EXIT_REFUSED
        if t is not None:
            with contextlib.suppress(Exception):
                note_refusal(home, t.sha, t.name, str(exc))
    except Deferred as exc:
        line, rc = f"VALIDATE_DEFERRED:{exc}", 0
    except basebranch.InvalidBaseBranch:
        line, rc = "VALIDATE_REFUSED:bad_base_branch", EXIT_REFUSED
    except Exception as exc:
        line, rc = f"VALIDATE_ERROR:{type(exc).__name__}: {adapters.one_line(exc)[:200]}", EXIT_ERROR
    print(line)
    return rc


if __name__ == "__main__":
    sys.exit(main())
