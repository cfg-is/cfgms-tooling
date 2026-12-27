#!/usr/bin/env python3
"""The use of the providers by the beside reviewers: counted, capped, fail closed.

Every provider except claude is paid by use (ollama now, agy and others later),
so a run is counted by provider and model and capped per run, per day and per month,
in requests (model turns) and prompt tokens:

  <state>/.usage/<provider>/<model>/day-YYYY-MM-DD.json    {"runs", "requests", "prompt_tokens", "completion_tokens"}
  <state>/.usage/<provider>/<model>/month-YYYY-MM.json     the same, for the month

A day is a UTC day. The sums count the runs that ended, the runs that were stopped
(the command's own cleanup adds the use of a run it ends by a signal) and the runs
that were killed (the next start finds the dead run's work folder and adds what
its container had written to usage.json, which the loop writes after every turn).
Runs that go on now are counted from their usage.json too (`inflight`).

The limits are the keys `beside_budget_run`, `beside_budget` (per day) and
`beside_budget_month` of the routing config: `provider/model=requests:prompt_tokens`.
A key with no entry for the model gives the low default below. It FAILS CLOSED: a
sum, a usage file or an entry that is there but cannot be read is `budget_unknown`
and no run starts. A file that was never written is no use yet; one that is there
and cannot be read is not "0 used". A run does not start when a period is used up
(`budget_reached`), and the loop in the container stops between two turns when
what is left of the smallest period is gone.
"""
import datetime
import fcntl
import json
import os
import re
import sys

# Low defaults: one deep review is about 100 requests and 3 to 4 million prompt tokens
DEFAULTS = {"run": (100, 4_000_000), "day": (200, 8_000_000), "month": (2000, 60_000_000)}
PERIODS = ("run", "day", "month")
KEYS = ("runs", "requests", "prompt_tokens", "completion_tokens")
SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")
SPEC_RE = re.compile(r"[0-9]{1,9}(:[0-9]{1,12}){5}")


class Unknown(Exception):
    """A sum, a usage file or a limit that cannot be read: budget_unknown."""


def today():
    return os.environ.get("CFGMS_BESIDE_TODAY") or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def parse_spec(spec):
    """The six limits `RR:RT:DR:DT:MR:MT` (0: the default) -> {period: (requests, tokens)}.
    None (no spec given, a manual run) is the defaults; `unknown` or a bad spec raises Unknown."""
    if spec is None:
        return dict(DEFAULTS)
    if not isinstance(spec, str) or not SPEC_RE.fullmatch(spec):
        raise Unknown("limits")
    n = [int(x) for x in spec.split(":")]
    out = {}
    for i, p in enumerate(PERIODS):
        r, t = n[2 * i], n[2 * i + 1]
        out[p] = (r if r > 0 else DEFAULTS[p][0], t if t > 0 else DEFAULTS[p][1])
    return out


def _dir(base, provider, model):
    return os.path.join(base, ".usage", SAFE_RE.sub("_", provider), SAFE_RE.sub("_", model))


def _load(path):
    """The sums of a file. A file that is not there is no use yet; one that is there and
    cannot be read or has the wrong shape is Unknown."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {k: 0 for k in KEYS}
    except (OSError, ValueError):
        raise Unknown(os.path.basename(path))
    if not isinstance(data, dict) or set(data) != set(KEYS) \
            or any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in data.values()):
        raise Unknown(os.path.basename(path))
    return data


def read(base, provider, model, day=None):
    """(day sums, month sums) for `day` (default: today). Raises Unknown."""
    day = day or today()
    d = _dir(base, provider, model)
    return _load(os.path.join(d, f"day-{day}.json")), _load(os.path.join(d, f"month-{day[:7]}.json"))


def inflight(base, provider, model, skip=None):
    """(requests, prompt tokens) of the runs of this provider and model that go on now: the
    usage.json each container writes after every turn. `skip` is the caller's own folder."""
    root = os.path.join(base, ".work")
    try:
        entries = sorted(os.listdir(root))
    except FileNotFoundError:
        return 0, 0
    except OSError:
        raise Unknown("work")
    req = tok = 0
    for e in entries:
        path = os.path.join(root, e)
        if path == skip or not os.path.isdir(path) or os.path.islink(path):
            continue
        try:
            with open(os.path.join(path, ".run"), encoding="utf-8") as fh:
                info = json.load(fh)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            raise Unknown("run")
        if not isinstance(info, dict) or info.get("provider") != provider or info.get("model") != model:
            continue
        t, p = work_usage(path)
        req += t
        tok += p
    return req, tok


