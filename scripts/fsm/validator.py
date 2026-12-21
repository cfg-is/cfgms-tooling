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
import posixpath
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import basebranch
import gitops
import safefs

VALIDATE_ENTRYPOINT = "/usr/local/bin/fsm-validate-entrypoint.sh"
CANDIDATE_MOUNT = "/fsm/candidate"
IMAGE = os.environ.get("CFGMS_FSM_IMAGE", "cfg-agent:latest")
DEFAULT_TIMEOUT_MIN = int(os.environ.get("CFGMS_FSM_VALIDATE_TIMEOUT_MIN", "75"))
LOG_TAIL_LINES = 400
# On a failed run the validator reads this many lines instead. Parallel test
# shards (test-framework-api-sharded runs 8 at once) print a failing shard's
# output long before the last 400 lines, so a 400-line tail can hold only a
# passing shard and the make error, and name no failing test.
FAIL_LOG_LINES = 50000
FAIL_EXCERPT_MAX = 300
FAIL_CONTEXT = 6
_FAIL_RE = re.compile(r"^(--- FAIL|FAIL\s|panic:|WARNING: DATA RACE|fatal error:|\s+Error Trace:|\s+Error:|make(\[\d+\])?: \*\*\*)")

# A failed run whose only failures are processes killed inside the container
# (the 4 GiB cgroup's OOM killer sends SIGKILL) or Go test binaries that hit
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

#: Set in the validator container when `skip_go_race` is True. The cfgms
#: Makefile is to read it and skip its Go -race test groups.
SKIP_GO_RACE_ENV = "CFGMS_VALIDATOR_SKIP_GO_RACE"

