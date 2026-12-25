#!/usr/bin/env python3
"""
publish: idempotent PUBLISH sub-steps (DESIGN.md §9).

  1. commit  -- `git commit-tree <validated tree> -p <expected parent>` in R
  2. push    -- `git push <fixed URL> <sha>:refs/heads/<branch>` with
                force-with-lease against the head recorded at PREPARE (empty
                expectation = the branch must not exist); skipped when the
                remote already has <sha>
  3. pr      -- find-or-create the PR; retitle + mark ready a WIP draft; post
                one round comment carrying `<!-- cfgms-fsm-round:<run-id> -->`
  4. landed  -- `git ls-remote` head == <sha> == PR headRefOid (retried)
  5. status  -- the commit status `validator` = success on <sha> (DESIGN.md
                §7.1): its tree passed the validator before publish. A failed
                post is a note, never a publish failure.

Every completed sub-step is recorded in state.jsonl (`publish_step`); a
resumed supervisor skips recorded steps and re-checks remote state before
repeating any side effect, so a crash between steps never pushes twice or
opens a second PR.

The commit's tree is the validated tree by construction: `commit()` refuses
any tree other than the one passed in from the VALIDATE verdict, and the
landed check compares the pushed commit's tree with it again.
"""

import os
import posixpath
import re
import stat
import time
from pathlib import Path

import basebranch
import gitops
import submit
import validator

PUBLIC_URL = "https://github.com/cfg-is/cfgms.git"
ROUND_MARKER = "<!-- cfgms-fsm-round:{run_id} -->"
STEPS = ("commit", "push", "pr", "landed", "status")
#: The description of the validator status the publish posts.
STATUS_DESCRIPTION = "make test-agent-complete passed in the FSM validator before publish"


class PublishError(Exception):
    def __init__(self, step, message):
        self.step = step
        super().__init__(f"{step}: {message}")


def remote_url():
    return os.environ.get("CFGMS_FSM_REMOTE_URL", PUBLIC_URL)


def write_askpass(run_path):
    """An askpass helper that prints the token from its environment only."""
    p = Path(run_path) / "askpass.sh"
    p.write_text('#!/bin/sh\ncase "$1" in\n  *sername*) printf "%s\\n" x-access-token ;;\n'
                 '  *) printf "%s\\n" "$CFGMS_FSM_PUSH_TOKEN" ;;\nesac\n')
    os.chmod(p, stat.S_IRWXU)
    return p


class Remote:
    """Fetch / ls-remote / push between R and the fixed remote URL."""

    def __init__(self, repo, url, token_fn=None, askpass=None):
        self.repo = repo
        self.url = url
        self.token_fn = token_fn
        self.askpass = askpass

    def _env(self):
        env = {"GIT_TERMINAL_PROMPT": "0"}
        if self.askpass and self.token_fn and self.url.startswith("https://"):
            env["GIT_ASKPASS"] = str(self.askpass)
            env["CFGMS_FSM_PUSH_TOKEN"] = self.token_fn()
        return env

    def _cfg(self):
        return ("credential.helper=",)

    def ls_remote(self, ref):
        proc = self.repo.git("ls-remote", self.url, ref, extra_env=self._env(), config=self._cfg(),
                             timeout=300)
        for line in proc.stdout.decode().splitlines():
            sha, _, name = line.partition("\t")
            if name == ref:
                return sha
        return None

    def list_heads(self, pattern):
        """[(sha, "refs/heads/<name>")] of the branches whose ref matches the
        ls-remote `pattern` (a glob, matched at the end of the ref)."""
        proc = self.repo.git("ls-remote", "--heads", self.url, pattern, extra_env=self._env(),
                             config=self._cfg(), timeout=300)
        out = []
        for line in proc.stdout.decode().splitlines():
            sha, _, name = line.partition("\t")
            if name.startswith("refs/heads/"):
                out.append((sha, name))
        return out

    def fetch(self, *refspecs, timeout=1800):
        self.repo.git("fetch", "-q", "--no-tags", "--no-write-fetch-head", self.url, *refspecs,
                      extra_env=self._env(), config=self._cfg(), timeout=timeout)

    def push(self, sha, branch, expect):
        """expect: None = plain push, "" = branch must not exist, <sha> = lease."""
        ref = f"refs/heads/{branch}"
        args = ["push", "-q", "--no-verify"]
        if expect is not None:
            args.append(f"--force-with-lease={ref}:{expect}")
        args += [self.url, f"{sha}:{ref}"]
        self.repo.git(*args, extra_env=self._env(), config=self._cfg(), timeout=1800)


def commit_message(subject, issue=None, run_id="", coauthor=None):
    lines = [subject, ""]
    if issue is not None:
        lines += [f"Fixes #{issue}", ""]
    lines.append(f"FSM-Run: {run_id}")
    lines.append(coauthor or os.environ.get("CFGMS_FSM_COAUTHOR",
                                            "Co-Authored-By: Claude <noreply@anthropic.com>"))
    return "\n".join(lines) + "\n"


