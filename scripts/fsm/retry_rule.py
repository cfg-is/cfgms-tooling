#!/usr/bin/env python3
"""
retry_rule: retry with a reason, not by count (canon
2026-12-05-retry-with-a-reason-not-by-count).

An owner run (epic mode) that ends FAILED sets its item to Blocked. What
follows is decided here, from this host's run index:

1. One plain retry (kind `flake`) is allowed as a test for a suspected rare
   flake. A pass shows the failure is rare, not that it is fixed.
2. After that, no plain retry. The next run is a `diagnosed` retry: it names
   what happened (`diagnosis`) and what was changed (`change`: the code, the
   test, the instructions or the environment). A change (or a retry note)
   that repeats one of an earlier retry of the same history is no change,
   and is refused.
3. With a new diagnosis and a new change, a retry may follow as often as
   needed. There is no count.
4. Orc asks a person only with a stated reason: `escalate` records
   `unexplained`, `out_of_scope` or `needs_decision` with a detail.
5. Orc may record that the item waits for a fix issue (`wait`): the
   preflight then holds it `waiting_for_fix` while that issue is open.

A dispatch with no `--retry` while the history window is open (it holds a
FAILED run or a retry run) is a person's start: po-act.sh lets it go only
when the item is at Ready (a person moved it) or with `--person-start` (a
person's word, `/orc start`). run.json records it as `person_start` ("ready"
or "flag"). Only such a run starts a new history: the flake retry is
available again and an escalation no longer applies. So the history window
of an epic is the runs since its newest run with `person_start` (all its
runs when it has none). A run with no `retry` and no `person_start` does not
end the window: a bare start after an ABANDONED or lease_lost retry does not
make the flake retry available again.

Records:
  run.json `retry`          {kind, diagnosis, change, note_sha256, prior_run_id}
                            (supervisor.py, from `po-act.sh dispatch --epic
                            <N> --retry ...`); the run index row has it as
                            `retry` (retry_of_params). A run.json from before
                            this rule with `auto_retry: true` reads as a
                            `flake` retry.
  run.json `person_start`   "ready" | "flag" (a start after a FAILED run that a
                            person asked for)
  <run dir>/retry-note.md   the optional retry note for the owner (orc-written,
                            copied by the supervisor; epic.py gives it to the
                            owner in the first turn)
  <run dir>/escalation.json {reason, detail, run_id, epic, at} on the FAILED
                            run that orc escalated; row field `escalation`
  <run dir>/retry-wait.json {fix, run_id, epic, at}: the item waits for fix
                            issue #fix; row field `retry_wait`
  Escalation and wait apply only while that run is the epic's last run. The
  run dirs of a history window whose last run is FAILED are not collected
  (runindex.gc keeps their records and logs; retained_run_ids).

CLI (po-act.sh calls it; read-only except `escalate` and `wait`):
  retry_rule.py check --epic N --kind flake|diagnosed --diagnosis TEXT
                 [--change TEXT] [--note-file PATH]
      RETRY_OK:<prior_run_id>:<note sha256 or ->   exit 0
      <reason>                                      exit 3 (a refusal)
  retry_rule.py read-text --name diagnosis|change|detail PATH
      the text of a file, white space collapsed     exit 0
      <name>_file_<why>                             exit 3
  retry_rule.py last-failed --epic N
      FAILED:<run_id>   the last run ended FAILED   exit 0
      OPEN:<run_id>     the window is open (a FAILED or retry run in it)
      NONE              a bare start needs no person's start
      (exit not 0 when the run index cannot be read: po-act.sh fails closed)
  retry_rule.py failure <RUN_ID>    the failure of one run, bounded, fenced
  retry_rule.py escalate --epic N --reason R (--detail TEXT | --detail-file PATH)
      ESCALATED:epic-<N>:<reason>:<run_id>          exit 0
      ESCALATE_REFUSED:epic-<N>:<why>               exit 2 (usage) or 3
  retry_rule.py wait --epic N --fix M
      RETRY_WAIT:epic-<N>:fix-<M>:<run_id>          exit 0
      RETRY_WAIT_REFUSED:epic-<N>:<why>             exit 2 (usage) or 3
  retry_rule.py flake-note --epic N --run RUN_ID --file PATH --scratch DIR --memory DIR
      copies an orc-written flake note (PATH, a plain file below DIR, at most
      16 KiB UTF-8) into the shared notes folder as
      areas/shared/memory/flake-<N>-<RUN_ID>.md, after the owner-note header
      FLAKE_NOTE:epic-<N>:<RUN_ID>:<relative path>  exit 0
      FLAKE_NOTE_REFUSED:epic-<N>:<why>             exit 2 (usage) or 3
"""

