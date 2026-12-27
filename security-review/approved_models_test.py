#!/usr/bin/env python3
"""approved_models.py: the match is the whole name, never a prefix."""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import approved_models  # noqa: E402

FAILURES: list = []


def check(cond, name, detail=""):
    if cond:
        print(f"  [PASS] {name}")
    else:
        FAILURES.append(name)
        print(f"  [FAIL] {name}" + (f"\n         {detail}" if detail else ""))


ALLOWED = ("glm-5.3-flash:cloud", "deepseek-v4.1-flash:cloud")
NEAR = ("glm-5.3:cloud", "glm-5.3-flash", "GLM-5.3-flash:cloud", "glm-5.3-flash:cloud ",
        " glm-5.3-flash:cloud", "glm-5.3-flash:cloud,glm-5.3:cloud", "glm-5.3-flash:cloud2",
        "glm-5.3-flash:cloud\n", "deepseek-v4.1-flash", "deepseek-v4.1:cloud", "")


def test_exact_match_on_every_governed_harness():
    for harness in ("ollama", "opencode_agent"):
        for model in ALLOWED:
            check(approved_models.refusal(harness, model) is None, f"{harness}:{model} passes")
        for model in NEAR:
            line = approved_models.refusal(harness, model)
            check(line is not None and "MODEL_NOT_APPROVED" in line and "project owner" in line,
                  f"{harness}:{model!r} is refused", str(line))
    for model in ALLOWED + NEAR + ("qwen3-coder", "glm-4.6", "big-pickle"):
        check(approved_models.refusal("opencode", model) is not None, f"opencode:{model!r} is refused (empty list)")


def test_named_harnesses_are_not_governed_and_every_other_name_is_refused():
    for harness in ("claude", "codex"):
        check(approved_models.refusal(harness, "anything") is None, f"{harness} is not governed")
    for harness in ("Ollama", "OLLAMA", "ollama ", " ollama", "", "opencode-agent", "opencode_agent2",
                    "agy", "gemini", "Claude", "codex "):
        line = approved_models.refusal(harness, "glm-5.3-flash:cloud")
        check(line is not None and "MODEL_NOT_APPROVED" in line, f"unknown harness {harness!r} is refused", str(line))
    check(approved_models.refusal("agy", "anything", approved_models.BESIDE_UNGOVERNED) is None,
          "agy is named as not governed for beside-review only")
    check(approved_models.refusal("Agy", "anything", approved_models.BESIDE_UNGOVERNED) is not None,
          "beside-review: Agy is refused (exact match)")
    check(approved_models.refusal("ollama", "glm-5.3:cloud", approved_models.BESIDE_UNGOVERNED) is not None,
          "beside-review: a governed harness is still checked")


def test_cli():
    script = str(Path(__file__).resolve().parent / "approved_models.py")
    for model, rc in (("glm-5.3-flash:cloud", 0), ("glm-5.3:cloud", 2), ("glm-5.3-flash:cloud ", 2)):
        p = subprocess.run([sys.executable, "-I", script, "check", "ollama", model], capture_output=True, text=True)
        check(p.returncode == rc, f"CLI check ollama {model!r} exits {rc}", p.stdout + p.stderr)
    for harness in ("Ollama", "agy", ""):
        p = subprocess.run([sys.executable, "-I", script, "check", harness, "glm-5.3-flash:cloud"], capture_output=True, text=True)
        check(p.returncode == 2, f"CLI check {harness!r} (unknown harness) exits 2", p.stdout + p.stderr)
    check(approved_models.main(["bad"]) == 1, "CLI usage error exits 1")


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if FAILURES:
        print(f"FAILED: {FAILURES}")
        return 1
    print("All approved_models.py checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