_WEB_TREE = "web/"
_WEB_EXCEPT = ("web/dist/",)
#: Path components that hold Go test fixtures.
_FIXTURE_DIRS = ("testdata", "fixtures")
#: Go files that may name a web/ path.
_GO_WEB_GREP = ("web/", 'web"', "web`", "go:embed")
_EMBED_RE = re.compile(r"^[ \t]*//go:embed(?:[ \t]+(.*))?$", re.M)
_EMBED_ARG_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|`([^`]*)`|(\S+)')
#: A literal that reaches web/ from the repository root or a package dir.
_PATH_LEAD_RE = re.compile(r"^(?:\.{0,2}/)*")
#: A call that opens, reads or walks the literal it is passed.
_FILE_CALL_RE = re.compile(r"(?:Join|Open\w*|Read\w*|Stat|Lstat|Walk\w*|Glob|DirFS|Sub)\([^()]*$")
_GLOB_CHARS = re.compile(r"[*?\[{%]")
#: The next plain string argument of a call.
_NEXT_ARG_RE = re.compile(r'\s*,\s*"([^"\\]*)"')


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
SHARED_KEEP_HOURS = float(os.environ.get("CFGMS_VALIDATOR_SHARED_KEEP_HOURS", "6"))


def container_name(target):
    return f"cfg-validate-{target}"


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
                base_branch, shared_cache=None, skip_go_race=False):
    """`docker run -d` argv for one validator container. No credential of any kind.
    `base_branch` goes in as CFGMS_BASE_BRANCH; the entrypoint keeps it in the
    scrubbed environment make sees, so the cfgms gates read origin/<base>.
    `skip_go_race` (the first value of `skip_go_race()`) adds
    SKIP_GO_RACE_ENV=1, which the entrypoint also passes to make.

    Caches: `shared_cache` (a `shared_cache()` generation) gives go-build,
    golangci-lint and staticcheck; without it go-build is `cache_dir`/go-build
    (per run). The temp dir is always `cache_dir`/tmp."""
    cache_dir = Path(cache_dir)
    if shared_cache is not None:
        mounts = [(Path(shared_cache) / sub, CACHE_MOUNTS[sub]) for sub in SHARED_CACHE_DIRS]
    else:
        mounts = [(cache_dir / "go-build", CACHE_MOUNTS["go-build"])]
    mounts.append((cache_dir / "tmp", CACHE_MOUNTS["tmp"]))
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
        "--memory=4g", "--cpus=4", "--stop-timeout=60",
        "--pids-limit", "8192", "--security-opt", "no-new-privileges",
        "--cap-add", "NET_ADMIN",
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


def run_validator(docker, argv, name, timeout_min, log_path, on_started=None):
    """Start the container, wait with a timeout, capture logs, remove it.

    `on_started` (no arguments) is called once `docker run -d` has returned,
    whether it started the container or failed: the container then exists
    (and counts toward the capacity gate) or never will. The caller releases
    its capacity lock there.

    Returns {"verdict": "pass"|"fail"|"infra_error", "infra_kind", "exit_code",
             "timed_out", "duration_seconds", "log_tail"}.
    `infra_kind` says why an infra_error is one: "killed" (the container
    or a process in it was killed, exit 137 or `killed_without_failure`:
    an OOM or a Go test timeout), "timeout" (the validator's own time
    limit), "docker" (docker could not start or wait for the container,
    exit 125/126/127). It is "" for pass and fail.
    """
    started = time.time()
    try:
        docker.rm_force(name)   # a leftover from a crashed attempt would collide
        docker.run_detached(argv)
    except Exception as exc:
        return {"verdict": "infra_error", "infra_kind": "docker", "exit_code": None,
                "timed_out": False, "duration_seconds": 0,
                "log_tail": f"docker run failed: {exc}"[:2000]}
    finally:
        if on_started is not None:
            on_started()
    timed_out = False
    try:
        code = docker.wait(name, timeout_min * 60)
    except Exception as exc:
        code = None
        tail_note = f"docker wait failed: {exc}"
    else:
        tail_note = ""
    if code is None and not tail_note:
        timed_out = True
        docker.kill(name)
    failed = not (code == 0 and not timed_out)
    tail = docker.logs_tail(name, FAIL_LOG_LINES if failed else LOG_TAIL_LINES)
    docker.rm_force(name)
    # classified on the log itself, before the excerpt is put in front of it
    killed = failed and code is not None and killed_without_failure(tail)
    excerpt = failure_excerpt(tail) if failed else ""
    if excerpt:
        tail = excerpt + "\n\n=== log ===\n" + tail
    Path(log_path).write_text(tail)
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
            "log_tail": _summary(tail_note, excerpt, tail)}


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


def web_only_path(path):
    """True when `path` is under web/, not under web/dist/, not a `*.go`
    file and not in a testdata/ or fixtures/ directory."""
    if path.endswith(".go") or any(d in _FIXTURE_DIRS for d in path.split("/")[:-1]):
        return False
    return path.startswith(_WEB_TREE) and not path.startswith(_WEB_EXCEPT)


class _Doubt(Exception):
    pass


def _go_literals(src):
    """(literal, code before it, source after it) for each string literal.
    Raises _Doubt when a literal or comment does not end."""
    out, code, i, n = [], [], 0, len(src)
    while i < n:
        c = src[i]
        if src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j < 0 else j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            if j < 0:
                raise _Doubt("unterminated comment")
            i = j + 2
        elif c in "\"'`":
            j = i + 1
            while j < n and src[j] != c:
                if c != "`" and src[j] == "\n":
                    raise _Doubt("unterminated literal")
                j += 2 if c != "`" and src[j] == "\\" else 1
            if j >= n:
                raise _Doubt("unterminated literal")
            if c != "'":
                out.append((src[i + 1:j], "".join(code[-200:]), src[j + 1:j + 400]))
            code.append('""')
            i = j + 1
        else:
            code.append(c)
            i += 1
    return out


def _web_ref(rel, whole_tree_ok):
    """The web/ path prefix `rel` (repository-relative) names, or None."""
    m = _GLOB_CHARS.search(rel)
    cut = rel[:m.start()] if m else rel
    ref = posixpath.normpath(cut) if cut else "."
    if ref == "web":
        return "web" if (m or whole_tree_ok) else None
    return ref if ref.startswith(_WEB_TREE) else None


