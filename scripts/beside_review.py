#!/usr/bin/env python3
"""A reviewer on another model provider that runs beside the Claude reviewer.

  agent-dispatch.sh beside-review <PR> --role acceptance-review \\
      --provider ollama --model <model> [--head <sha>] [--role-prompt <file>]

CLAUDE'S VERDICT DECIDES. The result of this command is only RECORDED on this
host, in a file. Nothing goes to GitHub, nothing is enqueued, no label is set,
no project field is changed, and no merge step reads these files. A failed or
slow run changes nothing else.

What it does, in order:
  1. refuses a private item (before it collects anything) and anything it
     cannot decide to be public;
  2. the HOST collects the input with its own credentials: the diff (merge
     base to head), the PR's claim text, the acceptance criteria of its issue,
     the state of the checks, and the whole source at the head as a snapshot
     with no .git;
  3. takes one of the provider's slots on this host (ollama 3, agy 1, codex 1);
  4. starts one container with no GitHub token, no lease, no Claude
     credential and no git folder, the snapshot and the input read-only, one
     writable folder, and network only to the provider's hosts
     (devcontainer/scripts/verdict-entrypoint.sh);
  5. checks the answer with the strict contract (verdict_contract.py). No
     answer, bad JSON, a wrong head, a finding that names no file of the
     snapshot, or a time-out is NO_VERDICT with the reason, never PASS;
  6. writes one record file under
     ~/.local/state/cfgms/review-verdicts/beside/<pr>/<head>/<run>.json
     (mode 700 folders, mode 600 file; one file per run, so three runs of the
     same head stay apart) and prints one line:
        BESIDE_VERDICT:<pr>:<head>:<PASS|FAIL|NO_VERDICT[:reason]> <path>

Exit codes: 0 a record was written (whatever the verdict), 2 bad usage,
3 refused (BESIDE_REFUSED:<pr>:<reason>, nothing collected, nothing written).
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import signal
import shutil
import stat
import subprocess
import sys
import tarfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import beside_config  # noqa: E402
import beside_config as bc  # noqa: E402
import beside_usage as bu  # noqa: E402
import verdict_contract as vc  # noqa: E402
import beside_proxy  # noqa: E402

REPO = "cfg-is/cfgms"
ROLE_AGENTS = {"acceptance-review": "acceptance-reviewer"}
PROVIDERS = ("ollama", "agy", "codex")
# requests at one time on this host, for each provider
# agy has ONE slot on purpose: the quota (percent left) is read before a start, and starts that come at one moment
# would all read the same percent. One slot at a time makes each start see the use of the one before it.
PROVIDER_SLOTS = {"ollama": 3, "agy": 1, "codex": 1}
PR_RE = re.compile(r"[1-9][0-9]{0,8}")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,80}")
PRIVATE_RANGE = (900000000, 999999998)
MAX_DIFF = 8 << 20
MAX_TEXT = 100000
MAX_UNPACKED = 1500 << 20
MAX_FILES = 300000
MAX_ANSWER_BYTES = 1 << 20
# 45 minutes: a deep review (every changed file read in the source, callers, tests)
# took 3 to 5 times the old 40-turn runs, which ended at 165 to 1070 s.
DEFAULT_TIMEOUT = 2700
CLOSING_RE = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+#([1-9][0-9]{0,8})\b", re.IGNORECASE)
EPIC_SLICE_RE = re.compile(r"feature/epic-([1-9][0-9]{0,8})-slice-[1-9][0-9]*")
TITLE_ISSUE_RE = re.compile(r"\(Issue #([1-9][0-9]{0,8})\)")


class Refused(Exception):
    """The item is private, or could not be shown to be public."""


class NoVerdict(Exception):
    """A run that ends without a checked answer; the reason is a short token.
    `rejected` is the refused answer (verdict and findings) when the model gave one
    that the contract refuses for being contradictory, so a replay can count it."""
    rejected = None


def state_dir():
    base = os.environ.get("CFGMS_BESIDE_STATE_DIR")
    if base:
        return base
    xdg = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(xdg, "cfgms", "review-verdicts", "beside")


def private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


# --------------------------------------------------------------------------
# gh, with the host's own credentials. Nothing is ever posted: GET only.
# --------------------------------------------------------------------------
def gh_get(endpoint, accept=None, out_file=None, timeout=300, jq=None):
    cmd = ["gh", "api"]
    if jq:
        cmd += ["--paginate", "--jq", jq]
    if accept:
        cmd += ["-H", f"Accept: {accept}"]
    cmd.append(endpoint)
    try:
        if out_file:
            with open(out_file, "wb") as fh:
                p = subprocess.run(cmd, stdout=fh, stderr=subprocess.DEVNULL, timeout=timeout)
            return b"" if p.returncode == 0 else None
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def gh_json(endpoint):
    raw = gh_get(endpoint)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Private items
# --------------------------------------------------------------------------
def has_private_marker(text):
    """Uses lib/private-marker.py, the one place that holds the marker pattern.
    Returns True/False, or None when it cannot be told (callers refuse)."""
    tool = os.path.join(HERE, "lib", "private-marker.py")
    try:
        p = subprocess.run([sys.executable, "-I", tool, "check", "-"], input=text.encode("utf-8", "replace"),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode == 0:
        return False
    if p.returncode == 3:
        return True
    return None


def keyed_in_space(branch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("keyed_branch", os.path.join(HERE, "keyed_branch.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.in_space(branch)


def linked_issues(pull):
    nums = []
    for m in CLOSING_RE.finditer(pull.get("body") or ""):
        nums.append(int(m.group(1)))
    for m in TITLE_ISSUE_RE.finditer(pull.get("title") or ""):
        nums.append(int(m.group(1)))
    out = []
    for n in nums:
        if n not in out:
            out.append(n)
    return out[:5]


def decide_public(pr):
    """Return (pull, [(issue_number, issue_dict)]) for a public item.

    Raises Refused(reason) for a private item or one that cannot be decided.
    Only the pull request and its linked issues are read here; no diff, no
    snapshot, no other input is collected before this returns."""
    n = int(pr)
    if PRIVATE_RANGE[0] <= n <= PRIVATE_RANGE[1]:
        raise Refused("private_range")
    pull = gh_json(f"repos/{REPO}/pulls/{n}")
    if not isinstance(pull, dict) or not isinstance(pull.get("head"), dict) or not isinstance(pull.get("base"), dict):
        raise Refused("private_check_undecidable")
    branch = pull["head"].get("ref")
    if not isinstance(branch, str) or not branch:
        raise Refused("private_check_undecidable")
    if keyed_in_space(branch):
        raise Refused("private_branch")
    # A `feature/item-<ID>-agent` branch is the branch of a project item. An
    # item that is a private draft has no issue and a neutral text, so nothing
    # in the PR can show that it is private: every such branch is refused.
    if "feature/item-" in branch.lower():
        raise Refused("item_branch")
    nums = linked_issues(pull)
    # a slice of an owner-run epic reads the epic issue (public: it has a number)
    em = EPIC_SLICE_RE.fullmatch(branch)
    if em and int(em.group(1)) not in nums:
        nums.append(int(em.group(1)))
    # no issue at all: the PR cannot be shown to belong to a public item
    if not nums:
        raise Refused("no_linked_issue")
    texts = [str(pull.get("title") or ""), str(pull.get("body") or "")]
    issues = []
    for num in nums:
        issue = gh_json(f"repos/{REPO}/issues/{num}")
        if not isinstance(issue, dict):
            raise Refused("private_check_undecidable")
        issues.append((num, issue))
        texts += [str(issue.get("title") or ""), str(issue.get("body") or "")]
    for t in texts:
        marked = has_private_marker(t)
        if marked is None:
            raise Refused("private_check_undecidable")
        if marked:
            raise Refused("private_marker")
    return pull, issues


# --------------------------------------------------------------------------
# Collecting the input (host side, before the container exists)
# --------------------------------------------------------------------------
# Files and folders that a command-line agent may LOAD as settings, tools or
# instructions (an MCP server, allowed tools, a prompt). For agy and Codex the
# snapshot leaves them out, in every folder; the model is told when the PR
# changes one of them (input/omitted.md).
OMIT_DIRS = (".gemini", ".agents", ".agent", ".codex", ".claude")
OMIT_FILES = (".mcp.json", "GEMINI.md", "AGENTS.md", "CLAUDE.md")
_OMIT_DIRS_L = {d.lower() for d in OMIT_DIRS}
_OMIT_FILES_L = {f.lower() for f in OMIT_FILES}


def omitted_rel(rel):
    return any(p.lower() in _OMIT_DIRS_L for p in rel) or rel[-1].lower() in _OMIT_FILES_L


def unpack_snapshot(tar_path, dest, omitted=None):
    """Unpack the GitHub tarball without its top folder: regular files and
    folders only, no link, no device, no path outside `dest`. When `omitted`
    is a list, the agent-settings files (OMIT_DIRS, OMIT_FILES) are left out
    and their paths are added to it."""
    total = count = 0
    with tarfile.open(tar_path, "r:*") as tf:
        for m in tf:
            parts = [p for p in m.name.split("/") if p not in ("", ".")]
            if len(parts) < 2 and not m.isdir():
                continue
            rel = parts[1:]
            if not rel or ".." in parts or m.name.startswith("/"):
                continue
            if not (m.isfile() or m.isdir()):
                continue
            if any(p == ".git" for p in rel):
                continue
            if omitted is not None and omitted_rel(rel):
                if m.isfile():
                    omitted.append("/".join(rel))
                continue
            target = os.path.join(dest, *rel)
            if m.isdir():
                os.makedirs(target, mode=0o755, exist_ok=True)
                continue
            total += m.size
            count += 1
            if total > MAX_UNPACKED or count > MAX_FILES:
                raise NoVerdict("snapshot_too_big")
            os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
            src = tf.extractfile(m)
            if src is None:
                continue
            with open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(target, 0o644)
    if count == 0:
        raise NoVerdict("snapshot_empty")


def head_is_of_pr(pr, head, api_head):
    """True when `head` is the PR's head or one of its commits as GitHub lists
    them; False when that cannot be shown (a force-pushed old head, a list GitHub
    does not give). The record says which (`head_checked`)."""
    if head == api_head:
        return True
    raw = gh_get(f"repos/{REPO}/pulls/{pr}/commits?per_page=100", jq=".[].sha")
    if raw is None:
        return False
    return head in raw.decode("utf-8", "replace").split()


def strip_frontmatter(text):
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5:]
    return text


def collect(pull, issues, head, role, role_prompt, work, provider=None):
    """Write everything the container may read. Returns (snapshot_dir, input_dir).
    Raises NoVerdict(reason) when a part cannot be collected."""
    inp = os.path.join(work, "input")
    snap = os.path.join(work, "snapshot")
    out = os.path.join(work, "out")
    for d in (work, inp, snap, out):
        os.makedirs(d, mode=0o755, exist_ok=True)
    os.chmod(work, 0o755)  # the container user is the host user (keep-id); the folder is under a 700 parent

    base = pull["base"].get("sha")
    if not isinstance(base, str) or not vc.HEAD_RE.fullmatch(base):
        raise NoVerdict("input_base_unknown")
    mb = gh_get(f"repos/{REPO}/compare/{base}...{head}?per_page=1")
    try:
        merge_base = json.loads((mb or b"").decode("utf-8"))["merge_base_commit"]["sha"]
    except (ValueError, KeyError, TypeError):
        merge_base = None
    if not isinstance(merge_base, str) or not vc.HEAD_RE.fullmatch(merge_base):
        raise NoVerdict("input_merge_base_unavailable")
    diff = gh_get(f"repos/{REPO}/compare/{merge_base}...{head}", accept="application/vnd.github.v3.diff")
    if not diff:
        raise NoVerdict("input_diff_unavailable")
    if len(diff) > MAX_DIFF:
        diff = diff[:MAX_DIFF] + b"\n... (diff cut)\n"
    with open(os.path.join(inp, "pr.diff"), "wb") as fh:
        fh.write(diff)

    claim = f"# {pull.get('title') or ''}\n\n{pull.get('body') or ''}\n"
    with open(os.path.join(inp, "claim.md"), "w", encoding="utf-8") as fh:
        fh.write(claim[:MAX_TEXT])

    if issues:
        crit = "\n\n".join(f"# Issue #{n}: {i.get('title') or ''}\n\n{i.get('body') or ''}" for n, i in issues)
    else:
        crit = "(the PR has no linked issue)"
    with open(os.path.join(inp, "criteria.md"), "w", encoding="utf-8") as fh:
        fh.write(crit[:MAX_TEXT])

    cr = gh_json(f"repos/{REPO}/commits/{head}/check-runs?per_page=100")
    if not isinstance(cr, dict) or not isinstance(cr.get("check_runs"), list):
        raise NoVerdict("input_checks_unavailable")
    checks = [{"name": str(c.get("name")), "status": c.get("status"), "conclusion": c.get("conclusion")}
              for c in cr["check_runs"] if isinstance(c, dict)]
    with open(os.path.join(inp, "checks.json"), "w", encoding="utf-8") as fh:
        json.dump({"head_sha": head, "checks": checks}, fh)

    try:
        with open(role_prompt, encoding="utf-8") as fh:
            role_text = strip_frontmatter(fh.read())
    except OSError:
        raise NoVerdict("input_role_prompt_unreadable")
    with open(os.path.join(inp, "role.md"), "w", encoding="utf-8") as fh:
        fh.write(role_text)

    tar_path = os.path.join(work, "snapshot.tar.gz")
    if gh_get(f"repos/{REPO}/tarball/{head}", out_file=tar_path, timeout=900) is None:
        raise NoVerdict("input_snapshot_unavailable")
    try:
        omitted = [] if provider in ("agy", "codex") else None
        unpack_snapshot(tar_path, snap, omitted)
        if omitted:
            diff_text = diff.decode("utf-8", "replace")
            touched = sorted(x for x in omitted if x in diff_text)
            if touched:
                with open(os.path.join(inp, "omitted.md"), "w", encoding="utf-8") as fh:
                    fh.write("This PR changes files that were LEFT OUT of the source you can read, because a tool "
                             "could load them as settings or instructions: " + ", ".join(touched[:40])
                             + ". Their changes are in the diff only.\n")
    except (tarfile.TarError, OSError, EOFError):
        raise NoVerdict("input_snapshot_bad")
    finally:
        try:
            os.unlink(tar_path)
        except OSError:
            pass
    return snap, inp, out


# --------------------------------------------------------------------------
# At most N provider requests at one time on this host
# --------------------------------------------------------------------------
def podman_bin():
    return os.environ.get("CFGMS_BESIDE_PODMAN", "podman")


def podman_env():
    return {k: os.environ[k] for k in ("PATH", "HOME", "XDG_RUNTIME_DIR", "USER", "LANG") if k in os.environ}


def state_label(base):
    """A short hash of the state folder: containers of another state folder
    (another test, another user setting) are never ours to count or remove."""
    return hashlib.sha256(os.path.realpath(base).encode()).hexdigest()[:12]


def beside_containers(base, all_states=False, provider=None):
    """Names of the containers this command started for this state folder
    (labels cfg-beside=true and cfg-beside-state=<hash>); None when podman
    cannot be asked."""
    cmd = [podman_bin(), "ps"] + (["-a"] if all_states else []) + [
        "--filter", "label=cfg-beside=true", "--filter", f"label=cfg-beside-state={state_label(base)}"] + (
        ["--filter", f"label=cfg-beside-provider={provider}"] if provider else []) + ["--format", "{{.Names}}"]
    try:
        p = subprocess.run(cmd, env=podman_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        return None
    return [x for x in p.stdout.decode("utf-8", "replace").split() if x.startswith("cfg-beside-")]


def slot_count(provider):
    """The slots of a provider: CFGMS_BESIDE_SLOTS_<PROVIDER> may lower them (to 1 at least), never raise them."""
    top = PROVIDER_SLOTS[provider]
    try:
        return min(top, max(1, int(os.environ.get(f"CFGMS_BESIDE_SLOTS_{provider.upper()}", str(top)))))
    except ValueError:
        return top


def acquire_slot(base, provider):
    """One of N slots (a lock file each, held until this process ends). A slot
    also stays taken while a labelled container of an earlier run still lives
    (a run that was killed): the running count is checked after the lock."""
    if os.environ.get("CFGMS_BESIDE_SLOTS"):
        print("beside: CFGMS_BESIDE_SLOTS is ignored; set CFGMS_BESIDE_SLOTS_<PROVIDER> (OLLAMA, AGY, CODEX)", file=sys.stderr)
    n = slot_count(provider)
    wait = float(os.environ.get("CFGMS_BESIDE_SLOT_WAIT_SECONDS", "1800"))
    slots = os.path.join(base, ".slots")
    private_dir(slots)
    deadline = time.monotonic() + wait
    podman_down = False
    while True:
        for i in range(n):
            fd = os.open(os.path.join(slots, f"{provider}.{i}"), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                continue
            # Taken slots: every held lock counts, also the one of a run whose
            # container has not started yet; and every container no live run owns
            # (a run that was killed). When podman cannot be asked, wait.
            orphans = orphan_containers(base, provider)
            if orphans is not None and held_slots(slots, provider, n) + len(orphans) <= n:
                return fd
            os.close(fd)
            podman_down = orphans is None
            break
        if time.monotonic() > deadline:
            raise NoVerdict("podman_unavailable" if podman_down else "no_slot")
        time.sleep(2)


def held_slots(slots, provider, n):
    """How many of the n slot locks are held now (by any process, this one too)."""
    held = 0
    for i in range(n):
        fd = os.open(os.path.join(slots, f"{provider}.{i}"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            held += 1
        finally:
            os.close(fd)
    return held


def live_container_names(base):
    """Containers named by the work folders of runs that are alive."""
    root = os.path.join(base, ".work")
    live = set()
    try:
        entries = os.listdir(root)
    except OSError:
        return live
    for e in entries:
        path = os.path.join(root, e)
        if os.path.isdir(path) and not os.path.islink(path) and work_is_live(path):
            try:
                with open(os.path.join(path, ".container")) as fh:
                    live.add(fh.read().strip())
            except OSError:
                pass
    return live


def orphan_containers(base, provider=None):
    """Containers of this state folder that no live run owns; None when podman
    cannot be asked. (Listed first, then the folders are read: a run that starts
    in between has its folder, but its container is not in the list.)"""
    names = beside_containers(base, all_states=True, provider=provider)
    if names is None:
        return None
    live = live_container_names(base)
    return [x for x in names if x not in live]


process_start = bu.process_start


def mark_work(work, container=None):
    """Who owns a work folder, and which container it started."""
    with open(os.path.join(work, ".pid"), "w") as fh:
        json.dump({"pid": os.getpid(), "start": process_start(os.getpid())}, fh)
    if container:
        with open(os.path.join(work, ".container"), "w") as fh:
            fh.write(container)


def work_is_live(path):
    try:
        with open(os.path.join(path, ".pid")) as fh:
            info = json.load(fh)
        return info["start"] is not None and process_start(info["pid"]) == info["start"]
    except (OSError, ValueError, KeyError, TypeError):
        # no owner written yet: a folder that is only just made is live
        try:
            return time.time() - os.stat(path).st_mtime < 120
        except OSError:
            return False


def remove_container(name):
    if not re.fullmatch(r"cfg-beside-[0-9]+-[0-9a-f]{8}-[0-9a-f]{6}", name or ""):
        return
    subprocess.run([podman_bin(), "rm", "-f", name], env=podman_env(), stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=False)


def strip_work(path):
    """Remove everything of a work folder (the key copy among it) but the marks of the run and its
    out folder: the use inside cannot be read, so the folder stays and the next start says budget_unknown."""
    try:
        names = os.listdir(path)
    except OSError:
        return
    for n in names:
        if n in (".run", ".pid", ".container", "out", bu.PROXY_USE):
            continue
        full = os.path.join(path, n)
        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full, ignore_errors=True)
        else:
            try:
                os.unlink(full)
            except OSError:
                pass


def sweep_work(base):
    """At each start: remove the containers and the work folders (with the key copy) of runs whose process is
    gone, then settle their use. The order matters for the money: the container first (it can no longer spend),
    then its last use is counted, then the reservation is released. A reservation stays while its container may
    still live, and when podman cannot be asked. Returns True when every dead run is settled."""
    root = os.path.join(base, ".work")
    live = set()
    # List the containers FIRST, then read the folders. A run that starts in
    # between has its folder (with .container written before its start) but is
    # not in the list, so it is never removed; the other order could remove it.
    listed = beside_containers(base, all_states=True)
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        entries = []
    dead = []
    for e in entries:
        path = os.path.join(root, e)
        if not os.path.isdir(path) or os.path.islink(path):
            continue
        name = None
        try:
            with open(os.path.join(path, ".container")) as fh:
                name = fh.read().strip()
        except OSError:
            pass
        if work_is_live(path):
            if name:
                live.add(name)
            continue
        if name:
            remove_container(name)
        dead.append(path)
    for name in listed or []:
        if name not in live:
            remove_container(name)
    still = beside_containers(base, all_states=True)  # who is left after the removals; None: cannot be told

    def gone(info):
        try:
            with open(os.path.join(info["work"], ".container")) as fh:
                name = fh.read().strip()
        except OSError:
            return True  # no container was ever started
        return not name or (still is not None and name not in still)
    # the use of the runs that were killed goes into the sums, when their container is gone; when a use cannot be
    # read, or a container may still live, the run file (its reservation) stays and so does the folder, without the key copy
    try:
        bu.settle_dead(bu.usage_root(), gone=gone)
        settled = not [1 for _, info in bu.run_files(bu.usage_root()) if not bu.is_live(info)]
    except bu.Unknown:
        settled = False
    for path in dead:
        if settled:
            shutil.rmtree(path, ignore_errors=True)
        else:
            strip_work(path)
    return settled


# --------------------------------------------------------------------------
# The provider's credential and the container
# --------------------------------------------------------------------------
def ollama_key_dir():
    override = os.environ.get("CFGMS_BESIDE_OLLAMA_KEY_DIR")
    if override:
        return override
    try:
        p = subprocess.run(["systemctl", "show", "-p", "LoadState", "--value", "ollama.service"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, text=True)
        if p.stdout.strip() == "loaded":
            u = subprocess.run(["systemctl", "show", "-p", "User", "--value", "ollama.service"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, text=True)
            user = u.stdout.strip() or "root"
            return os.path.join(pwd.getpwnam(user).pw_dir, ".ollama")
    except (OSError, subprocess.TimeoutExpired, KeyError):
        pass
    return os.path.join(os.path.expanduser("~"), ".ollama")


def ollama_mounts(provider, tooling, work):
    """(extra podman args, error-token). The provider's credential and hosts.

    The ollama key pair belongs to the service account (owner and group
    `ollama`, mode 640) and this user reads it through that group. In a
    rootless container that owner and group are not mapped: measured with
    `podman run --userns=keep-id:uid=1000,gid=1000 --group-add <gid>` the key
    shows as 65534:65534 mode 640, and `--group-add` names a gid inside the
    container, not the host gid, so the agent user cannot read the original.
    The pair is therefore copied into a mode-700 folder of this run's work
    folder, owned by this user (which is `agent` inside the container), and
    mounted read-only. The copy is removed when the run ends, when this
    process gets SIGTERM, SIGINT or SIGHUP, and by the sweep at the next
    start when this process was killed outright."""
    kd = ollama_key_dir()
    priv, pub = os.path.join(kd, "id_ed25519"), os.path.join(kd, "id_ed25519.pub")
    if not (os.path.isfile(priv) and os.path.isfile(pub)):
        return None, "credential_unavailable"
    kdir = os.path.join(work, "provider-key")
    try:
        os.makedirs(kdir, mode=0o700, exist_ok=True)
        os.chmod(kdir, 0o700)
        for src, name in ((priv, "id_ed25519"), (pub, "id_ed25519.pub")):
            dst = os.path.join(kdir, name)
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out, open(src, "rb") as fh:
                out.write(fh.read(65536))
    except OSError:
        return None, "credential_unreadable"
    args = ["-v", f"{kdir}/id_ed25519:/home/agent/.ollama/id_ed25519:ro",
            "-v", f"{kdir}/id_ed25519.pub:/home/agent/.ollama/id_ed25519.pub:ro",
            "-v", f"{tooling}/devcontainer/dnsmasq-allowlist.d/ollama.conf:/etc/cfgms-egress/verdict.d/ollama.conf:ro"]
    return args, None


# --------------------------------------------------------------------------
# agy: NO real token in the container
# --------------------------------------------------------------------------
# The agy login asks for the scope cloud-platform and agy runs its own tools
# over text written by others (its file tool can read outside its workspace),
# so a real token in the container could open the user's cloud projects. The
# container therefore gets dummy login files and NO network; a proxy on this
# host (beside_proxy.py, a child of this process) holds the real login:
#   - it reads the real access token from the user's own login file at the
#     start of each request, so the user's own agy can renew it. This code
#     NEVER writes to the login files (the host files are only read);
#   - it forwards only to the one model host, only a short list of request
#     paths, over verified TLS, with a CA made for this run (the key stays on
#     the host and goes with the work folder);
#   - it keeps counters only, never a header or a body (the record's `proxy`).
# Only an agy run gets a proxy: it is started inside agy_mounts, which only
# run_container calls, after the item was shown to be public and its input
# was collected.
# Codex is NOT released: it would need the same design, and it cannot be
# tested without a subscription. A real run ends provider_not_released; there
# is no switch in the environment.
DUMMY = "removed-by-beside-review"
CREDENTIAL_SECRETS = []  # values the answer files and the tail must never hold (plain check)
AGY_TOKEN_REL = os.path.join(".gemini", "antigravity-cli", "antigravity-oauth-token-unified")
AGY_SCOPE_REL = os.path.join(".config", "antigravity", "credential-user-scope")
MIN_SECRET_LEN = 16
PROXY = {"proc": None, "stats": None}
PROXY_TRACE = None


def _json_walk(node, visit):
    """Calls visit(key, value) for each string value, at any depth."""
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(v, str):
                visit(k, v)
            else:
                _json_walk(v, visit)
    elif isinstance(node, list):
        for v in node:
            _json_walk(v, visit)


def _private_copy(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)


def _private_dirs(*paths):
    for d in paths:
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)


def agy_login_home():
    """The home of the account that runs this program (no variable names another one; a test patches this)."""
    return pwd.getpwuid(os.getuid()).pw_dir


def agy_binary():
    found = shutil.which("agy")   # no variable names another command; a test patches this function
    return os.path.realpath(found) if found else None


def load_login_json(path):
    try:
        with open(path, "rb") as fh:
            raw = fh.read(1 << 20)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def seconds_left(expiry):
    """Seconds until an RFC 3339 time (the fraction may have nine digits); None when unreadable."""
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", expiry or "")
    if not m:
        return None
    frac = (m.group(2) or "0")[:6].ljust(6, "0")
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        when = datetime.datetime.fromisoformat(f"{m.group(1)}.{frac}{tz}")
    except ValueError:
        return None
    return (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds()


def agy_token(home):
    data = load_login_json(os.path.join(home, AGY_TOKEN_REL))
    tok = data.get("token") if data else None
    if not isinstance(tok, dict) or not isinstance(tok.get("access_token"), str) or not tok["access_token"]:
        return None
    return data


def ensure_agy_login_lasts(home, need_seconds=None):
    """The host login must give a token now (the proxy asks again for each
    request). beside_proxy.ensure_token renews it through agy's own `usage`
    call when it has run out, with a small environment; see there for what that
    touches. Returns an error token or None."""
    data = agy_token(home)
    if data is None:
        return "credential_unavailable"
    binp = agy_binary()
    if not binp:
        return "cli_unavailable"
    login = os.path.join(home, AGY_TOKEN_REL)
    return None if beside_proxy.ensure_token(login, binp, home) else "login_expiring"


def stop_proxy():
    proc = PROXY["proc"]
    PROXY["proc"] = None
    if proc is not None:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass


def proxy_stats():
    """The counters of the proxy (counts and paths, no header, no body), or None."""
    path = PROXY["stats"]
    raw = read_small(path) if path else None
    try:
        obj = json.loads(raw.decode("utf-8")) if raw else None
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def start_proxy(work, login_file, model=None):
    """Start the proxy as a child; returns (socket dir, ca.pem path) or an error token."""
    pdir = os.path.join(work, "proxy")      # host only: CA key, server key, stats
    sdir = os.path.join(work, "sock")       # mounted: the socket
    _private_dirs(pdir)
    os.makedirs(sdir, mode=0o755, exist_ok=True)
    os.chmod(sdir, 0o755)
    tool = os.path.join(HERE, "beside_proxy.py")
    try:
        subprocess.run([sys.executable, "-I", tool, "make-ca", pdir], check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return "proxy_start_failed"
    sock = os.path.join(sdir, "p.sock")
    PROXY["stats"] = os.path.join(pdir, "stats.json")
    if PROXY_TRACE:  # a test sets this module value: one line for each proxy start
        with open(PROXY_TRACE, "a") as fh:
            fh.write("start\n")
    try:
        PROXY["proc"] = subprocess.Popen(
            [sys.executable, "-I", tool, "serve", "--socket", sock, "--cert", os.path.join(pdir, "server.pem"),
             "--key", os.path.join(pdir, "server.key"), "--login", login_file, "--stats", PROXY["stats"],
             "--agy-bin", agy_binary() or "", "--agy-home", agy_login_home(), "--model", model or "",
             "--use", os.path.join(work, bu.PROXY_USE),
             "--max-calls", str(max(0, BUDGET[0])), "--max-tokens", str(max(0, BUDGET[1]))],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    except OSError:
        return "proxy_start_failed"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not os.path.exists(sock):
        if PROXY["proc"].poll() is not None:
            return "proxy_start_failed"
        time.sleep(0.05)
    if not os.path.exists(sock):
        return "proxy_start_failed"
    return None


def agy_mounts(tooling, work, timeout, model=None):
    home = agy_login_home()
    binp = agy_binary()
    if not binp or not os.path.isfile(binp):
        return None, "cli_unavailable"
    bad = ensure_agy_login_lasts(home)
    if bad:
        return None, bad
    real = agy_token(home)
    # the real token values are held in memory only for the plain output check
    CREDENTIAL_SECRETS[:] = [v for k, v in real["token"].items()
                             if isinstance(v, str) and len(v) >= MIN_SECRET_LEN and k.endswith("token")]
    # dummy login: the same shape, nothing real, an expiry that does not make agy renew
    fake = json.loads(json.dumps(real))
    when = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=6)
    fake["token"] = {"access_token": DUMMY + "-access", "token_type": "Bearer", "refresh_token": DUMMY + "-refresh",
                     "expiry": when.strftime("%Y-%m-%dT%H:%M:%S.000000000+00:00")}
    if "id_token_email" in fake:
        fake["id_token_email"] = "user@example.com"
    ah = os.path.join(work, "agy-home")
    cli_dir = os.path.join(ah, ".gemini", "antigravity-cli")
    cfg_dir = os.path.join(ah, ".config", "antigravity")
    try:
        _private_dirs(ah, os.path.join(ah, ".gemini"), cli_dir, os.path.join(ah, ".config"), cfg_dir)
        _private_copy(os.path.join(cli_dir, "antigravity-oauth-token-unified"), json.dumps(fake).encode("utf-8"))
        _private_copy(os.path.join(cli_dir, "antigravity-oauth-token-unified-session"), b"")
        scope = os.path.join(home, AGY_SCOPE_REL)
        if os.path.isfile(scope):
            with open(scope, "rb") as fh:
                _private_copy(os.path.join(cfg_dir, "credential-user-scope"), fh.read(4096))
    except OSError:
        return None, "credential_unreadable"
    err = start_proxy(work, os.path.join(home, AGY_TOKEN_REL), model)
    if err:
        return None, err
    host = "daily-cloudcode-pa.googleapis.com"
    return ["--network=none", "--add-host", f"{host}:127.0.0.1",
            "-v", f"{ah}:/home/agent/agy-home", "-v", f"{binp}:/usr/local/bin/agy:ro",
            "-v", f"{os.path.join(work, 'sock')}:/proxy",
            "-v", f"{os.path.join(work, 'proxy', 'ca.pem')}:/etc/cfgms-ca/ca.pem:ro",
            "-v", f"{tooling}/devcontainer/scripts/verdict_forward.py:/opt/verdict/verdict_forward.py:ro",
            "-e", "CFGMS_VERDICT_AGY_HOME=/home/agent/agy-home", "-e", "CFGMS_VERDICT_CA=/etc/cfgms-ca/ca.pem",
            "-e", "CFGMS_VERDICT_PROXY_SOCKET=/proxy/p.sock"], None


def agy_check():
    """(may start, why not) for agy: the quota question (bu.agy_quota) on the host. The proxy asks it again
    during the run. Anything unreadable is no start."""
    binp = agy_binary()
    if not binp or not os.path.isfile(binp):
        return True, ""   # no command to ask: agy_mounts ends the run with cli_unavailable before anything starts
    return bu.agy_quota(binp, agy_login_home())


bu.PROVIDER_CHECKS["agy"] = agy_check


def provider_mounts(provider, tooling, work, timeout=None, model=None):
    """(extra podman args, error-token): the provider's credential and hosts."""
    if timeout is None:
        timeout = float(os.environ.get("CFGMS_BESIDE_TIMEOUT_SECONDS", "1500"))
    CREDENTIAL_SECRETS[:] = []
    if provider == "ollama":
        return ollama_mounts(provider, tooling, work)
    if provider == "agy":
        return agy_mounts(tooling, work, timeout, model)
    if provider == "codex":
        return None, "provider_not_released"
    return None, "provider_unsupported"