import argparse
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path

KINDS = ("flake", "diagnosed")
#: The shortest diagnosis, change or detail text that is taken (characters,
#: after the white space is collapsed).
MIN_TEXT = 20
#: The fewest words (runs of letters and digits) in such a text.
MIN_WORDS = 3
#: The longest diagnosis, change or escalation detail text (characters).
MAX_TEXT = 2000
#: The largest retry note, and the largest diagnosis/change/detail file (bytes).
NOTE_MAX_BYTES = 16384
NOTE_FILE = "retry-note.md"
ESCALATION_FILE = "escalation.json"
WAIT_FILE = "retry-wait.json"
ESCALATION_REASONS = ("unexplained", "out_of_scope", "needs_decision")
PERSON_START = ("ready", "flag")
#: The text of a retry run's run.json from before this rule.
LEGACY_DIAGNOSIS = "(the automatic retry of the rule before 2026-12-05: no diagnosis recorded)"
#: The first words of the owner event of a retry run (epic.py): a PREPARE
#: that runs again after a crash does not queue it twice.
EVENT_PREFIX = "This run is a retry after the failed run"

_EPIC_KEY_RE = re.compile(r"^epic-(\d+)$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
#: Control characters other than newline and tab.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

#: Bounds of `failure`.
FAILURE_TAIL_LINES = 40
FAILURE_LINE_MAX = 300
FAILURE_MAX_CHARS = 16000
FAILURE_ERRORS = 5
FAILURE_READ_BYTES = 64 * 1024


# --- texts and files ---------------------------------------------------------------------

def clean_text(text):
    """A diagnosis, change or detail text with each run of white space (new
    lines included) made one space: such a text is one line, so it cannot
    copy the layout of the owner event or of a report."""
    return " ".join(str(text or "").split())


def normalise(text):
    """The words of a text, case-folded, for the "same change" test: case,
    white space and punctuation do not make a change new."""
    return " ".join(re.findall(r"[0-9a-z]+", str(text or "").casefold()))


def text_problem(name, text, required=True):
    """None, or the refusal reason for a diagnosis, change or detail text
    (after clean_text)."""
    t = clean_text(text)
    if not t:
        return f"{name}_missing" if required else None
    if len(t) < MIN_TEXT:
        return f"{name}_too_short"
    if len(t) > MAX_TEXT:
        return f"{name}_too_long"
    if _CONTROL_RE.search(t):
        return f"{name}_has_control_characters"
    if len(normalise(t).split()) < MIN_WORDS:
        return f"{name}_too_few_words"
    return None


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


class NoteError(Exception):
    """A file that is not taken; str() is the refusal reason."""


def _read_bounded(path, prefix):
    """The bytes of a plain file (not a link), UTF-8 text, not empty, at most
    NOTE_MAX_BYTES. NoteError(<prefix>_<why>) otherwise. O_NONBLOCK: a FIFO
    put in the file's place (an owner can write the memory folder, wake.py)
    is refused as not_a_file instead of blocking the open."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise NoteError(f"{prefix}_unreadable")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NoteError(f"{prefix}_not_a_file")
        data = b""
        while len(data) <= NOTE_MAX_BYTES:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    if len(data) > NOTE_MAX_BYTES:
        raise NoteError(f"{prefix}_too_large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise NoteError(f"{prefix}_not_text")
    if not text.strip():
        raise NoteError(f"{prefix}_empty")
    if _CONTROL_RE.search(text):
        raise NoteError(f"{prefix}_has_control_characters")
    return data


def read_note(path):
    """The bytes of a retry note (_read_bounded, reasons `note_*`)."""
    return _read_bounded(path, "note")


def read_text_file(path, name):
    """The text of a diagnosis, change or detail file, clean_text applied.
    NoteError(<name>_file_<why>) when the file is not taken; the text itself
    is checked by text_problem."""
    return clean_text(_read_bounded(path, f"{name}_file").decode("utf-8"))


# --- records -----------------------------------------------------------------------------

def retry_of_params(params):
    """The `retry` record of a run.json, or None (a person's start)."""
    params = params or {}
    r = params.get("retry")
    if isinstance(r, dict) and r.get("kind") in KINDS:
        return {"kind": r["kind"],
                "diagnosis": str(r.get("diagnosis") or "")[:MAX_TEXT],
                "change": str(r.get("change") or "")[:MAX_TEXT],
                "note_sha256": str(r.get("note_sha256") or ""),
                "prior_run_id": str(r.get("prior_run_id") or "")}
    if params.get("auto_retry") is True:
        return {"kind": "flake", "diagnosis": LEGACY_DIAGNOSIS, "change": "",
                "note_sha256": "", "prior_run_id": "", "legacy": True}
    return None


def person_start_of(params):
    """"ready" or "flag" for a run that a person started after a FAILED run
    (run.json `person_start`), else None."""
    v = (params or {}).get("person_start")
    return v if v in PERSON_START else None


def _read_record(run_path, name):
    """A small JSON record in a run dir (not a link), or None."""
    try:
        data = _read_bounded(Path(run_path) / name, "record")
        data = json.loads(data.decode("utf-8"))
    except (NoteError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def escalation_of(run_path):
    """The escalation record in a run dir, or None. A file that cannot be
    read or does not hold a known reason is None."""
    data = _read_record(run_path, ESCALATION_FILE)
    if not data or data.get("reason") not in ESCALATION_REASONS:
        return None
    return {"reason": data["reason"], "detail": clean_text(data.get("detail"))[:MAX_TEXT],
            "at": str(data.get("at") or "")}


def wait_of(run_path):
    """The wait record in a run dir ({fix, at}), or None."""
    data = _read_record(run_path, WAIT_FILE)
    fix = (data or {}).get("fix")
    if not isinstance(fix, int) or isinstance(fix, bool) or fix <= 0:
        return None
    return {"fix": fix, "at": str(data.get("at") or "")}


# --- history -----------------------------------------------------------------------------

def epic_of(row):
    m = (_EPIC_KEY_RE.match(str(row.get("key") or ""))
         or _EPIC_KEY_RE.match(str(row.get("target") or "")))
    if row.get("mode") != "epic" or not m:
        return None
    return int(m.group(1))


def epic_histories(runs):
    """{epic: [rows, oldest first]}. A REFUSED run that was a deferral is
    left out: it started no owner and is tried again."""
    history = {}
    for r in sorted(runs or [], key=lambda r: r.get("created") or 0):
        n = epic_of(r)
        if n is None:
            continue
        if r.get("state") == "REFUSED" and r.get("refused_deferred") is True:
            continue
        history.setdefault(n, []).append(r)
    return history


def is_failed(row):
    """A run that ended FAILED and wrote Blocked (lease_lost writes nothing:
    another holder can own the item)."""
    return (row.get("status") == "done" and row.get("state") == "FAILED"
            and row.get("reason") != "lease_lost")


def _row_retry(row):
    r = row.get("retry")
    return r if isinstance(r, dict) and r.get("kind") in KINDS else None


def _window(rows):
    """The history window of an epic (rows oldest first): the runs back to
    its newest run with `person_start`, that run included; all the rows when
    no run has it. A run with no `retry` that a person did not start (a
    bare start while the window was clean) does not end the window."""
    window = []
    for r in reversed(rows):
        window.append(r)
        if r.get("person_start") in PERSON_START:
            break
    window.reverse()
    return window


def window_open(rows):
    """True when the history window holds a FAILED run (is_failed) or a
    retry run, finished or not: then a start with no `--retry` must be a
    person's start (po-act.sh)."""
    return any(is_failed(r) or _row_retry(r) for r in _window(rows or []))


def state_for(rows):
    """The retry state of one epic (rows oldest first), or None when its last
    run did not end FAILED.

    {action, run_id, failed_runs, retry_history, flake_retry_available,
     escalation, waiting_for_fix, window_run_ids, failure}

    `failed_runs` are the FAILED runs of the window, newest first.
    `retry_history` holds each retry run of the window, oldest first:
    {run_id, kind, diagnosis, change, note_sha256, prior_run_id, result}.
    `action` is "escalated" when the last run carries an escalation, else
    "diagnose". `waiting_for_fix` is the fix issue number of the last run's
    wait record, or None."""
    if not rows or not is_failed(rows[-1]):
        return None
    window = _window(rows)
    history = []
    for r in window:
        rt = _row_retry(r)
        if not rt:
            continue
        result = str(r.get("state") or "")
        if r.get("reason"):
            result += f" ({r['reason']})"
        if r.get("status") != "done":
            result = f"{r.get('status')}: {result}"
        history.append({"run_id": r.get("run_id"), "kind": rt["kind"],
                        "diagnosis": rt.get("diagnosis", ""), "change": rt.get("change", ""),
                        "note_sha256": rt.get("note_sha256", ""),
                        "prior_run_id": rt.get("prior_run_id", ""), "result": result})
    last = rows[-1]
    esc = last.get("escalation") if isinstance(last.get("escalation"), dict) else None
    wait = last.get("retry_wait") if isinstance(last.get("retry_wait"), dict) else None
    path = str(last.get("path") or "")
    return {
        "action": "escalated" if esc else "diagnose",
        "run_id": last.get("run_id"),
        "failed_runs": [r.get("run_id") for r in reversed(window) if is_failed(r)],
        "retry_history": history,
        "flake_retry_available": not any(h["kind"] == "flake" for h in history),
        "escalation": esc,
        "waiting_for_fix": (wait or {}).get("fix"),
        "window_run_ids": [r.get("run_id") for r in window],
        "failure": {"run_dir": path, "state": last.get("state"), "reason": last.get("reason") or "",
                    "supervisor_log": os.path.join(path, "logs", "supervisor.log") if path else "",
                    "command": f"po-act.sh run-failure {last.get('run_id')}"},
    }


def retry_states(runs):
    """{epic: state_for(...)} for each epic whose last run on this host ended
    FAILED."""
    out = {}
    for n, rows in epic_histories(runs).items():
        st = state_for(rows)
        if st:
            out[n] = st
    return out


def retained_run_ids(runs):
    """The run ids that runindex.gc must not collect: each run of the history
    window of an epic whose last run ended FAILED. Their records (retry,
    escalation, wait) and logs are what orc reads to diagnose; a person's
    start or a run that does not end FAILED releases them."""
    keep = set()
    for st in retry_states(runs).values():
        keep.update(r for r in st["window_run_ids"] if r)
    return keep


def check_request(runs, epic, kind, diagnosis, change="", note_path=None):
    """(refusal reason or None, prior_run_id, note sha256 or "")."""
    if kind not in KINDS:
        return "retry_kind_unknown", "", ""
    why = text_problem("diagnosis", diagnosis)
    if why:
        return why, "", ""
    if kind == "flake":
        if clean_text(change):
            return "flake_takes_no_change", "", ""
        if note_path:
            return "flake_takes_no_note", "", ""
    else:
        why = text_problem("change", change)
        if why:
            return why, "", ""
    st = state_for(epic_histories(runs).get(int(epic)) or [])
    if st is None:
        return "no_failed_run", "", ""
    if st["escalation"]:
        return "escalated", st["run_id"], ""
    if kind == "flake" and not st["flake_retry_available"]:
        return "flake_retry_used", st["run_id"], ""
    sha = ""
    if note_path:
        try:
            sha = sha256_hex(read_note(note_path))
        except NoteError as exc:
            return str(exc), st["run_id"], ""
    if kind == "diagnosed":
        new = normalise(change)
        for h in st["retry_history"]:
            if h.get("change") and normalise(h["change"]) == new:
                return "change_repeated", st["run_id"], ""
            if sha and h.get("note_sha256") == sha:
                return "change_repeated", st["run_id"], ""
    return None, st["run_id"], sha


def build_record(kind, diagnosis, change, prior_run_id, note_bytes=None):
    """The run.json `retry` record (supervisor.py). ValueError on a record
    that check_request would not have passed."""
    if kind not in KINDS:
        raise ValueError("retry_kind_unknown")
    for name, text, required in (("diagnosis", diagnosis, True),
                                 ("change", change, kind == "diagnosed")):
        why = text_problem(name, text, required)
        if why:
            raise ValueError(why)
    if kind == "flake" and (clean_text(change) or note_bytes):
        raise ValueError("flake_takes_no_change")
    if not _RUN_ID_RE.match(str(prior_run_id or "")):
        raise ValueError("prior_run_id_invalid")
    return {"kind": kind, "diagnosis": clean_text(diagnosis),
            "change": clean_text(change),
            "note_sha256": sha256_hex(note_bytes) if note_bytes else "",
            "prior_run_id": str(prior_run_id)}


def owner_event_text(record, note_text=None):
    """The owner event of a retry run (epic.py queues it before the first
    turn). Diagnosis and change are one line each (clean_text)."""
    prior = record.get("prior_run_id") or "?"
    if record.get("kind") == "flake":
        return (f"{EVENT_PREFIX} {prior}. Orc judged that failure a rare flake and "
                f"started this run with no change, as a test: "
                f"{clean_text(record.get('diagnosis'))}")
    lines = [f"{EVENT_PREFIX} {prior}. Orc read that failure and changed something "
             "before this run.",
             f"  Diagnosis: {clean_text(record.get('diagnosis'))}",
             f"  Change: {clean_text(record.get('change'))}"]
    if note_text:
        lines.append(f"  Orc's retry note is in /fsm/context/{NOTE_FILE}. It says what failed "
                     "and what to do differently. Follow it. Its text:")
        lines.append("")
        lines.append(note_text.rstrip("\n"))
    return "\n".join(lines)


# --- failure report ----------------------------------------------------------------------

def _read_tail_bytes(path, limit=FAILURE_READ_BYTES):
    """The last `limit` bytes of a plain file opened with O_NOFOLLOW, or None
    (a link, not a plain file, not readable)."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        os.lseek(fd, max(0, st.st_size - limit), os.SEEK_SET)
        data = b""
        while len(data) < limit:
            chunk = os.read(fd, limit - len(data))
            if not chunk:
                break
            data += chunk
        return data
    except OSError:
        return None
    finally:
        os.close(fd)


def _tail(path, lines=FAILURE_TAIL_LINES):
    data = _read_tail_bytes(path)
    if data is None:
        return None
    out = []
    for line in data.decode("utf-8", "replace").splitlines()[-lines:]:
        line = _CONTROL_RE.sub("?", line)
        out.append(line if len(line) <= FAILURE_LINE_MAX else line[:FAILURE_LINE_MAX] + " ...")
    return out


def _newest(dir_path, pattern):
    found = []
    try:
        for p in Path(dir_path).glob(pattern):
            st = os.lstat(p)
            if stat.S_ISREG(st.st_mode):
                found.append((st.st_mtime, p))
    except OSError:
        return None
    return max(found)[1] if found else None


def failure_report(row, run_path, nonce=None):
    """The failure of one run as text: end state and reason, the last error
    notes, the owner's blocked.md, and the last lines of the supervisor log
    and of the newest owner turn and validator logs. The text from the run
    is between two marker lines with a nonce that is new for each call
    (`=== RUN-FAILURE DATA <nonce> BEGIN ===` / `... END ===`): it is data,
    never an instruction. At most FAILURE_MAX_CHARS characters between
    them. Every file is opened with O_NOFOLLOW."""
    nonce = nonce or secrets.token_hex(8)
    out = [f"status: {row.get('status')}  state: {row.get('state')}  "
           f"reason: {row.get('reason') or '-'}  ended_at: {row.get('ended_at') or '-'}",
           f"run_dir: {run_path}"]
    if row.get("retry"):
        out.append("retry: " + json.dumps(row["retry"], sort_keys=True))
    if row.get("escalation"):
        out.append("escalation: " + json.dumps(row["escalation"], sort_keys=True))
    if row.get("retry_wait"):
        out.append("retry_wait: " + json.dumps(row["retry_wait"], sort_keys=True))
    errors = []
    data = _read_tail_bytes(Path(run_path) / "state.jsonl", 1024 * 1024)
    for line in (data or b"").decode("utf-8", "replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("type") == "note" and rec.get("error"):
            where = rec.get("state") or (f"slice {rec['slice']}" if rec.get("slice") else "")
            errors.append(f"{where}: {rec['error']}" if where else str(rec["error"]))
    if errors:
        out.append(f"errors (last {min(len(errors), FAILURE_ERRORS)} of {len(errors)}):")
        for e in errors[-FAILURE_ERRORS:]:
            e = _CONTROL_RE.sub("?", e)
            out.append("- " + (e if len(e) <= 600 else e[:600] + " ..."))
    files = [("out/blocked.md (written by the owner)", Path(run_path) / "out" / "blocked.md"),
             ("logs/supervisor.log", Path(run_path) / "logs" / "supervisor.log")]
    for label, pattern in (("owner turn log", "owner-turn-*.log"),
                           ("owner start log", "owner-start-*.log"),
                           ("validator log", "validate-*.log"),
                           ("agent log", "agent-*.log")):
        p = _newest(Path(run_path) / "logs", pattern)
        if p:
            files.append((f"logs/{p.name} (the newest {label})", p))
    for label, p in files:
        lines = _tail(p)
        if lines is None:
            continue
        out.append(f"--- {label}, last {len(lines)} lines ---")
        out += lines
    text = "\n".join(out).replace(nonce, "?" * len(nonce))
    if len(text) > FAILURE_MAX_CHARS:
        text = text[:FAILURE_MAX_CHARS] + "\n... (cut at %d characters)" % FAILURE_MAX_CHARS
    return "\n".join([f"RUN_FAILURE:{row.get('run_id')}",
                      f"=== RUN-FAILURE DATA {nonce} BEGIN ===",
                      text,
                      f"=== RUN-FAILURE DATA {nonce} END ==="])


# --- CLI ---------------------------------------------------------------------------------

def _runindex():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import runindex  # noqa: E402
    return runindex


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def cmd_check(a):
    ri = _runindex()
    why, prior, sha = check_request(ri.list_runs(), a.epic, a.kind, a.diagnosis,
                                    a.change or "", a.note_file)
    if why:
        print(why)
        return 3
    print(f"RETRY_OK:{prior}:{sha or '-'}")
    return 0


def cmd_read_text(a):
    try:
        print(read_text_file(a.path, a.name))
    except NoteError as exc:
        print(str(exc))
        return 3
    return 0


def cmd_last_failed(a):
    # list_runs raises when the runs dir cannot be read: the exit is not 0
    # and po-act.sh fails closed (UNKNOWN), never NONE.
    rows = epic_histories(_runindex().list_runs()).get(a.epic) or []
    st = state_for(rows)
    if st:
        print(f"FAILED:{st['run_id']}")
    elif window_open(rows):
        print(f"OPEN:{rows[-1].get('run_id')}")
    else:
        print("NONE")
    return 0


def cmd_failure(a):
    if not _RUN_ID_RE.match(a.run_id or ""):
        print("RUN_FAILURE_REFUSED:invalid_run_id")
        return 2
    ri = _runindex()
    row = ri.describe(a.run_id)
    if row is None:
        print(f"RUN_FAILURE_REFUSED:{a.run_id}:unknown_run")
        return 3
    print(failure_report(row, row.get("path") or ""))
    return 0


def _last_failed_dir(label, epic, refused):
    """(state, run dir) of the epic's last FAILED run, or (None, exit code)
    after the refusal line."""
    st = state_for(epic_histories(_runindex().list_runs()).get(epic) or [])
    if st is None:
        print(f"{refused}:{label}:no_failed_run (the last owner run of the epic on this "
              "host did not end FAILED)")
        return None, 3
    path = st["failure"]["run_dir"]
    if not path or os.path.islink(path) or not os.path.isdir(path):
        print(f"{refused}:{label}:run_dir_missing")
        return None, 3
    return st, path


def cmd_escalate(a):
    label = f"epic-{a.epic}"
    if a.reason not in ESCALATION_REASONS:
        print(f"ESCALATE_REFUSED:{label}:reason_unknown (one of {', '.join(ESCALATION_REASONS)})")
        return 2
    if a.detail and a.detail_file:
        print(f"ESCALATE_REFUSED:{label}:detail_twice (give --detail or --detail-file)")
        return 2
    detail = a.detail
    if a.detail_file:
        try:
            detail = read_text_file(a.detail_file, "detail")
        except NoteError as exc:
            print(f"ESCALATE_REFUSED:{label}:{exc}")
            return 2
    why = text_problem("detail", detail)
    if why:
        print(f"ESCALATE_REFUSED:{label}:{why} ({MIN_TEXT} to {MAX_TEXT} characters, "
              f"at least {MIN_WORDS} words)")
        return 2
    st, path = _last_failed_dir(label, a.epic, "ESCALATE_REFUSED")
    if st is None:
        return path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import safefs  # noqa: E402
    safefs.write_file(path, ESCALATION_FILE, json.dumps({
        "reason": a.reason, "detail": clean_text(detail), "run_id": st["run_id"],
        "epic": a.epic, "at": _now_iso()}, indent=2, sort_keys=True) + "\n")
    print(f"ESCALATED:{label}:{a.reason}:{st['run_id']}")
    return 0


def cmd_wait(a):
    label = f"epic-{a.epic}"
    if a.fix <= 0 or a.fix == a.epic:
        print(f"RETRY_WAIT_REFUSED:{label}:fix_invalid (the number of the fix issue)")
        return 2
    st, path = _last_failed_dir(label, a.epic, "RETRY_WAIT_REFUSED")
    if st is None:
        return path
    if st["escalation"]:
        print(f"RETRY_WAIT_REFUSED:{label}:escalated (the failure is a person's now)")
        return 3
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import safefs  # noqa: E402
    safefs.write_file(path, WAIT_FILE, json.dumps({
        "fix": a.fix, "run_id": st["run_id"], "epic": a.epic, "at": _now_iso()},
        indent=2, sort_keys=True) + "\n")
    print(f"RETRY_WAIT:{label}:fix-{a.fix}:{st['run_id']}")
    return 0


FLAKE_NOTE_DIR = ("areas", "shared", "memory")


def _open_dir_chain(base, parts, make=False):
    """A dir fd for base/parts..., each part opened with O_NOFOLLOW (a link
    anywhere on the way is refused). `make`: create a missing part (0755)."""
    fd = os.open(str(base), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            try:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not make:
                    raise
                os.mkdir(part, 0o755, dir_fd=fd)
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except BaseException:
        os.close(fd)
        raise
    return fd


def flake_note_text(epic, run_id, body, date=None):
    """The note: the owner-note header (.claude/agents/owner.md), then orc's text."""
    return ("area: shared\nauthor: orc\n"
            f"date: {date or time.strftime('%Y-%m-%d', time.gmtime())}\n"
            "commit: unknown\nreplaces: none\nexpires: none\n\n"
            f"# Flake retry of epic {epic}, run {run_id}\n\n" + body.rstrip("\n") + "\n")


def cmd_flake_note(a):
    label = f"epic-{a.epic}"
    if a.epic <= 0 or not _RUN_ID_RE.match(a.run or ""):
        print(f"FLAKE_NOTE_REFUSED:{label}:invalid_run_id")
        return 2
    scratch = os.path.realpath(a.scratch)
    src = os.path.abspath(a.file)
    # the file must be below the scratch dir, with no link on the way: its
    # real path is its plain path, and both are below the real scratch dir
    if (os.path.realpath(src) != src
            or not src.startswith(scratch.rstrip("/") + "/")):
        print(f"FLAKE_NOTE_REFUSED:{label}:file_outside_scratch (the file must be a plain "
              f"file below {a.scratch})")
        return 3
    try:
        body = _read_bounded(src, "file").decode("utf-8")
    except NoteError as exc:
        print(f"FLAKE_NOTE_REFUSED:{label}:{exc}")
        return 3
    row = _runindex().describe(a.run)
    if row is None or epic_of(row) != a.epic:
        print(f"FLAKE_NOTE_REFUSED:{label}:unknown_run (no owner run {a.run} of the epic on this host)")
        return 3
    name = f"flake-{a.epic}-{a.run}.md"
    try:
        dfd = _open_dir_chain(a.memory, FLAKE_NOTE_DIR, make=True)
    except OSError:
        print(f"FLAKE_NOTE_REFUSED:{label}:memory_dir_unusable ({a.memory}: not a plain "
              "directory, or a link on the way)")
        return 3
    try:
        try:
            os.lstat(name, dir_fd=dfd)
            print(f"FLAKE_NOTE_REFUSED:{label}:exists ({'/'.join(FLAKE_NOTE_DIR)}/{name})")
            return 3
        except FileNotFoundError:
            pass
        data = flake_note_text(a.epic, a.run, body).encode("utf-8")
        tmp = f".{name}.tmp"
        try:
            os.unlink(tmp, dir_fd=dfd)
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dfd)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        os.close(dfd)
    print(f"FLAKE_NOTE:{label}:{a.run}:{'/'.join(FLAKE_NOTE_DIR)}/{name}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="retry_rule.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--epic", type=int, required=True)
    c.add_argument("--kind", required=True)
    c.add_argument("--diagnosis", default="")
    c.add_argument("--change", default="")
    c.add_argument("--note-file")
    t = sub.add_parser("read-text")
    t.add_argument("--name", required=True, choices=["diagnosis", "change", "detail"])
    t.add_argument("path")
    lf = sub.add_parser("last-failed")
    lf.add_argument("--epic", type=int, required=True)
    f = sub.add_parser("failure")
    f.add_argument("run_id")
    e = sub.add_parser("escalate")
    e.add_argument("--epic", type=int, required=True)
    e.add_argument("--reason", required=True)
    e.add_argument("--detail", default="")
    e.add_argument("--detail-file", default="")
    w = sub.add_parser("wait")
    w.add_argument("--epic", type=int, required=True)
    w.add_argument("--fix", type=int, required=True)
    fn = sub.add_parser("flake-note")
    fn.add_argument("--epic", type=int, required=True)
    fn.add_argument("--run", required=True)
    fn.add_argument("--file", required=True)
    fn.add_argument("--scratch", required=True)
    fn.add_argument("--memory", required=True)
    a = ap.parse_args(argv)
    return {"check": cmd_check, "read-text": cmd_read_text, "last-failed": cmd_last_failed,
            "failure": cmd_failure, "escalate": cmd_escalate, "wait": cmd_wait,
            "flake-note": cmd_flake_note}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
