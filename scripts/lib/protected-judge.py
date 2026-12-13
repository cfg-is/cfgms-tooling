#!/usr/bin/env python3
"""Judge the `## Protected Paths` section of an issue with one fresh,
independent judge session, and on its approve write the host's approval
record (fsm/protected_approval.py; EPIC-DESIGN.md section 7). Issue #179.

Used by `pipeline-helper.sh protected-judge <issue_num>`, which reads the
live body into a private copy (mode 600) and runs

  protected-judge.py run <repo> <issue> <body_file>

Refused (exit 6, nothing written, nothing started) when CFGMS_AUTONOMOUS is
set (not empty/0/false/no) or inside a container (`/.dockerenv`,
`/run/.containerenv`): a record written there never reaches the host.

1. Input. The copy is checked with the rules of `protected-approval.py
   write`: no control character, the paths of `section_paths` with no
   problem, and the section hash. A failure prints
   `PROTECTED_JUDGED:#<n>:rejected:<reason>` (exit 1) and starts no judge.
2. Context. A new empty workspace, an empty `out/` and a context directory
   holding only `body.md` (the checked copy), `paths.txt` (one path per
   line) and `base-<k>.txt` per path: the path's content on the base branch
   (`gh api` contents of <repo>), or the line `ABSENT ON <branch>`. Nothing
   comes from the caller's prompt, environment or session.
3. The judge. One session through the FSM agent-session launcher
   (agent_session.docker_argv + run_session), kind `protected-judge`, so the
   image-baked entrypoint runs the fixed prompt
   `devcontainer/fsm/prompts/protected-judge.md`. Credential, model and
   effort come from supervisor.Services; the container is
   `cfg-agent-protected-judge-<n>`; the timeout is 15 minutes. run_session
   refuses a GitHub credential in the argv or the docker environment, so the
   judge cannot write to GitHub.
4. The verdict. Only the regular file `out/verdict.txt` (no link) is read.
   Its whole content `JUDGE_APPROVE`, with an optional trailing newline, of
   a session that exited 0 is an approve. Everything else is a reject.
5. On approve the live body is read again and the existing writer runs:
   `protected-approval.py write <repo> <n> <new copy> <judged hash>`. A
   section that changed while the judge ran ends in `hash_mismatch` and no
   record. Exit 0 prints `PROTECTED_JUDGED:#<n>:approved:<sha256>` and the
   writer's lines; a reject prints `PROTECTED_JUDGED:#<n>:rejected:<reason>`
   (escaped, one line) and exits 1.
6. Every judged run appends one JSON line (`issue`, `repo`, `paths`,
   `sha256`, `verdict`, `reason`, `at`) to
   `<home>/.local/state/cfgms/protected-judge.log` (mode 600; the home from
   the password database). With CFGMS_TEST_SEAMS=1,
   CFGMS_TEST_PROTECTED_JUDGE_LOG names another file and
   CFGMS_TEST_PROTECTED_JUDGE_TIMEOUT_SECS another timeout.
"""
import datetime
import importlib.util
import json
import os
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

import adapters  # noqa: E402
import agent_session  # noqa: E402
import basebranch  # noqa: E402
import outputs  # noqa: E402
import protected_approval as PA  # noqa: E402
import safefs  # noqa: E402
import supervisor  # noqa: E402

KIND = "protected-judge"
TIMEOUT_MIN = 15
VERDICT_FILE = "verdict.txt"
VERDICT_MAX_BYTES = 4096
BASE_MAX_BYTES = 256 * 1024
REASON_MAX = 300
LOG_SUBPATH = (".local", "state", "cfgms", "protected-judge.log")
SEAM_LOG_ENV = "CFGMS_TEST_PROTECTED_JUDGE_LOG"
SEAM_TIMEOUT_ENV = "CFGMS_TEST_PROTECTED_JUDGE_TIMEOUT_SECS"
APPROVE = "JUDGE_APPROVE"
REJECT_PREFIX = "JUDGE_REJECT:"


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


def seam_on(env):
    return env.get(PA.SEAM_FLAG) == "1"


def log_path(env=None):
    """(path, seam) of the verdict log: the seam file only with
    CFGMS_TEST_SEAMS=1."""
    env = os.environ if env is None else env
    seam = env.get(SEAM_LOG_ENV) or ""
    if seam_on(env) and seam:
        return seam, True
    return os.path.join(PA.host_home(), *LOG_SUBPATH), False


def timeout_min(env=None):
    env = os.environ if env is None else env
    secs = env.get(SEAM_TIMEOUT_ENV) or ""
    if seam_on(env) and secs:
        return max(1, int(secs)) / 60
    return TIMEOUT_MIN


def one_line(text):
    """`text` escaped (`protected_approval.safe` escapes line ends too) and cut."""
    s = safe(" ".join(str(text).splitlines()) if text else "")
    return s[:REASON_MAX]


def append_log(entry, env=None):
    """Append one JSON line to the verdict log (mode 600, never through a
    link). Returns an error text, or None."""
    path, _ = log_path(env)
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


# --- input ------------------------------------------------------------------

