#!/usr/bin/env python3
"""Judge an issue with a `## Protected Paths` section with one fresh,
independent judge session, and on its approve write the host's approval
record (fsm/protected_approval.py; EPIC-DESIGN.md section 7). Issue #179.
The judge reads the title and the whole body, as the owner's spec.md has
them; the record holds their hash (`protected_approval.approval_hash`).

Used by `pipeline-helper.sh protected-judge <issue_num>`, which reads the
live title and body (`gh issue view --json title,body`) into a private copy
(mode 600) and runs

  protected-judge.py run <repo> <issue> <issue_json>

Refused (exit 6, nothing written, nothing started) when CFGMS_AUTONOMOUS is
set (not empty/0/false/no) or inside a container (`/.dockerenv`,
`/run/.containerenv`): a record written there never reaches the host.

1. Input. The copy is checked with the rules of `protected-approval.py
   write`: no control character, the paths of `section_paths` with no
   problem, and the hash; then no path may be on the deny list
   (`NEVER_APPROVE`: the judge's own gate files in the tooling and the
   cfgms form, and `.claude/settings*.json`). A section that lists a CI
   path (`workflow_pins.is_ci_path`: `.github/workflows/`,
   `.github/actions/`, `.github/scripts/`, `.github/ci-images.yml`) must
   also pass `workflow_precheck`: each such item reads, the path in
   backticks, `- <path> -- pin-only: version, SHA, digest or checksum
   pins; every other line of these workflow files is out of scope`
   (PIN_ONLY_STATEMENT, inside the hashed section), and, once the base
   files are read, the file exists on the base branch. The FSM snapshot
   then lets the owner run change only pin lines of it
   (`fsm/workflow_pins.py`). A failure prints
   `PROTECTED_JUDGED:#<n>:rejected:<reason>` (exit 1), claims no hash and
   starts no judge.
2. One judge run per hash. The first run for a hash claims it
   (`<state>/protected-judge-verdicts/<owner>__<name>-<n>-<sha256>.json`,
   created exclusively, mode 600) before the judge starts, and stores the
   verdict there. A later run for the same hash prints
   `PROTECTED_JUDGE_REFUSED:#<n>:already judged ...` (exit 1) and starts
   nothing, whatever that verdict was: the author of a section cannot ask
   again until a judge approves. A changed title or body is a new hash. A person
   can still override with `approve-protected <n> <sha256>`.
3. Context. A new empty workspace, an empty `out/` and a context directory
   holding only `body.md` (`# <title>`, a blank line, then the checked
   body: what the owner's spec.md holds), `paths.txt` (one path per
   line) and `base-<k>.txt` per path: the path's content on the base branch
   (`gh api` contents of <repo>), or the line `ABSENT ON <branch>`. In each
   file the `<` of a context-file tag is written `&lt;` (`escape_wrapper`),
   so a file cannot close or forge the wrapper the entrypoint puts around
   it. Nothing comes from the caller's prompt, environment or session.
4. The judge. One session through the FSM agent-session launcher
   (agent_session.docker_argv + run_session, no Go caches), kind
   `protected-judge`, so the image-baked entrypoint runs the fixed prompt
   `devcontainer/fsm/prompts/protected-judge.md` with Read under
   /fsm/context as its only tool, and writes the session's final answer to
   `out/verdict.txt`. Credential, model and effort come from
   supervisor.Services; the container is `cfg-agent-protected-judge-<n>`;
   the timeout is 15 minutes. run_session refuses a GitHub credential in the
   argv or the docker environment.
5. The verdict. Only the regular file `out/verdict.txt` (no link) is read.
   Its whole content `JUDGE_APPROVE`, with an optional trailing newline, of
   a session that exited 0 is an approve. Everything else is a reject.
6. On approve the live title and body are read again and the existing
   writer runs: `protected-approval.py write <repo> <n> <new copy> <judged
   hash>`. A title or body that changed while the judge ran ends in `hash_mismatch` and no
   record. Exit 0 prints `PROTECTED_JUDGED:#<n>:approved:<sha256>` and the
   writer's lines; a reject prints `PROTECTED_JUDGED:#<n>:rejected:<reason>`
   (escaped, one line) and exits 1.
7. Every judged run appends one JSON line (`issue`, `repo`, `paths`,
   `sha256`, `verdict`, `reason`, `at`) to `<state>/protected-judge.log`
   (mode 600).

`<state>` is the parent of the approval directory
(`protected_approval.approval_dir()`): `~/.local/state/cfgms`, the home from
the password database. There is no separate seam. Only the approval-record
seam (CFGMS_TEST_SEAMS=1 with CFGMS_TEST_PROTECTED_APPROVAL_DIR) moves the
state, and it moves the records with it, so a seam can never change the
verdicts, the log or the records that the owner start reads. With that seam
on, CFGMS_TEST_PROTECTED_JUDGE_TIMEOUT_SECS sets a shorter timeout.
"""
import collections
import datetime
import fnmatch
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from urllib.parse import quote

