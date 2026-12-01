"""Are the real stewards back? (cfg-is/cfgms-tooling#53)

The steward heartbeat signal carries no tenant or steward label, so the
count-based gate.stewards_heartbeat_fresh counts virtual and real stewards
together: with enough virtual stewards it passes while every real steward is
offline. This check names the real stewards the cell composition declares
(`real_stewards`, load/cell.py) and asks the controller for each one's state.

One controller CLI call reads them all:

    <controller_cli> steward status id:<a>,<b>,... --json

The selector is built from the declared IDs only (load/fence.py target_selector:
the controller's selector grammar takes a comma list in its `id` term, cfgms
features/controller/fleet/selector/selector.go). One call stays inside every
composition's controller-call budget (max_controller_calls is at least 3).

`cfg steward status --json` prints one entry per matched steward (cfgms
cmd/cfg/cmd/steward_selector.go KeyedOutputEntry): {"key": "<hostname>#<id>",
"success": bool, "payload": <GET /api/v1/stewards/{id} body>, "error": str}.
The payload's "data" carries (cfgms features/controller/api/types.go
StewardInfo, cmd/cfg/cmd/steward.go stewardStatusInfo):

    id                the steward ID
    connection_state  "connected" or "disconnected": whether the steward holds a
                      session on the controller node that answered. The session
                      registry is per node (handlers_stewards.go
                      stewardConnectionState), so a steward attached to another
                      node of a cluster reads "disconnected" there
                      (fleet_view.go writeStewardFromDurableRecord).
    status            the lifecycle status ("active", "registered", "lost", ...;
                      pkg/storage/interfaces/business/steward_store.go)
    last_seen         the last heartbeat time (RFC 3339). The durable copy other
                      nodes read is written at most every 30 s
                      (features/controller/service/controller_service.go
                      heartbeatPersistInterval).

A steward is connected when connection_state is "connected", or when its status
is "active" and its last heartbeat is at most max_heartbeat_age seconds old. The
second form covers a steward attached to another controller node. The default
age, 90 s, is the controller's steward offline timeout (60 s,
features/controller/heartbeat/service.go) plus the 30 s durable write interval.

Fail closed: a controller call that fails, times out, or answers with output that
is empty, malformed or does not cover every declared steward never reads as "all
up". A declared steward missing from the answer is unknown to the controller and
is down; a clean "matched no stewards" means every declared steward is unknown.
A steward listed twice with different states is ambiguous and is down. A row for
an ID that is not declared is ignored and never named. A last_seen more than
FUTURE_SKEW_TOLERANCE_S (30 s) ahead of this host's clock is unreadable, never
fresh, and max_heartbeat_age is capped at MAX_HEARTBEAT_AGE_CAP_S (3600 s).

Controller text (stderr, per-entry error strings) can carry tenant paths, host
names and control characters. It never goes into an alert: the check's errors and
reasons are fixed text, and the controller text is kept apart as "detail" for the
human report, cut down to printable ASCII, with undeclared steward IDs replaced,
and clipped to DETAIL_MAX (200) characters (clean_detail says exactly how).
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone

from cell import STEWARD_ID_RE, RuntimeFailure, run_cli  # load/cell.py
from fence import target_selector  # load/fence.py

DEFAULT_MAX_HEARTBEAT_AGE_S = 90
# --max-heartbeat-age above this is refused: a looser bound would count a steward
# that stopped heartbeating long ago as connected.
MAX_HEARTBEAT_AGE_CAP_S = 3600
# A last_seen further ahead of this host's clock than this is not believed: a
# heartbeat from the future (clock skew, a corrupt record) is unreadable, never fresh.
FUTURE_SKEW_TOLERANCE_S = 30
# Controller text (stderr, per-entry errors) is shown only in the human report,
# redacted and clipped to this; it never goes into an alert.
DETAIL_MAX = 200
# An ID in controller text: "steward-" and every ID character after it, with no
# length limit (a bound would leave the tail of a longer one in the text).
_ID_PREFIX_RE = re.compile(r"steward-[A-Za-z0-9-]*")
_TIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
# Only well-formed SGR (colours, bold) is removed as a sequence; see clean_detail.
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
ESC = chr(27)
# What withholds the detail once the colour sequences are gone: ESC, or any C1
# control character (U+0080 to U+009F), among them the 8-bit CSI (U+009B), OSC
# (U+009D) and ST (U+009C), which start and end sequences without an ESC.
# U+FFFD is what run_cli puts in place of a byte that is not UTF-8 (a raw 0x9B,
# say), so it withholds too.
_WITHHOLD_RE = re.compile("[" + ESC + chr(0x80) + "-" + chr(0x9F) + chr(0xFFFD) + "]")
# At most this many SGR-removal passes (nested sequences need more than one; the
# bound keeps a deeply nested input from taking quadratic time).
SGR_PASSES = 8
# The whole detail when controller text holds a control sequence other than SGR.
DETAIL_WITHHELD = "(withheld: the text held terminal control sequences other than colours)"
# clean_detail works on at most this many characters of controller text.
INPUT_MAX = 64 * 1024
# What clean_detail keeps: printable ASCII and the ASCII space; everything else goes.
_NOT_PRINTABLE_ASCII_RE = re.compile(r"[^\x20-\x7e]")
_WORD_RE = re.compile(r"^[a-z][a-z_-]{0,31}$")   # status and connection_state values


def heartbeat_age_problem(value) -> str | None:
    """None when value is a usable --max-heartbeat-age, else why not."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return "--max-heartbeat-age must be a finite number of seconds"
    if not 0 < value <= MAX_HEARTBEAT_AGE_CAP_S:
        return f"--max-heartbeat-age must be more than 0 and at most {MAX_HEARTBEAT_AGE_CAP_S} seconds"
    return None


