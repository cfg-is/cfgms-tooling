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
   test, the instructions or the environment). A change that repeats an
   earlier change of the same history is no change, and is refused.
3. With a new diagnosis and a new change, a retry may follow as often as
   needed. There is no count.
4. Orc asks a person only with a stated reason: `escalate` records
   `unexplained`, `out_of_scope` or `needs_decision` with a detail.

A run that a person starts (no `retry` in its run.json) starts a new history:
the flake retry is available again and an escalation no longer applies.

Records:
  run.json `retry`          {kind, diagnosis, change, note_sha256, prior_run_id}
                            (supervisor.py, from `po-act.sh dispatch --epic
                            <N> --retry ...`); the run index row has it as
                            `retry` (retry_of_params). A run.json from before
                            this rule with `auto_retry: true` reads as a
                            `flake` retry.
  <run dir>/retry-note.md   the optional retry note for the owner (orc-written,
                            copied by the supervisor; epic.py gives it to the
                            owner in the first turn)
  <run dir>/escalation.json {reason, detail, run_id, epic, at} on the FAILED
                            run that orc escalated; the run index row has it as
                            `escalation`. It applies only while that run is the
                            epic's last run.

CLI (po-act.sh calls it; read-only except `escalate`):
  retry_rule.py check --epic N --kind flake|diagnosed --diagnosis TEXT
                 [--change TEXT] [--note-file PATH]
      RETRY_OK:<prior_run_id>:<note sha256 or ->   exit 0
      <reason>                                      exit 3 (a refusal)
  retry_rule.py failure <RUN_ID>    the failure of one run, bounded in size
  retry_rule.py escalate --epic N --reason R --detail TEXT
      ESCALATED:epic-<N>:<reason>:<run_id>          exit 0
      ESCALATE_REFUSED:epic-<N>:<why>               exit 3
"""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

KINDS = ("flake", "diagnosed")
#: The shortest diagnosis or change text that is taken (characters, after
#: the outer white space is removed).
MIN_TEXT = 20
#: The longest diagnosis, change or escalation detail text (characters).
MAX_TEXT = 2000
#: The largest retry note (bytes).
NOTE_MAX_BYTES = 16384
NOTE_FILE = "retry-note.md"
ESCALATION_FILE = "escalation.json"
ESCALATION_REASONS = ("unexplained", "out_of_scope", "needs_decision")
#: The text of a retry run's run.json from before this rule.
LEGACY_DIAGNOSIS = "(the automatic retry of the rule before 2026-12-05: no diagnosis recorded)"
#: The first words of the owner event of a retry run (epic.py): a PREPARE
#: that runs again after a crash does not queue it twice.
EVENT_PREFIX = "This run is a retry after the failed run"

_EPIC_KEY_RE = re.compile(r"^epic-(\d+)$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
#: Control characters other than newline and tab.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

#: Bounds of `failure`.
FAILURE_TAIL_LINES = 40
FAILURE_LINE_MAX = 300
FAILURE_MAX_CHARS = 16000
FAILURE_ERRORS = 5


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


def escalation_of(run_path):
    """The escalation record in a run dir, or None. A file that cannot be
    read or does not hold a known reason is None."""
    try:
        p = Path(run_path) / ESCALATION_FILE
        if p.is_symlink() or not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("reason") not in ESCALATION_REASONS:
        return None
    return {"reason": data["reason"], "detail": str(data.get("detail") or "")[:MAX_TEXT],
            "at": str(data.get("at") or "")}


def normalise(text):
    """The words of a text, case-folded, for the "same change" test: case,
    white space and punctuation do not make a change new."""
    return " ".join(re.findall(r"[0-9a-z]+", str(text or "").casefold()))


def text_problem(name, text, required=True):
    """None, or the refusal reason for a diagnosis, change or detail text."""
    t = str(text or "").strip()
    if not t:
        return f"{name}_missing" if required else None
    if len(t) < MIN_TEXT:
        return f"{name}_too_short"
    if len(t) > MAX_TEXT:
        return f"{name}_too_long"
    if _CONTROL_RE.search(t):
        return f"{name}_has_control_characters"
    return None


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


class NoteError(Exception):
    """A retry note that is not taken; str() is the refusal reason."""


def read_note(path):
    """The bytes of a retry note: a plain file (not a link), UTF-8 text, not
    empty, at most NOTE_MAX_BYTES. NoteError otherwise."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise NoteError("note_unreadable")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NoteError("note_not_a_file")
        data = b""
        while len(data) <= NOTE_MAX_BYTES:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    if len(data) > NOTE_MAX_BYTES:
        raise NoteError("note_too_large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise NoteError("note_not_text")
    if not text.strip():
        raise NoteError("note_empty")
    if _CONTROL_RE.search(text):
        raise NoteError("note_has_control_characters")
    return data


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
    if isinstance(r, dict) and r.get("kind") in KINDS:
        return r
    if row.get("auto_retry") is True:          # a row of an older run index
        return retry_of_params({"auto_retry": True})
    return None


def state_for(rows):
    """The retry state of one epic (rows oldest first), or None when its last
    run did not end FAILED.

    {action, run_id, failed_runs, retry_history, flake_retry_available,
     escalation, failure}

    The history is the runs since the last run that a person started (the
    window ends at the newest run with no `retry`; that run is in it).
    `failed_runs` are the FAILED runs of the window, newest first.
    `retry_history` holds each retry run of the window, oldest first:
    {run_id, kind, diagnosis, change, prior_run_id, result}. `action` is
    "escalated" when the last run carries an escalation, else "diagnose"."""
    if not rows or not is_failed(rows[-1]):
        return None
    window = []
    for r in reversed(rows):
        window.append(r)
        if not _row_retry(r):
            break
    window.reverse()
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
                        "prior_run_id": rt.get("prior_run_id", ""), "result": result})
    last = rows[-1]
    esc = last.get("escalation") if isinstance(last.get("escalation"), dict) else None
    path = str(last.get("path") or "")
    return {
        "action": "escalated" if esc else "diagnose",
        "run_id": last.get("run_id"),
        "failed_runs": [r.get("run_id") for r in reversed(window) if is_failed(r)],
        "retry_history": history,
        "flake_retry_available": not any(h["kind"] == "flake" for h in history),
        "escalation": esc,
        "failure": {"run_dir": path, "state": last.get("state"), "reason": last.get("reason") or "",
                    "supervisor_log": os.path.join(path, "logs", "supervisor.log") if path else "",
                    "command": f"po-act.sh run-failure {last.get('run_id')}"},
    }