sys.dont_write_bytecode = True
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.dirname(_HERE)
_TOOLING = os.path.dirname(_SCRIPTS)
sys.path.insert(0, os.path.join(_SCRIPTS, "fsm"))

import agent_session  # noqa: E402
import basebranch  # noqa: E402
import outputs  # noqa: E402
import protected_approval as PA  # noqa: E402
import safefs  # noqa: E402
import supervisor  # noqa: E402
import workflow_pins  # noqa: E402

KIND = "protected-judge"
TIMEOUT_MIN = 15
VERDICT_FILE = "verdict.txt"
VERDICT_MAX_BYTES = 4096
BASE_MAX_BYTES = 256 * 1024
REASON_MAX = 300
LOG_NAME = "protected-judge.log"
VERDICTS_NAME = "protected-judge-verdicts"
SEAM_TIMEOUT_ENV = "CFGMS_TEST_PROTECTED_JUDGE_TIMEOUT_SECS"
APPROVE = "JUDGE_APPROVE"
REJECT_PREFIX = "JUDGE_REJECT:"

#: The judge's own gate files, in the tooling-repository form; NEVER_APPROVE
#: lists each one also under `.claude/tooling/` (the cfgms form).
GATE_FILES = (
    "devcontainer/fsm/prompts/protected-judge.md",  # the judge's rules
    "devcontainer/fsm-agent-entrypoint.sh",         # renders the prompt, sets the judge's tools
    "devcontainer/Dockerfile",                      # bakes the prompt and the entrypoint
    "scripts/lib/protected-judge.py",               # this file: decides and writes
    "scripts/lib/protected-approval.py",            # the record writer
    "scripts/lib/strict-protected-paths.py",        # checks the section's paths
    "scripts/fsm/protected_approval.py",            # record format, hash, reader check
    "scripts/fsm/agent_session.py",                 # the judge's container and credential refusal
    "scripts/fsm/epic.py",                          # owner start: honours a record
    "scripts/fsm/outputs.py",                       # section reader, follow-up strip
    "scripts/fsm/snapshot.py",                      # PROTECTED_GLOBS: what is protected
    "scripts/fsm/workflow_pins.py",                 # CI files change only on pin lines
    "scripts/fsm/adapters.py",                      # GhCLI.api_json: verifies uses: refs
    "scripts/fsm/gitops.py",                        # the blobs and the diff the pin check reads
    "scripts/fsm/supervisor.py",                    # runs the story-run snapshot and its checks
    "scripts/po-cycle-preflight.py",                # extract_section: the hashed section
    "scripts/pipeline-helper.sh",                   # the verbs
)

#: Paths (fnmatch patterns; `*` matches `/` too) that the judge may never
#: approve: a section that lists one is rejected before any judge starts.
#: Canon 2026-12-20 (the pipeline never waits for the founder's button): any
#: protected path except the gate files, `.claude/settings*.json`, the
#: Dependabot configuration and the CodeQL configuration (founder-only,
#: built in an interactive session; the CodeQL extension pack under
#: `.github/codeql/extensions/`, where false-positive fixes go, stays
#: judgeable). A CI path (`workflow_pins.is_ci_path`) is judged only for a
#: pin bump (`workflow_precheck`), and the FSM snapshot lets an owner run
#: change only its pin lines (`fsm/workflow_pins.py`). `approve-protected`
#: stays the person's override.
NEVER_APPROVE = GATE_FILES + tuple(".claude/tooling/" + p for p in GATE_FILES) + (
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".github/dependabot.yml",
    ".github/dependabot.yaml",
    ".github/codeql/codeql-config.yml",
    ".github/codeql/codeql-config.yaml",
)