def check_body(body):
    """(paths, sha256) of the section of `body`, checked with the rules of
    `protected-approval.py write`. Raises Rejected."""
    sp = PACLI._strict()
    if sp.has_control(body):
        raise Rejected("the body has a NUL or another control character")
    paths, problems = sp.section_paths(body)
    if problems:
        raise Rejected("; ".join(problems))          # section_paths escapes what it quotes
    h = PACLI._hash(body)
    if h is None:
        raise Rejected("the body has no `## Protected Paths` section")
    return paths, h


def read_live_body(repo, issue, dest):
    """The live issue body into `dest` (mode 600), as pipeline-helper.sh
    reads it. Raises Rejected."""
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        proc = subprocess.run(["gh", "issue", "view", str(issue), "--repo", repo, "--json", "body",
                               "-q", ".body"], stdout=fh, stderr=subprocess.PIPE, timeout=120)
    if proc.returncode != 0:
        raise Rejected(f"the body of {repo}#{issue} could not be read again")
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


def build_context(ctx, raw_body, paths, repo, branch):
    """body.md is the checked copy byte for byte."""
    safefs.write_file(ctx, "body.md", raw_body)
    safefs.write_file(ctx, "paths.txt", "".join(p + "\n" for p in paths))
    for k, p in enumerate(paths, 1):
        safefs.write_file(ctx, f"base-{k}.txt", base_content(repo, branch, p))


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
        base_branch=branch)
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


def write_record(repo, issue, body_file, judged_hash):
    """The existing writer, unchanged. (rc, output)."""
    proc = subprocess.run([sys.executable, "-I", os.path.join(_HERE, "protected-approval.py"),
                           "write", repo, str(issue), body_file, judged_hash],
                          capture_output=True, timeout=120)
    return proc.returncode, (proc.stdout + proc.stderr).decode("utf-8", "replace")


# --- the run ----------------------------------------------------------------

def rejected(issue, reason):
    print(f"PROTECTED_JUDGED:#{issue}:rejected:{one_line(reason)}")
    return 1


def cmd_run(repo, issue, body_file):
    if PACLI.autonomous():
        print("refused: CFGMS_AUTONOMOUS is set (autonomous agents do not judge Protected Paths)")
        return 6
    if in_container():
        print("refused: this runs inside a container: an approval record written here never "
              "reaches the host. Run protected-judge on the host that runs the owner.")
        return 6
    with open(body_file, "rb") as fh:
        raw = fh.read()
    body = raw.decode("utf-8", "surrogateescape")          # as protected-approval.py reads it
    try:
        paths, judged = check_body(body)
    except Rejected as exc:
        return rejected(issue, exc)
    branch = basebranch.name()
    root = tempfile.mkdtemp(prefix=f"cfgms-protected-judge-{issue}-")
    try:
        for d in ("workspace", "context", "out"):
            os.mkdir(os.path.join(root, d), 0o700)
        try:
            build_context(os.path.join(root, "context"), raw, paths, repo, branch)
        except Rejected as exc:
            return rejected(issue, exc)
        try:
            res = launch(issue, root, branch)
        except agent_session.CredentialLeak as exc:
            res = {"launch_failed": True, "error": f"credential check: {exc}"}
        except Exception as exc:                     # every failure is a reject
            res = {"launch_failed": True, "error": type(exc).__name__}
        reason = verdict(res, os.path.join(root, "out"))
        lines = []
        if reason is None:
            try:
                fresh = read_live_body(repo, issue, os.path.join(root, "live-body.md"))
                rc, w_out = write_record(repo, issue, fresh, judged)
            except Rejected as exc:
                rc, w_out, reason = None, "", str(exc)
            except (OSError, subprocess.TimeoutExpired) as exc:
                rc, w_out, reason = None, "", f"the record could not be written ({type(exc).__name__})"
            if rc == 0:
                lines = [ln for ln in w_out.splitlines()
                         if ln.startswith(("APPROVED:", "APPROVAL_RECORD:", "TEST SEAM:"))]
            elif rc == 5:
                print(w_out.rstrip("\n"))
                reason = "hash_mismatch: the section changed while the judge ran; nothing was approved"
            elif rc is not None:
                print(w_out.rstrip("\n"))
                reason = f"the approval record could not be written (exit {rc})"
        entry = {"issue": issue, "repo": repo, "paths": paths, "sha256": judged,
                 "verdict": "approved" if reason is None else "rejected",
                 "reason": "" if reason is None else one_line(reason),
                 "at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        log_err = append_log(entry)
        if log_err:
            print(f"WARNING: {safe(log_err)}")
        if reason is not None:
            return rejected(issue, reason)
        print(f"PROTECTED_JUDGED:#{issue}:approved:{judged}")
        for ln in lines:
            print(ln)
        return 0
    finally:
        safefs.remove_tree(root)


def main(argv):
    if len(argv) == 4 and argv[0] == "run":
        return cmd_run(PACLI._repo(argv[1]), PACLI._issue(argv[2]), argv[3])
    print("usage: protected-judge.py run <repo> <issue> <body_file>", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
