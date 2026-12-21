#!/usr/bin/env python3
"""PreToolUse(Agent) gate: helpers run on Sonnet; Opus needs a fixed-form reason.

Reads the hook JSON on stdin. Exit 2 plus a message on stderr blocks the call;
any other outcome allows it. It never blocks on its own failure.

Only when CFGMS_AUTONOMOUS=true. Never checked: fork, and agent definitions in
$CLAUDE_PROJECT_DIR/.claude/agents/<type>.md that set their own model:.
  * model names Opus -> brief needs `opus-class:` or `opus-after:` (see
    metrics/helper_reason.py). For opus-after the named helper must appear in the
    session transcript (hook field transcript_path) as an earlier helper that was
    not Opus. A transcript that cannot be read leaves it unverified and allowed.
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
from helper_reason import CLASSES, parse_reason  # noqa: E402

FORM = (
    "opus-class: " + "|".join(CLASSES) + " -- <what>   or   "
    "opus-after: <name or id of the failed Sonnet helper> -- <what failed>"
)


def pins_model(project_dir: str, subagent_type: object) -> bool:
    if not isinstance(subagent_type, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", subagent_type):
        return False
    path = Path(project_dir) / ".claude" / "agents" / f"{subagent_type}.md"
    if not path.is_file():
        return False
    fences = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip() == "---":
            fences += 1
            if fences == 2:
                return False
        elif fences == 1 and re.match(r"model:[ \t]*[^ \t#]", line):
            return True
    return False


def earlier_non_opus_helper(transcript: object, token: str) -> bool | None:
    """True: found as a non-Opus helper. False: not found. None: cannot tell."""
    if not isinstance(transcript, str) or not transcript:
        return None
    pending: dict[str, dict] = {}
    found = False
    try:
        with open(transcript, "rb") as fh:
            for raw in fh:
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
                        names = {i.get("name"), i.get("description"), res.get("agentId")}
                        models = f"{i.get('model') or ''} {res.get('resolvedModel') or ''}".lower()
                        if token in names and "opus" not in models:
                            found = True
    except OSError:
        return None
    return found


def decide(payload: object, env: dict[str, str]) -> str | None:
    """None to allow, else the refusal message."""
    if env.get("CFGMS_AUTONOMOUS") != "true" or not isinstance(payload, dict):
        return None
    ti = payload.get("tool_input")
    if not isinstance(ti, dict):
        return None
    st = ti.get("subagent_type")
    project = env.get("CLAUDE_PROJECT_DIR") or str(Path(__file__).resolve().parents[3])
    if st == "fork" or (st not in ("", None, "general-purpose") and pins_model(project, st)):
        return None
    model = ti.get("model")
    if model is not None and not isinstance(model, str):
        return None
    model = (model or "").strip().lower()
    if model in ("", "inherit"):
        sub = env.get("CLAUDE_CODE_SUBAGENT_MODEL", "").lower()
        if "sonnet" in sub or "haiku" in sub:
            return None
        return "BLOCKED: helpers run on Sonnet. Pass model: sonnet on this Agent call."
    if "opus" not in model:
        return None
    reason = parse_reason(ti.get("prompt"))
    if reason is None:
        return f"BLOCKED: helpers run on Sonnet. For Opus add one line to the brief: {FORM}. Or pass model: sonnet."
    kind, value = reason
    if kind == "bad":
        return f"BLOCKED: Opus reason is malformed ({value}). Form: {FORM}"
    if kind == "after" and earlier_non_opus_helper(payload.get("transcript_path"), value) is False:
        return f"BLOCKED: opus-after names '{value[:40]}', but this session ran no such Sonnet helper."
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
