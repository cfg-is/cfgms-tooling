#!/usr/bin/env python3
"""
adapters: the supervisor's interfaces to docker, GitHub, the project board,
the distributed lease and the capacity gate.

Each adapter is a small class with a real implementation that shells out to
the existing tool (`docker`, `gh`, `scripts/project-queue.sh`,
`scripts/pipeline-helper.sh`, `scripts/agent-dispatch.sh capacity`). Tests
inject fakes either as objects or as executables on PATH.

Credential hygiene: `DockerCLI` runs `docker` with GH_TOKEN / GITHUB_TOKEN
removed from its environment, so no GitHub credential can reach a container
through `-e VAR` pass-through. `GhCLI` passes the supervisor's token to `gh`
via the environment of that one call only.
"""

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import runtime

TOOLING_ROOT = Path(__file__).resolve().parent.parent.parent

#: The one line `pipeline-helper.sh file-private-fix` passes on when the
#: draft was made but its status could not be set.
_HALF_DRAFT_RE = re.compile(r"^draft (PVTI_[A-Za-z0-9_-]+) exists without a status$", re.M)

#: Never present in the environment of a `docker` client call.
GITHUB_CREDENTIAL_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                         "GITHUB_ENTERPRISE_TOKEN", "CFGMS_FSM_PUSH_TOKEN")


def scrubbed_env(extra=None):
    env = {k: v for k, v in os.environ.items() if k not in GITHUB_CREDENTIAL_ENV}
    if extra:
        env.update(extra)
    return env


def rerun_refused(text):
    """True when the error text of `rerun_failed_jobs` is an answer of GitHub
    that refuses the request (HTTP 403, 404, 409 or 422), false for a timeout
    or any other call that gave no clear answer."""
    return re.search(r"HTTP (403|404|409|422)\b", text or "") is not None


class DockerError(RuntimeError):
    pass


class DockerCLI:
    """Thin wrapper over the podman client."""

    def __init__(self, binary=None):
        self.binary = binary or runtime.binary()

    def _run(self, args, timeout=120, env_extra=None, check=False):
        proc = subprocess.run([self.binary] + list(args), capture_output=True,
                              env=scrubbed_env(env_extra), timeout=timeout)
        if check and proc.returncode != 0:
            raise DockerError(f"podman {args[0]} exited {proc.returncode}: "
                              f"{proc.stderr.decode('utf-8', 'replace')[-300:]}")
        return proc

    def run_detached(self, argv, env_extra=None):
        """argv starts with `run`. Returns the container id."""
        if not argv or argv[0] != "run" or "-d" not in argv:
            raise ValueError("run_detached needs a `run -d ...` argv")
        proc = self._run(runtime.with_agent_run_args(argv), timeout=300,
                         env_extra=env_extra, check=True)
        return proc.stdout.decode().strip()

    def wait(self, name, timeout_secs):
        """Exit status of the container, or None on timeout."""
        try:
            proc = subprocess.run([self.binary, "wait", name], capture_output=True,
                                  env=scrubbed_env(), timeout=timeout_secs)
        except subprocess.TimeoutExpired:
            return None
        if proc.returncode != 0:
            raise DockerError(f"podman wait {name} failed: "
                              f"{proc.stderr.decode('utf-8', 'replace')[-300:]}")
        out = proc.stdout.decode().strip().splitlines()
        try:
            return int(out[-1])
        except (IndexError, ValueError):
            raise DockerError(f"podman wait {name}: unparsable status {out!r}")

    def logs_streams(self, name, lines=400, max_line=2000):
        """(stdout, stderr) of the last `lines` log lines, each line cut to
        `max_line` characters (a single unbounded line from candidate code
        must not exhaust memory). The log does not say how the lines of the
        two streams were mixed."""
        proc = self._run(["logs", "--tail", str(lines), name], timeout=120)
        return tuple("\n".join(ln[:max_line] for ln in raw.decode("utf-8", "replace").splitlines())
                     for raw in (proc.stdout[-16 * 1024 * 1024:], proc.stderr[-1024 * 1024:]))

    def logs_tail(self, name, lines=400, max_line=2000):
        """logs_streams as one text: all of stdout, then all of stderr."""
        return "\n".join(t for t in self.logs_streams(name, lines, max_line) if t)

    def exec(self, name, cmd, user=None, timeout_secs=120, max_output=4 * 1024 * 1024):
        """Run `cmd` in the running container `name` and wait for it.

        Returns (exit code, output). The exit code is None when the client
        timed out: the process may still run in the container. No environment
        is passed to the process beyond the container's own. Output is the
        last `max_output` bytes of stdout and stderr.

        The process in the container is not trusted: it can print without
        end. The output is read as it comes and only its tail is kept, so the
        memory this call uses does not grow with what the process prints.
        """
        argv = [self.binary, "exec"]
        if user:
            argv += ["--user", user]
        argv += [name] + list(cmd)
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=scrubbed_env())
        max_output = max(1, int(max_output))
        tail = bytearray()

        def pump():
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    return
                tail.extend(chunk)
                if len(tail) > 2 * max_output + 65536:
                    del tail[:len(tail) - max_output]

        reader = threading.Thread(target=pump, name="docker-exec-output", daemon=True)
        reader.start()
        try:
            code = proc.wait(timeout=timeout_secs)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            code = None
        # A process left behind can hold the pipe open: do not wait for it.
        reader.join(5 if code is None else 30)
        return code, bytes(tail[-max_output:]).decode("utf-8", "replace")

    def kill(self, name):
        self._run(["kill", name], timeout=60)

    def rm_force(self, name):
        self._run(["rm", "-f", name], timeout=120)

    def exists(self, name):
        return self._run(["inspect", "--format", "{{.Id}}", name], timeout=60).returncode == 0

    def image_id(self, image):
        """The id of a local image, or "" when it is not there."""
        proc = self._run(["image", "inspect", "--format", "{{.Id}}", image], timeout=60)
        return proc.stdout.decode().strip() if proc.returncode == 0 else ""

    def running_names(self, prefix):
        """Names of the running containers whose name starts with `prefix`."""
        return self.container_names(prefix)

    def container_names(self, prefix, *, label="", all_states=False):
        """Names of the containers whose name starts with `prefix`: running
        ones, or with `all_states` also exited and created ones; with
        `label` (`key=value`) only those that carry it."""
        argv = ["ps"] + (["-a"] if all_states else []) + ["--filter", f"name={prefix}"]
        if label:
            argv += ["--filter", f"label={label}"]
        proc = self._run(argv + ["--format", "{{.Names}}"], timeout=60)
        if proc.returncode != 0:
            raise DockerError(f"podman ps failed: {proc.stderr.decode('utf-8', 'replace')[-300:]}")
        return [n for n in proc.stdout.decode().split() if n.startswith(prefix)]

    def label(self, name, key):
        """The value of one label of a container, or "" when it has none or
        the container is not there."""
        proc = self._run(["inspect", "--format", '{{index .Config.Labels "%s"}}' % key, name],
                         timeout=60)
        return proc.stdout.decode().strip() if proc.returncode == 0 else ""

    def inspect_exit(self, name):
        proc = self._run(["inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}", name],
                         timeout=60)
        if proc.returncode != 0:
            return None, None
        parts = proc.stdout.decode().split()
        if len(parts) != 2:
            return None, None
        return parts[0], int(parts[1]) if parts[1].lstrip("-").isdigit() else None


