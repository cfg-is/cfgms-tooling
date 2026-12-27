#!/usr/bin/env python3
"""The verdict contract of a reviewer that runs beside the Claude reviewer.

A "beside" reviewer is a model on another provider that reviews the same PR
head as the Claude acceptance reviewer and is only RECORDED. Claude's verdict
decides every merge; nothing here may ever reach GitHub, a label, a project
field or the merge queue.

The container writes two files and the host checks both with the strict rules
below before it writes a record. A verdict is trusted only after this check:

  answer.json   {"role", "head_sha", "verdict", "findings"}
  usage.json    {"tokens_prompt", "tokens_completion", "turns", "tool_calls",
                 "files_read", "read_outside_diff", "changed_code_files",
                 "changed_code_read", "claimed_not_seen", "dropped_results",
                 "coverage"}   (tool_calls, files_read and read_outside_diff may
                 be null: a command-line provider does not report them)

  role       the role asked for (for example "acceptance-review")
  head_sha   40 hex characters; must be the head the host collected
  verdict    "PASS" or "FAIL"
  findings   a list; each item has exactly: file, line, severity, text,
             can_hurt. `file` must be a regular file of the snapshot (the
             source at the head), so a finding about a file that is not
             there is no verdict. A FAIL needs at least one finding. A PASS
             may not carry a finding of severity high or critical, or one
             whose can_hurt starts with "yes": that is a contradiction and
             is NO_VERDICT, not a PASS.

No answer, bad JSON, an unknown key, a wrong role, a wrong head, a finding
that names no file of the snapshot, or a time-out is NO_VERDICT with the
reason. It is never PASS.

The host adds provider, model, seconds and tokens when it writes the record.
"""
import json
import os
import re
import sys

PASS = "PASS"
FAIL = "FAIL"
NO_VERDICT = "NO_VERDICT"

SEVERITIES = ("info", "low", "medium", "high", "critical")
ANSWER_KEYS = {"role", "head_sha", "verdict", "findings"}
FINDING_KEYS = {"file", "line", "severity", "text", "can_hurt"}
USAGE_INT_KEYS = ("tokens_prompt", "tokens_completion", "turns", "tool_calls", "files_read",
                  "changed_code_files", "changed_code_read", "claimed_not_seen", "dropped_results")
USAGE_KEYS = set(USAGE_INT_KEYS) | {"read_outside_diff", "coverage"}
COVERAGE_KEYS = ("files_read", "files_not_read", "callers_checked", "criteria_checked")
SHALLOW_BELOW = 0.8  # fewer than this share of the changed code files read: the run is shallow
YES_RE = re.compile(r"\s*yes\b", re.IGNORECASE)
MAX_FINDINGS = 50
MAX_TEXT = 4000
MAX_BYTES = 1 << 20

HEAD_RE = re.compile(r"[0-9a-f]{40}")
ROLE_RE = re.compile(r"[a-z][a-z0-9-]{0,40}")


class Invalid(Exception):
    """The reason is a short token, never model text."""


def _load_object(raw, what):
    if raw is None or len(raw) == 0:
        raise Invalid(f"{what}_missing")
    if len(raw) > MAX_BYTES:
        raise Invalid(f"{what}_too_big")
    try:
        data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except (ValueError, UnicodeDecodeError):
        raise Invalid(f"{what}_bad_json")
    if not isinstance(data, dict):
        raise Invalid(f"{what}_not_an_object")
    return data


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def snapshot_file(root, rel):
    """True when `rel` names a regular file inside the snapshot `root`.

    A symbolic link, an absolute path, `..` and a name with a NUL are never a
    file of the snapshot."""
    if not isinstance(rel, str) or not rel or "\x00" in rel or len(rel) > 1024:
        return False
    if rel.startswith("/") or "\\" in rel:
        return False
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    full = os.path.join(root, *parts)
    # no link anywhere on the way
    cur = root
    for p in parts:
        cur = os.path.join(cur, p)
        if os.path.islink(cur):
            return False
    return os.path.isfile(full)


def check_answer(raw, role, head_sha, snapshot_root):
    """Return the checked answer dict, or raise Invalid(reason)."""
    data = _load_object(raw, "answer")
    if set(data) != ANSWER_KEYS:
        raise Invalid("answer_keys")
    if not isinstance(data["role"], str) or data["role"] != role:
        raise Invalid("wrong_role")
    if not isinstance(data["head_sha"], str) or not HEAD_RE.fullmatch(data["head_sha"]):
        raise Invalid("head_malformed")
    if data["head_sha"] != head_sha:
        raise Invalid("wrong_head")
    if data["verdict"] not in (PASS, FAIL):
        raise Invalid("bad_verdict")
    findings = data["findings"]
    if not isinstance(findings, list) or len(findings) > MAX_FINDINGS:
        raise Invalid("bad_findings")
    for f in findings:
        if not isinstance(f, dict) or set(f) != FINDING_KEYS:
            raise Invalid("finding_keys")
        if not _is_int(f["line"]) or f["line"] < 0:
            raise Invalid("finding_line")
        if f["severity"] not in SEVERITIES:
            raise Invalid("finding_severity")
        for k in ("text", "can_hurt"):
            if not isinstance(f[k], str) or not f[k].strip() or len(f[k]) > MAX_TEXT:
                raise Invalid(f"finding_{k}")
        if not snapshot_file(snapshot_root, f["file"]):
            raise Invalid("finding_file_not_in_snapshot")
    if data["verdict"] == FAIL and not findings:
        raise Invalid("fail_without_findings")
    if data["verdict"] == PASS and any(
            f["severity"] in ("high", "critical") or YES_RE.match(f["can_hurt"]) for f in findings):
        raise Invalid("pass_with_serious_finding")
    return data


