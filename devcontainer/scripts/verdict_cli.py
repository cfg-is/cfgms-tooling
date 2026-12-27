#!/usr/bin/env python3
"""The command-line providers of the verdict container: agy and Codex.

Runs INSIDE the container, called by verdict_agent.py. Ollama is a model behind
our own loop with our four read tools (verdict_agent.ask_provider). agy and
Codex are whole agents: each runs its own loop over the read-only snapshot, so
this module starts the command once, with the prompt, and returns its final
answer and its token counts. Everything after that (the answer check, the
files written) is the same code as for Ollama; the verdict contract does not
change.

agy holds NO real token: its login files are dummies and the container has no
network; the host proxy (scripts/beside_proxy.py) adds the real token and
forwards to the one model host. Codex is not released (see beside_review.py).

WHAT THE CONTAINER LIMITS, because the command cannot be limited enough:
  - agy has no documented way to switch off its own tools. Measured: in print
    mode a shell command is denied (`denied_actions`), `--mode plan` keeps it
    from editing the source, but its file tool CAN read a file outside the
    workspace. So agy is assumed able to read its own login copy. The
    container therefore holds nothing worth reading: dummy login values, a
    read-only source, and no network.
  - Codex runs with `--sandbox read-only` (its own shell cannot write) and the
    same login-copy rules.
Neither command is given a GitHub credential, the lease, or a Claude login:
the container has none.

What these commands do NOT report: which files the model read. The usage file
carries null for files_read, read_outside_diff and tool_calls: "not reported".
"""
import json
import os
import re
import subprocess
import sys

CLI_PROVIDERS = ("agy", "codex")

MAX_PROMPT_BYTES = 110000  # one argv string is limited to 131072 bytes on Linux
MAX_LAST_MESSAGE = 1 << 20
MIN_TIMEOUT = 15.0  # seconds; a test may lower it

FINDING_SCHEMA = {
    "type": "object",
    "properties": {
        "file": {"type": "string"},
        "line": {"type": "integer"},
        "severity": {"type": "string", "enum": ["info", "low", "medium", "high", "critical"]},
        "text": {"type": "string"},
        "can_hurt": {"type": "string"},
    },
    "required": ["file", "line", "severity", "text", "can_hurt"],
    "additionalProperties": False,
}
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
        "findings": {"type": "array", "items": FINDING_SCHEMA},
        "coverage": {
            "type": "object",
            "properties": {k: {"type": "array", "items": {"type": "string"}}
                           for k in ("files_read", "files_not_read", "callers_checked", "criteria_checked")},
            "required": ["files_read", "files_not_read", "callers_checked", "criteria_checked"],
            "additionalProperties": False,
        },
    },
    "required": ["verdict", "findings"],
    "additionalProperties": False,
}


class CliError(Exception):
    """The reason is a short token (timeout, login_expired, ...), never model text."""


def agy_bin():
    return os.environ.get("CFGMS_VERDICT_AGY_BIN", "/usr/local/bin/agy")


def codex_bin():
    return os.environ.get("CFGMS_VERDICT_CODEX_BIN", "codex")


def _base_env():
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "LANG": "C.UTF-8"}
    ca = os.environ.get("CFGMS_VERDICT_CA")
    if ca:
        # the CA of this run (agy has no network; its calls go to the host proxy)
        env["SSL_CERT_FILE"] = ca
    return env