def parse_time(value) -> datetime | None:
    """An RFC 3339 time as Go encodes it (up to nanoseconds), or None. Go's zero
    time (year 1) means never seen and is None too."""
    if not isinstance(value, str):
        return None
    m = _TIME_RE.match(value)
    if not m:
        return None
    frac = (m.group(2) or "")[:7]  # "." plus at most 6 digits
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        t = datetime.fromisoformat(m.group(1) + frac + tz)
    except ValueError:
        return None
    return None if t.year <= 1 else t


def _redact_word(word: str, declared: set[str]) -> str:
    """One space-free word with every steward ID that is not declared redacted.

    Scanning left to right, each "steward-" starts an ID: the longest run of
    [A-Za-z0-9-] after it. A declared ID is kept and the scan goes on after it.
    The first ID that is not declared is replaced by "steward-<undeclared>", and
    the rest of the word goes with it, whatever characters it holds."""
    # One pass with an index: no re-slicing of the remaining word, so the time is
    # linear in the word's length however many declared IDs it holds.
    out, pos = [], 0
    while True:
        i = word.find("steward-", pos)
        if i < 0:
            out.append(word[pos:])
            return "".join(out)
        out.append(word[pos:i])
        end = _ID_PREFIX_RE.match(word, i).end()
        if word[i:end] not in declared:
            out.append("steward-<undeclared>")
            return "".join(out)
        out.append(word[i:end])
        pos = end


def clean_detail(text, declared: set[str]) -> str:
    """Controller text for the human report only, in five steps:

    0. The text is clipped to INPUT_MAX (64 KiB) characters, so the work below is
       bounded however much the controller CLI wrote.
    1. Well-formed SGR sequences (ESC "[" digits and semicolons "m": colours and
       bold) are removed, again and again until none is left (removing one can
       complete another around it), for at most SGR_PASSES passes. If an ESC or
       any C1 control character (U+0080 to U+009F: the 8-bit CSI, OSC and ST
       among them) or U+FFFD (what run_cli puts for a byte that is not UTF-8)
       is still left after that (any other control sequence: cursor
       movement, a title, a malformed or unterminated one), the whole text is withheld and
       the detail is the fixed text DETAIL_WITHHELD. Parsing those sequences
       cannot be made safe: removing one too eagerly can take the "s" of
       "steward-" as its final byte, and leaving its visible part can put a
       space inside an ID. Either way part of an ID would show.
    2. Every character other than printable ASCII (U+0021 to U+007E) and the ASCII
       space is deleted: control characters (newline and tab included), and all
       non-ASCII text, such as other spaces, zero-width and combining characters,
       or lone surrogates. Deleting rather than replacing them with spaces joins
       the text on both sides, so an ID split by one of them is rejoined.
    3. In each space-separated word, the first steward ID that is not declared
       is replaced by "steward-<undeclared>", together with the rest of that
       word (_redact_word). Declared IDs before it are kept. Characters glued to
       an undeclared ID, such as "_", "." or "+", cannot leave part of it in
       the text, and the ID has no length limit. A declared ID that became
       glued to the next word (for example, by a deleted newline) is redacted
       with it: over-redaction is the safe side.
    4. Runs of spaces are collapsed, and the text is clipped to DETAIL_MAX
       characters."""
    text = terminal_safe(text)
    if text == DETAIL_WITHHELD:
        return text
    text = " ".join(_redact_word(w, declared) for w in text.split(" "))
    text = " ".join(text.split())
    return text[:DETAIL_MAX]


