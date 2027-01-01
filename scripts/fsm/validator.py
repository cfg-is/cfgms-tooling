#!/usr/bin/env python3
"""
validator: authoritative validation in an agent-free container (DESIGN.md §7).

The supervisor builds a private standalone clone of the candidate from `R`:

    HEAD                         = BASE (branch `fsm-validate`)
    refs/remotes/origin/<base>   = BASE, or the base tip a synced candidate
                                   was rebased onto (<base> is the run's
                                   base_branch; the cfgms Makefile and
                                   complexity gate read this ref)
    index                        = the candidate tree (staged, so
                                   `git diff --cached` gates see the change)
    work tree                    = the candidate tree
    .git                         = private and writable

The clone is mounted read-only at /fsm/candidate; the image-baked entrypoint
(`devcontainer/fsm-validate-entrypoint.sh`, PR 2) copies it into a tmpfs
/workspace, initialises the firewall as root, drops to `agent` and runs
`make test-agent-complete`. No credential, no `R` and no `A` is mounted, and
none of the shared named volumes of the agent containers. The build caches are
either the validator-only shared root (`shared_cache`, DESIGN.md §7) or
per-run directories. Verdict = `docker wait` status; evidence = `docker logs`.

A `(BASE, develop tip, tree, image id)` key that passed is cached and never
validated again.
"""

import fcntl
import json
import re
import os
import stat
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import basebranch
import gitops
import safefs
import validatorowners

VALIDATE_ENTRYPOINT = "/usr/local/bin/fsm-validate-entrypoint.sh"
CANDIDATE_MOUNT = "/fsm/candidate"
IMAGE = os.environ.get("CFGMS_FSM_IMAGE", "cfg-agent:latest")
DEFAULT_TIMEOUT_MIN = int(os.environ.get("CFGMS_FSM_VALIDATE_TIMEOUT_MIN", "75"))
LOG_TAIL_LINES = 400
# On a failed run the validator reads this many lines instead. Parallel test
# shards (test-framework-api-sharded runs 8 at once) print a failing shard's
# output long before the last 400 lines, so a 400-line tail can hold only a
# passing shard and the make error, and name no failing test.
FAIL_LOG_LINES = 100000
FAIL_EXCERPT_MAX = 300
FAIL_CONTEXT = 6
_FAIL_RE = re.compile(r"^(--- FAIL|FAIL\s|panic:|WARNING: DATA RACE|fatal error:|\s+Error Trace:|\s+Error:|make(\[\d+\])?: \*\*\*)")
#: The validator's log goes to a file of its own. The journald driver (podman's
#: default on a systemd host) drops lines above the host's rate limit (10000
#: in 30 s): a shard prints more, and its failure line was lost. The limit is
#: for candidate code that prints without end; the file goes with the container.
LOG_ARGS = ("--log-driver=k8s-file", "--log-opt=max-size=256mb")
#: The excerpt also holds the end of each stream: what the check that failed
#: printed last. make stops at the first failed target, so its output ends the
#: log.
FAIL_TAIL_LINES = 40
FAIL_STDERR_TAIL_LINES = 15
#: At most this many characters of excerpt, so the summary still has log.
FAIL_EXCERPT_CHARS = 14000
FAIL_LINE_CHARS = 1000
#: A finding of a check that is no Go test: a compile, vet or lint finding at
#: file.go:line:col, a gosec finding, a script test's or a Makefile's error
#: mark, an ERROR line. Matched by is_finding on a short text with no space in
#: front: the candidate writes these lines, so no pattern may backtrack.
_FINDING_RE = re.compile(r"[^\s:]+\.go:\d+:\d+: |\[/[^\s:\]]+\.go:\d+\] - G\d|❌|✗|ERROR\b")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]{0,20}m")
_FINDING_CONTEXT = 2

# A failed run whose only failures are processes killed inside the container
# (the 6 GiB cgroup's OOM killer sends SIGKILL) or Go test binaries that hit
# their -timeout is an infra_error, not a verdict on the candidate
# (`killed_without_failure`). A test failure or a data race anywhere in the
# log is always a fail.
_REAL_FAIL_RE = re.compile(r"^\s*(--- FAIL|WARNING: DATA RACE)")
#: A line that says a process was killed or a test binary timed out: go test's
#: `signal: killed` (a test binary or `compile`), bash's job line for a killed
#: child, go test's own kill after the timeout, and Go's timeout panic.
_KILL_RE = re.compile(r"signal: killed\b"
                      r"|^(/usr)?(/bin/)?(ba)?sh: line \d+: +\d+ Killed\b"
                      r"|^Killed$"
                      r"|^\*\*\* Test killed\b"
                      r"|^panic: test timed out after ")
#: go test's per-package result lines (package-list mode).
_PKG_FAIL_RE = re.compile(r"^FAIL\t\S")
_PKG_DONE_RE = re.compile(r"^(ok|\?) +\t\S")
#: The cfgms Makefile's api.test shards (test-framework-api-sharded).
_SHARD_START_RE = re.compile(r"^\s*Compiling the features/controller/api test binary once")
_SHARD_EXIT_RE = re.compile(r"^❌ shard \d+: the features/controller/api test binary exited (\d+)")
_SHARD_NOSTATUS_RE = re.compile(r"^❌ shard \d+: no readable exit status")
#: The last line of a test binary run whose tests all passed.
_BINARY_PASS_RE = re.compile(r"^PASS$")
#: A make recipe whose shell was killed (no Go result line follows).
_MAKE_KILLED_RE = re.compile(r"^make(\[\d+\])?: \*\*\* .*(\] Killed|Error 137)$")

#: The start of every line the validator entrypoint itself prints (phase and
#: target times, devcontainer/fsm-validate-entrypoint.sh). The failure
#: classifiers read the log without them: a time line after make's error
#: lines must not hide a flake or a kill.
ENTRYPOINT_LINE_PREFIX = "fsm-validate: "


def without_entrypoint_lines(text):
    """`text` without the lines the validator entrypoint printed."""
    return "\n".join(ln for ln in text.splitlines() if not ln.startswith(ENTRYPOINT_LINE_PREFIX))


#: Set in the validator container when every path the candidate changes is
#: on the non-Go allowlist (`skip_go_race`). The cfgms Makefile is to read it
#: and skip its Go -race test groups; until it does, the variable changes
#: nothing. Merge-queue CI always runs every group.
SKIP_GO_RACE_ENV = "CFGMS_VALIDATOR_SKIP_GO_RACE"