_FAILED_STATES = frozenset({"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED",
                            "STARTUP_FAILURE", "STALE"})


def rollup_state(rollup, gate=None):
    """The check state of a commit for the LANDING watcher. While the
    validator gate is off (validatorgate.live), the `validator` commit status
    does not count: GitHub's own rollup state does count it, so the state is
    computed from the contexts. Gate live, or no contexts: GitHub's state.
    Gate off and contexts not read to the end (pr_signals pages through
    them first): FAILURE only for a seen failure of another check, else
    PENDING, never GitHub's state."""
    import validatorgate
    state = str((rollup or {}).get("state", "")).upper()
    gate = validatorgate.live() if gate is None else gate
    ctx = (rollup or {}).get("contexts") or {}
    nodes = ctx.get("nodes") or []
    if gate or not nodes:
        return state
    partial = bool((ctx.get("pageInfo") or {}).get("hasNextPage"))
    failed = pending = False
    for n in nodes:
        if not isinstance(n, dict):
            continue
        if n.get("__typename") == "StatusContext" or "context" in n:
            if n.get("context") == "validator":
                continue
            v = str(n.get("state") or "").upper()
        else:
            if str(n.get("status") or "").upper() != "COMPLETED":
                pending = True
                continue
            v = str(n.get("conclusion") or "").upper()
        if v in _FAILED_STATES:
            failed = True
        elif v in ("PENDING", "EXPECTED", ""):
            pending = True
    return "FAILURE" if failed else "PENDING" if pending or partial else "SUCCESS"


class PublicTextRefused(Exception):
    """A GitHub call the supervisor refuses before gh runs, for what it
    would make public: the private-security-draft marker in a text, or a
    number of the private key range (fsm/workkey.py) as an issue or pull
    request. Not a RuntimeError on purpose: the epic driver reads a
    RuntimeError of a GitHub step as a network failure and tries again for
    hours; this is never tried again (the slice gets `public_text_refused`).
    The message never holds the refused text."""


#: Where an argument names an issue or a pull request: a bare number
#: (`#` optional), a field `key=<N>` (`-F n=<N>`, `-f number=#<N>`), or
#: `issues/<N>`, `pulls/<N>`, `pull/<N>` in an API path (then `/...`, `?...`
#: or `#...`, or the end).
_GH_NUMBER_ARG_RE = re.compile(r"#?([0-9]+)|[A-Za-z0-9_.\[\]-]+=#?([0-9]+)"
                               r"|.*/(?:issues|pulls|pull)/([0-9]+)(?:[/?#].*)?")