def leaked_secret(out_dir):
    """True when a file the container wrote holds a value of the provider login."""
    if not CREDENTIAL_SECRETS:
        return False
    for dirpath, dirnames, filenames in os.walk(out_dir, followlinks=False):
        for fn in filenames:
            raw = read_small(os.path.join(dirpath, fn))
            if raw is not None and any(x.encode("utf-8") in raw for x in CREDENTIAL_SECRETS):
                return True
    return False


LAST_TAIL = [""]
BUDGET = [0, 0]  # what is left of the day: requests, prompt tokens (given to the container)
CONTAINER = [None]  # the name of the container this process started and has not seen end


def _tail(raw):
    """The last 500 printable characters the container printed (the entrypoint
    and the loop print counters and fixed messages, never model text)."""
    text = (raw or b"").decode("utf-8", "replace")
    for secret in CREDENTIAL_SECRETS:
        text = text.replace(secret, "[removed]")
    text = text[-500:]
    return "".join(c if c.isprintable() or c == "\n" else "?" for c in text)


def run_container(pr, head, role, provider, model, snap, inp, out, tooling, timeout, work, context_tokens=None):
    prov_args, err = provider_mounts(provider, tooling, work, timeout, model)
    if err:
        raise NoVerdict(err)
    podman = podman_bin()
    image = os.environ.get("CFGMS_BESIDE_IMAGE", "cfg-agent:latest")
    name = f"cfg-beside-{pr}-{head[:8]}-{secrets.token_hex(3)}"
    dev = os.path.join(tooling, "devcontainer")
    # No GitHub token, no lease key, no Claude credential, no .git: none of
    # them is passed, and the environment of this process is not forwarded.
    # Labels: NOT cfg-agent=true (the capacity gate counts that label, and these
    # containers must not take places from Claude reviews, validators and
    # owners) and no pr=<n> (the lease sweep reads it). `--timeout` is the
    # limit in podman itself: the container never outlives it, even when this
    # process is killed. The leftovers are found by label cfg-beside=true.
    cmd = [podman, "run", "--rm", "--init", "--user", "0", "--userns=keep-id:uid=1000,gid=1000",
           "--timeout", str(int(timeout) + 30),
           "--name", name, "--label", "cfg-beside=true", "--label", f"cfg-beside-state={state_label(state_dir())}",
           "--label", "mode=beside-review", "--label", f"cfg-beside-provider={provider}"]
    if provider != "agy":  # agy has no network at all: no firewall, no capability
        cmd += ["--cap-add", "NET_ADMIN",
                "-v", f"{dev}/dnsmasq-allowlist-model-only.conf:/etc/cfgms-egress/verdict-base.conf:ro"]
    cmd += ["--memory=2g", "--cpus=2", "--pids-limit=512",
           "-v", f"{snap}:/snapshot:ro", "-v", f"{inp}:/review-input:ro", "-v", f"{out}:/verdict-out",
           "-v", f"{dev}/scripts/verdict-entrypoint.sh:/usr/local/bin/verdict-entrypoint.sh:ro",
           "-v", f"{dev}/scripts/verdict_agent.py:/opt/verdict/verdict_agent.py:ro",
           "-v", f"{HERE}/verdict_contract.py:/opt/verdict/verdict_contract.py:ro",
           "-v", f"{tooling}/security-review/approved_models.py:/opt/verdict/approved_models.py:ro",
           "-v", f"{dev}/scripts/verdict_cli.py:/opt/verdict/verdict_cli.py:ro"]
    cmd += prov_args
    cmd += ["-e", f"CFGMS_VERDICT_PROVIDER={provider}", "-e", f"CFGMS_VERDICT_MODEL={model}",
            "-e", f"CFGMS_VERDICT_ROLE={role}", "-e", f"CFGMS_VERDICT_HEAD={head}",
            "-e", f"CFGMS_VERDICT_TIMEOUT_SECONDS={max(30, int(timeout) - 60)}"]
    if context_tokens:
        cmd += ["-e", f"CFGMS_VERDICT_CONTEXT_TOKENS={int(context_tokens)}"]
    cmd += ["-e", f"CFGMS_VERDICT_BUDGET_REQUESTS={BUDGET[0]}", "-e", f"CFGMS_VERDICT_BUDGET_PROMPT_TOKENS={BUDGET[1]}"]
    cmd += ["--entrypoint", "/usr/local/bin/verdict-entrypoint.sh", image]
    env = podman_env()
    mark_work(work, name)  # before the start: a kill after this leaves a sweep a name to remove
    CONTAINER[0] = name
    try:
        p = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout)
        LAST_TAIL[:] = [_tail(p.stdout)]
    except subprocess.TimeoutExpired as te:
        LAST_TAIL[:] = [_tail(te.stdout)]
        # only the container this run named
        remove_container(name)
        CONTAINER[0] = None
        raise NoVerdict("timeout")
    except OSError:
        CONTAINER[0] = None
        raise NoVerdict("container_start_failed")
    CONTAINER[0] = None  # --rm: it is gone
    return p.returncode


