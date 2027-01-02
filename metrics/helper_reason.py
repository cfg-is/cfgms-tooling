"""Reason line of an Opus helper spawn (read by the gate and the usage report).

A brief that starts a helper on Opus carries one line at column 0:

    opus-class: authorization|trust|crypto|concurrency|large -- <what>
    opus-after: <agentId or "quoted description"> -- <what failed>

"large" is a piece that changes LARGE_FILES files or more and cannot be split. The
brief lists their paths; the gate counts them.
"""
from __future__ import annotations

import re

CLASSES = ("authorization", "trust", "crypto", "concurrency", "large")
LARGE_FILES = 10

_LINE = re.compile(r"^(opus-class|opus-after):[ \t]*(.*)$")
_BODY = re.compile(r'^(?:"([^"]+)"|(\S+))[ \t]+--[ \t]+(\S.*)$')
_FILE = re.compile(r"(?<![\w./-])(?:[\w.-]+/)+[\w.-]*[\w-]\.[A-Za-z]{1,5}\b")


def listed_files(prompt: object) -> int:
    """How many different repository files (folder/name.ext) a brief names."""
    if not isinstance(prompt, str):
        return 0
    return len({m.group(0) for m in _FILE.finditer(prompt.replace("/workspace/", ""))})


def parse_reason(prompt: object) -> tuple[str, str] | None:
    """Return ("class", name), ("after", helper) or ("bad", why); None if no line.

    The first line that starts with opus-class: or opus-after: decides.
    """
    if not isinstance(prompt, str):
        return None
    for line in prompt.splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        kind, rest = m.groups()
        b = _BODY.match(rest)
        if not b:
            return ("bad", f"{kind}: needs '<value> -- <what>'")
        value = (b.group(1) or b.group(2)).strip()
        if kind == "opus-class":
            if value not in CLASSES:
                return ("bad", f"class '{value[:30]}' is not one of {'|'.join(CLASSES)}")
            return ("class", value)
        return ("after", value)
    return None