#: The fixed reason a `## Protected Paths` item for a CI path must carry,
#: exactly, after one of the separators the section parser takes (` -- `,
#: ` — `, ` – `, ` - `). It holds both the pin-only statement and the fence,
#: and it is inside the hashed section, so an edit of either after an
#: approval changes the hash and voids the record:
#:   - `.github/workflows/ci.yml` -- pin-only: version, SHA, digest or checksum pins; every other line of these workflow files is out of scope
PIN_ONLY_STATEMENT = ("pin-only: version, SHA, digest or checksum pins; "
                      "every other line of these workflow files is out of scope")

_ITEM_REASON = re.compile(r"^\s*[-*+]\s+`([^`]+)`(?:\s+(?:—|–|--|-)\s+(.*?))?\s*$")

_WRAPPER_TAG = re.compile(r"<(\s*/?\s*context-file)", re.IGNORECASE)

JudgeState = collections.namedtuple("JudgeState", "log verdicts seam")


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PACLI = _load("protected_approval_cli", "protected-approval.py")
safe = PA.safe


class Rejected(Exception):
    """The run ends in a reject: no record."""


def in_container():
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def judge_state(env=None):
    """Where the verdict log and the verdicts live: beside the approval
    records, and moved only by the approval-record seam."""
    directory, seam = PA.approval_dir(os.environ if env is None else env)
    parent = os.path.dirname(os.path.normpath(directory))
    return JudgeState(os.path.join(parent, LOG_NAME), os.path.join(parent, VERDICTS_NAME), seam)


def timeout_min(env=None):
    env = os.environ if env is None else env
    secs = env.get(SEAM_TIMEOUT_ENV) or ""
    if judge_state(env).seam and secs.isdigit():
        return max(1, int(secs)) / 60
    return TIMEOUT_MIN


def denied_paths(paths, deny=None):
    """The paths of `paths` that match a pattern of the deny list."""
    deny = NEVER_APPROVE if deny is None else deny
    return [p for p in paths if any(fnmatch.fnmatchcase(p, d) for d in deny)]


def escape_wrapper(text):
    """`text` with the `<` of every context-file tag (any case, any spacing
    around the slash) written `&lt;`: the same rule as the entrypoint's
    fsa_escape_wrapper, applied on the host too so it holds for any image."""
    return _WRAPPER_TAG.sub(r"&lt;\1", text)


