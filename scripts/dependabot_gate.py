#!/usr/bin/env python3
"""The deterministic gate for a Dependabot pull request on cfg-is/cfgms.

One definition, used by `agent-dispatch.sh _dependabot_pr_trusted` (the
author trust gate and the class `dependency` checks of review-pr and
`po-act.sh enqueue`, through the command line) and by `po-cycle-preflight.py`
(by import). A pull request passes only when every check below holds; any
lookup, parse or tool error fails it (fail closed).

  author       REST user: login dependabot[bot], id 49699333, type Bot.
  repository   head and base repository cfg-is/cfgms (no fork); head branch
               dependabot/*.
  head         when the caller gives a head, the live head equals it; the
               head is read again after every other read, and a move refuses.
  pushes       the push history of refs/heads/<head branch>
               (GET repos/cfg-is/cfgms/activity?ref=..., every page): not
               empty; its oldest event is the branch_creation (else the list
               may be cut short); every push, force_push and branch_creation
               has actor dependabot[bot] with id 49699333; a branch_deletion
               may only be followed by a new branch_creation; any other
               activity type refuses; the newest event is a push, force_push
               or branch_creation whose `after` is the head. A commit email
               can be forged and an old genuine Dependabot commit can be
               pushed back by anyone with the token; who pushed cannot.
  commits      every commit of pulls/<n>/commits (the list is whole: its
               length equals the PR's `commits`, at most 250) has author id
               49699333, committer id 19864447 (web-flow) and a verified
               signature.
  files        the whole list (equal to `changed_files`, at most 3000);
               every file `modified` (no added, removed, renamed or copied
               file: a new nested go.mod would split packages out of
               `go test ./...`), with a basename in
               no_story_class.DEPENDENCY_BASENAMES; at the head each is a
               regular file by its git tree mode (no symlink, no gitlink).
  content      compared between the merge base and the head:
               package.json       only version strings of keys that already
                                  exist in dependencies, devDependencies,
                                  optionalDependencies or peerDependencies
                                  change; the new value is ^x.y.z, ~x.y.z or
                                  x.y.z (optional -prerelease; no dist-tag
                                  such as "latest", no other range form) and
                                  is not below the old one's lowest version.
               package-lock.json  at the head every package entry other than
                                  the root is resolved from exactly
                                  https://registry.npmjs.org/<name>/-/
                                  <basename>-<version>.tgz with a sha512-
                                  integrity; no `link` entry.
               go.mod             `go mod edit -json` of both: only Require,
                                  Go and Toolchain may differ; Require keeps
                                  the same module paths and no version goes
                                  down; the only comment is `// indirect`;
                                  and, because go 1.23 to 1.25 leave godebug
                                  out of that JSON (1.26 and later emit it),
                                  the text of every directive other than
                                  require, go and toolchain is equal.
               go.sum             no content check.
  go           CFGMS_GO, else /usr/local/go/bin/go, else go on PATH; its
               `go env GOVERSION` must be go1.24 or later (an older go cannot
               parse tool or godebug lines), else refused.

Command line:
  dependabot_gate.py check <pr> [<expected head sha>]
      prints "ok" (exit 0) or "refused: <reason>" (exit 1).

Test hook: CFGMS_TEST_DEPENDABOT_FIXTURE names a JSON file that stands in
for every GitHub read: {"pr", "pr_after", "files", "commits", "activity",
"merge_base",
"contents": {"<sha>:<path>": {"type": "file"|"symlink"|"submodule",
"text": "..."}}, "errors": ["pr"|"files"|"commits"|"merge_base"|
"contents"|"pr_after"|"activity", ...]}. A missing key is a failed read.
"""
import importlib.util
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse

_NSC_SPEC = importlib.util.spec_from_file_location(
    "no_story_class", os.path.join(os.path.dirname(os.path.abspath(__file__)), "no_story_class.py"))
no_story_class = importlib.util.module_from_spec(_NSC_SPEC)
_NSC_SPEC.loader.exec_module(no_story_class)