def retry_states(runs):
    """{epic: state_for(...)} for each epic whose last run on this host ended
    FAILED. A run dir that gc collected is not known."""
    out = {}
    for n, rows in epic_histories(runs).items():
        st = state_for(rows)
        if st:
            out[n] = st
    return out


def check_request(runs, epic, kind, diagnosis, change="", note_path=None):
    """(refusal reason or None, prior_run_id, note sha256 or "")."""
    if kind not in KINDS:
        return "retry_kind_unknown", "", ""
    why = text_problem("diagnosis", diagnosis)
    if why:
        return why, "", ""
    if kind == "flake":
        if str(change or "").strip():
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
    if kind == "diagnosed":
        new = normalise(change)
        if any(normalise(h.get("change")) == new for h in st["retry_history"] if h.get("change")):
            return "change_repeated", st["run_id"], ""
    sha = ""
    if note_path:
        try:
            sha = sha256_hex(read_note(note_path))
        except NoteError as exc:
            return str(exc), st["run_id"], ""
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
    if kind == "flake" and (str(change or "").strip() or note_bytes):
        raise ValueError("flake_takes_no_change")
    if not _RUN_ID_RE.match(str(prior_run_id or "")):
        raise ValueError("prior_run_id_invalid")
    return {"kind": kind, "diagnosis": str(diagnosis).strip(),
            "change": str(change or "").strip(),
            "note_sha256": sha256_hex(note_bytes) if note_bytes else "",
            "prior_run_id": str(prior_run_id)}