def read_small(path):
    """The bytes of a regular file the container wrote, or None. Never a link."""
    try:
        # O_NONBLOCK: opening a FIFO the container left there must not block
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        # a regular file with ONE link: never a link to a file outside the folder the container wrote in
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_ANSWER_BYTES:
            return None
        chunks, size = [], 0
        while size <= MAX_ANSWER_BYTES:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks) if size <= MAX_ANSWER_BYTES else None
    finally:
        os.close(fd)


def read_rejected(out_dir):
    """The answer the container refused to give (rejected.json), checked for shape, or None."""
    raw = read_small(os.path.join(out_dir, "rejected.json"))
    try:
        obj = json.loads(raw.decode("utf-8")) if raw else None
    except ValueError:
        return None
    if not isinstance(obj, dict) or set(obj) != {"verdict", "findings"} or obj["verdict"] not in (vc.PASS, vc.FAIL) \
            or not isinstance(obj["findings"], list) or len(obj["findings"]) > vc.MAX_FINDINGS \
            or not all(isinstance(f, dict) for f in obj["findings"]):
        return None
    return obj


def judge(out_dir, role, head, snap, exit_code):
    """(answer, usage) or raise NoVerdict(reason)."""
    err = read_small(os.path.join(out_dir, "error.txt"))
    raw = read_small(os.path.join(out_dir, "answer.json"))
    usage_raw = read_small(os.path.join(out_dir, "usage.json"))
    if raw is None:
        token = (err or b"").decode("ascii", "replace").strip()
        if re.fullmatch(r"[a-z0-9_]{1,40}", token):
            nv = NoVerdict(token)
            nv.rejected = read_rejected(out_dir)
            raise nv
        raise NoVerdict("answer_missing" if exit_code == 0 else f"container_exit_{exit_code}")
    try:
        answer = vc.check_answer(raw, role, head, snap)
        usage = vc.check_usage(usage_raw) if usage_raw is not None else None
        if usage is None:
            raise vc.Invalid("usage_missing")
    except vc.Invalid as e:
        raise NoVerdict(str(e))
    return answer, usage


