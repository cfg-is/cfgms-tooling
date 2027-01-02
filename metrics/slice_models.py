#!/usr/bin/env python3
"""Which model wrote each slice of an owner run, and how that slice fared.

    slice_models.py [--since DAYS] [--json]

Nobody has to record anything: the report joins two things that exist already.

  * state.jsonl of each run (CFGMS_FSM_RUNS_DIR): when a round of a slice was
    submitted, and what came of it (validator, checks, review, merge).
  * the session transcripts (CFGMS_AGENT_SESSIONS_BASE): each call that writes a
    file of the repository with the model that made it, and each helper with its
    model.

The writer of a round is who wrote the most files in it. Read it as an estimate:

  * Agents write most files with shell commands, and a transcript keeps no list
    of the changed files for a helper. So the files are read from the text of the
    command (a redirect, sed -i, a patch, a script that writes). A file named
    only by a shell variable is not seen. The rule is the same for every model.
    Measured on 2027-01-01 against the file changes that the harness records for
    an owner (1202 of them): the rule found 91%, and 72% of its hits were right.
  * The work between two submits of a run counts for the later one. An owner that
    builds two slices at the same time gives both to the one submitted first.
  * The changes of a reviewer or a judge do not count: they only test a check.
  * A round with no file seen has the writer "unknown".

The output holds counts, run keys and helper roles, never text of a brief. A run
key can be the id of a private item: do not publish the output.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))
from token_report import _family, _parse_time, extract_agent_spawns  # noqa: E402

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
_PATH = r"[\w./-]*[\w-]\.[A-Za-z]{1,5}"
_CD = re.compile(r"(?:^|[\s;&|(])cd\s+['\"]?([^\s;&|)'\"]+)")
_REDIRECT = re.compile(rf">{{1,2}}\s*['\"]?({_PATH})(?![\w/])")
_SED = re.compile(r"\b(?:sed|perl)(?:\s+-[\w.-]+)*?\s+-\w*i(?:'[^']*'|\"(?:\\.|[^\"\\])*\"|[^\n;&|'\"])*")
_PATCH = re.compile(rf"^\+\+\+ b/({_PATH})", re.M)
_SCRIPT_WRITE = re.compile(r"\.write(?:_text|lines)?\(|writeFileSync\(")
_LITERAL = re.compile(rf"['\"]({_PATH})['\"]")
_WORD = re.compile(rf"(?<![\w./$-])({_PATH})(?![\w/(])")
_WRITE_LINE = re.compile(r"=|open\(|Path\(|\bfor\b|^\s*(?:\w+\()?['\"]")
#: Roles that check work. One may change a file to test a test; that is no writing.
CHECK_ROLES = ("security-engineer", "qa-code-reviewer", "acceptance-checker", "judge", "pr-reviewer")
#: slice_transition event -> name in the report
OUTCOMES = {
    "fail": "validator_failed",
    "checks_failed": "checks_failed",
    "review_findings": "review_failed",
    "merged": "merged",
}
_RUN_ID = re.compile(r"^(.+)-\d{8}T\d{6}Z-[0-9a-f]+$")


def _rows(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with path.open("rb") as handle:
            for raw in handle:
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row
    except OSError:
        return


def read_rounds(run_dir: Path) -> list[dict[str, Any]]:
    """The submitted rounds of one run, oldest first, with their outcomes."""
    rounds: list[dict[str, Any]] = []
    by_key: dict[tuple[Any, Any], dict[str, Any]] = {}
    for row in _rows(run_dir / "state.jsonl"):
        if row.get("type") != "slice_transition":
            continue
        event, key = row.get("event"), (row.get("slice"), row.get("round"))
        if event == "submitted":
            ts = _parse_time(row.get("ts"))
            if ts is None:
                continue
            by_key[key] = {"slice": key[0], "round": key[1], "ts": ts, "outcomes": set()}
            rounds.append(by_key[key])
        elif event in OUTCOMES and key in by_key:
            by_key[key]["outcomes"].add(OUTCOMES[event])
    rounds.sort(key=lambda r: r["ts"])
    return rounds


def _repo_file(path: str, cwd: str) -> str | None:
    """The path inside the repository, or None for notes, claims and temp files."""
    full = os.path.normpath(path if path.startswith("/") else f"{cwd}/{path}")
    # An owner builds a second slice in a git worktree below /tmp.
    m = re.match(r"^(?:/workspace|/tmp/[^/]*(?:wt|worktree)[^/]*)/(?!\.git/)(.+)$", full)
    return m.group(1) if m else None


def files_written(command: str) -> set[str]:
    """The repository files that the text of a shell command writes."""
    moves = [(m.start(), m.group(1)) for m in _CD.finditer(command)]

    def cwd(at: int) -> str:
        here = "/workspace"
        for start, target in moves:
            if start < at:
                here = target if target.startswith("/") else f"{here}/{target}"
        return here

    hits = [(m.start(), m.group(1)) for rx in (_REDIRECT, _PATCH) for m in rx.finditer(command)]
    for sed in _SED.finditer(command):
        hits += [(sed.start() + m.start(), m.group(1)) for m in _WORD.finditer(sed.group(0))]
    if _SCRIPT_WRITE.search(command):
        at = 0
        for line in command.splitlines(keepends=True):
            if _WRITE_LINE.search(line):
                hits += [(at + m.start(), m.group(1)) for m in _LITERAL.finditer(line)]
            at += len(line)
    return {f for f in (_repo_file(path, cwd(at)) for at, path in hits) if f}


def read_session(session_dir: Path) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """(edits by tool call id, helpers by agent id) of one session folder."""
    edits: dict[str, dict[str, Any]] = {}
    helpers: dict[str, dict[str, Any]] = {}
    failed: set[str] = set()
    for path in sorted(session_dir.rglob("*.jsonl")):
        layer = "helper" if "subagents" in path.relative_to(session_dir).parts else "owner"
        for row in _rows(path):
            msg = row.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result" and block.get("is_error"):
                    failed.add(str(block.get("tool_use_id")))
                # A row can be stored twice; the copy without a model adds nothing.
                if block.get("type") != "tool_use" or not msg.get("model"):
                    continue
                ti = block.get("input") if isinstance(block.get("input"), dict) else {}
                if block.get("name") == "Bash":
                    files = files_written(str(ti.get("command") or ""))
                elif block.get("name") in EDIT_TOOLS:
                    one = _repo_file(str(ti.get("file_path") or ti.get("notebook_path") or ""), "/")
                    files = {one} if one else set()
                else:
                    continue
                ts = _parse_time(row.get("timestamp"))
                if ts is not None and files:
                    edits[str(block.get("id"))] = {
                        "ts": ts, "writer": f"{layer}:{_family(msg.get('model'))}", "files": files,
                        "agent": path.stem.removeprefix("agent-") if layer == "helper" else None}
        try:
            spawns = extract_agent_spawns(path)
        except OSError:
            continue
        for sp in spawns:
            ts = _parse_time(sp.get("ts"))
            if sp.get("tool") not in ("Agent", "Task") or ts is None:
                continue
            reason = sp.get("reason")
            helpers[str(sp["agent_id"])] = {
                "ts": ts, "role": sp.get("role") or "general-purpose",
                "model": _family(sp.get("model") or sp.get("requested_model")),
                "reason": ":".join(reason) if reason and reason[0] == "class" else (reason[0] if reason else None)}
    checkers = {agent for agent, h in helpers.items() if h["role"] in CHECK_ROLES}
    edits = {call: e for call, e in edits.items() if call not in failed and e["agent"] not in checkers}
    return edits, helpers


def sessions_by_run(sessions_dir: Path) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = defaultdict(list)
    for meta in sorted(sessions_dir.glob("*/meta.json")):
        try:
            run_id = json.loads(meta.read_text(encoding="utf-8")).get("run_id")
        except (OSError, ValueError, AttributeError):
            continue
        if run_id:
            found[str(run_id)].append(meta.parent)
    return found


def slice_rounds(runs_dir: Path, sessions_dir: Path, since: datetime | None) -> list[dict[str, Any]]:
    """One row per submitted round: who wrote it, which helpers ran, the outcome."""
    sessions = sessions_by_run(sessions_dir)
    out = []
    for state in sorted(runs_dir.glob("*/state.jsonl")):
        run_id = state.parent.name
        rounds = read_rounds(state.parent)
        if not rounds or (since is not None and rounds[-1]["ts"] < since):
            continue
        edits: dict[str, dict[str, Any]] = {}
        helpers: dict[str, dict[str, Any]] = {}
        for folder in sessions.get(run_id, []):
            e, h = read_session(folder)
            edits.update(e)
            helpers.update(h)
        m = _RUN_ID.match(run_id)
        before = None
        for rnd in rounds:
            def inside(item: dict[str, Any]) -> bool:
                return item["ts"] <= rnd["ts"] and (before is None or item["ts"] > before)

            files: dict[str, set[str]] = defaultdict(set)
            for e in filter(inside, edits.values()):
                files[e["writer"]] |= e["files"]
            wrote = {k: len(v) for k, v in sorted(files.items())}
            used: dict[str, int] = defaultdict(int)
            reasons: dict[str, int] = defaultdict(int)
            for h in filter(inside, helpers.values()):
                used[f"{h['role']}:{h['model']}"] += 1
                if h["model"] == "opus" and h["reason"]:
                    reasons[h["reason"]] += 1
            before = rnd["ts"]
            if since is not None and rnd["ts"] < since:
                continue
            out.append({
                "run": m.group(1) if m else run_id, "slice": rnd["slice"], "round": rnd["round"],
                "submitted": rnd["ts"].isoformat(),
                "writer": max(wrote, key=wrote.__getitem__) if wrote else "unknown",
                "files": wrote, "helpers": dict(sorted(used.items())),
                "opus_reasons": dict(sorted(reasons.items())), "outcomes": sorted(rnd["outcomes"])})
    return out


def summary(rounds: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Per writer: rounds, how they ended, and how many were rework.

    The writer of a round is who wrote the most files in it. `rework` is the number
    of rounds after the first one of the same slice in the same run.
    """
    per: dict[str, dict[str, int]] = {}
    for r in rounds:
        row = per.setdefault(r["writer"], dict.fromkeys(("rounds", "rework", *OUTCOMES.values()), 0))
        row["rounds"] += 1
        row["rework"] += r["round"] != 1
        for name in r["outcomes"]:
            row[name] += 1
    return dict(sorted(per.items()))