# --- the fixed form of a private run's public text --------------------------------
#: A directory name that is shown in a public text.
_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/_.-]*$")
#: A name that reads as an issue reference or a commit ID: left out.
_REFERENCE_NAME_RE = re.compile(r"^(?:gh-[0-9]+|[0-9a-f]{7,40})$", re.I)
_SCOPE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
#: Package names in a title, and in a body.
TITLE_PACKAGES = 3
BODY_PACKAGES = 10
GENERIC_TITLE = "repo: update files"


def package_of(path):
    """The directory of a changed file ("." for a file at the top)."""
    return posixpath.dirname(path) or "."


def changed_packages(paths):
    """The sorted directories that hold the changed files."""
    return sorted({package_of(p) for p in paths})


def showable(package):
    """True when a directory name may be shown in a public text."""
    if package == ".":
        return True
    return bool(_PACKAGE_RE.fullmatch(package)) and not any(
        _REFERENCE_NAME_RE.fullmatch(part) for part in package.split("/"))


def _shown(package):
    return "root" if package == "." else package


def neutral_title(packages, total):
    """The pull request title and commit subject of a private run: the
    directories that the diff changes, nothing the owner wrote. `packages`
    are the shown names (checked by the caller), `total` the number of
    directories that the diff changes. Always a valid subject
    (submit.validate_subject), at most submit.SUBJECT_MAX_CHARS."""
    if not packages:
        return GENERIC_TITLE
    top = packages[0].split("/", 1)[0].lower() if packages[0] != "." else ""
    scope = top if _SCOPE_RE.fullmatch(top) else "repo"
    listed = [_shown(p) for p in packages[:TITLE_PACKAGES]]
    more = total - len(listed)
    text = f"{scope}: update {', '.join(listed)}" + (f" and {more} more" if more > 0 else "")
    try:
        return submit.validate_subject(text)
    except ValueError:
        return GENERIC_TITLE


def neutral_summary(packages, total, files):
    """The two lines that stand for the owner's claim in a pull request body
    or a round comment of a private run."""
    listed = [f"`{_shown(p)}`" for p in packages[:BODY_PACKAGES]]
    more = total - len(listed)
    names = ", ".join(listed) if listed else "other"
    tail = f" and {more} more" if listed and more > 0 else ""
    return f"Packages changed: {names}{tail}.\nFiles changed: {files}.\n"


AGENT_IDENT = {
    "GIT_AUTHOR_NAME": "cfg-agent", "GIT_AUTHOR_EMAIL": "agent@cfg.is",
    "GIT_COMMITTER_NAME": "cfg-agent", "GIT_COMMITTER_EMAIL": "agent@cfg.is",
}