# The non-Go allowlist (`non_go_path`). A path is on it only when no Go code
# in cfgms builds, embeds (//go:embed) or reads it in a test. Checked against
# cfgms develop (2026-12-20):
#   //go:embed reads *.yaml (cmd/cfg/cmd/templates, features/controller/
#     registration, features/modules/stdlib/*/module.yaml), *.sql
#     (fleet/storage, entitygraph/providers/database), *.ps1
#     (modules/extended/activedirectory/scripts) and web/dist (web/embed.go);
#   Go tests read docs/** (*.md, deployment/*.cfg and compose files,
#     examples/), CLAUDE.md, CODEOWNERS, Makefile, .claude/agents/*.md
#     (scripts/complexity/wiring_test.go), module README.md files,
#     docker-compose.test.yml, examples/, build/, scripts/, test/fixtures/
#     and features/workflow/examples/*.yaml.
# None of those is on the allowlist, so a slice touching *.md or docs/ still
# runs Go. Every path that is not on the allowlist runs Go. A Go test that
# starts reading an allowlisted path must take it off the list here; until
# then the merge queue, which runs every group, finds it.
#: Top-level trees with no Go input: GitHub metadata (minus the workflows),
#: the web source (Go embeds only web/dist, built after the Go groups) and the
#: agent configuration (minus `_NON_GO_EXCEPT`). Go tests that walk the
#: repository read only *.go files (checked on develop).
_NON_GO_TREES = (".github/", "web/", ".claude/")
#: Paths under `_NON_GO_TREES` that Go embeds or reads, or that are not plain
#: files: the workflows (Go tests check workflow wiring against the
#: Makefile), the embedded web build, the agent definitions a Go test reads
#: (scripts/complexity/wiring_test.go) and the tooling submodule pointer.
_NON_GO_EXCEPT = (".github/workflows/", "web/dist/", ".claude/agents/", ".claude/tooling/")
_NON_GO_EXACT_EXCEPT = (".claude/tooling",)
#: Image files anywhere outside the excepted trees and test fixture trees.
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp")
#: Directory names whose files Go tests read as fixtures.
_FIXTURE_DIRS = ("testdata", "test", "fixtures")


#: The build caches a validator keeps between runs, under the shared root.
SHARED_CACHE_DIRS = ("go-build", "golangci-lint", "staticcheck")
#: Where each cache is mounted in the validator container (HOME=/home/agent;
#: golangci-lint and staticcheck use $HOME/.cache/<tool> by default).
CACHE_MOUNTS = {
    "go-build": "/home/agent/.cache/go-build",
    "golangci-lint": "/home/agent/.cache/golangci-lint",
    "staticcheck": "/home/agent/.cache/staticcheck",
    "tmp": "/home/agent/.cache/fsm-tmp",
}
#: A shared cache generation that no run has used for this long is removed.
#: Longer than the longest validator run (timeout + slack), so a run that
#: started on yesterday's generation is never left without its cache.
# `.last-used` is set once, when a run starts, and a flake rerun uses the same
# generation again: the default is two full time limits, each with its
# extension (EXTEND_MIN_DEFAULT), plus 30 minutes. The limit is the longer one
# of a slice's run and a pull request's run.
EXTEND_MIN_DEFAULT = 30
SHARED_KEEP_HOURS = float(os.environ.get(
    "CFGMS_VALIDATOR_SHARED_KEEP_HOURS",
    (2 * (max(DEFAULT_TIMEOUT_MIN, validatorowners.timeout_min()) + EXTEND_MIN_DEFAULT) + 30) / 60))

#: One extension of the time limit, in whole minutes (0 = off, at most
#: EXTEND_MIN_DEFAULT; any other value gives the default). Read at each use.
EXTEND_MIN_ENV = "CFGMS_VALIDATOR_EXTEND_MIN"
#: The CPU weight of a validator against the other containers (podman's own
#: default is 1024). It counts only when the host is busy. An owner session
#: runs its own local tests on up to 4 CPUs, and a final validator must not
#: run into its time limit behind them.
CPU_SHARES = 8192


def extend_min():
    v = os.environ.get(EXTEND_MIN_ENV, "").strip()
    return int(v) if re.fullmatch(r"[0-9]{1,3}", v) and int(v) <= EXTEND_MIN_DEFAULT \
        else EXTEND_MIN_DEFAULT


def host_overloaded():
    """True when the 15-minute load is above the core count: a run at its
    time limit is then slow, not hung. An unreadable load says False."""
    try:
        return os.getloadavg()[2] > (os.cpu_count() or 1)
    except OSError:
        return False

#: Size limit of each generation's go-build cache, in whole GB (0 = off; a
#: value that is not a whole number gives the default). Read at each use.
SHARED_MAX_GB_DEFAULT = 60
SHARED_MAX_GB_ENV = "CFGMS_VALIDATOR_SHARED_MAX_GB"


def container_name(target, seq=None):
    """`cfg-validate-<target>`; with `seq` (an epic run, which can run more
    than one validator at a time) `cfg-validate-<target>-v<seq>`. Readers
    find a run's validators by the `run_id` label, not by the name."""
    if seq is None:
        return f"cfg-validate-{target}"
    return f"cfg-validate-{target}-v{int(seq)}"


def validator_home():
    """The host folder of the validator: shared cache, PR verdicts, logs.
    Never mounted into an agent container."""
    return Path(os.environ.get("CFGMS_VALIDATOR_HOME")
                or Path.home() / ".cache" / "cfgms-validator")


#: The host-wide capacity lock file, in the validator home. prvalidate's
#: Home.lock("capacity") and `agent-dispatch.sh review-pr` (flock) take the
#: same file.
CAPACITY_LOCK_NAME = "capacity.lock"


def capacity_lock_path():
    return validator_home() / CAPACITY_LOCK_NAME


class CapacityLock:
    """The host-wide capacity lock (flock on <validator home>/capacity.lock).

    A validator or reviewer that asks the capacity gate with kind `review` is
    admitted at one free raw slot, and its container counts toward the gate
    only once it exists. It holds this lock from its capacity check until its
    container exists (or its start fails), so two of them cannot both pass at
    one free slot. try_acquire never blocks; release is idempotent and may be
    called from another thread (flock belongs to the open file, not the
    thread)."""

    def __init__(self, path=None):
        self.path = Path(path) if path else capacity_lock_path()
        self._fd = None
        self._guard = threading.Lock()

    def try_acquire(self):
        """True when the lock is now held; False when another holds it."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        with self._guard:
            self._fd = fd
        return True

    @property
    def held(self):
        return self._fd is not None

    def release(self):
        with self._guard:
            fd, self._fd = self._fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def mark_head(sha, **fields):
    """Merge `fields` into <validator home>/heads/<sha>.json (the record the
    preflight and prvalidate.py read). Best effort: False when it cannot be
    written."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        return False
    try:
        d = validator_home() / "heads"
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{sha}.json"
        try:
            rec = json.loads(path.read_text())
            rec = rec if isinstance(rec, dict) else {}
        except (OSError, ValueError):
            rec = {}
        rec.update(fields)
        rec["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tmp = d / f".{sha}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(rec, indent=1, sort_keys=True))
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def image_id(docker, image=None):
    """The id of the validator image, or "" when it cannot be read (a fake
    without the call, a missing image)."""
    fn = getattr(docker, "image_id", None)
    if fn is None:
        return ""
    try:
        out = fn(image or IMAGE) or ""
    except Exception:
        return ""
    out = str(out).strip()
    return out if re.fullmatch(r"(sha256:)?[0-9a-f]{12,64}", out) else ""


