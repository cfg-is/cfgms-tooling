#!/usr/bin/env python3
"""
private_review: the checks of a review of a keyed slice pull request, a
slice of a private run (EPIC-DESIGN.md §9a, fsm/workkey.py). The pull request
branch is `feature/slice-<T>-<n>`; <T> is the run's public token. Each
subcommand prints one line and never the item's title, body or ID in a
refusal:

  resolve <T>                stdin: `project-queue.sh list-work-keys` JSON.
                             `item:<ITEM_ID>` when exactly one item holds the
                             key <T>, else `refuse:<reason>`:
                             work_key_unknown (no item, or <T> is no token),
                             work_keys_unreadable (the list is no list),
                             work_key_collision (two items hold <T>).
  check                      stdin: `project-queue.sh get-item` JSON.
                             `ok`, or `refuse:private_item_unreadable` (no
                             body) or `refuse:not_a_private_item` (no marker,
                             or the item has an issue: a private item never
                             has one).
  verdict-terms <T> <ITEM_ID>
                             writes `verdict-terms.json` (0600) next to the
                             guard data of that run: the judge verdict names of
                             the run's private epic folder as word runs
                             (publicguard.verdict_terms), for the reviewer's
                             container, which cannot read the memory folder.
                             Prints `file:<path>` or
                             `refuse:private_guard_unavailable`.
  claim-file <T> <ITEM_ID> <n> <HEAD>
                             writes `review-claim-s<n>.md` (0600) next to the
                             guard data of the run that published <HEAD> as
                             the head of slice <n> (the newest such run of the
                             token and item): the owner's subject and claim of
                             the rounds up to and including the round of
                             <HEAD>, for the reviewer's container only. The
                             claim of a private run is never in a public text.
                             Prints `file:<path>`, `refuse:private_claim_head_unknown`
                             (no run published <HEAD> as a round of the slice)
                             or `refuse:private_claim_unavailable`.
  guard-file <T> <ITEM_ID>   the guard data of this host's newest private run
                             of the item with the token <T>:
                             `file:<path>`, or `refuse:private_guard_unavailable`.
                             The data is checked: it must load as a
                             publicguard.Guard. This file is mounted read-only
                             into the reviewer, and the comment path of
                             pipeline-helper.sh reads it (lib/public-text-check.py).

Exit status 0 with the line; 2 for bad arguments.
"""
import json
import os
import re
import stat
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "fsm"))

import keyed_branch  # noqa: E402
import publicguard  # noqa: E402
import workkey  # noqa: E402
from private_start import PRIVATE_MARKER_RE  # noqa: E402

#: The one rule for the name of a keyed slice is keyed_branch.py.
KEYED_BRANCH_RE = keyed_branch.KEYED_BRANCH_RE
ITEM_RE = re.compile(r"PVTI_[A-Za-z0-9_-]+")
#: The most bytes read from a data file (guard data, run record, terms).
DATA_CAP = 4 * 1024 * 1024
TERMS_FILE = "verdict-terms.json"
TERMS_ENV = "CFGMS_PUBLIC_VERDICT_TERMS_FILE"
SLICE_RE = re.compile(r"[1-9][0-9]{0,2}")
ROUND_FILE_RE = re.compile(r"slice-([1-9][0-9]{0,2})-r([1-9][0-9]{0,3})-claim\.md")
#: The most bytes of the claim file of one slice.
CLAIM_CAP = 256 * 1024


def keyed_token(branch):
    """The token <T> of a keyed slice branch, or None."""
    ex = keyed_branch.exact(branch)
    return ex[0] if ex else None