def one_line(text):
    """`text` escaped (`protected_approval.safe` escapes line ends too) and cut."""
    s = safe(" ".join(str(text).splitlines()) if text else "")
    return s[:REASON_MAX]


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def append_log(entry):
    """Append one JSON line to the verdict log (mode 600, never through a
    link). Returns an error text, or None."""
    path = judge_state().log
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NOCTTY,
                     0o600)
    except OSError as exc:
        return f"verdict log cannot be opened ({type(exc).__name__})"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return "verdict log is not a regular file of this user"
        os.fchmod(fd, 0o600)
        os.write(fd, (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8"))
    except OSError as exc:
        return f"verdict log cannot be written ({type(exc).__name__})"
    finally:
        os.close(fd)
    return None


# --- one run per body hash --------------------------------------------------

def _verdict_name(repo, issue, sha):
    return f"{repo.replace('/', '__')}-{issue}-{sha}.json"


class AlreadyJudged(Exception):
    pass


def claim(repo, issue, sha):
    """Claim the body hash before the judge starts: create its verdict
    file exclusively (directory mode 700, file mode 600, no link followed).
    Raises AlreadyJudged with the stored verdict when the file exists, and
    Rejected when the directory cannot be trusted."""
    d = judge_state().verdicts
    try:
        PA._ensure_dir(d)                          # real dir of this user, mode 700
    except (PA.ApprovalError, OSError) as exc:
        raise Rejected(f"the verdict directory cannot be used ({safe(exc)})")
    name = _verdict_name(repo, issue, sha)
    try:
        dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise Rejected(f"the verdict directory cannot be opened ({type(exc).__name__})")
    try:
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                         dir_fd=dfd)
        except FileExistsError:
            text, _ = outputs.read_nofollow(d, name, 64 * 1024)
            try:
                prior = json.loads(text or "")
            except ValueError:
                prior = {}
            raise AlreadyJudged(prior.get("verdict") if isinstance(prior, dict) else None)
        except OSError as exc:
            raise Rejected(f"the verdict file cannot be made ({type(exc).__name__})")
        with os.fdopen(fd, "w") as fh:
            json.dump({"issue": issue, "repo": repo, "sha256": sha, "verdict": "started",
                       "at": _now()}, fh)
    finally:
        os.close(dfd)


def store_verdict(repo, issue, sha, verdict_word, reason):
    safefs.write_file(judge_state().verdicts, _verdict_name(repo, issue, sha), json.dumps(
        {"issue": issue, "repo": repo, "sha256": sha, "verdict": verdict_word,
         "reason": reason, "at": _now()}) + "\n")


# --- input ------------------------------------------------------------------

def check_issue(title, body):
    """(paths, sha256) of `title` and `body`, checked with the rules of
    `protected-approval.py write`, then the deny list. Raises Rejected."""
    sp = PACLI._strict()
    if PACLI.bad_text(sp, title, body):
        raise Rejected("the title or body has a NUL or another control character")
    paths, problems = sp.section_paths(body)
    if problems:
        raise Rejected("; ".join(problems))          # section_paths escapes what it quotes
    h = PACLI._hash(title, body)
    if h is None:
        raise Rejected("the body has no `## Protected Paths` section")
    denied = denied_paths(paths)
    if denied:
        raise Rejected("the judge may never approve: " + ", ".join(safe(p) for p in denied)
                       + " (a person can, with approve-protected)")
    workflow_precheck(body, paths)
    return paths, h


def workflow_precheck(body, paths):
    """A section that lists a CI path (`workflow_pins.is_ci_path`) is judged
    only when every line of the section that names that path (a path listed
    twice counts twice, in any form) is an item whose reason is exactly
    PIN_ONLY_STATEMENT (the pin-only statement and the fence, inside the
    hashed section). Raises
    Rejected. Deterministic: it runs before any judge session and claims no
    hash."""
    workflows = [p for p in paths if workflow_pins.is_ci_path(p)]
    if not workflows:
        return
    pf = outputs._preflight()
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    section = pf.extract_section(text, outputs.PROTECTED_SECTION) or ""
    ok, bad = set(), set()
    for line in section.split("\n"):
        m = _ITEM_REASON.match(line)
        fixed = bool(m) and (m.group(2) or "").strip() == PIN_ONLY_STATEMENT
        for p in workflows:
            # every line that names the path, in any form, is an item for it
            if p in line:
                (ok if fixed and m.group(1) == p else bad).add(p)
    missing = [p for p in workflows if p in bad or p not in ok]
    if missing:
        raise Rejected("a CI path is judged only for a pin bump: the item for "
                       + ", ".join(safe(p) for p in missing)
                       + f" must read `<path>` -- {PIN_ONLY_STATEMENT}")


def workflow_bases_present(paths, bases, branch):
    """A CI path must exist on the base branch: a pin bump changes a file
    that is there. Raises Rejected."""
    absent = [p for p, b in zip(paths, bases)
              if workflow_pins.is_ci_path(p) and b == f"ABSENT ON {branch}\n"]
    if absent:
        raise Rejected("a CI path is judged only for a pin bump of an existing file: "
                       + ", ".join(safe(p) for p in absent) + f" is absent on {branch}")


def read_live_issue(repo, issue, dest):
    """The live title and body into `dest` (mode 600), as pipeline-helper.sh
    reads them. Raises Rejected."""
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        proc = subprocess.run(["gh", "issue", "view", str(issue), "--repo", repo, "--json",
                               "title,body"], stdout=fh, stderr=subprocess.PIPE, timeout=120)
    if proc.returncode != 0:
        raise Rejected(f"the issue {repo}#{issue} could not be read again")
    return dest


def base_content(repo, branch, path):
    """The text of `path` on `branch` of `repo`, or `ABSENT ON <branch>`.
    Raises Rejected for any other error."""
    target = f"repos/{repo}/contents/{quote(path, safe='/')}?ref={quote(branch, safe='')}"
    try:
        proc = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw", target],
                              capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Rejected(f"the base content of {safe(path)} could not be read ({type(exc).__name__})")
    if proc.returncode != 0:
        if b"HTTP 404" in proc.stderr:
            return f"ABSENT ON {branch}\n"
        raise Rejected(f"the base content of {safe(path)} could not be read")
    data = proc.stdout
    text = data[:BASE_MAX_BYTES].decode("utf-8", "replace")
    if len(data) > BASE_MAX_BYTES:
        text += f"\n[TRUNCATED: the file has {len(data)} bytes; the first {BASE_MAX_BYTES} are shown]\n"
    return text


def base_contents(repo, branch, paths):
    """Every base file, read before the hash is claimed (a read failure is
    not a verdict). Raises Rejected."""
    return [base_content(repo, branch, p) for p in paths]


def build_context(ctx, title, body, paths, bases):
    """body.md is `# <title>`, a blank line and the checked body (as the
    owner's spec.md), with only the wrapper tags escaped."""
    safefs.write_file(ctx, "body.md", escape_wrapper(f"# {title}\n\n{body}").encode(
        "utf-8", "surrogatepass"))
    safefs.write_file(ctx, "paths.txt", "".join(p + "\n" for p in paths))
    for k, text in enumerate(bases, 1):
        safefs.write_file(ctx, f"base-{k}.txt", escape_wrapper(text))


# --- the judge --------------------------------------------------------------

def launch(issue, root, branch):
    """Run the judge session. Returns run_session's result."""
    svc = supervisor.Services({"tooling_root": _TOOLING})
    token, _why = svc.claude_token()
    cred_args = agent_session.claude_credential_args(bool(token), svc.credentials_file())
    env_extra = {"CLAUDE_CODE_OAUTH_TOKEN": token} if token else {}
    model, effort = svc.resolve_model(KIND)
    name = agent_session.container_name(KIND, agent_session.validate_target(issue))
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{KIND}-{issue}-{stamp}"
    sdir = agent_session.prepare_session_dir(name, 1, {"mode": KIND, "issue": issue,
                                                        "run_id": run_id, "kind": KIND})
    trust = agent_session.trust_file(name, 1)
    argv = agent_session.docker_argv(
        name=name, mode=KIND, kind=KIND, seq=1, run_id=run_id,
        workspace=os.path.join(root, "workspace"), context_dir=os.path.join(root, "context"),
        out_dir=os.path.join(root, "out"), session_dir=sdir, trust=trust, model=model,
        effort=effort, target_labels=[f"issue={issue}"], cred_args=cred_args,
        base_branch=branch, go_caches=False)
    try:
        gh_token = svc.gh.token()
    except Exception:
        gh_token = None
    return agent_session.run_session(svc.docker, argv, name, env_extra, timeout_min(),
                                     gh_token=gh_token)


def verdict(res, out_dir):
    """None for an approve, else the reject reason."""
    if res.get("launch_failed"):
        return f"judge launch failed: {res.get('error') or ''}"
    if res.get("timed_out"):
        return "judge timeout"
    if res.get("error"):
        return f"judge error: {res['error']}"
    if res.get("exit_code") != 0:
        return f"judge exit code {res.get('exit_code')}"
    text, problem = outputs.read_nofollow(out_dir, VERDICT_FILE, VERDICT_MAX_BYTES)
    if problem:
        return f"{VERDICT_FILE} {problem}"
    if text in (APPROVE, APPROVE + "\n"):
        return None
    if text.startswith(REJECT_PREFIX):
        return "judge: " + (text[len(REJECT_PREFIX):].splitlines() or [""])[0]
    return f"{VERDICT_FILE} is not a verdict"


def write_record(repo, issue, issue_file, judged_hash):
    """The existing writer, unchanged. (rc, output)."""
    proc = subprocess.run([sys.executable, "-I", os.path.join(_HERE, "protected-approval.py"),
                           "write", repo, str(issue), issue_file, judged_hash],
                          capture_output=True, timeout=120)
    return proc.returncode, (proc.stdout + proc.stderr).decode("utf-8", "replace")


# --- the run ----------------------------------------------------------------

def rejected(issue, reason):
    print(f"PROTECTED_JUDGED:#{issue}:rejected:{one_line(reason)}")
    return 1


def judge_and_record(repo, issue, root, branch, judged):
    """(reason or None, writer lines). The hash is claimed already."""
    try:
        res = launch(issue, root, branch)
    except agent_session.CredentialLeak as exc:
        res = {"launch_failed": True, "error": f"credential check: {exc}"}
    except Exception as exc:                     # every failure is a reject
        res = {"launch_failed": True, "error": type(exc).__name__}
    reason = verdict(res, os.path.join(root, "out"))
    if reason is not None:
        return reason, []
    try:
        fresh = read_live_issue(repo, issue, os.path.join(root, "live-issue.json"))
        rc, w_out = write_record(repo, issue, fresh, judged)
    except Rejected as exc:
        return str(exc), []
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"the record could not be written ({type(exc).__name__})", []
    if rc == 0:
        return None, [ln for ln in w_out.splitlines()
                      if ln.startswith(("APPROVED:", "APPROVAL_RECORD:", "TEST SEAM:"))]
    print(w_out.rstrip("\n"))
    if rc == 5:
        return "hash_mismatch: the issue changed while the judge ran; nothing was approved", []
    return f"the approval record could not be written (exit {rc})", []


def cmd_run(repo, issue, issue_file):
    if PACLI.autonomous():
        print("refused: CFGMS_AUTONOMOUS is set (autonomous agents do not judge Protected Paths)")
        return 6
    if in_container():
        print("refused: this runs inside a container: an approval record written here never "
              "reaches the host. Run protected-judge on the host that runs the owner.")
        return 6
    title, body = PACLI._read(issue_file)               # as protected-approval.py reads it
    branch = basebranch.name()
    try:
        paths, judged = check_issue(title, body)
        bases = base_contents(repo, branch, paths)
        workflow_bases_present(paths, bases, branch)
        claim(repo, issue, judged)
    except Rejected as exc:
        return rejected(issue, exc)
    except AlreadyJudged as exc:
        print(f"PROTECTED_JUDGE_REFUSED:#{issue}:already judged ({safe(exc.args[0] or 'unknown')}) "
              f"for {judged}: one judge run per hash; a changed title or body is a new "
              f"hash. A person can override with approve-protected {issue} <sha256>")
        return 1
    root = tempfile.mkdtemp(prefix=f"cfgms-protected-judge-{issue}-")
    try:
        for d in ("workspace", "context", "out"):
            os.mkdir(os.path.join(root, d), 0o700)
        build_context(os.path.join(root, "context"), title, body, paths, bases)
        reason, lines = judge_and_record(repo, issue, root, branch, judged)
    except Exception as exc:                         # the hash is claimed: record a reject
        reason, lines = f"the judge run failed ({type(exc).__name__})", []
    finally:
        safefs.remove_tree(root)
    word = "approved" if reason is None else "rejected"
    short = "" if reason is None else one_line(reason)
    try:
        store_verdict(repo, issue, judged, word, short)
    except OSError as exc:
        print(f"WARNING: the verdict could not be stored ({type(exc).__name__}); "
              "the claim still blocks a second run")
    log_err = append_log({"issue": issue, "repo": repo, "paths": paths, "sha256": judged,
                          "verdict": word, "reason": short, "at": _now()})
    if log_err:
        print(f"WARNING: {safe(log_err)}")
    if reason is not None:
        return rejected(issue, reason)
    print(f"PROTECTED_JUDGED:#{issue}:approved:{judged}")
    for ln in lines:
        print(ln)
    return 0


def main(argv):
    if len(argv) == 4 and argv[0] == "run":
        return cmd_run(PACLI._repo(argv[1]), PACLI._issue(argv[2]), argv[3])
    print("usage: protected-judge.py run <repo> <issue> <issue_json>", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