def check_usage(raw):
    data = _load_object(raw, "usage")
    if set(data) != USAGE_KEYS:
        raise Invalid("usage_keys")
    # a command that does not report these (agy, Codex) writes null: "not reported"
    NULLABLE = ("tool_calls", "files_read", "changed_code_read")
    for k in USAGE_INT_KEYS:
        if data[k] is None and k in NULLABLE:
            continue
        if not _is_int(data[k]) or data[k] < 0 or data[k] > 10**12:
            raise Invalid("usage_value")
    if data["read_outside_diff"] is not None and not isinstance(data["read_outside_diff"], bool):
        raise Invalid("usage_value")
    cov = data["coverage"]
    if cov is not None:
        if not isinstance(cov, dict) or set(cov) != set(COVERAGE_KEYS):
            raise Invalid("usage_value")
        for k in COVERAGE_KEYS:
            v = cov[k]
            if not isinstance(v, list) or len(v) > 200 or not all(isinstance(x, str) and len(x) <= 300 for x in v):
                raise Invalid("usage_value")
    if data["changed_code_read"] is not None and data["changed_code_read"] > data["changed_code_files"]:
        raise Invalid("usage_value")
    return data


def is_shallow(info):
    """True when the run read fewer than SHALLOW_BELOW of the changed code files.
    The host works this out from the counts the loop saw; the model's own
    coverage claim is never used for it. A change with no code file is not shallow."""
    changed = info["changed_code_files"]
    if info["changed_code_read"] is None:
        return None   # a command that does not report its reads: neither shallow nor deep
    return changed > 0 and info["changed_code_read"] < SHALLOW_BELOW * changed

def build_record(*, pr, role, head_sha, provider, model, seconds, answer=None, usage=None, reason=None,
                 head_checked=None, read_info=None):
    """The record the host writes. NO_VERDICT carries `reason` and no findings."""
    tokens = {"prompt": 0, "completion": 0, "total": 0}
    if usage is not None:
        tokens = {"prompt": usage["tokens_prompt"], "completion": usage["tokens_completion"],
                  "total": usage["tokens_prompt"] + usage["tokens_completion"]}
    rec = {
        "pr": pr,
        "role": role,
        "head_sha": head_sha,
        "provider": provider,
        "model": model,
        "seconds": round(float(seconds), 1),
        "tokens": tokens,
    }
    if head_checked is not None:
        rec["head_checked"] = head_checked
    info = read_info if read_info is not None else usage
    if info is not None:
        rec["files_read"] = info["files_read"]
        rec["read_outside_diff"] = info["read_outside_diff"]
        rec["changed_code_files"] = info["changed_code_files"]
        rec["changed_code_read"] = info["changed_code_read"]
        rec["shallow"] = is_shallow(info)
        rec["claimed_not_seen"] = info["claimed_not_seen"]
        rec["dropped_results"] = info["dropped_results"]
        rec["coverage"] = info["coverage"]
        if info["files_read"] is None:
            rec["reads"] = "not reported"
    if answer is not None:
        rec["verdict"] = answer["verdict"]
        rec["findings"] = answer["findings"]
        if answer["verdict"] == PASS and info is not None and is_shallow(info):
            rec["pass_shallow"] = True  # a PASS from a run that read too little: weigh it as such
        if usage is not None:
            rec["turns"] = usage["turns"]
            rec["tool_calls"] = usage["tool_calls"]
    else:
        rec["verdict"] = NO_VERDICT
        rec["reason"] = reason or "unknown"
        rec["findings"] = []
    return rec


if __name__ == "__main__":
    # check <answer.json> <role> <head> <snapshot-root>: prints the verdict or the reason
    if len(sys.argv) != 6 or sys.argv[1] != "check":
        sys.exit(2)
    try:
        with open(sys.argv[2], "rb") as fh:
            ans = check_answer(fh.read(), sys.argv[3], sys.argv[4], sys.argv[5])
        print(ans["verdict"])
    except (Invalid, OSError) as e:
        print(f"{NO_VERDICT}:{e}")
        sys.exit(1)