def terminal_safe(text) -> str:
    """Steps 0 to 2 of clean_detail, and the space collapse, without the steward
    ID redaction: the text clipped to INPUT_MAX, colour sequences removed, the
    whole text replaced by DETAIL_WITHHELD when an ESC, a C1 control or U+FFFD
    is left, then only printable ASCII and single spaces. The load driver puts
    every controller CLI output it records through this (load/driver.py _clip)."""
    text = ("" if text is None else str(text))[:INPUT_MAX]
    for _ in range(SGR_PASSES):
        stripped = _SGR_RE.sub("", text)
        if stripped == text:
            break
        text = stripped
    if _WITHHOLD_RE.search(text):
        return DETAIL_WITHHELD
    return " ".join(_NOT_PRINTABLE_ASCII_RE.sub("", text).split())


def _word(value) -> str | None:
    """A status or connection_state value as the controller sends it, or None. Any
    other text is not passed through: it would reach the report and the alert."""
    if value is None:
        return None
    return value if isinstance(value, str) and _WORD_RE.match(value) else "unrecognized"


def _key_id(key) -> str | None:
    if not isinstance(key, str) or "#" not in key:
        return None
    return key.rpartition("#")[2]


def _row(sid: str, data: dict, now: datetime, max_age: float) -> dict:
    conn, status = _word(data.get("connection_state")), _word(data.get("status"))
    last = parse_time(data.get("last_seen"))
    row = {"steward_id": sid, "connection_state": conn, "status": status, "last_seen": None,
           "heartbeat_age_s": None}
    if last is not None:
        ahead = (last - now).total_seconds()
        if ahead > FUTURE_SKEW_TOLERANCE_S:
            row.update(connected=False, unreadable=True,
                       error=f"last heartbeat time is more than {FUTURE_SKEW_TOLERANCE_S}s in the future")
            return row
        age = max(0.0, -ahead)   # within the tolerance ahead: treated as just now
        row["last_seen"] = last.strftime("%Y-%m-%dT%H:%M:%SZ")
        row["heartbeat_age_s"] = int(age)
    age = row["heartbeat_age_s"]
    row["connected"] = conn == "connected" or (status == "active" and age is not None and age <= max_age)
    return row


