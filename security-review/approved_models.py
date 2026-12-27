#!/usr/bin/env python3
"""The one list of models that may start on a metered model harness.

Ollama bills by use, so only the project owner decides which models run.
This file is the only place the list lives. Every path that can start an
Ollama cloud model (the `ollama` and `opencode_agent` roster lanes, the
agentic verifier, `verify.py`, `adversarial.py`, the output-cap fallback in
`resume.py`, `launch-investigator` in `agent-dispatch.sh`, and the
`beside-review` verb) asks this module first and stops before any container
or request starts.

There is no environment variable and no config key that widens the list.
Only the project owner widens it, by a change of this file.

The `opencode` harness (OpenCode Zen) has an empty list: no OpenCode Zen
model is approved at present. The `claude` and `codex` harnesses are named
as not metered by this list (`agy` too, for `beside-review` only). Every other
harness name is refused, by exact match: the list fails closed.

Command line (used by agent-dispatch.sh):
    approved_models.py check <harness> <model>   exit 0 when allowed or unlisted,
                                                 exit 2 and a refusal line when not
"""
from __future__ import annotations

import sys

APPROVED_OLLAMA_MODELS = (
    "glm-5.3-flash:cloud",
    "deepseek-v4.1-flash:cloud",
)

# harness -> models the project owner approved. A harness that is a key here
# is checked. A harness that is not a key here is not governed by this list.
APPROVED_MODELS = {
    "ollama": APPROVED_OLLAMA_MODELS,
    "opencode_agent": APPROVED_OLLAMA_MODELS,
    "opencode": (),
}


# Harnesses named as not metered by this list. A name that is neither here nor
# in APPROVED_MODELS is refused.
UNGOVERNED_HARNESSES = ("claude", "codex")
BESIDE_UNGOVERNED = ("agy",)


class ModelNotApproved(ValueError):
    """The model is not on the list for its harness."""


def refusal(harness: str, model: str, ungoverned: "tuple[str, ...]" = UNGOVERNED_HARNESSES) -> "str | None":
    """None when the pair may start. Otherwise one clear refusal line.

    `ungoverned` names the harnesses that this list does not meter. A harness
    that is neither in `ungoverned` nor in APPROVED_MODELS is refused."""
    if harness in ungoverned and harness not in APPROVED_MODELS:
        return None
    if harness not in APPROVED_MODELS:
        return (
            f"MODEL_NOT_APPROVED: harness {harness!r} is not known to the model list "
            f"(known: {', '.join(sorted(APPROVED_MODELS))}; not metered: {', '.join(ungoverned)}). "
            "Only the project owner widens this list, by a change of "
            "security-review/approved_models.py. No setting or environment variable overrides it."
        )
    allowed = APPROVED_MODELS[harness]
    if model in allowed:
        return None
    listing = ", ".join(allowed) if allowed else "(none: no model is approved for this harness)"
    return (
        f"MODEL_NOT_APPROVED: harness {harness!r} may not run model {model!r}. "
        f"Approved list for {harness!r}: {listing}. "
        "Only the project owner widens this list, by a change of "
        "security-review/approved_models.py. No setting or environment variable overrides it."
    )


def require(harness: str, model: str) -> None:
    """Raise ModelNotApproved when the pair may not start."""
    line = refusal(harness, model)
    if line is not None:
        raise ModelNotApproved(line)


def main(argv: "list[str]") -> int:
    if len(argv) != 3 or argv[0] != "check":
        print("usage: approved_models.py check <harness> <model>", file=sys.stderr)
        return 1
    line = refusal(argv[1], argv[2])
    if line is None:
        return 0
    print(line)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