def main(argv: list[str] | None = None) -> int:
    home = Path.home() / ".cache"
    ap = argparse.ArgumentParser(description="Which model wrote each slice, and how the slice fared.")
    ap.add_argument("--since", type=float, metavar="DAYS", help="Only rounds submitted in the last N days.")
    ap.add_argument("--json", action="store_true", help="Print the rounds and the summary as JSON.")
    ap.add_argument("--runs-dir", type=Path,
                    default=Path(os.environ.get("CFGMS_FSM_RUNS_DIR") or home / "cfgms-fsm-runs"))
    ap.add_argument("--sessions-dir", type=Path,
                    default=Path(os.environ.get("CFGMS_AGENT_SESSIONS_BASE") or home / "cfgms-agent-sessions"))
    args = ap.parse_args(argv)
    for folder in (args.runs_dir, args.sessions_dir):
        if not folder.is_dir():
            print(f"slice_models: no such folder: {folder}", file=sys.stderr)
            return 2
    since = datetime.now(timezone.utc) - timedelta(days=args.since) if args.since is not None else None
    rounds = slice_rounds(args.runs_dir, args.sessions_dir, since)
    per = summary(rounds)
    if args.json:
        json.dump({"rounds": rounds, "by_writer": per}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    for r in rounds:
        files = " ".join(f"{k}={v}" for k, v in r["files"].items()) or "-"
        helpers = " ".join(f"{k}x{v}" for k, v in r["helpers"].items()) or "-"
        print(f"{r['run']} s{r['slice']}r{r['round']}  files: {files}  helpers: {helpers}  "
              f"-> {','.join(r['outcomes']) or 'open or replaced'}")
    names = ("rounds", "rework", *OUTCOMES.values())
    print("\n" + f"{'writer':<18}" + "".join(f"{n:>18}" for n in names))
    for writer, row in per.items():
        print(f"{writer:<18}" + "".join(f"{row[n]:>18}" for n in names))
    return 0


if __name__ == "__main__":
    sys.exit(main())