def read_usage_info(out_dir):
    """The checked usage of a run that has no verdict (for the read counts), or None."""
    try:
        raw = read_small(os.path.join(out_dir, "usage.json"))
        return vc.check_usage(raw) if raw is not None else None
    except (vc.Invalid, OSError):
        return None


def _on_signal(signum, frame):
    raise SystemExit(128 + signum)


def write_record(base, pr, head, record):
    run_id = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"-{os.getpid()}-{secrets.token_hex(4)}"
    d = os.path.join(base, str(pr), head)
    private_dir(base)
    private_dir(os.path.join(base, str(pr)))
    private_dir(d)
    path = os.path.join(d, f"{run_id}.json")
    tmp = os.path.join(d, f".{run_id}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path


ROUTING = None  # a test sets it; no variable does (a config from the environment could raise the limits)


def default_routing():
    return ROUTING or os.path.realpath(os.path.join(HERE, "..", "..", "model-routing.yaml"))


def default_role_prompt(role):
    root = os.environ.get("CFGMS_BESIDE_ROLE_PROMPT_DIR")
    if not root:
        root = os.path.join(os.environ.get("CFGMS_REPO_ROOT", os.path.join(HERE, "..", "..", "..")), ".claude", "agents")
    return os.path.join(root, ROLE_AGENTS[role] + ".md")


def refusal_unknown(pr, e):
    """The refusal line of a sum, a run file or a limit that cannot be read: the reason and the way out."""
    return f"BESIDE_REFUSED:{pr}:budget_unknown reason={e} way_out: {bu.way_out(e)}"


def main(argv):
    if argv == ["--sweep"]:
        # cleanup-stale of agent-dispatch.sh: leftovers after a reboot or a kill
        sweep_work(state_dir())
        return 0
    if argv[:1] == ["--budget"]:
        # the use and the limits of every provider except claude, no run. --rebuild first adds the sums up again
        # from the records of the runs (the way out of `sums_gone`).
        rest = argv[1:]
        rebuild = rest[:1] == ["--rebuild"]
        if rebuild:
            rest = rest[1:]
        routing = rest[1] if len(rest) == 2 and rest[0] == "--routing" else default_routing()
        lines = []
        try:
            if rebuild:
                n, skipped = bu.rebuild(bu.usage_root(), state_dir())
                lines.append(f"rebuilt from the records: {n} runs added up, {skipped} records skipped")
            lines += bu.report(bu.usage_root(), routing, state_dir())
        except bu.Unknown as e:
            lines.append(f"budget_unknown reason={e} way_out: {bu.way_out(e)}")
        for text in lines:
            print(text)
        return 0
    ap = argparse.ArgumentParser(prog="beside-review", add_help=True)
    ap.add_argument("pr")
    ap.add_argument("--role", required=True, choices=sorted(ROLE_AGENTS))
    ap.add_argument("--provider", required=True, choices=PROVIDERS)
    ap.add_argument("--model", required=True)
    ap.add_argument("--head")
    ap.add_argument("--role-prompt")
    ap.add_argument("--context-tokens", type=int)
    ap.add_argument("--limits")  # RR:RT:DR:DT:MR:MT (run, day, month), or "unknown"; none: the low defaults
    try:
        a = ap.parse_args(argv)
    except SystemExit:
        return 2
    refused = beside_config.refusal(a.provider, a.model)
    if refused is not None:
        print(refused, file=sys.stderr)
        return 2
    if not PR_RE.fullmatch(a.pr or "") or not MODEL_RE.fullmatch(a.model):
        print("usage: beside-review <PR> --role acceptance-review --provider ollama|agy|codex --model <model> [--head <sha>]", file=sys.stderr)
        return 2
    if a.head is not None and not vc.HEAD_RE.fullmatch(a.head):
        print("--head must be 40 lowercase hex characters", file=sys.stderr)
        return 2
    pr = int(a.pr)
    base = state_dir()
    tooling = os.environ.get("CFGMS_BESIDE_TOOLING_DIR") or os.path.realpath(os.path.join(HERE, ".."))
    started = time.monotonic()
    head = a.head or ""
    work = None
    slot = None
    out = None
    checked = None
    usage = None
    finish_failed = False
    finish_error = None  # why the use of the run could not be added
    ran = None  # the use of this run, read before the work folder is removed
    counted = None  # (day sums, month sums) once the use of this run is added
    run_id = None
    # the configured limits, and the lower of them and the limits of a manual start when both exist
    routing = default_routing()
    try:
        uroot = bu.usage_root()
        limits = bu.parse_spec(bc.budget_spec(routing, a.role, a.provider, a.model))
        if a.limits is not None:
            limits = bu.lowest(limits, bu.parse_spec(a.limits))
    except bu.Unknown as e:
        print(refusal_unknown(pr, e))
        return 3
    for sg in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sg, _on_signal)
    try:
        # 1. private items: before any input is collected
        try:
            pull, issues = decide_public(pr)
        except Refused as r:
            print(f"BESIDE_REFUSED:{pr}:{r}")
            return 3
        api_head = pull["head"].get("sha")
        head = a.head or (api_head if isinstance(api_head, str) else "")
        if not vc.HEAD_RE.fullmatch(head):
            raise NoVerdict("head_unknown")
        if a.provider == "codex":
            raise NoVerdict("provider_not_released")
        # the use of the day and the month: a run does not start when a period is used up, and a
        # sum or a limit that cannot be read is no run either
        private_dir(base)
        private_dir(os.path.join(base, ".work"))
        try:
            if not sweep_work(base):   # containers of dead runs first, then their use, then their reservation
                raise bu.Unknown("unsettled")
            BUDGET[:] = bu.room(uroot, a.provider, a.model, limits, records_base=base)
            day, month = bu.read(uroot, a.provider, a.model)
        except bu.Unknown as e:
            print(refusal_unknown(pr, e))
            return 3
        if BUDGET[0] <= 0 or BUDGET[1] <= 0:
            print(f"BESIDE_REFUSED:{pr}:budget_reached " + bu.line((0, 0, 0), day, month, limits))
            return 3
        may, why = bu.provider_check(a.provider)
        if not may:
            print(f"BESIDE_REFUSED:{pr}:provider_not_ready:{why}")
            return 3
        checked = head_is_of_pr(pr, head, api_head)
        run_id = bu.new_run_id(pr, head)
        work = os.path.join(base, ".work", run_id)
        os.makedirs(work, mode=0o700)
        mark_work(work)
        role_prompt = a.role_prompt or default_role_prompt(a.role)
        # 2. collect on the host
        snap, inp, out = collect(pull, issues, head, a.role, role_prompt, work, a.provider)
        # 3. a slot, 4. the container
        slot = acquire_slot(base, a.provider)
        # With the slot: the room is worked out again under the lock, and the whole room is reserved in the
        # run file, so runs that start together (or waited for a slot) cannot spend past a limit.
        may, why = bu.provider_check(a.provider)
        if not may:
            print(f"BESIDE_REFUSED:{pr}:provider_not_ready:{why}")
            return 3
        try:
            BUDGET[:] = bu.reserve(uroot, a.provider, a.model, limits, run_id, work, records_base=base)
            day, month = bu.read(uroot, a.provider, a.model)
        except bu.Unknown as e:
            print(refusal_unknown(pr, e))
            return 3
        if BUDGET[0] <= 0 or BUDGET[1] <= 0:
            print(f"BESIDE_REFUSED:{pr}:budget_reached " + bu.line((0, 0, 0), day, month, limits))
            return 3
        timeout = float(os.environ.get("CFGMS_BESIDE_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT)))
        code = run_container(pr, head, a.role, a.provider, a.model, snap, inp, out, tooling, timeout, work, a.context_tokens)
        if leaked_secret(out):
            raise NoVerdict("credential_in_output")
        # 5. the strict check
        answer, usage = judge(out, a.role, head, snap, code)
        record = vc.build_record(pr=pr, role=a.role, head_sha=head, provider=a.provider, model=a.model,
                                 seconds=time.monotonic() - started, answer=answer, usage=usage,
                                 head_checked=checked)
        ran = usage
        stop_proxy()
        if proxy_stats() is not None:
            record["proxy"] = proxy_stats()
    except NoVerdict as nv:
        if not vc.HEAD_RE.fullmatch(head):
            print(f"BESIDE_REFUSED:{pr}:{nv}")
            return 3
        stopped = bu.proxy_refusal(work) if work else ""   # the proxy refused model calls: that is the reason
        record = vc.build_record(pr=pr, role=a.role, head_sha=head, provider=a.provider, model=a.model,
                                 seconds=time.monotonic() - started, reason=stopped or str(nv), head_checked=checked,
                                 read_info=read_usage_info(out) if out else None)
        if nv.rejected is not None:
            record["rejected_answer"] = nv.rejected
        stop_proxy()
        if proxy_stats() is not None:
            record["proxy"] = proxy_stats()
    finally:
        stop_proxy()
        # the container first, then the slot: the slot stays taken while its container lives
        if CONTAINER[0]:
            remove_container(CONTAINER[0])
        if slot is not None:
            os.close(slot)
        keep = False  # the folder stays (without the key copy) when its use cannot be added
        if ran is None and out and os.path.isdir(out):
            ran = read_usage_info(out)  # an error or a signal: what the container had written so far
            if ran is None:
                try:
                    t, pt = bu.work_usage(work)  # a file the strict check refuses still holds the counts
                    ran = {"turns": t, "tokens_prompt": pt, "tokens_completion": 0} if (t or pt) else None
                except bu.Unknown:
                    keep = True
        if work and os.path.isdir(work):
            try:
                pc, pq = bu.proxy_usage(work)   # an agy run: the model calls the host proxy saw count as well
            except bu.Unknown:
                pc, pq, keep = 0, 0, True
            if pc or pq:
                base_use = (ran["turns"], ran["tokens_prompt"], ran["tokens_completion"]) if ran is not None else (0, 0, 0)
                ran = {"turns": max(base_use[0], pc), "tokens_prompt": max(base_use[1], pq), "tokens_completion": base_use[2]}
        if run_id is not None:
            try:
                # the use replaces the reservation: added and the run file removed in one step
                counted = bu.finish(uroot, run_id, a.provider, a.model,
                                    (ran["turns"], ran["tokens_prompt"], ran["tokens_completion"]) if ran is not None else None)
            except bu.Unknown as e:
                counted = None  # the run file stays: the next start settles it from the kept folder
                finish_failed, finish_error = True, e
                keep = True
        if work and os.path.isdir(work):
            if keep:
                strip_work(work)
            else:
                shutil.rmtree(work, ignore_errors=True)
    # 6. the record, and the use of the run (already added to the day and the month). A record with `use` always
    # has its sums: a run that used nothing is written as zeros.
    if counted is None and not finish_failed:
        try:
            counted = bu.finish(uroot, run_id or "none", a.provider, a.model, (0, 0, 0))
        except bu.Unknown as e:
            finish_failed, finish_error = True, e
    run_use = (ran["turns"], ran["tokens_prompt"], ran["tokens_completion"]) if ran is not None else (0, 0, 0)
    try:
        day, month = counted if counted is not None else bu.read(uroot, a.provider, a.model)
    except bu.Unknown as e:
        day = month = {"requests": 0, "prompt_tokens": 0}
        record["budget"] = f"budget_unknown reason={e} way_out: {bu.way_out(e)}"
    if finish_error is not None and "budget" not in record:
        record["budget"] = f"budget_unknown reason={finish_error} way_out: {bu.way_out(finish_error)}"
    record["use"] = {"requests": run_use[0], "prompt_tokens": run_use[1], "completion_tokens": run_use[2],
                     "day_requests": day["requests"], "day_prompt_tokens": day["prompt_tokens"]}
    if LAST_TAIL[0]:
        record["container_tail"] = LAST_TAIL[0]
    path = write_record(base, pr, head, record)
    tail = record["verdict"] + (f":{record['reason']}" if record["verdict"] == vc.NO_VERDICT else "")
    if record.get("pass_shallow"):
        tail = "PASS_SHALLOW"  # a pass of a run that did not read enough: never read it as a full PASS
    print(f"BESIDE_VERDICT:{pr}:{head}:{tail} {path} " + bu.line(run_use, day, month, limits))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