def owner_event_text(record, note_text=None):
    """The owner event of a retry run (epic.py queues it before the first
    turn)."""
    prior = record.get("prior_run_id") or "?"
    if record.get("kind") == "flake":
        return (f"{EVENT_PREFIX} {prior}. Orc judged that failure a rare flake and "
                f"started this run with no change, as a test: {record.get('diagnosis', '')}")
    lines = [f"{EVENT_PREFIX} {prior}. Orc read that failure and changed something "
             "before this run.",
             f"  Diagnosis: {record.get('diagnosis', '')}",
             f"  Change: {record.get('change', '')}"]
    if note_text:
        lines.append(f"  Orc's retry note is in /fsm/context/{NOTE_FILE}. It says what failed "
                     "and what to do differently. Follow it. Its text:")
        lines.append("")
        lines.append(note_text.rstrip("\n"))
    return "\n".join(lines)


# --- failure report ----------------------------------------------------------------------

def _tail(path, lines=FAILURE_TAIL_LINES):
    try:
        if Path(path).is_symlink():
            return None
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 64 * 1024))
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    out = []
    for line in data.splitlines()[-lines:]:
        line = _CONTROL_RE.sub("?", line)
        out.append(line if len(line) <= FAILURE_LINE_MAX else line[:FAILURE_LINE_MAX] + " ...")
    return out


def _newest(dir_path, pattern):
    try:
        found = sorted(Path(dir_path).glob(pattern), key=lambda p: p.stat().st_mtime)
    except OSError:
        return None
    return found[-1] if found else None


def failure_report(row, run_path):
    """The failure of one run as text: end state and reason, the last error
    notes, the owner's blocked.md, and the last lines of the supervisor log
    and of the newest owner turn and validator logs. At most
    FAILURE_MAX_CHARS characters."""
    out = [f"RUN_FAILURE:{row.get('run_id')}",
           f"status: {row.get('status')}  state: {row.get('state')}  "
           f"reason: {row.get('reason') or '-'}  ended_at: {row.get('ended_at') or '-'}",
           f"run_dir: {run_path}"]
    if row.get("retry"):
        out.append("retry: " + json.dumps(row["retry"], sort_keys=True))
    if row.get("escalation"):
        out.append("escalation: " + json.dumps(row["escalation"], sort_keys=True))
    errors = []
    try:
        with open(Path(run_path) / "state.jsonl", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("type") == "note" and rec.get("error"):
                    where = rec.get("state") or (f"slice {rec['slice']}" if rec.get("slice") else "")
                    errors.append(f"{where}: {rec['error']}" if where else str(rec["error"]))
    except OSError:
        pass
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
    text = "\n".join(out)
    if len(text) > FAILURE_MAX_CHARS:
        text = text[:FAILURE_MAX_CHARS] + "\n... (cut at %d characters)" % FAILURE_MAX_CHARS
    return text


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


def cmd_escalate(a):
    label = f"epic-{a.epic}"
    if a.reason not in ESCALATION_REASONS:
        print(f"ESCALATE_REFUSED:{label}:reason_unknown (one of {', '.join(ESCALATION_REASONS)})")
        return 2
    why = text_problem("detail", a.detail)
    if why:
        print(f"ESCALATE_REFUSED:{label}:{why} (at least {MIN_TEXT} characters)")
        return 2
    ri = _runindex()
    st = state_for(epic_histories(ri.list_runs()).get(a.epic) or [])
    if st is None:
        print(f"ESCALATE_REFUSED:{label}:no_failed_run (the last owner run of the epic on this "
              "host did not end FAILED)")
        return 3
    path = st["failure"]["run_dir"]
    if not path or not os.path.isdir(path):
        print(f"ESCALATE_REFUSED:{label}:run_dir_missing")
        return 3
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import safefs  # noqa: E402
    safefs.write_file(path, ESCALATION_FILE, json.dumps({
        "reason": a.reason, "detail": a.detail.strip(), "run_id": st["run_id"],
        "epic": a.epic, "at": _now_iso()}, indent=2, sort_keys=True) + "\n")
    print(f"ESCALATED:{label}:{a.reason}:{st['run_id']}")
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
    f = sub.add_parser("failure")
    f.add_argument("run_id")
    e = sub.add_parser("escalate")
    e.add_argument("--epic", type=int, required=True)
    e.add_argument("--reason", required=True)
    e.add_argument("--detail", default="")
    a = ap.parse_args(argv)
    if a.cmd == "check":
        return cmd_check(a)
    if a.cmd == "failure":
        return cmd_failure(a)
    return cmd_escalate(a)


if __name__ == "__main__":
    sys.exit(main())