def work_usage(path):
    """(turns, prompt tokens) the container of the work folder `path` has written so far; (0, 0)
    when it has written nothing. A file that is there and bad raises Unknown."""
    try:
        with open(os.path.join(path, "out", "usage.json"), encoding="utf-8") as fh:
            u = json.load(fh)
    except FileNotFoundError:
        return 0, 0
    except (OSError, ValueError):
        raise Unknown("usage")
    t, p = (u.get("turns"), u.get("tokens_prompt")) if isinstance(u, dict) else (None, None)
    if not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in (t, p)):
        raise Unknown("usage")
    return t, p


def room(base, provider, model, limits, day=None, skip=None):
    """What a run that starts now may use: (requests, prompt tokens) = the smallest of the run limit
    and what is left of the day and of the month, runs that go on now counted. Raises Unknown."""
    d, m = read(base, provider, model, day)
    fr, ft = inflight(base, provider, model, skip)
    left = [limits["run"]]
    for sums, key in ((d, "day"), (m, "month")):
        left.append((limits[key][0] - sums["requests"] - fr, limits[key][1] - sums["prompt_tokens"] - ft))
    return max(0, min(x[0] for x in left)), max(0, min(x[1] for x in left))


def _write(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def add(base, provider, model, requests, prompt_tokens, completion_tokens, day=None):
    """Add one run to the sums of its day and month. Returns (day sums, month sums). Raises Unknown
    when a sum that is there cannot be read (nothing is overwritten then)."""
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
        sums = []
        for name in (f"day-{day}.json", f"month-{day[:7]}.json"):
            s = _load(os.path.join(d, name))
            s["runs"] += 1
            s["requests"] += max(0, int(requests))
            s["prompt_tokens"] += max(0, int(prompt_tokens))
            s["completion_tokens"] += max(0, int(completion_tokens))
            sums.append((name, s))
        for name, s in sums:
            _write(os.path.join(d, name), s)
        return sums[0][1], sums[1][1]
    finally:
        os.close(lock)


def line(run, day, month, limits):
    """Words without spaces for the end of the result line: the use of the run, of the day and
    of the month, the last two against their limits."""
    return (f"run_requests={run[0]} run_prompt_tokens={run[1]} run_completion_tokens={run[2]}"
            f" day_requests={day['requests']}/{limits['day'][0]} day_prompt_tokens={day['prompt_tokens']}/{limits['day'][1]}"
            f" month_requests={month['requests']}/{limits['month'][0]} month_prompt_tokens={month['prompt_tokens']}/{limits['month'][1]}")


def known_models(base):
    """[(provider, model)] that have sums in the state folder (the folder names)."""
    out = []
    root = os.path.join(base, ".usage")
    try:
        for p in sorted(os.listdir(root)):
            for m in sorted(os.listdir(os.path.join(root, p))):
                out.append((p, m))
    except FileNotFoundError:
        return []
    except OSError:
        raise Unknown("usage_dir")
    return out


def report(base, routing, segment="acceptance-review"):
    """Text lines: the use and the limits of every provider except claude, no run. A model that
    is in the config's `beside` list or has sums is shown; `budget_unknown` where it cannot be read."""
    import beside_config as bc
    lines = []
    models = {(p, m) for p, m in bc.beside_entries(routing, segment)}
    try:
        models |= set(known_models(base))
    except Unknown:
        return ["budget_unknown: the usage folder cannot be read"]
    for provider, model in sorted(models):
        if provider == "claude":
            continue
        name = f"{provider}/{model}"
        try:
            limits = parse_spec(bc.budget_spec(routing, segment, provider, model))
            d, m = read(base, provider, model)
            fr, ft = inflight(base, provider, model)
            left = room(base, provider, model, limits)
        except Unknown as e:
            lines.append(f"{name}: budget_unknown ({e})")
            continue
        lines.append(f"{name}: per run {limits['run'][0]} requests {limits['run'][1]} prompt tokens;"
                     f" day {d['requests']}/{limits['day'][0]} requests {d['prompt_tokens']}/{limits['day'][1]} prompt tokens;"
                     f" month {m['requests']}/{limits['month'][0]} requests {m['prompt_tokens']}/{limits['month'][1]} prompt tokens;"
                     f" going on now {fr} requests {ft} prompt tokens; a run that starts now may use"
                     f" {left[0]} requests {left[1]} prompt tokens")
    return lines or ["no provider is set to run beside the Claude reviewer and nothing has been used"]


if __name__ == "__main__":
    # beside_usage.py show <state-folder> <provider> <model>: the sums of today and this month
    if len(sys.argv) != 5 or sys.argv[1] != "show":
        sys.exit(2)
    try:
        d, m = read(sys.argv[2], sys.argv[3], sys.argv[4])
    except Unknown:
        print("budget_unknown")
        sys.exit(3)
    print(json.dumps({"day": d, "month": m}))
