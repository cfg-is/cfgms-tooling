#!/usr/bin/env python3
"""PreToolUse(Agent) gate: helpers run on Sonnet; Opus needs a fixed-form reason.

Reads the hook JSON on stdin. Exit 2 plus a message on stderr blocks the call;
any other outcome allows it. It never blocks on its own failure.

Only when CFGMS_AUTONOMOUS=true. Never checked: fork, and a call with no model to an agent
definition in $CLAUDE_PROJECT_DIR/.claude/agents/<type>.md that sets its own
model:. An explicit Opus model on such an agent is gated like any other.
  * model names Opus -> brief needs `opus-class:` or `opus-after:` (see
    metrics/helper_reason.py). opus-class: large needs LARGE_FILES different file
    paths in the brief; whether the piece could be split is not judged. For opus-after the named helper must appear in the
    session transcript (hook field transcript_path) as an earlier helper that was
    not Opus, by agentId or by its description in double quotes, and not still
    running (a background launch with no finish note). Success is not judged. A transcript that cannot be read leaves it unverified and allowed.
  * no model (or "inherit") -> the helper takes CLAUDE_CODE_SUBAGENT_MODEL; the
    call is refused when that is not Sonnet/Haiku, so a helper never inherits
    the owner's Opus by accident.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "metrics"))
from helper_reason import CLASSES, LARGE_FILES, listed_files, parse_reason  # noqa: E402

FORM = (
    "opus-class: " + "|".join(CLASSES) + " -- <what>   or   "
    'opus-after: <agentId or "quoted description"> -- <what failed>'
)


def pins_model(project_dir: str, subagent_type: object) -> str | None:
    """The `model:` an agent definition pins, lower case; "?" if it cannot be read."""
    if not isinstance(subagent_type, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", subagent_type):
        return None
    path = Path(project_dir) / ".claude" / "agents" / f"{subagent_type}.md"
    if not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "?"
    fences = 0
    for line in lines:
        if line.strip() == "---":
            fences += 1
            if fences == 2:
                return None
        elif fences == 1:
            m = re.match(r"model:[ \t]*([^ \t#]+)", line)
            if m:
                return m.group(1).strip("\"'").lower()
    return None


_FINISHED = re.compile(rb'<task-id>([^<]+)</task-id>|<agent-message from="([^"]+)"')


def helper_state(transcript: object, token: str) -> str | None:
    """State of an earlier non-Opus helper named by agentId or description.

    "done", "running" (background spawn with no finish note yet), "missing", or
    None when the transcript cannot be read. Success is not judged.
    """
    if not isinstance(transcript, str) or not transcript:
        return None
    pending: dict[str, dict] = {}
    launched: dict[str, bool] = {}  # agentId -> still a background launch
    finished: set[str] = set()
    try:
        with open(transcript, "rb") as fh:
            for raw in fh:
                for m in _FINISHED.finditer(raw):
                    finished.add((m.group(1) or m.group(2)).decode("utf-8", "replace").strip())
                if b'"Agent"' not in raw and b'"agentId"' not in raw:
                    continue
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                msg = row.get("message") if isinstance(row, dict) else None
                content = msg.get("content") if isinstance(msg, dict) else None
                if not isinstance(content, list):
                    continue
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "tool_use" and b.get("name") == "Agent":
                        i = b.get("input") if isinstance(b.get("input"), dict) else {}
                        pending[str(b.get("id"))] = i
                    elif b.get("type") == "tool_result":
                        i = pending.get(str(b.get("tool_use_id")))
                        if i is None:
                            continue
                        res = row.get("toolUseResult")
                        res = res if isinstance(res, dict) else {}
                        models = f"{i.get('model') or ''} {res.get('resolvedModel') or ''}".lower()
                        aid = res.get("agentId")
                        if token in (aid, i.get("description")) and "opus" not in models:
                            launched[str(aid or token)] = res.get("status") == "async_launched"
    except OSError:
        return None
    if not launched:
        return "missing"
    if any(not bg or aid in finished for aid, bg in launched.items()):
        return "done"
    return "running"


def decide(payload: object, env: dict[str, str]) -> str | None:
    """None to allow, else the refusal message."""
    if env.get("CFGMS_AUTONOMOUS") != "true" or not isinstance(payload, dict):
        return None
    ti = payload.get("tool_input")
    if not isinstance(ti, dict):
        return None
    st = ti.get("subagent_type")
    if st == "fork":
        return None
    model = ti.get("model")
    if model is not None and not isinstance(model, str):
        return None
    model = (model or "").strip().lower()
    project = env.get("CLAUDE_PROJECT_DIR") or str(Path(__file__).resolve().parents[3])
    pin = pins_model(project, st) if st not in ("", None, "general-purpose") else None
    pinned = pin is not None
    if model in ("", "inherit"):
        sub = env.get("CLAUDE_CODE_SUBAGENT_MODEL", "").lower()
        if pinned or "sonnet" in sub or "haiku" in sub:
            return None
        return "BLOCKED: helpers run on Sonnet. Pass model: sonnet on this Agent call."
    if "opus" not in model or pin == "?" or (pin and "opus" in pin):
        return None  # not Opus, or Opus asked of an agent that already runs on Opus
    reason = parse_reason(ti.get("prompt"))
    if reason is None:
        return f"BLOCKED: helpers run on Sonnet. For Opus add one line to the brief: {FORM}. Or pass model: sonnet."
    kind, value = reason
    if kind == "bad":
        return f"BLOCKED: Opus reason is malformed ({value}). Form: {FORM}"
    if kind == "class" and value == "large":
        named = listed_files(ti.get("prompt"))
        if named < LARGE_FILES:
            return (f"BLOCKED: opus-class large is for a piece that changes {LARGE_FILES} or more files and "
                    f"cannot be split. This brief names {named}. List each file by its full path "
                    "(folder/name.ext), or split the piece, or pass model: sonnet.")
    if kind == "after":
        state = helper_state(payload.get("transcript_path"), value)
        if state == "missing":
            return (f"BLOCKED: opus-after '{value[:60]}' matches no earlier Sonnet helper of this "
                    "session. Name it by the agentId from its result, or by its description in double quotes.")
        if state == "running":
            return f"BLOCKED: opus-after '{value[:60]}' is still running. Wait for it to finish."
    return None


def main() -> int:
    try:
        msg = decide(json.load(sys.stdin), dict(os.environ))
    except Exception:
        return 0
    if msg:
        print(msg, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