def go_web_refs(repo, tree):
    """Path prefixes under web/ that Go code in `tree` embeds or names:
    //go:embed patterns (relative to the file's directory), literals that
    start with web/ (after any ./, ../ or /), and every literal in a Go
    file under web/ (relative to its directory). A literal naming the
    whole web/ tree as bare "web" (or "." in web/) counts only when passed
    to a file call (`_FILE_CALL_RE`). Raises on any git error or doubt."""
    args = ["grep", "-l", "-z", "-I", "-F"]
    for p in _GO_WEB_GREP:
        args += ["-e", p]
    g = repo.git(*args, tree, "--", "*.go", check=False)
    if g.returncode not in (0, 1) or g.stderr.strip():
        # git grep exits 1 when it cannot read a blob; stderr says so.
        raise _Doubt(f"git grep exit {g.returncode}: {g.stderr[:200]!r}")
    pfx = f"{tree}:".encode()
    hits = set()
    for raw in g.stdout.split(b"\0"):
        if raw:
            if not raw.startswith(pfx):
                raise _Doubt("git grep output")
            hits.add(raw[len(pfx):].decode("utf-8", "surrogateescape"))
    blobs = {}
    for ent in repo.git("ls-tree", "-r", "-z", "--full-tree", tree).stdout.split(b"\0"):
        if ent:
            meta, _, name = ent.partition(b"\t")
            path = name.decode("utf-8", "surrogateescape")
            if path.endswith(".go") and (path in hits or path.startswith(_WEB_TREE)):
                blobs[path] = meta.split()[2].decode()
    if not hits <= set(blobs):
        raise _Doubt("grep hit not in tree")
    refs = set()
    for path, sha in sorted(blobs.items()):
        src = repo.git("cat-file", "blob", sha).stdout.decode("utf-8", "surrogateescape")
        d = posixpath.dirname(path)
        for m in _EMBED_RE.finditer(src):
            pats = _EMBED_ARG_RE.findall(m.group(1) or "")
            if not pats:
                raise _Doubt(f"empty //go:embed in {path}")
            for q in pats:
                pat = next(x for x in q if x)
                pat = pat[4:] if pat.startswith("all:") else pat
                refs.add(_web_ref(posixpath.join(d, pat), True))
        in_web = path.startswith(_WEB_TREE)
        for lit, before, after in _go_literals(src):
            call = bool(_FILE_CALL_RE.search(before))
            if in_web and "://" not in lit and not lit.startswith("/"):
                refs.add(_web_ref(posixpath.join(d, lit), call))
            rest = lit[_PATH_LEAD_RE.match(lit).end():]
            if call and rest == "web":
                # filepath.Join(root, "web", "a", "b") names web/a/b.
                pos = 0
                while m := _NEXT_ARG_RE.match(after, pos):
                    rest, pos = rest + "/" + m.group(1), m.end()
            if rest == "web" or rest.startswith(_WEB_TREE):
                refs.add(_web_ref(rest, call or lit != "web"))
    refs.discard(None)
    return refs


def skip_go_race(repo, base, tree):
    """(skip, why). Skip only when the tree changes at least one path
    against `base`, every changed path is `web_only_path`, and no changed
    path starts with a `go_web_refs` prefix of the candidate tree. Fails
    closed: any git error, parse doubt or empty diff runs the groups."""
    try:
        out = repo.git("diff-tree", "-r", "-z", "--no-renames", "--name-only", base, tree).stdout
        paths = [raw.decode("utf-8", "surrogateescape") for raw in out.split(b"\0") if raw]
        if not paths:
            return False, "empty diff"
        off = next((p for p in paths if not web_only_path(p)), None)
        if off is not None:
            return False, f"not web/ source: {off}"
        refs = go_web_refs(repo, tree)
        for p in paths:
            ref = next((r for r in sorted(refs) if p.startswith(r)), None)
            if ref is not None:
                return False, f"Go reads {ref}: {p}"
    except Exception as exc:
        return False, f"check failed: {type(exc).__name__}: {str(exc)[:200]}"
    return True, "web/ source no Go code reads"


def failure_excerpt(text):
    """The failure lines of a test log with FAIL_CONTEXT lines after each,
    capped at FAIL_EXCERPT_MAX lines; "" when nothing matches."""
    lines = text.splitlines()
    keep = []
    for i, ln in enumerate(lines):
        if _FAIL_RE.match(ln):
            keep.extend(range(i, min(len(lines), i + FAIL_CONTEXT + 1)))
    if not keep:
        return ""
    out, last = [], -2
    for i in sorted(set(keep)):
        if i != last + 1:
            out.append("...")
        out.append(lines[i])
        last = i
    return "=== failure lines ===\n" + "\n".join(out[:FAIL_EXCERPT_MAX])


def _summary(note, excerpt, tail):
    """At most 20000 characters for the fix agent: the failure lines first,
    then as much of the end of the log as fits."""
    head = (note + "\n" + excerpt).strip()
    budget = 20000 - len(head) - 2
    rest = tail if not excerpt else tail.split("\n\n=== log ===\n", 1)[-1]
    return (head + "\n\n" + (rest[-budget:] if budget > 0 else "")).strip()[:20000]
