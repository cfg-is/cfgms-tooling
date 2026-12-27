#!/usr/bin/env python3
"""The use of a provider and model by the beside reviewers, per day and per month.

A provider can be paid by use, so the use is counted and capped:

  <state>/.usage/<provider>/<model>/day-YYYY-MM-DD.json    {"runs", "requests", "prompt_tokens", "completion_tokens"}
  <state>/.usage/<provider>/<model>/month-YYYY-MM.json     the same, for the month

A day is a UTC day. `requests` are the model turns of every run, `prompt_tokens`
the prompt tokens the provider reported. The limit per day (requests and prompt
tokens) is the `beside_budget` key of the routing config, `provider/model=R:T`,
or the low default below. A run does not start when the day is used up
(BESIDE_REFUSED:<pr>:budget_reached), and the loop in the container stops
between two turns when what is left of the day is gone (NO_VERDICT, reason
budget_reached). Runs that go on at the same time each get what was left when
they started, so three at once can pass the limit by their own use, not more.
"""
import datetime
import fcntl
import json
import os
import re
import sys

DEFAULT_REQUESTS = 100
DEFAULT_PROMPT_TOKENS = 2_000_000
KEYS = ("runs", "requests", "prompt_tokens", "completion_tokens")
SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


def today():
    return os.environ.get("CFGMS_BESIDE_TODAY") or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def limits(requests, prompt_tokens):
    """The limits of a day: the values given (0 or less: the default)."""
    return (requests if isinstance(requests, int) and requests > 0 else DEFAULT_REQUESTS,
            prompt_tokens if isinstance(prompt_tokens, int) and prompt_tokens > 0 else DEFAULT_PROMPT_TOKENS)


def _dir(base, provider, model):
    return os.path.join(base, ".usage", SAFE_RE.sub("_", provider), SAFE_RE.sub("_", model))


def _load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    return {k: data.get(k, 0) if isinstance(data.get(k, 0), int) and data.get(k, 0) >= 0 else 0 for k in KEYS}


def read(base, provider, model, day=None):
    """(day sums, month sums) for `day` (default: today)."""
    day = day or today()
    d = _dir(base, provider, model)
    return _load(os.path.join(d, f"day-{day}.json")), _load(os.path.join(d, f"month-{day[:7]}.json"))


def remaining(base, provider, model, req_limit, tok_limit, day=None):
    """(requests left, prompt tokens left) of the day; never below 0."""
    used, _ = read(base, provider, model, day)
    return max(0, req_limit - used["requests"]), max(0, tok_limit - used["prompt_tokens"])


def _write(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def add(base, provider, model, requests, prompt_tokens, completion_tokens, day=None):
    """Add one run to the sums of its day and month. Returns (day sums, month sums)."""
    day = day or today()
    d = _dir(base, provider, model)
    old = os.umask(0o077)
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
    finally:
        os.umask(old)
    lock = os.open(os.path.join(d, ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        out = []
        for name in (f"day-{day}.json", f"month-{day[:7]}.json"):
            path = os.path.join(d, name)
            s = _load(path)
            s["runs"] += 1
            s["requests"] += max(0, int(requests))
            s["prompt_tokens"] += max(0, int(prompt_tokens))
            s["completion_tokens"] += max(0, int(completion_tokens))
            _write(path, s)
            out.append(s)
        return out[0], out[1]
    finally:
        os.close(lock)


def line(run, day, month, req_limit, tok_limit):
    """Words without spaces for the end of the result line: the use of the run, of the day
    (against its limits) and of the month."""
    return (f"run_requests={run[0]} run_prompt_tokens={run[1]} run_completion_tokens={run[2]}"
            f" day_requests={day['requests']}/{req_limit} day_prompt_tokens={day['prompt_tokens']}/{tok_limit}"
            f" month_requests={month['requests']} month_prompt_tokens={month['prompt_tokens']}")


if __name__ == "__main__":
    # beside_usage.py show <state-folder> <provider> <model>: the sums of today and this month
    if len(sys.argv) != 5 or sys.argv[1] != "show":
        sys.exit(2)
    d, m = read(sys.argv[2], sys.argv[3], sys.argv[4])
    print(json.dumps({"day": d, "month": m}))