class GhCLI:
    """GitHub access through `gh`, authenticated by the supervisor's token."""

    def __init__(self, repo, token=None, binary="gh"):
        self.repo = repo
        self.binary = binary
        self._token = token

    def token(self):
        if self._token is None:
            proc = subprocess.run([self.binary, "auth", "token"], capture_output=True, timeout=60)
            if proc.returncode != 0 or not proc.stdout.strip():
                raise RuntimeError("gh auth token failed: no GitHub credential for the supervisor")
            self._token = proc.stdout.decode().strip()
        return self._token

    @staticmethod
    def _refuse_private_text(args):
        """Every gh call of the supervisor goes through _gh, so this is the one
        place that keeps private text out of a PR title, a PR body or a
        comment: no argument, and no file named by --body-file or -F key=@file,
        may hold the private-security-draft marker. Fails closed: a file that
        cannot be read, or a checker that cannot load, is a refusal. Never
        puts the text in the error."""
        import importlib.util
        try:
            spec = importlib.util.spec_from_file_location(
                "private_marker", TOOLING_ROOT / "scripts" / "lib" / "private-marker.py")
            pm = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(pm)
        except Exception:
            raise PublicTextRefused("gh call refused: the private-security-draft check could not load")
        texts = [str(a) for a in args]
        args = list(args)
        for i, a in enumerate(args):
            path = None
            if a == "--body-file" and i + 1 < len(args):
                path = str(args[i + 1])
            elif a == "-F" and i + 1 < len(args) and "=@" in str(args[i + 1]):
                path = str(args[i + 1]).split("=@", 1)[1]
            if path and path != "-":
                try:
                    with open(path, "rb") as f:
                        texts.append(f.read().decode("utf-8", errors="replace"))
                except OSError:
                    raise PublicTextRefused("gh call refused: a body file could not be checked for "
                                            "the private-security-draft marker")
        for t in texts:
            if pm.PRIVATE_SECURITY_MARKER_RE.search(t):
                raise PublicTextRefused("gh call refused: the text has the private-security-draft "
                                        "marker, so it must not become public")

    @staticmethod
    def private_marker_in(texts):
        """True when one of `texts` holds the private-security-draft marker
        (the check of _refuse_private_text, for a caller that checks its
        texts before it pushes). Raises PublicTextRefused when the check
        cannot load (fail closed)."""
        import importlib.util
        try:
            spec = importlib.util.spec_from_file_location(
                "private_marker", TOOLING_ROOT / "scripts" / "lib" / "private-marker.py")
            pm = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(pm)
        except Exception:
            raise PublicTextRefused("the private-security-draft check could not load")
        return any(pm.PRIVATE_SECURITY_MARKER_RE.search(str(t or "")) for t in texts)

    @staticmethod
    def _refuse_private_number(args):
        """No issue or pull request number of the private key range in a gh
        call (fsm/workkey.py): such a number is a private run's internal
        key, never a GitHub object."""
        import workkey
        for a in args:
            m = _GH_NUMBER_ARG_RE.fullmatch(str(a))
            if not m:
                continue
            n = m.group(1) or m.group(2) or m.group(3)
            if n and workkey.is_private_number(int(n)):
                raise PublicTextRefused("gh call refused: a number of the private key range "
                                        "is not an issue or a pull request")

    def _gh(self, args, timeout=120, check=True):
        self._refuse_private_number(args)
        self._refuse_private_text(args)
        env = scrubbed_env({"GH_TOKEN": self.token(), "GH_PROMPT_DISABLED": "1",
                            "GH_NO_UPDATE_NOTIFIER": "1"})
        proc = subprocess.run([self.binary] + list(args), capture_output=True, env=env,
                              timeout=timeout)
        if check and proc.returncode != 0:
            raise RuntimeError(f"gh {' '.join(args[:2])} exited {proc.returncode}: "
                               f"{proc.stderr.decode('utf-8', 'replace')[-300:]}")
        return proc

    def _json(self, args, timeout=120):
        return json.loads(self._gh(args, timeout=timeout).stdout.decode() or "null")

    def api_json(self, path):
        """GET `path` of the REST API (any repository the token can read).
        Raises on a gh error (an unknown tag is a 404)."""
        return self._json(["api", "-X", "GET", path])

    PR_FIELDS = ("number,isDraft,headRefOid,headRefName,title,url,body,state,author,mergeable,"
                 "isCrossRepository")

    def find_open_pr(self, branch):
        rows = self._json(["pr", "list", "--repo", self.repo, "--head", branch, "--state", "open",
                           "--json", self.PR_FIELDS, "--limit", "5"])
        # A fork PR can carry the same head branch name; it is never this
        # run's PR (the supervisor pushes only to this repository).
        rows = [r for r in (rows or []) if r.get("headRefName", branch) == branch
                and not r.get("isCrossRepository")]
        return rows[0] if rows else None

    def merged_prs(self, branch):
        return self._json(["pr", "list", "--repo", self.repo, "--head", branch, "--state", "merged",
                           "--json", "number,headRefOid", "--limit", "20"]) or []

    def pr_view(self, number):
        return self._json(["pr", "view", str(number), "--repo", self.repo, "--json",
                           self.PR_FIELDS + ",comments,reviews"])

    def pr_state(self, number):
        """{"state": OPEN|MERGED|CLOSED, "merge_commit": sha or "", "head": sha}
        of one pull request, or None when it cannot be read."""
        proc = self._gh(["pr", "view", str(number), "--repo", self.repo, "--json",
                         "state,mergeCommit,headRefOid"], check=False)
        if proc.returncode != 0:
            return None
        try:
            d = json.loads(proc.stdout.decode() or "null")
        except json.JSONDecodeError:
            return None
        if not isinstance(d, dict):
            return None
        mc = d.get("mergeCommit")
        return {"state": str(d.get("state", "")).upper(),
                "merge_commit": str((mc or {}).get("oid", "")) if isinstance(mc, dict) else "",
                "head": str(d.get("headRefOid", ""))}

    _SIGNALS_QUERY = (
        "query($owner:String!,$repo:String!,$n:Int!){repository(owner:$owner,name:$repo){"
        "pullRequest(number:$n){state headRefOid isInMergeQueue mergeable "
        "commits(last:1){nodes{commit{oid statusCheckRollup{state "
        "contexts(first:100){pageInfo{hasNextPage endCursor} nodes{__typename "
        "... on StatusContext{context state} ... on CheckRun{name status conclusion}}}}}}} "
        "comments(last:30){nodes{createdAt body author{login}}} "
        "timelineItems(itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT],last:1){nodes{"
        "... on RemovedFromMergeQueueEvent{createdAt reason}}}}}}")

    _CONTEXTS_PAGE_QUERY = (
        "query($owner:String!,$repo:String!,$oid:GitObjectID!,$cursor:String!){"
        "repository(owner:$owner,name:$repo){object(oid:$oid){... on Commit{statusCheckRollup{"
        "contexts(first:100,after:$cursor){pageInfo{hasNextPage endCursor} nodes{__typename "
        "... on StatusContext{context state} ... on CheckRun{name status conclusion}}}}}}}}")
    CONTEXT_PAGES_MAX = 10

    def _all_contexts(self, rollup, oid):
        """The rollup with every context page read, following
        contexts(after:) by the commit oid, at most CONTEXT_PAGES_MAX more
        pages. A page that cannot be read leaves hasNextPage true, and
        rollup_state then scores it without GitHub's state."""
        ctx = (rollup or {}).get("contexts") or {}
        info = ctx.get("pageInfo") or {}
        if not info.get("hasNextPage") or not oid:
            return rollup
        nodes = list(ctx.get("nodes") or [])
        cursor, more = info.get("endCursor"), True
        owner, _, repo = self.repo.partition("/")
        for _ in range(self.CONTEXT_PAGES_MAX):
            if not cursor:
                break
            proc = self._gh(["api", "graphql", "-f", f"query={self._CONTEXTS_PAGE_QUERY}",
                             "-F", f"owner={owner}", "-F", f"repo={repo}", "-f", f"oid={oid}",
                             "-f", f"cursor={cursor}"], check=False)
            if proc.returncode != 0:
                break
            try:
                page = json.loads(proc.stdout.decode())["data"]["repository"]["object"][
                    "statusCheckRollup"]["contexts"]
                page_nodes = page["nodes"]
                info = page.get("pageInfo") or {}
            except (ValueError, KeyError, TypeError):
                break
            if not isinstance(page_nodes, list):
                break
            nodes.extend(page_nodes)
            if not info.get("hasNextPage"):
                more = False
                break
            cursor = info.get("endCursor")
        return dict(rollup, contexts={"nodes": nodes, "pageInfo": {"hasNextPage": more}})

    def _signals_rollup(self, commit):
        import validatorgate
        rollup = commit.get("statusCheckRollup") or {}
        gate = validatorgate.live()
        if not gate:
            rollup = self._all_contexts(rollup, commit.get("oid"))
        return rollup_state(rollup, gate)

    def pr_signals(self, number):
        """One read of what the LANDING watcher needs (landing.signal), or
        None when it cannot be read. Comment bodies are cut to their first
        500 characters: only the verdict heading is looked at."""
        owner, _, repo = self.repo.partition("/")
        proc = self._gh(["api", "graphql", "-f", f"query={self._SIGNALS_QUERY}", "-F", f"owner={owner}",
                         "-F", f"repo={repo}", "-F", f"n={int(number)}"], check=False)
        if proc.returncode != 0:
            return None
        try:
            pr = json.loads(proc.stdout.decode())["data"]["repository"]["pullRequest"]
            commit = ((pr.get("commits") or {}).get("nodes") or [{}])[-1].get("commit") or {}
            removed = ((pr.get("timelineItems") or {}).get("nodes") or [{}])[-1] or {}
            return {
                "state": str(pr.get("state", "")).upper(),
                "head": str(pr.get("headRefOid", "")),
                "rollup": self._signals_rollup(commit)
                if commit.get("oid") == pr.get("headRefOid") else "",
                "mergeable": str(pr.get("mergeable") or "").upper(),
                "in_queue": bool(pr.get("isInMergeQueue")),
                "removed_at": removed.get("createdAt") or "",
                "removed_reason": str(removed.get("reason") or "")[:100],
                "comments": [{"author": str((c.get("author") or {}).get("login") or ""),
                              "created_at": str(c.get("createdAt") or ""),
                              "body": str(c.get("body") or "")[:500]}
                             for c in ((pr.get("comments") or {}).get("nodes") or [])
                             if isinstance(c, dict)],
            }
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            return None

    #: Check-run conclusions that count as a failed job.
    #: Check-run conclusions that count as a failed job; a job that failed
    #: by itself sorts before one that was cancelled (a fail-fast sibling).
    FAILED_JOB_CONCLUSIONS = ("failure", "timed_out", "startup_failure", "cancelled")
    #: The most pages of check runs read (100 a page).
    CHECK_RUN_PAGES = 5
    #: The most bytes of one job log kept (its tail).
    JOB_LOG_CAP = 8 * 1024 * 1024

    def _check_runs(self, sha, timeout, deadline):
        """The raw check runs of a commit and GitHub's total, read page by
        page (at most CHECK_RUN_PAGES of 100; each page read takes at most
        `timeout` seconds and ends by `deadline`, a time.monotonic() value),
        or None when the first page cannot be read."""
        runs, total = [], None
        for page in range(1, self.CHECK_RUN_PAGES + 1):
            left = timeout if deadline is None else min(timeout, deadline - time.monotonic())
            if left < 1:
                break
            try:
                proc = self._gh(["api", "-X", "GET", f"repos/{self.repo}/commits/{sha}/check-runs",
                                 "-f", "per_page=100", "-f", f"page={page}"],
                                timeout=left, check=False)
                if proc.returncode != 0:
                    break
                data = json.loads(proc.stdout.decode())
                batch = [r for r in data["check_runs"] if isinstance(r, dict)]
                total = int(data["total_count"])
            except (ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
                break
            runs.extend(batch)
            if len(batch) < 100 or len(runs) >= total:
                break
        return None if total is None else (runs, total)

    _RUN_ID_RE = re.compile(r"/actions/runs/(\d+)(?:/|$)")

    def head_checks(self, sha, timeout=60, deadline=None):
        """Every check run of a commit: ([{"id", "name", "status",
        "conclusion", "app", "run"}], complete). `run` is the id of the
        GitHub Actions workflow run of a job (from its URL), else None;
        `complete` as in failed_check_jobs. None when the first page cannot
        be read."""
        got = self._check_runs(sha, timeout, deadline)
        if got is None:
            return None
        runs, total = got
        out = []
        for r in runs:
            try:
                m = self._RUN_ID_RE.search(str(r.get("details_url") or r.get("html_url") or ""))
                out.append({"id": int(r["id"]), "name": str(r.get("name") or "")[:200],
                            "status": str(r.get("status") or ""),
                            "conclusion": str(r.get("conclusion") or ""),
                            "app": str((r.get("app") or {}).get("slug") or ""),
                            "run": int(m.group(1)) if m else None})
            except (KeyError, TypeError, ValueError):
                continue
        return out, len(runs) >= total

    def run_info(self, run_id, timeout=60):
        """{"attempt", "status", "conclusion"} of a GitHub Actions workflow
        run, or None when it cannot be read."""
        try:
            proc = self._gh(["api", "-X", "GET", f"repos/{self.repo}/actions/runs/{int(run_id)}"],
                            timeout=timeout, check=False)
            if proc.returncode != 0:
                return None
            d = json.loads(proc.stdout.decode())
            return {"attempt": int(d["run_attempt"]), "status": str(d.get("status") or ""),
                    "conclusion": str(d.get("conclusion") or "")}
        except (ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
            return None

    def rerun_failed_jobs(self, run_id, timeout=60):
        """Ask GitHub to run the failed jobs of a workflow run, and the jobs
        that need them, again: POST .../actions/runs/<id>/rerun-failed-jobs.
        GitHub refuses (403) a run that is still in progress. Returns (ok,
        the end of the error text). `rerun_refused(text)` tells a refusal of
        GitHub from a call that has no clear answer (a timeout, no network)."""
        try:
            proc = self._gh(["api", "-X", "POST",
                             f"repos/{self.repo}/actions/runs/{int(run_id)}/rerun-failed-jobs"],
                            timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return False, "timeout"
        return proc.returncode == 0, proc.stderr.decode("utf-8", "replace")[-200:]

    #: The most pages of changed files read (100 a page): 3000 files.
    COMPARE_PAGES = 30

    def compare_files(self, base, head, timeout=60, deadline=None):
        """The paths changed between `base` (a ref or a sha) and `head`, as
        the pull request shows them (merge base to head; a renamed file gives
        both paths), or None when they cannot be read, are more than
        COMPARE_PAGES pages, or `deadline` (a time.monotonic() value) passes."""
        out = []
        for page in range(1, self.COMPARE_PAGES + 1):
            left = timeout if deadline is None else min(timeout, deadline - time.monotonic())
            if left < 1:
                return None
            try:
                proc = self._gh(["api", "-X", "GET", f"repos/{self.repo}/compare/{base}...{head}",
                                 "-f", "per_page=100", "-f", f"page={page}"],
                                timeout=left, check=False)
                if proc.returncode != 0:
                    return None
                batch = json.loads(proc.stdout.decode())["files"]
                if not isinstance(batch, list):
                    return None
                for f in batch:
                    out.append(str(f["filename"]))
                    if f.get("previous_filename"):
                        out.append(str(f["previous_filename"]))
            except (ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
                return None
            if len(batch) < 100:
                return out
        return None

    def failed_check_jobs(self, sha, timeout=60, deadline=None):
        """The failed GitHub Actions jobs of a commit: ([{"id", "name",
        "conclusion"}], complete), failed ones before cancelled ones (a
        check run of GitHub Actions has the job's id). `complete` is False
        when not every check run was listed: more than CHECK_RUN_PAGES
        pages, a later page could not be read, or `deadline` (a
        time.monotonic() value) passed. Each page read takes at most
        `timeout` seconds and ends by `deadline`. None when the first page
        cannot be read."""
        got = self._check_runs(sha, timeout, deadline)
        if got is None:
            return None
        runs, total = got
        jobs = []
        for r in runs:
            conclusion = str(r.get("conclusion") or "")
            if ((r.get("app") or {}).get("slug") == "github-actions"
                    and conclusion in self.FAILED_JOB_CONCLUSIONS):
                try:
                    jobs.append({"id": int(r["id"]), "name": str(r.get("name") or "")[:200],
                                 "conclusion": conclusion})
                except (KeyError, TypeError, ValueError):
                    continue
        jobs.sort(key=lambda j: self.FAILED_JOB_CONCLUSIONS.index(j["conclusion"]))
        return jobs, len(runs) >= total

    def job_log(self, job_id, timeout=60):
        """The last JOB_LOG_CAP bytes of the log of one GitHub Actions job,
        or None when it cannot be read in `timeout` seconds (GitHub serves it
        only to a signed-in request). A job log holds colour codes, which
        `gh api` refuses to print without --allow-escape-sequences; the
        caller (cilog.py) removes them."""
        try:
            proc = self._gh(["api", "--allow-escape-sequences",
                             f"repos/{self.repo}/actions/jobs/{int(job_id)}/logs"],
                            timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return None
        return proc.stdout[-self.JOB_LOG_CAP:] if proc.returncode == 0 else None

    def create_pr(self, branch, base, title, body_file, draft=False):
        args = ["pr", "create", "--repo", self.repo, "--head", branch, "--base", base,
                "--title", title, "--body-file", str(body_file)]
        if draft:
            args.append("--draft")
        out = self._gh(args).stdout.decode().strip().splitlines()
        url = out[-1] if out else ""
        num = url.rstrip("/").rsplit("/", 1)[-1]
        return int(num) if num.isdigit() else None, url

    def edit_title(self, number, title):
        self._gh(["api", "--method", "PATCH", f"repos/{self.repo}/pulls/{number}",
                  "-f", f"title={title}"])

    def edit_body(self, number, body_file):
        self._gh(["api", "--method", "PATCH", f"repos/{self.repo}/pulls/{number}",
                  "-F", f"body=@{body_file}"])

    def close_pr(self, number):
        self._gh(["pr", "close", str(number), "--repo", self.repo])

    def mark_ready(self, number):
        self._gh(["pr", "ready", str(number), "--repo", self.repo])

    def comment(self, number, body_file):
        self._gh(["pr", "comment", str(number), "--repo", self.repo, "--body-file", str(body_file)])

    def issue_comment(self, number, body_file):
        self._gh(["issue", "comment", str(number), "--repo", self.repo, "--body-file",
                  str(body_file)])

    def pr_comments(self, number):
        """[{"body", "author"}] of the PR's issue comments."""
        data = self._json(["pr", "view", str(number), "--repo", self.repo, "--json", "comments"])
        return [{"body": c.get("body", ""), "author": ((c.get("author") or {}).get("login") or "")}
                for c in (data or {}).get("comments", [])]

    def pr_comment_bodies(self, number):
        return [c["body"] for c in self.pr_comments(number)]

    #: The commit-status context the validator posts (DESIGN.md §7).
    STATUS_CONTEXT = "validator"
    STATUS_STATES = ("pending", "success", "failure", "error")

    def post_status(self, sha, state, description, context=None):
        """Post a commit status on `sha`. No target_url: the log stays on the
        host. The description is cut to 140 characters (GitHub's limit) and
        holds no log text. True when GitHub took it."""
        if state not in self.STATUS_STATES:
            raise ValueError(f"bad commit status state {state!r}")
        if not (isinstance(sha, str) and len(sha) == 40
                and all(c in "0123456789abcdef" for c in sha)):
            raise ValueError("commit status needs a full commit sha")
        desc = one_line(description)[:140]
        proc = self._gh(["api", "--method", "POST", f"repos/{self.repo}/statuses/{sha}",
                         "-f", f"state={state}", "-f", f"context={context or self.STATUS_CONTEXT}",
                         "-f", f"description={desc}"], check=False)
        return proc.returncode == 0

    def status_state(self, sha, context=None):
        """The newest state of commit status `context` (default `validator`)
        on `sha`: success, failure, error, pending; "" when there is none or
        it cannot be read."""
        if not (isinstance(sha, str) and len(sha) == 40
                and all(c in "0123456789abcdef" for c in sha)):
            return ""
        ctx = context or self.STATUS_CONTEXT
        if not all(c.isalnum() or c in "-_./" for c in ctx):
            return ""
        proc = self._gh(["api", f"repos/{self.repo}/commits/{sha}/status", "--jq",
                         f'[.statuses[]? | select(.context == "{ctx}") | .state][0] // ""'], check=False)
        if proc.returncode != 0:
            return ""
        out = proc.stdout.decode("utf-8", "replace").strip()
        return out if out in self.STATUS_STATES else ""

    def login(self):
        """Login of the supervisor's own GitHub identity."""
        if not getattr(self, "_login", None):
            proc = self._gh(["api", "user", "--jq", ".login"], check=False)
            self._login = proc.stdout.decode().strip() if proc.returncode == 0 else ""
        return self._login

    def issue_labels(self, number):
        """The label names of issue `number`, or None when they cannot be read."""
        proc = self._gh(["api", f"repos/{self.repo}/issues/{int(number)}/labels", "--paginate",
                         "--jq", ".[].name"], check=False)
        if proc.returncode != 0:
            return None
        return [ln for ln in proc.stdout.decode("utf-8", "replace").splitlines() if ln]

    def add_issue_label(self, number, label):
        """Add `label` to issue `number`; True when GitHub took it."""
        proc = self._gh(["api", "--method", "POST", f"repos/{self.repo}/issues/{int(number)}/labels",
                         "-f", f"labels[]={label}"], check=False)
        return proc.returncode == 0

    FLAKE_QUERY = """
query($owner: String!, $name: String!, $label: String!) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, states: OPEN, labels: [$label]) {
      totalCount
      nodes {
        number title body state
        labels(first: 50) { nodes { name } }
        timelineItems(last: 100, itemTypes: [LABELED_EVENT, RENAMED_TITLE_EVENT]) {
          nodes {
            __typename
            ... on LabeledEvent { createdAt actor { login } label { name } }
            ... on RenamedTitleEvent { createdAt actor { login } }
          }
        }
        userContentEdits(first: 100) { totalCount nodes { editedAt editor { login } } }
      }
    }
  }
}"""

    def open_flake_issues(self, label="flaky", poster=None, timeout=120):
        """{"trusted": login, "issues": [...]} for validator.flake_tests: the
        open issues with the flake label, each {number, title, body, state,
        labels: [names], label_events: [{at, actor, label}], renames:
        [{at, actor}], edits: [{at, editor}], edits_complete}, and the
        trusted identity: the login audit-close posts as
        (epic_audit.poster_login: CFGMS_AUDIT_POSTER, else `gh api user`).
        `poster` (no arguments) replaces that lookup in tests.

        Raises when gh fails, the login is unknown, or more than 100 issues
        carry the label: the validator then reruns nothing. One GraphQL call
        (the newest 100 label and rename events of each issue; an issue with
        more than 100 body edits gets edits_complete False)."""
        if poster is None:
            import sys
            scripts = str(TOOLING_ROOT / "scripts")
            if scripts not in sys.path:
                sys.path.insert(0, scripts)
            import epic_audit
            poster = epic_audit.poster_login
        trusted = poster()
        if not isinstance(trusted, str) or not trusted:
            raise RuntimeError("no trusted login")
        owner, name = self.repo.split("/", 1)
        data = self._json(["api", "graphql", "-f", f"query={self.FLAKE_QUERY}",
                           "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"label={label}"],
                          timeout=timeout)
        issues = (((data or {}).get("data") or {}).get("repository") or {}).get("issues")
        if not isinstance(issues, dict) or not isinstance(issues.get("nodes"), list):
            raise RuntimeError("flake issue query returned no issues")
        if (issues.get("totalCount") or 0) > len(issues["nodes"]):
            raise RuntimeError("more flake issues than one page")

        def login(v):
            return (v or {}).get("login") if isinstance(v, dict) else None

        out = []
        for n in issues["nodes"]:
            if not isinstance(n, dict):
                raise RuntimeError("flake issue query returned a bad node")
            events = ((n.get("timelineItems") or {}).get("nodes"))
            edits = n.get("userContentEdits") or {}
            if not isinstance(events, list) or not isinstance(edits.get("nodes"), list):
                raise RuntimeError(f"flake issue #{n.get('number')}: no timeline")
            out.append({
                "number": n.get("number"), "title": n.get("title") or "",
                "body": n.get("body") or "", "state": n.get("state") or "",
                "labels": [x.get("name") for x in ((n.get("labels") or {}).get("nodes") or [])
                           if isinstance(x, dict)],
                "label_events": [{"at": e.get("createdAt"), "actor": login(e.get("actor")),
                                  "label": ((e.get("label") or {}).get("name"))}
                                 for e in events if isinstance(e, dict)
                                 and e.get("__typename") == "LabeledEvent"],
                "renames": [{"at": e.get("createdAt"), "actor": login(e.get("actor"))}
                            for e in events if isinstance(e, dict)
                            and e.get("__typename") == "RenamedTitleEvent"],
                "edits": [{"at": e.get("editedAt"), "editor": login(e.get("editor"))}
                          for e in edits["nodes"] if isinstance(e, dict)],
                "edits_complete": (edits.get("totalCount") or 0) <= len(edits["nodes"]),
            })
        return {"trusted": trusted, "issues": out}

    def permission(self, login):
        proc = self._gh(["api", f"repos/{self.repo}/collaborators/{login}/permission",
                         "--jq", ".permission"], check=False)
        return proc.stdout.decode().strip() if proc.returncode == 0 else ""

    # A check run's conclusion, or a commit status's state, that means the check failed.
    FAILED_CHECK_STATES = ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED",
                           "STARTUP_FAILURE")

    def failing_checks(self, number):
        """[{"name", "state", "link"}] of the PR's failed checks.

        Reads `statusCheckRollup` from `gh pr view`, which every supported gh
        has; `gh pr checks --json` does not exist before gh 2.48. A gh error
        raises, like every other `_json` read: an unreadable rollup must never
        be reported to the fix agent as "no failing checks"."""
        data = self._json(["pr", "view", str(number), "--repo", self.repo, "--json",
                           "statusCheckRollup"])
        out = []
        for r in (data or {}).get("statusCheckRollup") or []:
            if not isinstance(r, dict):
                continue
            if r.get("__typename") == "StatusContext":
                name, state, link = r.get("context"), r.get("state"), r.get("targetUrl")
            else:
                name, state, link = r.get("name"), r.get("conclusion"), r.get("detailsUrl")
            if str(state or "").upper() in self.FAILED_CHECK_STATES:
                out.append({"name": name or "", "state": str(state).upper(), "link": link or ""})
        return out


def one_line(text):
    """`text` on one line for a log: control characters (newlines, ESC, ...)
    become spaces and runs of whitespace collapse to one space."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text)).split())


def script_timeout(default):
    """Seconds one project-queue.sh or pipeline-helper.sh call may take:
    `default`, or CFGMS_FSM_SCRIPT_TIMEOUT_SECS when it is a whole number
    above 0 (the tests use it to make a call run out of time quickly)."""
    v = os.environ.get("CFGMS_FSM_SCRIPT_TIMEOUT_SECS", "")
    return int(v) if v.isdigit() and int(v) > 0 else default


class Board:
    """Project board via scripts/project-queue.sh."""

    def __init__(self, script=None):
        self.script = script or os.environ.get("CFGMS_FSM_PROJECT_QUEUE") or str(
            TOOLING_ROOT / "scripts" / "project-queue.sh")
        # The error text of the last write that failed ("" after a write that
        # succeeded), so a caller can log why: a rate limit and a real fault
        # look the same from the exit code alone.
        self.last_error = ""

    def _run(self, *args):
        return subprocess.run(["bash", self.script] + list(args), capture_output=True,
                              timeout=script_timeout(120))

    def _write(self, *args):
        proc = self._run(*args)
        if proc.returncode == 0:
            self.last_error = ""
            return True
        text = (proc.stderr or b"").decode("utf-8", "replace").strip() or \
            (proc.stdout or b"").decode("utf-8", "replace").strip()
        text = one_line(text)[-300:]
        self.last_error = f"{args[0]} exited {proc.returncode}" + (f": {text}" if text else "")
        return False

    def get_item(self, item_id):
        proc = self._run("get-item", item_id)
        if proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout.decode())
        except json.JSONDecodeError:
            return None

    def set_pr(self, item_id, pr):
        return self._write("set-pr", item_id, str(pr))

    def update_field(self, item_id, field, value):
        return self._write("update-field", item_id, field, str(value))


class Helper:
    """Lease + follow-up filing via scripts/pipeline-helper.sh."""

    def __init__(self, script=None, holder=None):
        self.script = script or os.environ.get("CFGMS_FSM_PIPELINE_HELPER") or str(
            TOOLING_ROOT / "scripts" / "pipeline-helper.sh")
        self.holder = holder or os.environ.get("CFGMS_HOST_ID") or os.uname().nodename

    def _run(self, *args):
        return subprocess.run(["bash", self.script] + list(args), capture_output=True,
                              timeout=script_timeout(180))

    def lease_status(self, key):
        """("held_by_me" | "held_by_other" | "free" | "expired" | "error", raw)."""
        proc = self._run("lease-status", key)
        line = proc.stdout.decode().strip().splitlines()[-1:] or [""]
        line = line[0]
        if line.startswith("FREE:"):
            return "free", line
        if line.startswith("HELD:"):
            parts = line.split(":")
            holder = parts[2] if len(parts) > 2 else ""
            if "expired=true" in line:
                return "expired", line
            return ("held_by_me" if holder == self.holder else "held_by_other"), line
        return "error", line

    def lease_acquire(self, key, ttl):
        proc = self._run("lease-acquire", key, str(ttl))
        return proc.returncode == 0, proc.stdout.decode().strip()

    def lease_renew(self, key, ttl):
        """("renewed" | "not_holder" | "error", raw line) via `lease-renew`."""
        proc = self._run("lease-renew", key, str(ttl))
        line = (proc.stdout.decode().strip().splitlines() or [""])[-1]
        if proc.returncode == 0 and line.startswith("RENEWED:"):
            return "renewed", line
        if line.startswith("NOT_HOLDER:"):
            return "not_holder", line
        return "error", line

    def lease_release(self, key):
        return self._run("lease-release", key).returncode == 0

    def create_fix_issue_defer(self, title, body_file):
        """A defect outside any epic, kept as a private draft (`--defer`): the
        text comes from an agent and is not public until a person or the
        pipeline materialises it."""
        proc = self._run("create-fix-issue", title, str(body_file), "--defer")
        return proc.returncode == 0, proc.stdout.decode().strip()[-300:]

    def file_private_fix(self, title, body_file):
        """A follow-up of a private run, kept as a private draft through the
        strict verb `file-private-fix` (no issue). True only on its
        `CREATED_DRAFT:` line. Its output is never returned: it can hold
        private text."""
        proc = self._run("file-private-fix", title, str(body_file))
        out = proc.stdout.decode("utf-8", "replace")
        ok = proc.returncode == 0 and any(line.startswith("CREATED_DRAFT:")
                                          for line in out.splitlines())
        if ok:
            return True, ""
        # The verb passes on one line when the draft was made but its status
        # could not be set: the id only, so that nothing files it again.
        m = _HALF_DRAFT_RE.search(out)
        return False, (m.group(1) if m else "")

    def create_story_defer(self, epic, title, body_file):
        proc = self._run("create-story", str(epic), title, str(body_file), "--defer")
        return proc.returncode == 0, proc.stdout.decode().strip()[-300:]


def capacity_ok(cmd=None, kind="launch"):
    """True when the host admits one more container (agent-dispatch.sh
    capacity --kind <kind>). Kind `launch` (an owner or a story) keeps the
    review reserve free once an agent runs; kind `review` (a slice or PR
    validator, an acceptance reviewer) may use it. The gate reads
    CFGMS_AGENT_CAPACITY_GATE=off itself (inherited from the caller's
    environment), so the override reaches this probe too (Issue #149)."""
    if kind not in ("launch", "review"):
        raise ValueError(f"capacity kind must be launch or review, not {kind!r}")
    script = cmd or os.environ.get("CFGMS_FSM_AGENT_DISPATCH") or str(
        TOOLING_ROOT / "scripts" / "agent-dispatch.sh")
    try:
        proc = subprocess.run(["bash", script, "capacity", "--kind", kind],
                              capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False, "capacity probe failed"
    out = proc.stdout.decode().strip()
    return out.startswith("CAPACITY_OK"), out.splitlines()[-1:] and out.splitlines()[-1] or out