class Publisher:
    def __init__(self, run, repo, remote, gh, *, mode, branch, run_id, issue=None,
                 base_branch, landed_retries=5, landed_sleep=None,
                 scope=None):
        self.run = run
        self.repo = repo
        self.remote = remote
        self.gh = gh
        self.mode = mode
        self.branch = branch
        self.run_id = run_id
        self.issue = issue
        #: the PR base: the run's base_branch (run.json), never a default.
        self.base_branch = basebranch.check(base_branch, "base branch")
        #: None in a story run. In an epic run, one slice round ("s2r1").
        self.scope = scope
        self.landed_retries = landed_retries
        self.landed_sleep = (float(os.environ.get("CFGMS_FSM_LANDED_RETRY_SECS", "5"))
                             if landed_sleep is None else landed_sleep)

    def _done(self):
        return self.run.publish_steps(self.scope) if self.scope else self.run.publish_steps()

    def _record(self, step, **fields):
        if self.scope:
            fields["scope"] = self.scope
        self.run.append("publish_step", step=step, **fields)

    # 1 ------------------------------------------------------------------
    def commit(self, validated_tree, parent, message, extra_parents=()):
        """`extra_parents`: more parents after `parent`. A later round of a
        published slice uses it to join the develop commit it was validated
        on, so the pull request's diff is measured against that commit."""
        done = self._done().get("commit")
        if done:
            return done["sha"]
        if self.repo.tree_of(parent) == validated_tree and not extra_parents \
                and self.mode in ("fix-pr", "resolve-conflict"):
            # promotion of a validated WIP draft: nothing new to commit
            sha = parent
        else:
            sha = self.repo.commit_tree(validated_tree, [parent] + list(extra_parents), message,
                                        ident=AGENT_IDENT)
        if self.repo.tree_of(sha) != validated_tree:
            raise PublishError("commit", "commit tree differs from the validated tree")
        self.repo.update_ref(f"refs/fsm/publish-{self.scope}" if self.scope else "refs/fsm/publish",
                             sha)
        self._record("commit", sha=sha, tree=validated_tree, parent=parent,
                     **({"extra_parents": list(extra_parents)} if extra_parents else {}))
        return sha

    # 2 ------------------------------------------------------------------
    def push(self, sha, expect):
        if self._done().get("push"):
            return
        ref = f"refs/heads/{self.branch}"
        current = self.remote.ls_remote(ref)
        if current == sha:
            self._record("push", sha=sha, skipped=True)
            return
        if expect is not None and current != (expect or None):
            raise PublishError("push", f"remote head moved (expected {expect or 'absent'}, "
                                       f"found {current or 'absent'})")
        try:
            self.remote.push(sha, self.branch, expect)
        except gitops.GitError as exc:
            raise PublishError("push", str(exc))
        self._record("push", sha=sha, skipped=False)

    # 3 ------------------------------------------------------------------
    def pr(self, title, body_file, round_body_file=None, wip_ready_title=None, replace=False):
        """`replace`: a later round of a private run puts its own title and
        body on the pull request (they are a fixed form that the diff of the
        round decides). Each call compares first, so a publish that is tried
        again after a crash repeats nothing that was done."""
        done = self._done().get("pr")
        if done:
            return done["number"], done.get("url", "")
        pr = self.gh.find_open_pr(self.branch)
        created = False
        if pr is None:
            if self.mode not in ("issue", "branch", "item"):
                raise PublishError("pr", f"no open PR for {self.branch}")
            number, url = self.gh.create_pr(self.branch, self.base_branch, title, body_file)
            if not number:
                raise PublishError("pr", "PR creation returned no number")
            created = True
        elif not (replace and self.mode == "fix-pr") \
                and f"FSM run: `{self.run_id}`" in str(pr.get("body", "")):
            # this run created it and crashed before recording the step: it is
            # the run's own new PR, so no round comment
            number, url = pr["number"], pr.get("url", "")
            created = True
        else:
            number, url = pr["number"], pr.get("url", "")
            if pr.get("isDraft") and str(pr.get("title", "")).startswith("WIP:"):
                self.gh.edit_title(number, wip_ready_title or title)
                self.gh.edit_body(number, body_file)
                self.gh.mark_ready(number)
            elif replace:
                if str(pr.get("title", "")) != title:
                    self.gh.edit_title(number, title)
                if str(pr.get("body", "")).strip() != Path(body_file).read_text().strip():
                    self.gh.edit_body(number, body_file)
        if not created and round_body_file is not None:
            marker = ROUND_MARKER.format(run_id=self.run_id)
            if not any(marker in b for b in self.gh.pr_comment_bodies(number)):
                self.gh.comment(number, round_body_file)
        self._record("pr", number=number, url=url, created=created)
        return number, url

    # 4 ------------------------------------------------------------------
    def landed(self, sha, number, validated_tree):
        if self._done().get("landed"):
            return True
        last = None
        for attempt in range(self.landed_retries):
            head = self.remote.ls_remote(f"refs/heads/{self.branch}")
            pr = self.gh.pr_view(number) or {}
            last = (head, pr.get("headRefOid"))
            if head == sha and pr.get("headRefOid") == sha:
                if self.repo.tree_of(sha) != validated_tree:
                    raise PublishError("landed", "landed commit tree differs from validated tree")
                self._record("landed", sha=sha, pr=number)
                return True
            if attempt + 1 < self.landed_retries:
                time.sleep(self.landed_sleep * (attempt + 1))
        raise PublishError("landed", f"remote head / PR head {last} != {sha}")

    # 5 ------------------------------------------------------------------
    def status(self, sha):
        """Post `validator` = success on the landed head, once. The run
        validated this commit's tree, so the PR needs no second validator
        run. False (and a note) when GitHub did not take it: the publish
        still stands, and the /orc preflight then recommends validate_head."""
        if self._done().get("status"):
            return True
        post = getattr(self.gh, "post_status", None)
        ok = False
        read = getattr(self.gh, "status_state", None)
        if read is not None and read(sha) == "success":
            # posted before a crash that came before the record: not again
            post, ok = None, True
        if post is not None:
            try:
                ok = bool(post(sha, "success", STATUS_DESCRIPTION))
            except Exception as exc:  # noqa: BLE001 -- never fails the publish
                self.run.append("note", status_post_error=f"{type(exc).__name__}"[:100],
                                **({"scope": self.scope} if self.scope else {}))
        if not ok:
            self.run.append("note", status_post_failed=sha,
                            **({"scope": self.scope} if self.scope else {}))
            return False
        self._record("status", sha=sha)
        # the PR validator never runs this head again (no `pending` over this
        # success): prvalidate.py and the preflight read the mark
        validator.mark_head(sha, published_by_fsm=True, last="pass")
        return True