def read_regular(path, cap=DATA_CAP):
    """The bytes of a regular file, or None. Opened without following a link
    and without blocking (a FIFO, a device or a socket in its place is no
    file: it is refused, never waited for); at most `cap` bytes."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, size = [], 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > cap:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def read_json_file(path, cap=DATA_CAP):
    data = read_regular(path, cap)
    if data is None:
        return None
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def load_guard_file(path):
    """The Guard of a guard data file (read as a regular file only), or raise
    GuardUnavailable."""
    p = Path(path)
    if p.name != publicguard.FILE_NAME:
        raise publicguard.GuardUnavailable("guard file name")
    data = read_json_file(p)
    if data is None:
        raise publicguard.GuardUnavailable("guard file unreadable")
    return publicguard.Guard(data)


def _term_list(value):
    """A list of word runs from JSON, or raise GuardUnavailable."""
    if not isinstance(value, list) or len(value) > publicguard.VERDICT_NAMES_CAP:
        raise publicguard.GuardUnavailable("terms file")
    out = []
    for t in value:
        if not isinstance(t, list) or not t or not all(isinstance(w, str) and w for w in t):
            raise publicguard.GuardUnavailable("terms file")
        out.append(t)
    return out


def load_comment_guard(guard_path, terms_path=None):
    """The guard for a public comment of a keyed slice: the guard data of the
    run plus the judge verdict names (publicguard.verdict_terms), as the
    supervisor's guard_now adds them. ONE function for the host path and the
    container path.

    Host path: `run.json` sits beside the guard data and names the run's
    memory folder; the verdict names are read from it now. Container path: the
    memory folder is not there; the host wrote the names into the terms file
    (`verdict-terms` below) at launch, and `terms_path` (or the environment
    variable TERMS_ENV) names it: a terms file that is named and cannot be
    read refuses. Raises GuardUnavailable."""
    guard = load_guard_file(guard_path)
    extra = []
    params = read_json_file(Path(guard_path).parent / "run.json")
    if isinstance(params, dict) and params.get("memory_dir"):
        extra += publicguard.verdict_terms(str(params["memory_dir"]), guard.number)
    if terms_path is None:
        terms_path = os.environ.get(TERMS_ENV) or None
    if terms_path:
        extra += _term_list(read_json_file(terms_path))
    return guard.with_terms(extra) if extra else guard


def resolve(token, stdin_text):
    if not workkey.is_token(token):
        return "refuse:work_key_unknown"
    try:
        rows = json.loads(stdin_text)
    except ValueError:
        return "refuse:work_keys_unreadable"
    if not isinstance(rows, list):
        return "refuse:work_keys_unreadable"
    found = set()
    for row in rows:
        if isinstance(row, dict) and row.get("work_key") == token:
            iid = row.get("item_id")
            if isinstance(iid, str) and ITEM_RE.fullmatch(iid):
                found.add(iid)
    if not found:
        return "refuse:work_key_unknown"
    if len(found) > 1:
        return "refuse:work_key_collision"
    return "item:" + next(iter(found))


def check(stdin_text):
    try:
        item = json.loads(stdin_text)
    except ValueError:
        return "refuse:private_item_unreadable"
    if not isinstance(item, dict) or not isinstance(item.get("body"), str):
        return "refuse:private_item_unreadable"
    if item.get("issue_num") is not None or not PRIVATE_MARKER_RE.search(item["body"]):
        return "refuse:not_a_private_item"
    return "ok"


def runs_dir():
    return Path(os.environ.get("CFGMS_FSM_RUNS_DIR") or Path.home() / ".cache" / "cfgms-fsm-runs")


def guard_files(token, item_id=None, base=None):
    """[(mtime, guard file)] of the private runs with this token (and, when
    given, this item) in the runs folder, newest first. A file that is not a
    regular file (a link) or that does not load is left out."""
    base = Path(base) if base else runs_dir()
    found = []
    try:
        names = os.listdir(base)
    except OSError:
        return []
    for name in names:
        run_dir = base / name
        params = read_json_file(run_dir / "run.json")
        if not isinstance(params, dict) or params.get("public_token") != token or params.get("private") is not True:
            continue
        if item_id is not None and params.get("item_id") != item_id:
            continue
        f = run_dir / publicguard.FILE_NAME
        try:
            st = os.lstat(f)
            if not stat.S_ISREG(st.st_mode):
                continue
            load_guard_file(f)
        except (OSError, publicguard.GuardUnavailable):
            continue
        found.append((st.st_mtime, f))
    found.sort(key=lambda t: t[0], reverse=True)
    return found


def find_guard_file(token, item_id=None, base=None):
    """The newest guard data file of a private run with this token (and, when
    given, this item) in the runs folder, or None."""
    found = guard_files(token, item_id, base)
    return found[0][1] if found else None


def guard_file(token, item_id):
    if not workkey.is_token(token) or not ITEM_RE.fullmatch(item_id or ""):
        return "refuse:private_guard_unavailable"
    f = find_guard_file(token, item_id)
    return f"file:{f}" if f else "refuse:private_guard_unavailable"


def write_verdict_terms(token, item_id):
    """Write the judge verdict names of the run's memory folder next to its
    guard data, for the reviewer's container. `file:<path>` or
    `refuse:private_guard_unavailable`."""
    if not workkey.is_token(token) or not ITEM_RE.fullmatch(item_id or ""):
        return "refuse:private_guard_unavailable"
    f = find_guard_file(token, item_id)
    if f is None:
        return "refuse:private_guard_unavailable"
    try:
        guard = load_guard_file(f)
        params = read_json_file(f.parent / "run.json")
        terms = []
        if isinstance(params, dict) and params.get("memory_dir"):
            terms = publicguard.verdict_terms(str(params["memory_dir"]), guard.number)
        dest = f.parent / TERMS_FILE
        tmp = f.parent / (TERMS_FILE + ".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(terms, fh)
        os.replace(str(tmp), str(dest))
    except (OSError, publicguard.GuardUnavailable):
        return "refuse:private_guard_unavailable"
    return f"file:{dest}"


SCOPE_RE = re.compile(r"s([1-9][0-9]{0,2})r([1-9][0-9]{0,3})")
HEAD_RE = re.compile(r"[0-9a-f]{40}")


def regular_lines(path):
    """The lines of a regular file (opened as read_regular does: no link, no
    blocking, no cap), one at a time. Nothing for a file that is no regular
    file or cannot be read."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY)
    except OSError:
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return
        fh = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return
    with fh:
        try:
            for raw in fh:
                yield raw.decode("utf-8", "replace")
        except OSError:
            return