def shared_cache(image, now=None, root=None):
    """The validator-only shared build cache for `image` (an image id), or
    None when the image id is unknown (the caller then uses per-run caches).

    One generation folder per UTC day and image: `<root>/shared/<day>-<id12>`
    with go-build, golangci-lint and staticcheck. A new day or a new image
    starts a new, empty generation (the "wiped daily and on image change"
    rule). Each use touches `.last-used`; any other generation not used for
    SHARED_KEEP_HOURS is removed (`prune_shared`), so a run still on an older
    generation keeps it. Never mounted into an agent container."""
    if not image:
        return None
    now = time.time() if now is None else now
    base = Path(root or validator_home()) / "shared"
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%d")
    short = image.split(":", 1)[-1][:12]
    gen = base / f"{day}-{short}"
    safefs.ensure_plain_dir(base)
    safefs.ensure_plain_dir(gen)
    for sub in SHARED_CACHE_DIRS:
        safefs.ensure_plain_dir(gen / sub)
    stamp = gen / ".last-used"
    stamp.write_text(str(int(now)))
    os.utime(stamp, (now, now))
    prune_shared(now=now, root=root, exclude=(gen.name,))
    return gen


def _tree_bytes(path):
    """The bytes of the regular files under `path`, counted the way
    safefs.remove_tree counts what it frees: no symlink is followed."""
    total = 0
    if os.path.islink(path):
        return 0
    for top, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                st = os.lstat(os.path.join(top, name))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def prune_shared(now=None, root=None, exclude=(), dry_run=False):
    """Remove the generations of `<root>/shared/` that no run has used for
    SHARED_KEEP_HOURS. The one prune rule: `shared_cache` (each validator
    start) and `runindex.gc` (cleanup-stale, every orc cycle) both call it.

    An entry is a generation only when it is a real directory (a symlink or a
    file is skipped and left alone). Its last use is the mtime of its
    `.last-used` (not followed), else the folder's own lstat mtime. A
    generation is removed with safefs.remove_tree (never follows a link) and
    reported only when it is gone afterwards. A `shared/` that is missing or
    is not a real directory (a symlink) prunes nothing.

    Returns [(generation name, bytes freed)]. With `dry_run` nothing is
    removed and the bytes are those a removal would free."""
    now = time.time() if now is None else now
    base = Path(root or validator_home()) / "shared"
    try:
        if not stat.S_ISDIR(os.lstat(base).st_mode):
            return []
        entries = sorted(os.scandir(base), key=lambda e: e.name)
    except OSError:
        return []
    removed = []
    for entry in entries:
        if entry.name in exclude:
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        other = base / entry.name
        try:
            used = os.stat(other / ".last-used", follow_symlinks=False).st_mtime
        except OSError:
            try:
                used = os.lstat(other).st_mtime
            except OSError:
                continue
        if now - used > SHARED_KEEP_HOURS * 3600:
            if dry_run:
                removed.append((entry.name, _tree_bytes(other)))
                continue
            freed, _errors = safefs.remove_tree(other)
            if not os.path.lexists(other):
                removed.append((entry.name, freed))
    return removed


def shared_max_bytes():
    """The size limit of one generation's go-build cache in bytes: the whole
    GB of CFGMS_VALIDATOR_SHARED_MAX_GB (60 when unset or not a whole number;
    0 turns the limit off)."""
    raw = os.environ.get(SHARED_MAX_GB_ENV, "")
    gb = int(raw) if re.fullmatch(r"[0-9]+", raw) else SHARED_MAX_GB_DEFAULT
    return gb * 1024 ** 3


def trim_shared(now=None, root=None, dry_run=False, limit=None):
    """Keep the go-build cache of every generation of `<root>/shared/` to the
    size limit (`shared_max_bytes`): over it, the files with the oldest mtime
    go first until the cache is at 80% of the limit, and a file changed in the
    last 2 hours never goes (safefs.trim_oldest). `prune_shared` removes idle
    generations; this limits the one in use.

    Called by `runindex.gc` (cleanup-stale), not by a validator start, so a
    start never waits for the scan. It takes no lock: a deleted entry is a
    cache miss, and a validator that runs now keeps every file it touched in
    the last 2 hours. A generation is a real directory and its `go-build` is
    opened without following a link; anything else is skipped. Never raises.

    Returns [(generation name, bytes freed)] for the generations that lost
    files (with `dry_run`, those that would)."""
    limit = shared_max_bytes() if limit is None else limit
    if limit <= 0:
        return []
    now = time.time() if now is None else now
    base = Path(root or validator_home()) / "shared"
    try:
        if not stat.S_ISDIR(os.lstat(base).st_mode):
            return []
        entries = sorted(os.scandir(base), key=lambda e: e.name)
    except OSError:
        return []
    freed_by_gen = []
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            before, after, _errors = safefs.trim_oldest(
                base / entry.name / "go-build", limit, now=now, dry_run=dry_run)
        except Exception:
            continue
        if before > after:
            freed_by_gen.append((entry.name, before - after))
    return freed_by_gen


def build_clone(repo, dest, base, develop, tree, public_url, populate=None, *, base_branch):
    """Build the validator clone of (base, tree) into `dest` (must not exist)."""
    dest = safefs.fresh_dir(dest)
    cand = repo.commit_tree(tree, [base], "fsm candidate (internal)\n")
    repo.update_ref("refs/fsm/v-base", base)
    repo.update_ref("refs/fsm/v-develop", develop)
    repo.update_ref("refs/fsm/v-cand", cand)
    v = gitops.Repo(dest / ".git", repo.home, repo.gitconfig)
    wt = dict(work_tree=dest)
    v.git("init", "-q", "-b", "fsm-init", **wt)
    v.git("fetch", "-q", "--no-tags", str(repo.git_dir),
          "refs/fsm/v-base:refs/heads/fsm-validate",
          f"refs/fsm/v-develop:{basebranch.remote_ref(base_branch)}",
          "refs/fsm/v-cand:refs/fsm/cand", **wt)
    v.git("symbolic-ref", "HEAD", "refs/heads/fsm-validate", **wt)
    # index + work tree = candidate; HEAD stays at BASE.
    v.git("read-tree", "-u", "--reset", tree, **wt)
    v.git("update-ref", "-d", "refs/fsm/cand")
    v.git("config", "remote.origin.url", public_url)
    v.git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    v.git("config", "user.name", "cfgms-validator")
    v.git("config", "user.email", "cfgms-validator@localhost")
    if populate:
        populate(dest)
    staged = v.out("write-tree", **wt)
    if staged != tree:
        raise RuntimeError(f"validator clone index {staged} != candidate tree {tree}")
    head = v.out("rev-parse", "HEAD")
    if head != base:
        raise RuntimeError(f"validator clone HEAD {head} != BASE {base}")
    return {"clone": str(dest), "base": base, "develop": develop, "tree": tree}