def build_command(provider, model, prompt, snapshot, input_dir, schema_path, last_message_path, timeout):
    """(argv, stdin text or None, environment). No shell is involved."""
    if provider == "agy":
        # --mode plan: the model proposes, it does not edit. --sandbox: terminal
        # restrictions. --print-timeout ends the turn before our own limit.
        # The prompt is one argv string, so it is checked for size.
        if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
            raise CliError("prompt_too_big")
        env = _base_env()
        env["HOME"] = os.environ.get("CFGMS_VERDICT_AGY_HOME", "/home/agent/agy-home")
        argv = [agy_bin(), "--print", prompt, "--json-schema", schema_path, "--output-format", "json",
                "--sandbox", "--mode", "plan", "--model", model, "--disable-slash-commands",
                "--add-dir", input_dir, "--print-timeout", f"{max(10, int(timeout) - 10)}s"]
        return argv, None, env
    if provider == "codex":
        env = _base_env()
        env["HOME"] = "/home/agent"
        env["CODEX_HOME"] = os.environ.get("CFGMS_VERDICT_CODEX_HOME", "/home/agent/codex-home")
        argv = [codex_bin(), "exec", "--model", model, "--sandbox", "read-only", "--skip-git-repo-check",
                "--ephemeral", "--ignore-user-config", "--ignore-rules", "--output-schema", schema_path,
                "--output-last-message", last_message_path, "--json", "-C", snapshot, "-"]
        return argv, prompt, env
    raise CliError("provider_unsupported")


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def parse_agy(stdout):
    """(structured answer dict or None, final text, tokens_prompt, tokens_completion, turns)."""
    try:
        obj = json.loads(stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else stdout)
    except ValueError:
        raise CliError("provider_bad_json")
    if not isinstance(obj, dict):
        raise CliError("provider_bad_json")
    if obj.get("status") != "SUCCESS":
        err = obj.get("error")
        low = err.lower() if isinstance(err, str) else ""
        raise CliError("login_expired" if ("authentic" in low or "logged in" in low) else "agy_error")
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    so = obj.get("structured_output")
    text = obj.get("response") if isinstance(obj.get("response"), str) else ""
    return (so if isinstance(so, dict) else None, text,
            _int(usage.get("input_tokens")), _int(usage.get("output_tokens")), _int(obj.get("num_turns")))


def parse_codex_events(stdout):
    """(tokens_prompt, tokens_completion, turns) from the JSONL events; a line
    that is not an event is skipped."""
    pt = ct = turns = 0
    for line in (stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else stdout).splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "turn.completed":
            turns += 1
            u = ev.get("usage")
            if isinstance(u, dict):
                pt += _int(u.get("input_tokens"))
                ct += _int(u.get("output_tokens"))
    return pt, ct, turns


def _failure_token(provider, rc, text):
    low = (text or "").lower()
    if "rate limit" in low or "usage limit" in low or "quota" in low:
        return "rate_limited"
    if "log in" in low or "logged in" in low or "authentic" in low or "401" in low or "sign in" in low:
        return "login_expired"
    return f"{provider}_failed"


def run(provider, model, prompt, timeout, snapshot, input_dir, work, final_answer):
    """One command, one answer. Returns (parsed dict or None, tokens_prompt,
    tokens_completion, turns). `final_answer` is verdict_agent.final_answer
    (the strict whole-message JSON rule). Raises CliError(token)."""
    schema_path = os.path.join(work, "answer-schema.json")
    last_path = os.path.join(work, "last-message.txt")
    with open(schema_path, "w", encoding="utf-8") as fh:
        json.dump(ANSWER_SCHEMA, fh)
    argv, stdin_text, env = build_command(provider, model, prompt, snapshot, input_dir, schema_path, last_path, timeout)
    try:
        p = subprocess.run(argv, input=stdin_text.encode("utf-8") if stdin_text is not None else None,
                           stdin=None if stdin_text is not None else subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=snapshot,
                           timeout=max(MIN_TIMEOUT, float(timeout)))
    except subprocess.TimeoutExpired:
        raise CliError("timeout")
    except OSError:
        raise CliError("cli_missing")
    if provider == "agy":
        try:
            obj, text, pt, ct, turns = parse_agy(p.stdout)
        except CliError as e:
            if str(e) == "provider_bad_json" and p.returncode != 0:
                raise CliError(_failure_token(provider, p.returncode, p.stderr.decode("utf-8", "replace")))
            raise
        parsed = obj if obj is not None else final_answer(text)
        return parsed, pt, ct, turns
    # codex
    pt, ct, turns = parse_codex_events(p.stdout)
    if p.returncode != 0:
        raise CliError(_failure_token(provider, p.returncode,
                                      p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")))
    try:
        with open(last_path, "rb") as fh:
            raw = fh.read(MAX_LAST_MESSAGE + 1)
    except OSError:
        raise CliError("no_answer")
    if len(raw) > MAX_LAST_MESSAGE:
        raise CliError("answer_too_big")
    return final_answer(raw.decode("utf-8", "replace")), pt, ct, turns


if __name__ == "__main__":
    sys.exit(2)