def published_rounds(run_dir, slice_no):
    """{sha: round} of the heads that this run published for slice <n>, from
    its state records: `slice_published` (with its round) and the `commit`
    step of a publish (scope `s<n>r<k>`, which an older run has too)."""
    commits, published = {}, []
    for line in regular_lines(run_dir / "state.jsonl"):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or not isinstance(rec.get("sha"), str):
            continue
        if rec.get("type") == "publish_step" and rec.get("step") == "commit":
            m = SCOPE_RE.fullmatch(str(rec.get("scope", "")))
            if m and m.group(1) == slice_no:
                commits[rec["sha"]] = int(m.group(2))
        elif rec.get("type") == "slice_published" and str(rec.get("slice")) == slice_no:
            published.append(rec)
    out = dict(commits)
    for rec in published:
        rnd = rec.get("round")
        if isinstance(rnd, int) and not isinstance(rnd, bool) and rnd > 0:
            out[rec["sha"]] = rnd
    return out


def write_claim_file(token, item_id, slice_no, head):
    """Write the owner's subject and claim of the rounds of one slice, up to
    and including the round whose published head is <head>, in round order,
    to `review-claim-s<n>.md` in the run folder that published it, for the
    reviewer's container. The run folders of the token and item are looked
    through, newest first. `file:<path>`, `refuse:private_claim_head_unknown`
    (no run published <head> as a round of the slice) or
    `refuse:private_claim_unavailable` (no run, no claim, a claim that is no
    regular file or is too large, a bad argument)."""
    refuse = "refuse:private_claim_unavailable"
    if (not workkey.is_token(token) or not ITEM_RE.fullmatch(item_id or "")
            or not SLICE_RE.fullmatch(slice_no or "") or not HEAD_RE.fullmatch(head or "")):
        return refuse
    runs = guard_files(token, item_id)
    if not runs:
        return refuse
    run_dir, last = None, None
    for _mtime, f in runs:
        got = published_rounds(f.parent, slice_no).get(head)
        if got:
            run_dir, last = f.parent, got
            break
    if run_dir is None:
        return "refuse:private_claim_head_unknown"
    rounds = []
    try:
        for name in os.listdir(run_dir):
            m = ROUND_FILE_RE.fullmatch(name)
            if m and m.group(1) == slice_no and int(m.group(2)) <= last:
                rounds.append(int(m.group(2)))
    except OSError:
        return refuse
    parts = ["# The owner's claim for slice %s\n\nFor the reviewer only: it is in no public text.\n"
             % slice_no]
    for rnd in sorted(rounds):
        claim = read_regular(run_dir / ("slice-%s-r%d-claim.md" % (slice_no, rnd)), CLAIM_CAP)
        subject = read_regular(run_dir / ("slice-%s-r%d-subject.txt" % (slice_no, rnd)), 4096)
        if claim is None:
            continue
        parts.append("\n## Round %d\n\nSubject: %s\n\n%s\n" % (
            rnd, (subject or b"").decode("utf-8", "replace").strip(),
            claim.decode("utf-8", "replace").strip()))
    if len(parts) == 1:
        return refuse
    data = "".join(parts).encode("utf-8")
    if len(data) > CLAIM_CAP:
        return refuse
    name = "review-claim-s%s.md" % slice_no
    try:
        tmp = run_dir / (name + ".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(str(tmp), str(run_dir / name))
    except OSError:
        return refuse
    return "file:%s" % (run_dir / name)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "resolve" and len(argv) == 3:
        print(resolve(argv[2], sys.stdin.read()))
    elif cmd == "check" and len(argv) == 2:
        print(check(sys.stdin.read()))
    elif cmd == "verdict-terms" and len(argv) == 4:
        print(write_verdict_terms(argv[2], argv[3]))
    elif cmd == "claim-file" and len(argv) == 6:
        print(write_claim_file(argv[2], argv[3], argv[4], argv[5]))
    elif cmd == "guard-file" and len(argv) == 4:
        print(guard_file(argv[2], argv[3]))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