def docker_argv(name, run_id, seq, mode, target_label, clone_dir, cache_dir, image=IMAGE, *,
                base_branch, shared_cache=None, skip_go_race=False, tmp_dir=None):
    """`docker run -d` argv for one validator container. No credential of any kind.
    `base_branch` goes in as CFGMS_BASE_BRANCH; the entrypoint keeps it in the
    scrubbed environment make sees, so the cfgms gates read origin/<base>.
    `skip_go_race` (every changed path on the non-Go allowlist, `skip_go_race()`) adds
    SKIP_GO_RACE_ENV=1, which the entrypoint also passes to make.

    Caches: `shared_cache` (a `shared_cache()` generation) gives go-build,
    golangci-lint and staticcheck; without it go-build is `cache_dir`/go-build
    (per run). The temp dir is `tmp_dir`, else `cache_dir`/tmp (a run that
    runs two validators at once gives each its own)."""
    cache_dir = Path(cache_dir)
    if shared_cache is not None:
        mounts = [(Path(shared_cache) / sub, CACHE_MOUNTS[sub]) for sub in SHARED_CACHE_DIRS]
    else:
        mounts = [(cache_dir / "go-build", CACHE_MOUNTS["go-build"])]
    mounts.append((Path(tmp_dir) if tmp_dir is not None else cache_dir / "tmp", CACHE_MOUNTS["tmp"]))
    base_branch = basebranch.check(base_branch, "base branch")
    argv = [
        "run", "-d",
        "--name", name,
        "--label", "cfg-agent=true",
        "--label", f"run_id={run_id}",
        "--label", "state=validate",
        "--label", "kind=validate",
        "--label", f"seq={seq}",
        "--label", f"mode={mode}",
    ]
    if target_label:
        argv += ["--label", target_label]
    argv += [
        # The entrypoint derives CFGMS_API_TEST_SHARDS from these two limits.
        # 6g: at 4g the kernel killed compile and lint steps. The tmpfs
        # workspace below counts against this limit.
        "--memory=6g", "--cpus=4", f"--cpu-shares={CPU_SHARES}", "--stop-timeout=60",
        "--pids-limit", "8192", "--security-opt", "no-new-privileges",
        "--cap-add", "NET_ADMIN", *LOG_ARGS,
        "--tmpfs", "/workspace:rw,exec,size=12g",
        "-v", f"{clone_dir}:{CANDIDATE_MOUNT}:ro",
    ]
    for host, target in mounts:
        argv += ["-v", f"{host}:{target}"]
    argv += [
        "-e", "CFGMS_AUTONOMOUS=true",
        "-e", "CFGMS_AGENT_MODE=true",
        "-e", f"CFGMS_FSM_RUN_ID={run_id}",
        "-e", f"CFGMS_BASE_BRANCH={base_branch}",
    ]
    if skip_go_race:
        argv += ["-e", f"{SKIP_GO_RACE_ENV}=1"]
    argv += [
        "--entrypoint", VALIDATE_ENTRYPOINT,
        image,
    ]
    return argv


class ValidationCache:
    """Passing (BASE, develop tip, tree[, image id]) keys, persisted in the run
    dir. The develop tip is part of the key because it is the clone's
    origin/<base>, which merge-base gates compare against. The image id (when
    known) is part of it because a new image is a new validator."""

    def __init__(self, path):
        self.path = Path(path)

    def _load(self):
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    @staticmethod
    def key(base, develop, tree, image=""):
        k = f"{base}:{develop}:{tree}"
        return f"{k}:{image}" if image else k

    def hit(self, base, develop, tree, image=""):
        return self._load().get(self.key(base, develop, tree, image))

    def record_pass(self, base, develop, tree, info, image=""):
        data = self._load()
        data[self.key(base, develop, tree, image)] = info
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.replace(tmp, self.path)


def run_validator(docker, argv, name, timeout_min, log_path, on_started=None, flakes=None,
                  rerun_gate=None, before_rerun=None):
    """Start the container, wait with a timeout, capture logs, remove it.

    `on_started` (no arguments) is called once `docker run -d` has returned,
    whether it started the container or failed: the container then exists
    (and counts toward the capacity gate) or never will. The caller releases
    its capacity lock there.

    `flakes` (no arguments) returns the flake issues and the trusted
    identity ({"trusted", "issues"}, GhCLI.open_flake_issues); it is called
    only for a run that failed. When every failure of that run is a test
    named, with its package, in a flake issue the trusted identity vouches
    for (`failing_tests`, `flake_tests`), the same argv runs once more (the
    flake rerun, `_flake_rerun`): after `before_rerun` (no arguments; False
    keeps the first fail: the PR validator renews its lease there) and once
    the host capacity gate admits it (`rerun_gate`, default
    `capacity_rerun_gate`: a bounded wait; not admitted keeps the first
    fail). None, or a list that cannot be read: no rerun.

    At the time limit on an overloaded host (`host_overloaded`) the run goes
    on one time for `extend_min` minutes: a new run would cost the whole time
    again. `before_rerun` is called first; False: no extension. A flake
    rerun is a run of its own and may go on one time too.

    Returns {"verdict": "pass"|"fail"|"infra_error", "infra_kind", "exit_code",
             "timed_out", "duration_seconds", "log_tail"}, plus "flake_rerun"
    when a flake rerun ran.
    `infra_kind` says why an infra_error is one: "killed" (the container
    or a process in it was killed, exit 137 or `killed_without_failure`:
    an OOM or a Go test timeout), "timeout" (the validator's own time
    limit), "docker" (docker could not start or wait for the container,
    exit 125/126/127). It is "" for pass and fail.
    """
    res, raw = _run_once(docker, argv, name, timeout_min, on_started, before_rerun)
    if res["verdict"] == "fail" and flakes is not None:
        rerun = _flake_rerun(docker, argv, name, timeout_min, res, raw, flakes, rerun_gate,
                             before_rerun)
        if rerun is not None:
            res = rerun
    log = res.get("_log")
    if log is not None:
        Path(log_path).write_text(log)
    return {k: v for k, v in res.items() if not k.startswith("_")}


def _may_extend(before_extend):
    """True when a run at its time limit may go on: the host is overloaded,
    the extension is on and `before_extend` (the lease renewal) agrees."""
    if not extend_min() or not host_overloaded():
        return False
    try:
        return before_extend is None or bool(before_extend())
    except Exception:
        return False