REPO = "cfg-is/cfgms"
DEPENDABOT_LOGIN = "dependabot[bot]"
DEPENDABOT_ID = 49699333
WEB_FLOW_ID = 19864447
MAX_FILES = 3000
MAX_COMMITS = 250  # pulls/<n>/commits lists at most 250 commits
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DEP_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
# a new package.json value: ^, ~ or exact, then x.y.z with an optional prerelease
VERSION_RE = re.compile(r"^[\^~]?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
NPM_REGISTRY = "https://registry.npmjs.org/"
GO_MOD_FREE = ("Require", "Go", "Toolchain")
PUSH_TYPES = ("push", "force_push", "branch_creation")
ZERO_SHA = "0" * 40
MIN_GO = (1, 24)


class Refused(Exception):
    pass


def _run_gh(args):
    """stdout bytes of `gh <args>`, or None on any failure."""
    try:
        r = subprocess.run(["gh", *args], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


class LiveSource:
    """Every read from GitHub through `gh`; None on any failure. `runner`
    (a function of the argument list, returning stdout bytes or None)
    stands in for gh in tests."""

    def __init__(self, runner=None):
        self.runner = runner or _run_gh

    def _gh(self, *args):
        return self.runner(list(args))

    def _json(self, *args):
        out = self._gh(*args)
        try:
            return json.loads(out) if out is not None else None
        except ValueError:
            return None

    def _stream(self, path):
        out = self._gh("api", "--paginate", path, "--jq", ".[] | tojson")
        if out is None:
            return None
        try:
            return [json.loads(line) for line in out.decode("utf-8").splitlines() if line.strip()]
        except ValueError:
            return None

    def pr(self, n):
        return self._json("api", f"repos/{REPO}/pulls/{n}")

    def pr_after(self, n):
        return self.pr(n)

    def files(self, n):
        return self._stream(f"repos/{REPO}/pulls/{n}/files?per_page=100")

    def commits(self, n):
        return self._stream(f"repos/{REPO}/pulls/{n}/commits?per_page=100")

    def activity(self, ref):
        """Every event of the ref's push history, newest first (all pages)."""
        q = urllib.parse.urlencode({"ref": ref, "per_page": 100})
        return self._stream(f"repos/{REPO}/activity?{q}")

    def merge_base(self, base, head):
        d = self._json("api", f"repos/{REPO}/compare/{base}...{head}")
        return ((d or {}).get("merge_base_commit") or {}).get("sha")

    def content(self, path, sha):
        """(type, text or None) of path at commit sha; None when it cannot
        be read. The git trees are walked one folder at a time and the entry
        mode decides the type (the contents API follows a symlink to a file
        and reports the target as a file): 100644/100755 blob is "file",
        120000 "symlink", 160000 "submodule". A file's text is its blob."""
        commit = self._json("api", f"repos/{REPO}/git/commits/{sha}")
        tree = ((commit or {}).get("tree") or {}).get("sha")
        parts = path.split("/")
        for i, part in enumerate(parts):
            if not isinstance(tree, str) or not SHA_RE.match(tree):
                return None
            listing = self._json("api", f"repos/{REPO}/git/trees/{tree}")
            if not isinstance(listing, dict) or listing.get("truncated"):
                return None
            entry = [e for e in listing.get("tree") or [] if isinstance(e, dict) and e.get("path") == part]
            if len(entry) != 1:
                return None
            entry = entry[0]
            if i < len(parts) - 1:
                if (entry.get("type"), entry.get("mode")) != ("tree", "040000"):
                    return None
                tree = entry.get("sha")
        mode, kind, blob = entry.get("mode"), entry.get("type"), entry.get("sha")
        if mode == "120000":
            return ("symlink", None)
        if mode == "160000" or kind == "commit":
            return ("submodule", None)
        if mode not in ("100644", "100755") or kind != "blob" or not SHA_RE.match(blob or ""):
            return (f"mode {mode}", None)
        raw = self._gh("api", "-H", "Accept: application/vnd.github.raw", f"repos/{REPO}/git/blobs/{blob}")
        if raw is None:
            return None
        try:
            return ("file", raw.decode("utf-8"))
        except UnicodeDecodeError:
            return None


class FixtureSource:
    def __init__(self, path):
        with open(path) as fh:
            self.d = json.load(fh)
        self.errors = set(self.d.get("errors") or [])

    def _get(self, key):
        return None if key in self.errors else self.d.get(key)

    def pr(self, n):
        return self._get("pr")

    def pr_after(self, n):
        return self._get("pr_after") if "pr_after" in self.d or "pr_after" in self.errors else self._get("pr")

    def files(self, n):
        return self._get("files")

    def commits(self, n):
        return self._get("commits")

    def activity(self, ref):
        return self._get("activity")

    def merge_base(self, base, head):
        return self._get("merge_base")

    def content(self, path, sha):
        if "contents" in self.errors:
            return None
        c = (self.d.get("contents") or {}).get(f"{sha}:{path}")
        if not isinstance(c, dict):
            return None
        return (c.get("type"), c.get("text"))


def source():
    fx = os.environ.get("CFGMS_TEST_DEPENDABOT_FIXTURE")
    return FixtureSource(fx) if fx else LiveSource()


def _cmp_prerelease(a, b):
    """semver 2.0 order of two prerelease strings ('' = a release)."""
    if a == b:
        return 0
    if not a:
        return 1
    if not b:
        return -1
    for x, y in zip(a.split("."), b.split(".")):
        if x == y:
            continue
        xd, yd = x.isdigit(), y.isdigit()
        if xd and yd:
            return -1 if int(x) < int(y) else 1
        if xd != yd:
            return -1 if xd else 1
        return -1 if x < y else 1
    return (len(a.split(".")) > len(b.split("."))) - (len(a.split(".")) < len(b.split(".")))


GO_VERSION_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$")


def cmp_go_version(a, b):
    """-1, 0, 1 for two Go module versions (semver; +build ignored);
    Refused when either is not one."""
    ma, mb = GO_VERSION_RE.match(a or ""), GO_VERSION_RE.match(b or "")
    if not ma or not mb:
        raise Refused(f"go.mod: version {a if not ma else b} is not semver")
    ka = tuple(int(x) for x in ma.group(1, 2, 3))
    kb = tuple(int(x) for x in mb.group(1, 2, 3))
    if ka != kb:
        return -1 if ka < kb else 1
    return _cmp_prerelease(ma.group(4) or "", mb.group(4) or "")


NPM_LOW_RE = re.compile(r"(\d+)(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?(?:-([0-9A-Za-z.-]+))?")


def npm_lowest(spec, path):
    """(major, minor, patch, prerelease) of the first version in an npm
    range, x/* as 0; Refused when there is none (a dist-tag)."""
    m = NPM_LOW_RE.search(spec)
    if not m:
        raise Refused(f"{path}: {spec!r} has no version")
    nums = tuple(int(g) if g and g.isdigit() else 0 for g in m.group(1, 2, 3))
    return nums, m.group(4) or ""


def npm_not_lower(old, new, path, name):
    (on, op), (nn, np_) = npm_lowest(old, path), npm_lowest(new, path)
    if nn < on or (nn == on and _cmp_prerelease(np_, op) < 0):
        raise Refused(f"{path}: {name} goes down ({old} -> {new})")


def _no_dupes(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise Refused("duplicate JSON key")
    return dict(pairs)


def _load_json(text, what):
    try:
        return json.loads(text, object_pairs_hook=_no_dupes)
    except Refused:
        raise Refused(f"{what}: duplicate key")
    except (ValueError, TypeError):
        raise Refused(f"{what}: not JSON")


def check_package_json(base_text, head_text, path="package.json"):
    base, head = _load_json(base_text, path), _load_json(head_text, path)
    if not isinstance(base, dict) or not isinstance(head, dict):
        raise Refused(f"{path}: not an object")
    if set(base) != set(head):
        raise Refused(f"{path}: top-level keys changed")
    for key in base:
        if key not in DEP_SECTIONS:
            if base[key] != head[key]:
                raise Refused(f"{path}: {key} changed")
            continue
        b, h = base[key], head[key]
        if not isinstance(b, dict) or not isinstance(h, dict):
            raise Refused(f"{path}: {key} is not an object")
        if set(b) != set(h):
            raise Refused(f"{path}: {key} added or removed a package")
        for name in b:
            if b[name] == h[name]:
                continue
            if not isinstance(b[name], str) or not isinstance(h[name], str) or not VERSION_RE.match(h[name]):
                raise Refused(f"{path}: {key}.{name} is not a plain version")
            npm_not_lower(b[name], h[name], path, f"{key}.{name}")


def check_package_lock(head_text, path="package-lock.json"):
    lock = _load_json(head_text, path)
    if not isinstance(lock, dict):
        raise Refused(f"{path}: not an object")
    packages, deps = lock.get("packages"), lock.get("dependencies")
    if packages is None and deps is None:
        raise Refused(f"{path}: no packages")

    def entry_ok(name, e, key=None):
        """name: the lock key (a node_modules/... path) or, for v1, the
        nested path shown in messages with key the package's own name."""
        if not isinstance(e, dict):
            raise Refused(f"{path}: {name} is not an object")
        if e.get("link"):
            raise Refused(f"{path}: {name} is a link")
        pkg = e.get("name") if isinstance(e.get("name"), str) else (key or name.rsplit("node_modules/", 1)[-1])
        version, resolved, integrity = e.get("version"), e.get("resolved"), e.get("integrity")
        if not pkg or not isinstance(version, str) or not version:
            raise Refused(f"{path}: {name} has no name or version")
        want = f"{NPM_REGISTRY}{pkg}/-/{pkg.rsplit('/', 1)[-1]}-{version}.tgz"
        if resolved != want:
            raise Refused(f"{path}: {name} is not resolved from {want}")
        if not isinstance(integrity, str) or not integrity.startswith("sha512-"):
            raise Refused(f"{path}: {name} has no sha512 integrity")

    if packages is not None:
        if not isinstance(packages, dict):
            raise Refused(f"{path}: packages is not an object")
        for name, e in packages.items():
            if name == "":
                continue
            entry_ok(name, e)

    def walk(d, prefix):
        if not isinstance(d, dict):
            raise Refused(f"{path}: dependencies is not an object")
        for name, e in d.items():
            entry_ok(prefix + name, e, name)
            if "dependencies" in e:
                walk(e["dependencies"], prefix + name + "/")

    if deps is not None:
        walk(deps, "")


GO_ENV = {"GOTOOLCHAIN": "local", "GOWORK": "off", "GOPROXY": "off", "GOFLAGS": "", "GO111MODULE": "on"}


def go_binary():
    """The go to run: CFGMS_GO, else /usr/local/go/bin/go, else go on PATH,
    whose `go env GOVERSION` is go1.24 or later; Refused otherwise."""
    cand = os.environ.get("CFGMS_GO") or ("/usr/local/go/bin/go" if os.access("/usr/local/go/bin/go", os.X_OK)
                                          else shutil.which("go"))
    if not cand or not os.access(cand, os.X_OK):
        raise Refused("go.mod: no go binary")
    try:
        r = subprocess.run([cand, "env", "GOVERSION"], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, **GO_ENV))
    except (OSError, subprocess.SubprocessError):
        raise Refused("go.mod: go env failed")
    m = re.match(r"^go(\d+)\.(\d+)", r.stdout.strip()) if r.returncode == 0 else None
    if not m or (int(m.group(1)), int(m.group(2))) < MIN_GO:
        raise Refused(f"go.mod: {cand} is not go1.24 or later ({r.stdout.strip() or 'unknown'})")
    return cand


def go_mod_json(text):
    """`go mod edit -json` of text, from a scratch folder (no module around
    it, no toolchain switch, no network)."""
    go = go_binary()
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "x.mod")
        with open(f, "w") as fh:
            fh.write(text)
        env = dict(os.environ, **GO_ENV)
        try:
            r = subprocess.run([go, "mod", "edit", "-json", f], cwd=d, env=env,
                               capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            raise Refused("go.mod: go mod edit could not run")
        if r.returncode != 0:
            raise Refused("go.mod: go mod edit failed")
        try:
            return json.loads(r.stdout)
        except ValueError:
            raise Refused("go.mod: go mod edit gave no JSON")


GO_MOD_FREE_DIRECTIVES = ("require", "go", "toolchain")


def go_mod_other_lines(text):
    """Every directive line of a go.mod other than require, go and toolchain,
    comments dropped and spaces collapsed, in order, each with its directive.
    `go mod edit -json` of go 1.23 to 1.25 leaves godebug out (1.26 and later
    emit it), so this text view is compared too."""
    out, block = [], None
    for raw in text.splitlines():
        line = " ".join(raw.split("//", 1)[0].split())
        if not line:
            continue
        if block is not None:
            if line == ")":
                block = None
            else:
                out.append((block, line))
            continue
        word, _, rest = line.partition(" ")
        if rest == "(":
            block = word
            continue
        out.append((word, line))
    return [(d, l) for d, l in out if d not in GO_MOD_FREE_DIRECTIVES]


def check_go_mod(base_text, head_text, path="go.mod", parse=go_mod_json):
    base, head = parse(base_text), parse(head_text)
    if not isinstance(base, dict) or not isinstance(head, dict):
        raise Refused(f"{path}: not parsed")
    for key in set(base) | set(head):
        if key in GO_MOD_FREE:
            continue
        if base.get(key) != head.get(key):
            raise Refused(f"{path}: {key} changed")
    breq = {r.get("Path"): r.get("Version") for r in base.get("Require") or []}
    hreq = {r.get("Path"): r.get("Version") for r in head.get("Require") or []}
    if set(breq) != set(hreq) or len(hreq) != len(head.get("Require") or []):
        raise Refused(f"{path}: require adds or removes a module")
    for mod, old in breq.items():
        if cmp_go_version(hreq[mod], old) < 0:
            raise Refused(f"{path}: {mod} goes down ({old} -> {hreq[mod]})")
    for raw in head_text.splitlines():
        if "//" in raw and not re.fullmatch(r"\s*(?:require\s+)?[^\s\"]+\s+v[^\s/]+\s+// indirect\s*", raw):
            raise Refused(f"{path}: a comment other than // indirect")
    b, h = go_mod_other_lines(base_text), go_mod_other_lines(head_text)
    if b != h:
        changed = sorted({d for d, _ in set(b) ^ set(h)} or {"order"})
        raise Refused(f"{path}: {', '.join(changed)} lines changed")


def check_activity(events, ref, head):
    """The ref's push history (newest first) shows only Dependabot pushing,
    and its newest push put `head` there; Refused otherwise."""
    if not isinstance(events, list) or not events:
        raise Refused("push history unreadable or empty")
    for e in events:
        if not isinstance(e, dict) or e.get("ref") != ref:
            raise Refused("push history has an event of another ref")
        kind, actor = e.get("activity_type"), e.get("actor") or {}
        if kind in PUSH_TYPES:
            if actor.get("login") != DEPENDABOT_LOGIN or actor.get("id") != DEPENDABOT_ID:
                raise Refused(f"a {kind} on the branch by {actor.get('login')}, not Dependabot")
        elif kind != "branch_deletion":
            raise Refused(f"push history has a {kind} event")
    newest, oldest = events[0], events[-1]
    if newest.get("activity_type") not in PUSH_TYPES or newest.get("after") != head:
        raise Refused("the newest push did not put the head there")
    if oldest.get("activity_type") != "branch_creation":
        raise Refused("push history does not start at the branch creation (may be cut short)")
    for newer, older in zip(events, events[1:]):
        if older.get("activity_type") == "branch_deletion" and newer.get("activity_type") != "branch_creation":
            raise Refused("a push after a branch deletion without a new creation")
    # A whole, ordered chain: each event starts where the next older one
    # ended (a creation starts from nothing), and time never goes up down
    # the list, so no event is missing or out of order.
    when = []
    for e in events:
        if not SHA_RE.match(str(e.get("before") or "")) or not SHA_RE.match(str(e.get("after") or "")):
            raise Refused("a push history event without before and after commits")
        try:
            when.append(datetime.datetime.fromisoformat(str(e.get("timestamp")).replace("Z", "+00:00")))
        except ValueError:
            raise Refused("a push history event without a valid timestamp")
        if when[-1].tzinfo is None:
            raise Refused("a push history event without a valid timestamp")
        if e.get("activity_type") == "branch_creation" and e.get("before") != ZERO_SHA:
            raise Refused("a branch creation that does not start from nothing")
    for (newer, older), (t_new, t_old) in zip(zip(events, events[1:]), zip(when, when[1:])):
        if newer.get("before") != older.get("after"):
            raise Refused("push history is not one chain (an event is missing)")
        if t_new < t_old:
            raise Refused("push history is out of time order")


def gate(pr_num, expected_head=None, src=None, parse_go_mod=go_mod_json):
    """None when the PR passes; else raises Refused(reason)."""
    src = src or source()
    if not re.fullmatch(r"[1-9][0-9]*", str(pr_num)):
        raise Refused("bad PR number")
    if expected_head and not SHA_RE.match(expected_head):
        raise Refused("bad expected head")
    pr = src.pr(pr_num)
    if not isinstance(pr, dict):
        raise Refused("PR unreadable")
    user = pr.get("user") or {}
    if (user.get("login"), user.get("id"), user.get("type")) != (DEPENDABOT_LOGIN, DEPENDABOT_ID, "Bot"):
        raise Refused("author is not the Dependabot app")
    head_o, base_o = pr.get("head") or {}, pr.get("base") or {}
    if (head_o.get("repo") or {}).get("full_name") != REPO:
        raise Refused("head repository is not cfg-is/cfgms")
    if (base_o.get("repo") or {}).get("full_name") != REPO:
        raise Refused("base repository is not cfg-is/cfgms")
    if not str(head_o.get("ref") or "").startswith("dependabot/"):
        raise Refused("head branch is not dependabot/*")
    head, base = head_o.get("sha") or "", base_o.get("sha") or ""
    if not SHA_RE.match(head) or not SHA_RE.match(base):
        raise Refused("head or base unreadable")
    if expected_head and head != expected_head:
        raise Refused("head moved")

    # pushes: only Dependabot ever pushed this branch, and its last push is the head
    ref = "refs/heads/" + str(head_o.get("ref"))
    check_activity(src.activity(ref), ref, head)

    # commits: whole list, all from Dependabot through web-flow, verified
    n_commits = pr.get("commits")
    commits = src.commits(pr_num)
    if not isinstance(n_commits, int) or not 1 <= n_commits <= MAX_COMMITS:
        raise Refused("commit count unreadable or over 250")
    if not isinstance(commits, list) or len(commits) != n_commits:
        raise Refused("commit list is not whole")
    for c in commits:
        if not isinstance(c, dict):
            raise Refused("commit unreadable")
        if (c.get("author") or {}).get("id") != DEPENDABOT_ID:
            raise Refused("a commit author is not Dependabot")
        if (c.get("committer") or {}).get("id") != WEB_FLOW_ID:
            raise Refused("a commit committer is not web-flow")
        if ((c.get("commit") or {}).get("verification") or {}).get("verified") is not True:
            raise Refused("a commit is not verified")

    # files: whole list, modified manifests only
    n_files = pr.get("changed_files")
    files = src.files(pr_num)
    if not isinstance(n_files, int) or not 1 <= n_files <= MAX_FILES:
        raise Refused("changed_files unreadable or over 3000")
    if not isinstance(files, list) or len(files) != n_files:
        raise Refused("file list is not whole")
    paths = []
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("filename"), str):
            raise Refused("file row unreadable")
        if f.get("status") != "modified":
            raise Refused(f"{f.get('filename')}: status {f.get('status')}, only modified")
        name = f["filename"]
        parts = name.split("/")
        if name.startswith("/") or any(p in ("", ".", "..") for p in parts):
            raise Refused(f"{name}: not a plain path")
        if parts[-1] not in no_story_class.DEPENDENCY_BASENAMES:
            raise Refused(f"{name}: not a dependency manifest")
        paths.append(name)

    # content: merge base vs head
    mb = src.merge_base(base, head)
    if not isinstance(mb, str) or not SHA_RE.match(mb):
        raise Refused("merge base unreadable")
    for name in paths:
        basename = name.rsplit("/", 1)[-1]
        at_head = src.content(name, head)
        if at_head is None:
            raise Refused(f"{name}: unreadable at the head")
        if at_head[0] != "file":
            raise Refused(f"{name}: a {at_head[0]} at the head, not a regular file")
        if basename == "go.sum":
            continue
        if not isinstance(at_head[1], str):
            raise Refused(f"{name}: unreadable at the head")
        if basename == "package-lock.json":
            check_package_lock(at_head[1], name)
            continue
        at_base = src.content(name, mb)
        if at_base is None or at_base[0] != "file" or not isinstance(at_base[1], str):
            raise Refused(f"{name}: unreadable at the merge base")
        if basename == "package.json":
            check_package_json(at_base[1], at_head[1], name)
        else:  # go.mod
            check_go_mod(at_base[1], at_head[1], name, parse_go_mod)

    # the head did not move while all this was read
    after = src.pr_after(pr_num)
    if not isinstance(after, dict) or ((after.get("head") or {}).get("sha")) != head:
        raise Refused("head moved while the PR was read")
    return None


def main():
    if len(sys.argv) not in (3, 4) or sys.argv[1] != "check":
        print("usage: dependabot_gate.py check <pr> [<expected head sha>]", file=sys.stderr)
        sys.exit(2)
    try:
        gate(sys.argv[2], sys.argv[3] if len(sys.argv) == 4 and sys.argv[3] else None)
    except Refused as e:
        print(f"refused: {e}")
        sys.exit(1)
    except Exception as e:  # fail closed on anything unexpected
        print(f"refused: error {type(e).__name__}")
        sys.exit(1)
    print("ok")


if __name__ == "__main__":
    main()