def _parse_entries(stdout: str, declared: set[str], now: datetime, max_age: float):
    """{steward_id: [row, ...]} for declared stewards, from `steward status --json`
    output. Raises ValueError when the output is not the expected JSON."""
    entries = json.loads(stdout)
    if not isinstance(entries, list) or not entries:
        raise ValueError("expected a non-empty JSON array")
    rows: dict[str, list[dict]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("an entry is not a JSON object")
        payload = entry.get("payload")
        data = payload.get("data") if isinstance(payload, dict) else None
        sid = data.get("id") if isinstance(data, dict) else None
        if not isinstance(sid, str):
            sid = _key_id(entry.get("key"))
        if sid not in declared:
            continue  # never reported, never named
        if entry.get("success") is True and isinstance(data, dict) and data.get("id") == sid:
            row = _row(sid, data, now, max_age)
        elif entry.get("success") is True:
            row = {"steward_id": sid, "connected": False, "unreadable": True,
                   "error": "the controller entry has no steward data"}
        else:
            row = {"steward_id": sid, "connected": False, "unreadable": True,
                   "error": "the controller reported a failed read",
                   "detail": clean_detail(entry.get("error") or "", declared)}
        rows.setdefault(sid, []).append(row)
    return rows


def _state_of(row: dict) -> tuple:
    return (row.get("connected"), row.get("unreadable", False), row.get("status"),
            row.get("connection_state"))


def check(comp: dict, runner, now: datetime | None = None,
          max_age: float = DEFAULT_MAX_HEARTBEAT_AGE_S) -> dict:
    """{"declared", "down", "error", "detail", "passed"}.

    Every declared real steward that is not connected, or whose state cannot be
    read, is one row of "down" with a "reason". "error" is a fixed description of
    what failed in the controller call itself; "detail" is the cleaned controller
    text behind it, for the human report only. passed is True only with no error
    and nothing down. Every field except "detail" (and a row's "detail") is built
    from fixed text and validated controller fields, so it may go into an alert."""
    problem = heartbeat_age_problem(max_age)
    if problem:
        raise ValueError(problem)
    declared_list = list(comp.get("real_stewards") or [])
    declared = set(declared_list)
    out = {"declared": declared_list, "down": [], "error": None, "detail": None, "passed": True}
    if not declared_list:
        return out
    if not all(isinstance(s, str) and STEWARD_ID_RE.fullmatch(s) for s in declared_list):
        raise ValueError("real_stewards holds a value that is not a steward ID")
    if not comp.get("controller_cli"):
        raise ValueError("composition has real_stewards but no controller_cli to read them with")
    now = now or datetime.now(timezone.utc)
    args = list(comp["controller_cli"]) + ["steward", "status", target_selector(declared_list), "--json"]

    def all_unreadable(why, detail=None):
        out["error"], out["detail"] = why, detail
        out["down"] = [{"steward_id": s, "connected": False, "unreadable": True, "error": why,
                        "reason": f"state cannot be read: {why}"} for s in declared_list]
        out["passed"] = False
        return out

    try:
        r = run_cli(runner, args)
    except RuntimeFailure:
        return all_unreadable("controller status call timed out")
    except OSError as e:
        return all_unreadable(f"controller CLI could not be run ({type(e).__name__})")
    stdout, stderr = r.stdout or "", r.stderr or ""
    rows = None
    if stdout.strip():
        try:
            rows = _parse_entries(stdout, declared, now, max_age)
        except (ValueError, AttributeError, TypeError) as e:
            if r.returncode == 0:
                return all_unreadable("controller status output was not the expected JSON",
                                      clean_detail(e, declared))
    if rows is None:
        if r.returncode == 0:
            return all_unreadable("controller status answered with empty output")
        detail = clean_detail(stderr or stdout or "", declared)
        # Read on the raw text: a long id: selector in the message would push the
        # phrase past the clipped detail.
        if "matched no stewards" in " ".join((stderr or stdout).split()):
            rows = {}   # a clean answer: none of the declared stewards is known
        else:
            return all_unreadable(f"controller status call failed (exit {r.returncode})", detail)
    elif r.returncode != 0:
        # The JSON names per-steward failures; the exit code still fails the check.
        out["error"] = f"controller status call failed (exit {r.returncode})"
        out["detail"] = clean_detail(stderr, declared) or None

    for sid in declared_list:
        got = rows.get(sid)
        if not got:
            out["down"].append({"steward_id": sid, "connected": False,
                                "reason": "unknown to the controller (not in its answer)"})
            continue
        if len({_state_of(x) for x in got}) > 1:
            out["down"].append({"steward_id": sid, "connected": False, "ambiguous": True,
                                "reason": f"listed {len(got)} times with different states",
                                "rows": got})
            continue
        row = dict(got[0])
        if row.get("unreadable"):
            row["reason"] = f"state cannot be read: {row['error']}"
            out["down"].append(row)
        elif not row["connected"]:
            row["reason"] = "not connected"
            out["down"].append(row)
    out["passed"] = not out["down"] and out["error"] is None
    return out


def alert_rows(down: list[dict]) -> list[dict]:
    """The down rows without controller text, for an alert's evidence."""
    def strip(row):
        r = {k: v for k, v in row.items() if k != "detail"}
        if "rows" in r:
            r["rows"] = [strip(x) for x in r["rows"]]
        return r
    return [strip(r) for r in down]


def describe(row: dict) -> str:
    """One line for a down steward: its id, why, and what the controller said."""
    parts = [row["steward_id"], row["reason"]]
    if row.get("heartbeat_age_s") is not None:
        parts.append(f"last heartbeat {row['heartbeat_age_s']}s ago")
    elif "status" in row and not row.get("unreadable"):
        parts.append("no heartbeat recorded")
    if row.get("status"):
        parts.append(f"status={row['status']}")
    if row.get("connection_state"):
        parts.append(f"connection={row['connection_state']}")
    if row.get("detail"):
        parts.append(f"controller said: {row['detail']}")
    if row.get("ambiguous"):
        for x in row["rows"]:
            parts.append("[" + ", ".join(f"{k}={x.get(k)}" for k in
                                         ("status", "connection_state", "heartbeat_age_s")) + "]")
    return "  ".join(parts)