def _run_once(docker, argv, name, timeout_min, on_started=None, before_extend=None):
    """One validator container run. Returns (result, raw log): the result of
    run_validator plus "_log" (the text for the log file, None when docker
    could not start the container) and "_note"/"_excerpt"/"_tail" (the parts
    of log_tail); the raw log is what the classifiers read."""
    started = time.time()
    try:
        docker.rm_force(name)   # a leftover from a crashed attempt would collide
        docker.run_detached(argv)
    except Exception as exc:
        return {"verdict": "infra_error", "infra_kind": "docker", "exit_code": None,
                "timed_out": False, "duration_seconds": 0,
                "log_tail": f"podman run failed: {exc}"[:2000], "_log": None}, ""
    finally:
        if on_started is not None:
            on_started()
    timed_out = False
    try:
        code = docker.wait(name, timeout_min * 60)
        if code is None and _may_extend(before_extend):
            code = docker.wait(name, extend_min() * 60)
    except Exception as exc:
        code = None
        tail_note = f"docker wait failed: {exc}"
    else:
        tail_note = ""
    if code is None and not tail_note:
        timed_out = True
        docker.kill(name)
    failed = not (code == 0 and not timed_out)
    out, err = _read_log(docker, name, FAIL_LOG_LINES if failed else LOG_TAIL_LINES)
    tail = "\n".join(t for t in (out, err) if t)
    docker.rm_force(name)
    raw = without_entrypoint_lines(tail)
    # classified on the log itself, before the excerpt is put in front of it
    killed = failed and code is not None and killed_without_failure(raw)
    excerpt = failure_excerpt(out, err) if failed else ""
    if excerpt:
        tail = excerpt + "\n\n=== log ===\n" + tail
    kind = ""
    if timed_out:
        verdict, kind = "infra_error", "timeout"
    elif code is None:
        verdict, kind = "infra_error", "docker"
    elif code == 0:
        verdict = "pass"
    elif code in (125, 126, 127):
        # docker-level failure: not a verdict on the candidate
        verdict, kind = "infra_error", "docker"
    elif code == 137:
        # the container itself was OOM-killed
        verdict, kind = "infra_error", "killed"
    elif killed:
        # make exited non-zero, but only because a process in the container
        # was killed (OOM) or a test binary timed out: no test failed
        verdict, kind = "infra_error", "killed"
        tail_note = ("validator: infra_error: a process was killed or timed out in the "
                     "container and no test failed (no --- FAIL line)")
    else:
        verdict = "fail"
    return {"verdict": verdict, "infra_kind": kind, "exit_code": code, "timed_out": timed_out,
            "duration_seconds": int(time.time() - started),
            "log_tail": _summary(tail_note, excerpt, tail),
            "_log": tail, "_note": tail_note, "_excerpt": excerpt, "_tail": tail}, raw


#: The label that marks an open cfgms issue as a flake issue.
FLAKY_LABEL = "flaky"
#: A Go test name: `Test` and then an upper-case letter, a digit or `_`.
_GO_TEST_RE = re.compile(r"\bTest[A-Z0-9_][A-Za-z0-9_]*")
#: A go test failure line (any depth; the top-level name is before the first /).
_TEST_FAIL_RE = re.compile(r"^\s*--- FAIL: (\S+)")
_RACE_RE = re.compile(r"^\s*WARNING: DATA RACE")
_MAKE_ERROR_RE = re.compile(r"^make(\[\d+\])?: \*\*\*")


