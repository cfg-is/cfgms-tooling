#!/usr/bin/env python3
"""validatorgate: whether the PR validator gate is live (DESIGN.md §7.1).

One host file holds the switch: CFGMS_VALIDATOR_GATE_FILE, default
~/.config/cfgms/validator-gate. The first word of its first non-blank line,
`1`, `on` or `live`, turns the gate on; anything else, or no file, leaves it off. The environment variable
CFGMS_VALIDATOR_GATE=1 or =0 overrides the file. scripts/lib/validator-gate.sh
reads the same file the same way for the shell scripts (po-act.sh,
pipeline-watch.sh).

Live: the `validator` status counts in the CI verdict, in the LANDING checks
signal, in enqueue and in the broken-develop check. Off: it is reported only.
"""
import os
from pathlib import Path

ON_WORDS = ("1", "on", "live")


def gate_file():
    v = os.environ.get("CFGMS_VALIDATOR_GATE_FILE", "")
    return Path(v) if v else Path.home() / ".config" / "cfgms" / "validator-gate"


def live():
    env = os.environ.get("CFGMS_VALIDATOR_GATE", "")
    if env in ("1", "0"):
        return env == "1"
    try:
        text = gate_file().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        words = line.split()
        if words:
            return words[0].lower() in ON_WORDS
    return False