#: The other label a flake issue must carry: the pipeline's own issues have
#: it, and an outside party cannot set a label.
INTERNAL_LABEL = "internal"
#: The cfgms Go module: a package is named relative to it (`pkg/x`).
GO_MODULE = "github.com/cfgis/cfgms"
#: The package the api.test shards test (test-framework-api-sharded).
API_SHARD_PKG = "features/controller/api"
#: A package as a flake issue names it: a module-relative path.
_PKG_RE = re.compile(r"[a-z0-9][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
#: A title whose scope (before the first `: `) is a package.
_TITLE_SCOPE_RE = re.compile(r"^\s*(\S+?):\s")
#: A body line that names one test of a flake issue: `Flaky test: <pkg> <TestName>`.
_FLAKY_TEST_LINE_RE = re.compile(
    r"^\s*Flaky test:\s*`?(\S+?)`?\s+`?(Test[A-Z0-9_][A-Za-z0-9_]*)`?\s*$", re.M | re.I)
#: A line in a failed log that is a failure, but not of a test: a runtime
#: fatal error, a panic, a compile, vet or lint finding at a .go position, a
#: package header of build output, a Makefile error mark, a tool error.
_NON_TEST_FAIL_RE = re.compile(r"^(fatal error:|panic:|\S+\.go:\d+(:\d+)?: |# \S|❌ |Error\b|ERROR\b"
                               r"|level=error)")
#: make lines that may follow its error lines at the end of the log.
_MAKE_TRAILER_RE = re.compile(r"^make(\[\d+\])?: (\*\*\*|Target .* not remade|Leaving directory"
                              r"|Entering directory)")


def norm_pkg(pkg):
    """A package as a module-relative path (`pkg/x`), from an import path
    (`github.com/cfgis/cfgms/pkg/x`) or `./pkg/x`; None when it is not a
    plain package path (a pattern with `...`, another module's path is kept
    as it is but still has to be a plain path)."""
    p = (pkg or "").strip().strip("`")
    if p.startswith(GO_MODULE + "/"):
        p = p[len(GO_MODULE) + 1:]
    elif p == GO_MODULE:
        return "."
    if p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    if "..." in p or ".." in p.split("/") or not _PKG_RE.fullmatch(p):
        return None
    return p


def _labels(it):
    out = set()
    for lab in it.get("labels") or []:
        name = lab.get("name") if isinstance(lab, dict) else lab
        if isinstance(name, str):
            out.add(name.lower())
    return out


def _events(it, key):
    """The list `key` of an issue (label_events, renames, edits); ValueError
    when it is missing or malformed: the timeline was not read."""
    v = it.get(key)
    if not isinstance(v, list) or not all(isinstance(e, dict) and isinstance(e.get("at"), str)
                                          for e in v):
        raise ValueError(f"flake issue #{it.get('number')}: no {key}")
    return v


def flake_tests(data):
    """{(package, test name): [issue numbers]} of the flake issues the
    trusted identity vouches for.

    `data` is {"trusted": login, "issues": [...]} (GhCLI.open_flake_issues).
    An issue counts only when all hold:
      - its state is OPEN and its labels hold FLAKY_LABEL and INTERNAL_LABEL;
      - the most recent `labeled` event for FLAKY_LABEL was made by
        `trusted` (the identity audit-close posts as, epic_audit.poster_login);
      - no title rename after that event was made by anyone else.
    Its tests: when the title's scope (before the first `: `) is a package,
    every Go test name in the title, in that package. And each body line
    `Flaky test: <package> <TestName>`, but only when every edit of the body
    after the label event was made by `trusted` and the edit list is
    complete. A test with no package never counts. TestMain is no test.
    Raises ValueError when `data` or any issue's timeline is malformed (the
    caller then reruns nothing)."""
    if not isinstance(data, dict):
        raise ValueError("flake issue list is not a dict")
    trusted, issues = data.get("trusted"), data.get("issues")
    if not isinstance(trusted, str) or not trusted or not isinstance(issues, list):
        raise ValueError("flake issue list has no trusted identity or no issues")
    out = {}
    for it in issues:
        if not isinstance(it, dict) or not isinstance(it.get("number"), int) \
                or isinstance(it.get("number"), bool):
            raise ValueError("flake issue without a number")
        labels, renames, edits = _events(it, "label_events"), _events(it, "renames"), \
            _events(it, "edits")
        if str(it.get("state") or "").upper() != "OPEN" \
                or not {FLAKY_LABEL, INTERNAL_LABEL} <= _labels(it):
            continue
        flaky = [e for e in labels if str(e.get("label") or "").lower() == FLAKY_LABEL]
        if not flaky:
            continue
        last = max(flaky, key=lambda e: e["at"])
        if last.get("actor") != trusted:
            continue
        since = last["at"]
        # an untrusted rename or body edit at or after the label time counts
        # against the issue: a tie in the second-resolution timestamps
        # cannot show which came first
        if any(e["at"] >= since and e.get("actor") != trusted for e in renames):
            continue
        tests = set()
        title = str(it.get("title") or "")
        m = _TITLE_SCOPE_RE.match(title)
        pkg = norm_pkg(m.group(1)) if m else None
        if pkg:
            tests.update((pkg, t) for t in _GO_TEST_RE.findall(title))
        body_ok = it.get("edits_complete") is True and all(
            e["at"] < since or e.get("editor") == trusted for e in edits)
        if body_ok:
            for p, t in _FLAKY_TEST_LINE_RE.findall(str(it.get("body") or "")):
                p = norm_pkg(p)
                if p:
                    tests.add((p, t))
        for key in tests:
            if key[1] != "TestMain":
                out.setdefault(key, set()).add(it["number"])
    return {k: sorted(v) for k, v in sorted(out.items())}


def failing_tests(text):
    """{(package, top-level test name)} of the failing tests of a failed run,
    when every failure in the log is a `--- FAIL` test failure; None
    otherwise.

    A go test package result `FAIL\\t<pkg>` (its package) and a failed
    api.test shard (API_SHARD_PKG) must each follow at least one `--- FAIL`
    line in their own output (since the previous package result or shard
    line). None when: a package or shard failed with no failing test, its
    output has a kill or Go timeout line (`_KILL_RE`), a shard has no exit
    status, a make recipe was killed, any data race is reported, any line
    is a failure that is no test's (`_NON_TEST_FAIL_RE`: a fatal error, any
    panic, a compile, vet or lint finding, a Makefile error mark), a
    `--- FAIL` line is left with no result line, a package result names no
    plain package, or make's error lines are not one group at the end of the
    log with only blank or `FAIL` lines between the last result and them."""
    names, section, bad = set(), set(), False
    lines = text.splitlines()
    first_make = next((i for i, ln in enumerate(lines) if _MAKE_ERROR_RE.match(ln)), None)
    if first_make is None:
        return None
    if not all(_MAKE_TRAILER_RE.match(ln) or not ln.strip() for ln in lines[first_make:]) \
            or any(_MAKE_KILLED_RE.match(ln) for ln in lines[first_make:]):
        return None
    last_result = None
    for i, ln in enumerate(lines[:first_make]):
        if _RACE_RE.match(ln):
            return None
        m = _TEST_FAIL_RE.match(ln)
        if m:
            section.add(m.group(1).split("/", 1)[0])
            continue
        if _PKG_FAIL_RE.match(ln):
            parts = ln.split("\t")
            pkg = norm_pkg(parts[1]) if len(parts) >= 2 and " " not in parts[1].strip() else None
            if not section or bad or not pkg:
                return None
            names |= {(pkg, t) for t in section}
            section, bad, last_result = set(), False, i
            continue
        if _PKG_DONE_RE.match(ln):
            if section:
                return None
            bad, last_result = False, i
            continue
        if _SHARD_EXIT_RE.match(ln):
            if not section or bad:
                return None
            names |= {(API_SHARD_PKG, t) for t in section}
            section, bad, last_result = set(), False, i
            continue
        if _SHARD_NOSTATUS_RE.match(ln) or _MAKE_KILLED_RE.match(ln) \
                or _NON_TEST_FAIL_RE.match(ln):
            return None
        if _SHARD_START_RE.match(ln):
            if section:
                return None
            bad = False
            continue
        if _KILL_RE.search(ln):
            bad = True
    if section or last_result is None:
        return None
    if not all(not ln.strip() or ln.strip() == "FAIL" for ln in lines[last_result + 1:first_make]):
        return None
    return names or None


def _label(key):
    return f"{key[0]}.{key[1]}"


def _issue_list(tests):
    return sorted({n for nums in tests.values() for n in nums})


def _refs(nums):
    return ", ".join(f"#{n}" for n in nums)


def record_flake_repeat(name, tests):
    """Append {at, validator, tests: [{package, test, issues}]} to
    <validator home>/flakes/repeats.jsonl for `tests` ({(package, test):
    [issues]}): tests that failed on a run and on its flake rerun, for
    quarantine. Best effort: False when not written."""
    try:
        d = validator_home() / "flakes"
        d.mkdir(parents=True, exist_ok=True)
        rec = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "validator": name,
               "tests": [{"package": p, "test": t, "issues": nums}
                         for (p, t), nums in sorted(tests.items())]}
        with open(d / "repeats.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def _note_first_and_last(note, res):
    """The log tail of `res` with `note` at its start and again at its end,
    at most 20000 characters: the slice validator and the story supervisor
    show the owner only the last lines of the log tail."""
    head = _summary((res["_note"] + "\n" + note).strip(), res["_excerpt"], res["_tail"])
    keep = max(0, 20000 - len(note) - 2)
    return (head[:keep] + "\n\n" + note)[-20000:]


#: How long a flake rerun waits for the host capacity gate before the first
#: run's fail stands (seconds), and how often it asks.
RERUN_GATE_WAIT_SECS = int(os.environ.get("CFGMS_VALIDATOR_RERUN_GATE_WAIT_SECS", "600"))
RERUN_GATE_POLL_SECS = 15


def _rerun_capacity():
    """adapters.capacity_ok(kind="review") outside the validator queue
    (validator_queue.py): a rerun that waited behind the first validators of
    other runs would run into its short wait. The name goes to the child
    only: this runs in a thread, beside other asks of the same process."""
    import adapters
    script = os.environ.get("CFGMS_FSM_AGENT_DISPATCH") or str(
        adapters.TOOLING_ROOT / "scripts" / "agent-dispatch.sh")
    proc = subprocess.run(["bash", script, "capacity", "--kind", "review"], capture_output=True,
                          timeout=120, env=dict(os.environ, CFGMS_CAPACITY_WAITER="rerun"))
    out = (proc.stdout.decode("utf-8", "replace").strip().splitlines() or [""])[-1]
    return out.startswith("CAPACITY_OK"), out


def capacity_rerun_gate(wait=None, poll=RERUN_GATE_POLL_SECS, capacity=None, lock_factory=None,
                        sleep=time.sleep, clock=time.monotonic):
    """The capacity gate for a flake rerun, as for any validator start: the
    host capacity lock (CapacityLock) and then the capacity gate with kind
    `review` (`_rerun_capacity`), asked again every `poll` seconds for at
    most `wait` seconds (RERUN_GATE_WAIT_SECS). Returns (the held lock, "")
    when admitted: the caller releases it once `docker run -d` returned.
    Returns (None, reason) when not admitted in time; it never waits
    longer. A gate that raises counts as not admitted."""
    if capacity is None:
        capacity = _rerun_capacity
    lock_factory = lock_factory or CapacityLock
    deadline = clock() + (RERUN_GATE_WAIT_SECS if wait is None else wait)
    why = "capacity lock busy"
    while True:
        lock = lock_factory()
        try:
            got = lock.try_acquire()
        except OSError as exc:
            got, why = False, f"capacity lock: {type(exc).__name__}"
        if got:
            try:
                ok, why = capacity()
            except Exception as exc:
                ok, why = False, f"capacity probe: {type(exc).__name__}"
            if ok:
                return lock, ""
            lock.release()
        if clock() >= deadline:
            return None, str(why or "no capacity")[:200]
        sleep(poll)


def _flake_rerun(docker, argv, name, timeout_min, first, first_raw, flakes, gate=None,
                 before_rerun=None):
    """The flake rerun of a failed run, or None when there is none.

    It runs only when every failure of the first run is a test failure
    (`failing_tests`) and every failing test is named in an open flake issue
    (`flake_tests` of `flakes()`). The rerun is the same argv: the same
    image, limits and `make test-agent-complete`. It is the whole make, not
    the named tests alone: make stops at the failing recipe, so the groups
    and stages after it never ran in the first run. The Go test cache (kept
    in the validator) answers every package that passed.

    - rerun passes: verdict pass, with a note that names the flake issues.
    - `before_rerun` (the PR validator renews its lease and its owner
      record there, before the capacity wait) returns False or raises: the
      first run's fail stands, outcome "rerun_no_lease".
    - the capacity gate does not admit the rerun in time (`gate`, default
      `capacity_rerun_gate`): the first run's fail stands, outcome
      "rerun_no_capacity".
    - rerun is an infra_error: the first run's fail stands.
    - rerun fails and every failure is again a test of an open flake issue:
      fail (the stages after it did not run), outcome "repeat"; the tests
      that failed in both runs are recorded for quarantine
      (`record_flake_repeat`).
    - rerun fails otherwise: a plain fail on the rerun's log.
    A flake list that cannot be read adds a note to the first result and
    reruns nothing."""
    names = failing_tests(first_raw)
    if not names:
        return None
    try:
        known = flake_tests(flakes())
    except Exception as exc:
        note = (f"validator: the flake list could not be read ({type(exc).__name__}): "
                "no flake rerun")
        return dict(first, log_tail=_summary((first["_note"] + "\n" + note).strip(),
                                             first["_excerpt"], first["_tail"]))
    if not names <= set(known):
        return None
    hit = {_label(k): known[k] for k in sorted(names)}
    issues = _issue_list(hit)
    info = {"tests": hit, "issues": issues, "first_exit_code": first["exit_code"],
            "repeated": []}
    which = f"{', '.join(sorted(hit))} ({_refs(issues)})"
    renewed = True
    if before_rerun is not None:
        try:
            renewed = bool(before_rerun())
        except Exception:
            renewed = False
    if not renewed:
        note = (f"validator: the first run failed only in known flakes ({which}), but the "
                "validator's lease could not be renewed for a flake rerun. The failure stands.")
        return dict(first, log_tail=_summary((first["_note"] + "\n" + note).strip(),
                                             first["_excerpt"], first["_tail"]),
                    _log=(first.get("_log") or "") + "\n\n" + note + "\n",
                    flake_rerun=dict(info, outcome="rerun_no_lease"))
    try:
        held, why = (gate or capacity_rerun_gate)()
    except Exception as exc:
        held, why = None, f"capacity gate: {type(exc).__name__}"
    if held is None:
        note = (f"validator: the first run failed only in known flakes ({which}), but the "
                f"flake rerun did not start: no capacity ({why}). The failure stands.")
        return dict(first, log_tail=_summary((first["_note"] + "\n" + note).strip(),
                                             first["_excerpt"], first["_tail"]),
                    _log=(first.get("_log") or "") + "\n\n" + note + "\n",
                    flake_rerun=dict(info, outcome="rerun_no_capacity"))
    try:
        second, second_raw = _run_once(docker, argv, name, timeout_min, on_started=held.release,
                                       before_extend=before_rerun)
    finally:
        held.release()
    log = ((first.get("_log") or "") + "\n\n=== flake rerun ===\n" + (second.get("_log") or
                                                                       second["log_tail"]))
    duration = first["duration_seconds"] + second["duration_seconds"]
    if second["verdict"] == "pass":
        note = (f"validator: flake rerun passed. The first run failed only in tests named in "
                f"open flake issues: {which}; the rerun of the same validator passed.")
        return dict(second, duration_seconds=duration, _log=log,
                    log_tail=_summary(note, "", second["_tail"]),
                    flake_rerun=dict(info, outcome="pass"))
    if second["verdict"] not in ("pass", "fail"):
        note = (f"validator: the flake rerun for {which} ended in infra_error "
                f"({second.get('infra_kind') or 'unknown'}); the first run's failure stands.")
        return dict(first, duration_seconds=duration, _log=log,
                    log_tail=_summary((first["_note"] + "\n" + note).strip(),
                                      first["_excerpt"], first["_tail"]),
                    flake_rerun=dict(info, outcome="rerun_infra_error"))
    again = failing_tests(second_raw)
    if again and again <= set(known):
        repeated = {k: known[k] for k in sorted(again & names)}
        if repeated:
            record_flake_repeat(name, repeated)
        twice = "; ".join(f"{_label(k)} ({_refs(known[k])})" for k in sorted(repeated)) or "none"
        once = "; ".join(f"{_label(k)} ({_refs(known[k])})" for k in sorted(again - names))
        note = ("validator: KNOWN FLAKES, NOT THIS CHANGE. These tests are named in open "
                f"`flaky` issues and failed on the run and again on its flake rerun: {twice}."
                + (f" Known flakes that failed only on the rerun: {once}." if once else "")
                + " No other test failed. They wait for quarantine (recorded on the validator "
                "host); do not try to fix them in this change. The verdict stays fail because "
                "make stopped at them, so the stages after them did not run.")
        return dict(second, duration_seconds=duration, _log=log + "\n\n" + note + "\n",
                    log_tail=_note_first_and_last(note, second),
                    flake_rerun=dict(info, outcome="repeat",
                                     repeated=[_label(k) for k in sorted(repeated)]))
    note = (f"validator: the first run failed only in known flakes ({which}); the flake "
            "rerun failed with other failures, shown below.")
    return dict(second, duration_seconds=duration, _log=log,
                log_tail=_summary((second["_note"] + "\n" + note).strip(),
                                  second["_excerpt"], second["_tail"]),
                flake_rerun=dict(info, outcome="fail"))


def killed_without_failure(text):
    """True when every failure in a failed run's log is a killed process or a
    Go test timeout, and there is at least one such failure.

    False when any test failed (`--- FAIL`) or a race was reported, anywhere
    in the log. Otherwise each failure the log reports must be explained:
      - a go test `FAIL\\t<pkg>` line, by a kill/timeout line (`_KILL_RE`)
        in that package's output (since the previous package result line);
      - an api.test shard that exited non-zero, by exit 137 (SIGKILL) or a
        kill/timeout line in the shard output printed before it (after the
        previous shard status line or `PASS` line, so one shard's kill line
        never explains another shard); a shard with no readable exit status
        is explained by itself;
      - a make recipe that was `Killed` or ended with `Error 137`.
    A run with no such failure line at all (a lint or build-script error)
    is False: the kill lines then belong to passing output."""
    lines = text.splitlines()
    if any(_REAL_FAIL_RE.match(ln) for ln in lines):
        return False
    failures = 0
    pkg_marker = shard_marker = False
    for ln in lines:
        if _PKG_FAIL_RE.match(ln):
            if not pkg_marker:
                return False
            failures += 1
            pkg_marker = False
            continue
        if _PKG_DONE_RE.match(ln):
            pkg_marker = False
            continue
        m = _SHARD_EXIT_RE.match(ln)
        if m:
            if m.group(1) != "137" and not shard_marker:
                return False
            failures += 1
            shard_marker = False
            continue
        if _SHARD_NOSTATUS_RE.match(ln) or _MAKE_KILLED_RE.match(ln):
            failures += 1
            continue
        if _SHARD_START_RE.match(ln) or _BINARY_PASS_RE.match(ln):
            # a new shard section, or the end of a passing api.test run: a
            # kill line before it explains no later shard
            shard_marker = False
            continue
        if _KILL_RE.search(ln):
            pkg_marker = shard_marker = True
    return failures > 0


def non_go_path(path):
    """True when `path` is on the non-Go allowlist (see `_NON_GO_TREES`):
    under .github/ (not .github/workflows/), web/ (not web/dist/) or
    .claude/ (not .claude/agents/, not the .claude/tooling submodule), or an
    image file outside test fixture directories. A `*.go` file is never on
    it."""
    if path.endswith(".go"):
        return False
    if path in _NON_GO_EXACT_EXCEPT or path.startswith(_NON_GO_EXCEPT):
        return False
    if path.startswith(_NON_GO_TREES):
        return True
    parts = path.split("/")
    return path.lower().endswith(_IMAGE_EXTS) and not any(d in _FIXTURE_DIRS for d in parts[:-1])


def skip_go_race(repo, base, tree):
    """True only when the tree changes at least one path against `base` and
    every changed path is on the non-Go allowlist (`non_go_path`). Added,
    deleted and modified paths count (`git diff-tree -r --no-renames`, so a
    rename names both paths). Fails closed: a diff that cannot be read, or
    no change at all, is False (the Go groups run)."""
    try:
        out = repo.git("diff-tree", "-r", "-z", "--no-renames", "--name-only", base, tree).stdout
    except Exception:
        return False
    paths = [raw.decode("utf-8", "surrogateescape") for raw in out.split(b"\0") if raw]
    return bool(paths) and all(non_go_path(p) for p in paths)


def is_finding(line):
    """True for a line that names a finding of a check that is no Go test."""
    text = _ANSI_RE.sub("", line[:300]).lstrip()
    return bool(_FINDING_RE.match(text)) or "violation(s) found" in text


def failure_excerpt(out, err=""):
    """What failed in a validator log (its stdout and its stderr), in log
    order: make's error lines, the end of each stream, the Go failure lines
    of the whole log with FAIL_CONTEXT lines after each, and the findings
    (is_finding), those nearest the end first. When the caps
    (FAIL_EXCERPT_MAX lines, FAIL_EXCERPT_CHARS characters) cut, they cut in
    this order of importance. "" when the log has no failure line."""
    olines, elines = out.splitlines(), err.splitlines()
    lines, cut = olines + elines, len(olines)
    errors = [i for i, ln in enumerate(lines) if _MAKE_ERROR_RE.match(ln)]
    order = list(errors)
    if errors:
        for first, end, count in ((0, cut, FAIL_TAIL_LINES), (cut, len(lines), FAIL_STDERR_TAIL_LINES)):
            stop = next((i for i in errors if first <= i < end), end)
            said = (i for i in range(stop - 1, first - 1, -1)
                    if lines[i].strip() and not lines[i].startswith(ENTRYPOINT_LINE_PREFIX))
            order += [i for i, _ in zip(said, range(count))]
    for i, ln in enumerate(lines):
        if _FAIL_RE.match(ln):
            order += range(i, min(len(lines), i + FAIL_CONTEXT + 1))
    if errors:
        for i in range(len(lines) - 1, -1, -1):
            if is_finding(lines[i]):
                order += range(i, min(len(lines), i + _FINDING_CONTEXT + 1))
    keep, size = set(), 0
    for i in order:
        if i in keep or lines[i].startswith(ENTRYPOINT_LINE_PREFIX):
            continue
        size += min(len(lines[i]), FAIL_LINE_CHARS) + 5      # 5: its line end and a "..." line
        if len(keep) >= FAIL_EXCERPT_MAX or size > FAIL_EXCERPT_CHARS:
            break
        keep.add(i)
    if not keep:
        return ""
    text, last = [], -2
    for i in sorted(keep):
        if i != last + 1:
            text.append("...")
        text.append(lines[i][:FAIL_LINE_CHARS])
        last = i
    return "=== failure lines ===\n" + "\n".join(text)


def _read_log(docker, name, lines):
    """(stdout, stderr) of the container; (the whole text, "") from a client
    that gives one text only."""
    streams = getattr(docker, "logs_streams", None)
    return streams(name, lines) if streams else (docker.logs_tail(name, lines), "")


def _summary(note, excerpt, tail):
    """At most 20000 characters for the fix agent: the failure lines first,
    then as much of the end of the log as fits."""
    head = (note + "\n" + excerpt).strip()
    budget = 20000 - len(head) - 2
    rest = tail if not excerpt else tail.split("\n\n=== log ===\n", 1)[-1]
    return (head + "\n\n" + (rest[-budget:] if budget > 0 else "")).strip()[:20000]
