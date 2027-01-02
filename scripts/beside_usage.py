#!/usr/bin/env python3
"""The use of the providers by the beside reviewers: counted, capped, fail closed.

Every provider except claude is paid by use (ollama now, agy and others later), so a run is
counted and capped per run, per day and per month, in requests (model turns) and prompt tokens.
One account pays for all the models of a provider, so the sums are kept per model AND per
provider, and a limit applies to both.

All of it lives in ONE fixed place that does not move with the state folder or any variable
(`usage_root`): ~/.local/state/cfgms/beside-usage of the account that runs the command.

  <root>/<provider>/<model>/day-YYYY-MM-DD.json, month-YYYY-MM.json   {"runs","requests","prompt_tokens","completion_tokens"}
  <root>/.provider/<provider>/day-..., month-...                      the same, all models of the provider
  <root>/.runs/<run>.json                                             a run that has started: its work folder and,
                                                                      once the slot is taken, the room it reserved
  <root>/.lock                                                        one lock for the sums and the reservations

A day is a UTC day. A run is counted when it ends (`finish`), also when it ends by an error or a
signal. A run that was killed leaves its run file; the next start (`settle_dead`) adds the use its
container had written to usage.json (written before each request) and removes the file. A run that
goes on counts for the whole room it reserved (or its usage so far if that is more), so runs that
start together cannot spend past a limit: `reserve` computes the room again under the lock.

The limits are the routing keys `beside_budget_run`, `beside_budget` (day) and `beside_budget_month`
(`provider/model=requests:prompt_tokens`), the lower of them and the limits of a manual start. It FAILS
CLOSED: a sum, a run file, a usage file or a limit that is there and cannot be read, a sums file that is
gone while the month has records of runs, a limit above its ceiling: `budget_unknown` and no run.
A provider may add its own check (`PROVIDER_CHECKS`): may I start, and why not.
"""
import contextlib
import datetime
import errno
import fcntl
import functools
import glob
import json
import os
import pwd
import re
import secrets
import subprocess
import sys

# One review: at most 70 requests and 3 million prompt tokens
DEFAULTS = {"run": (70, 3_000_000), "day": (200, 8_000_000), "month": (2000, 60_000_000)}
PERIODS = ("run", "day", "month")
# Hard ceilings in the code: a limit above one is refused (budget_unknown), whatever the config or a variable says.
CEILING = {"run": (200, 10_000_000), "day": (1000, 30_000_000), "month": (10000, 300_000_000)}
KEYS = ("runs", "requests", "prompt_tokens", "completion_tokens")
SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")
SPEC_RE = re.compile(r"[0-9]{1,9}(:[0-9]{1,12}){5}")
DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
RUN_RE = re.compile(r"[A-Za-z0-9._-]{1,80}")
PROVIDER_DIR = ".provider"
CHARS_PER_TOKEN = 4   # the estimate for a request body that has no token count (the same as the container's)
# agy: no start below these shares left, for the group of the model (`agy usage` lines: group, limit, percent left, reset)
AGY_GROUP = "Gemini Models"
AGY_MIN_WEEKLY = 30
AGY_MIN_FIVE_HOUR = 25

# provider -> function() -> (may start: bool, why not: str). Unreadable (an exception, a bad answer) = no start.
PROVIDER_CHECKS = {}


class Unknown(Exception):
    """A sum, a run file, a usage file or a limit that cannot be read: budget_unknown."""


def usage_root():
    """The one place of the sums: no variable and no flag moves it. (A test patches this function.)"""
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        raise Unknown("home")
    return os.path.join(home, ".local", "state", "cfgms", "beside-usage")


def clock_day():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def today():
    """The UTC day, from the clock. No variable changes it. (A test patches this function.)"""
    return clock_day()


def process_start(pid):
    """Field 22 of /proc/<pid>/stat (start time in ticks), or None."""
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as fh:
            return fh.read().rsplit(b")", 1)[1].split()[19].decode()
    except (OSError, IndexError, ValueError):
        return None


def is_live(info):
    start = info.get("start")
    return isinstance(info.get("pid"), int) and start is not None and process_start(info["pid"]) == start


def parse_spec(spec):
    """The six limits `RR:RT:DR:DT:MR:MT` (0: the default) -> {period: (requests, tokens)}.
    None (no spec given) is the defaults; `unknown` or a bad spec raises Unknown."""
    if spec is None:
        return dict(DEFAULTS)
    if not isinstance(spec, str) or not SPEC_RE.fullmatch(spec):
        raise Unknown("limits")
    n = [int(x) for x in spec.split(":")]
    out = {}
    for i, p in enumerate(PERIODS):
        r, t = n[2 * i], n[2 * i + 1]
        out[p] = (r if r > 0 else DEFAULTS[p][0], t if t > 0 else DEFAULTS[p][1])
        if out[p][0] > CEILING[p][0] or out[p][1] > CEILING[p][1]:
            raise Unknown("limits_above_ceiling")
    return out


def lowest(a, b):
    """The lower of two limit sets, field by field (both parsed)."""
    return {p: (min(a[p][0], b[p][0]), min(a[p][1], b[p][1])) for p in PERIODS}


def model_dir(root, provider, model):
    return os.path.join(root, SAFE_RE.sub("_", provider).lower(), SAFE_RE.sub("_", model).lower())


def provider_dir(root, provider):
    return os.path.join(root, PROVIDER_DIR, SAFE_RE.sub("_", provider).lower())


@contextlib.contextmanager
def locked(root):
    old = os.umask(0o077)
    try:
        os.makedirs(root, mode=0o700, exist_ok=True)
    finally:
        os.umask(old)
    fd = os.open(os.path.join(root, ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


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


def read(root, provider, model, day=None):
    """(day sums, month sums) of the model for `day` (default: today). Raises Unknown."""
    day = day or today()
    d = model_dir(root, provider, model)
    return _load(os.path.join(d, f"day-{day}.json")), _load(os.path.join(d, f"month-{day[:7]}.json"))


def read_provider(root, provider, day=None):
    """(day sums, month sums) of all the models of the provider."""
    day = day or today()
    d = provider_dir(root, provider)
    return _load(os.path.join(d, f"day-{day}.json")), _load(os.path.join(d, f"month-{day[:7]}.json"))


PROXY_USE = "proxy-use.json"   # in the work folder: written by the host proxy of an agy run, counts only


def proxy_usage(path):
    """(model calls, prompt tokens) the host proxy of the work folder saw; (0, 0) when there is no proxy file.
    The proxy writes it when a request COMES, so a killed run counts. A bad file raises Unknown."""
    try:
        with open(os.path.join(path, PROXY_USE), encoding="utf-8") as fh:
            u = json.load(fh)
    except FileNotFoundError:
        return 0, 0
    except (OSError, ValueError):
        raise Unknown("usage")
    c, t = (u.get("model_calls"), u.get("prompt_tokens")) if isinstance(u, dict) else (None, None)
    if not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in (c, t)):
        raise Unknown("usage")
    return c, t


def proxy_refusal(path):
    """Why the proxy of the work folder refused a model call: "budget_reached", "quota_low", or "" (none, or
    the file cannot be read)."""
    try:
        with open(os.path.join(path, PROXY_USE), encoding="utf-8") as fh:
            u = json.load(fh)
    except (OSError, ValueError):
        return ""
    if not isinstance(u, dict):
        return ""
    return "budget_reached" if u.get("budget_refused") is True else "quota_low" if u.get("quota_refused") else ""


def work_usage(path):
    """(turns, prompt tokens) of the work folder `path` so far: the larger of what the container has written
    and what the host proxy counted (an agy run). (0, 0) when nothing. A file that is there and bad raises Unknown."""
    t, p = container_usage(path)
    c, q = proxy_usage(path)
    return max(t, c), max(p, q)


def container_usage(path):
    """(turns, prompt tokens) the container of the work folder `path` has written so far."""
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


def run_files(root):
    """[(path, info)] of the run files. A file that cannot be read is Unknown."""
    d = os.path.join(root, ".runs")
    try:
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return []
    except OSError:
        raise Unknown("runs")
    out = []
    for n in names:
        if not n.endswith(".json"):
            continue
        path = os.path.join(d, n)
        try:
            with open(path, encoding="utf-8") as fh:
                info = json.load(fh)
        except (OSError, ValueError):
            raise Unknown("run")
        ok = isinstance(info, dict) and isinstance(info.get("provider"), str) and isinstance(info.get("model"), str) \
            and isinstance(info.get("work"), str)
        res = info.get("reserved") if ok else None
        if not ok or (res is not None and not (isinstance(res, list) and len(res) == 2
                                               and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in res))):
            raise Unknown("run")
        out.append((path, info))
    return out


def inflight(root, provider, model=None, live=is_live):
    """(requests, prompt tokens) of the runs that go on now, for the provider (and the model when given):
    the room each reserved, or its usage so far when that is more; a run that is gone counts its usage."""
    req = tok = 0
    for _, info in run_files(root):
        if info["provider"] != provider or (model is not None and info["model"] != model):
            continue
        t, p = work_usage(info["work"])
        if info.get("reserved"):
            # the reservation stays until the run is settled: a run whose process is gone may still have
            # its container (the sweep settles it only after the container is gone)
            t, p = max(t, info["reserved"][0]), max(p, info["reserved"][1])
        req += t
        tok += p
    return req, tok


def check_records(root, records_base, provider, day):
    """A month with records of counted runs but no sums file for the provider is not 0 used."""
    if not records_base:
        return
    if os.path.exists(os.path.join(provider_dir(root, provider), f"month-{day[:7]}.json")):
        return
    ym = day[:4] + day[5:7]
    for f in glob.glob(os.path.join(glob.escape(records_base), "*", "*", ym + "*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("provider") == provider and "use" in rec:
            raise Unknown("sums_gone")


def room(root, provider, model, limits, day=None, records_base=None, live=is_live):
    """What a run that starts now may use: (requests, prompt tokens) = the smallest of the run limit and
    what is left of the day and of the month, for the model and for the whole provider, runs that go
    on now counted. Raises Unknown."""
    day = day or today()
    check_records(root, records_base, provider, day)
    md, mm = read(root, provider, model, day)
    pd, pm = read_provider(root, provider, day)
    left = [limits["run"]]
    for (d, m), (fr, ft) in (((md, mm), inflight(root, provider, model, live)), ((pd, pm), inflight(root, provider, None, live))):
        for sums, key in ((d, "day"), (m, "month")):
            left.append((limits[key][0] - sums["requests"] - fr, limits[key][1] - sums["prompt_tokens"] - ft))
    r, t = min(x[0] for x in left), min(x[1] for x in left)
    return (r, t) if r > 0 and t > 0 else (0, 0)


def _write(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _add_nolock(root, provider, model, requests, prompt_tokens, completion_tokens, day):
    old = os.umask(0o077)
    try:
        os.makedirs(model_dir(root, provider, model), mode=0o700, exist_ok=True)
        os.makedirs(provider_dir(root, provider), mode=0o700, exist_ok=True)
    finally:
        os.umask(old)
    sums = []
    for d in (model_dir(root, provider, model), provider_dir(root, provider)):
        for name in (f"day-{day}.json", f"month-{day[:7]}.json"):
            s = _load(os.path.join(d, name))
            s["runs"] += 1
            s["requests"] += max(0, int(requests))
            s["prompt_tokens"] += max(0, int(prompt_tokens))
            s["completion_tokens"] += max(0, int(completion_tokens))
            sums.append((os.path.join(d, name), s))
    for path, s in sums:
        _write(path, s)
    return sums[0][1], sums[1][1]


def add(root, provider, model, requests, prompt_tokens, completion_tokens, day=None):
    """Add one run to the sums of its day and month (model and provider). Returns the model's (day, month).
    Raises Unknown when a sum that is there cannot be read (nothing is overwritten then)."""
    day = day or today()
    with locked(root):
        return _add_nolock(root, provider, model, requests, prompt_tokens, completion_tokens, day)


def finish(root, run_id, provider, model, use, day=None):
    """The end of a run: its use (requests, prompt tokens, completion tokens; zeros are written too; None: nothing
    is counted, the run never had a record) is added and its run file removed, in one step under the lock.
    Returns the model's (day, month) sums, or None. A month with a record of a run always has a sums file."""
    day = day or today()
    path = os.path.join(root, ".runs", run_id + ".json")
    with locked(root):
        out = None
        if use is not None:
            out = _add_nolock(root, provider, model, use[0], use[1], use[2], day)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return out


def reserve(root, provider, model, limits, run_id, work, day=None, records_base=None, live=is_live):
    """Under the lock: work out the room again and write the run file with the whole room as a reservation.
    Runs that start together see each other's reservation. Returns the room (it may be 0: nothing written)."""
    if not RUN_RE.fullmatch(run_id):
        raise Unknown("run_id")
    day = day or today()
    with locked(root):
        left = room(root, provider, model, limits, day, records_base, live)
        if left[0] <= 0 or left[1] <= 0:
            return left
        d = os.path.join(root, ".runs")
        old = os.umask(0o077)
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
        finally:
            os.umask(old)
        _write(os.path.join(d, run_id + ".json"), {"provider": provider, "model": model, "pid": os.getpid(),
                                                   "start": process_start(os.getpid()), "work": work,
                                                   "reserved": list(left)})
        return left


def settle_dead(root, day=None, live=is_live, gone=None):
    """Runs whose process is gone: add the use their container had written and remove their run files, but only
    for a run whose container is gone (`gone(info)` true; None: all are gone). The reservation of a run whose
    container may still live stays. Raises Unknown when a file cannot be read; the others are settled first."""
    day = day or today()
    bad = None
    with locked(root):
        for path, info in run_files(root):
            if live(info) or (gone is not None and not gone(info)):
                continue
            try:
                t, p = work_usage(info["work"])
                _add_nolock(root, info["provider"], info["model"], t, p, 0, day)
            except Unknown as e:
                bad = bad or e
                continue
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
    if bad:
        raise bad


def agy_quota(binp, home):
    """(may start, why not) from `agy usage` run on the host (a quota question, no model call) with the small
    environment of the proxy. The login file is never written here. Anything unreadable is no start."""
    env = {k: os.environ[k] for k in ("PATH", "LANG", "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY") if k in os.environ}
    env["HOME"] = home
    try:
        p = subprocess.run([binp, "usage"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return False, "usage_unreadable"
    if p.returncode != 0:
        return False, "usage_unreadable"
    return agy_may_start(p.stdout[:65536].decode("utf-8", "replace"))


def agy_may_start(text):
    """(may start, why not) from the text `agy usage` printed: tab-separated lines of group, limit name,
    percent left, reset time. The Gemini group must have a weekly and a five-hour line, both readable, and
    both above their minimum. A missing group or line, or a bad number, is no start."""
    seen = {}
    for line in (text or "").splitlines():
        cols = line.split("\t")
        if len(cols) < 3 or cols[0].strip() != AGY_GROUP:
            continue
        m = re.fullmatch(r"\s*([0-9]{1,3})%\s*", cols[2])
        name = cols[1].strip()
        key = "weekly" if name == "Weekly Limit Remaining" else "five_hour" if name == "Five Hour Limit Remaining" else None
        if key is None:
            continue
        if not m or int(m.group(1)) > 100 or key in seen:
            return False, "usage_unreadable"
        seen[key] = int(m.group(1))
    if "weekly" not in seen or "five_hour" not in seen:
        return False, "usage_unreadable"
    if seen["weekly"] < AGY_MIN_WEEKLY:
        return False, f"weekly_{seen['weekly']}_percent_left"
    if seen["five_hour"] < AGY_MIN_FIVE_HOUR:
        return False, f"five_hour_{seen['five_hour']}_percent_left"
    return True, ""


def provider_check(provider):
    """(may start, why not). A provider with no check may start; a check that fails or answers badly may not."""
    fn = PROVIDER_CHECKS.get(provider)
    if fn is None:
        return True, ""
    try:
        res = fn()
    except Exception:
        return False, "check_failed"
    if not (isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], bool) and isinstance(res[1], str)):
        return False, "check_failed"
    why = re.sub(r"[^a-z0-9_]", "_", res[1].lower())[:40] or "not_ready"
    return (True, "") if res[0] else (False, why)


def line(run, day, month, limits):
    """Words without spaces for the end of the result line: the use of the run, of the day and
    of the month, the last two against their limits."""
    return (f"run_requests={run[0]} run_prompt_tokens={run[1]} run_completion_tokens={run[2]}"
            f" day_requests={day['requests']}/{limits['day'][0]} day_prompt_tokens={day['prompt_tokens']}/{limits['day'][1]}"
            f" month_requests={month['requests']}/{limits['month'][0]} month_prompt_tokens={month['prompt_tokens']}/{limits['month'][1]}")


def known_models(root):
    """[(provider, model)] that have sums in the folder (the folder names)."""
    out = []
    try:
        for p in sorted(os.listdir(root)):
            if p.startswith(".") or not os.path.isdir(os.path.join(root, p)):
                continue
            for m in sorted(os.listdir(os.path.join(root, p))):
                if os.path.isdir(os.path.join(root, p, m)):
                    out.append((p, m))
    except FileNotFoundError:
        return []
    except OSError:
        raise Unknown("usage_dir")
    return out


def report(root, routing, records_base=None, segment="acceptance-review"):
    """Text lines: the use and the limits of every provider except claude, no run. `budget_unknown` where
    it cannot be read."""
    import beside_config as bc
    models = {(p, m) for p, m in bc.beside_entries(routing, segment)}
    try:
        models |= set(known_models(root))
    except Unknown:
        return ["budget_unknown: the usage folder cannot be read"]
    lines = []
    for provider in sorted({p for p, _ in models if p != "claude"}):
        try:
            pd, pm = read_provider(root, provider)
            fr, ft = inflight(root, provider)
            lines.append(f"{provider} (all models): day {pd['requests']} requests {pd['prompt_tokens']} prompt tokens;"
                         f" month {pm['requests']} requests {pm['prompt_tokens']} prompt tokens; going on now {fr} requests {ft} prompt tokens")
        except Unknown as e:
            lines.append(f"{provider} (all models): budget_unknown ({e})")
        ok, why = provider_check(provider)
        if not ok:
            lines.append(f"{provider}: no start ({why})")
    for provider, model in sorted(models):
        if provider == "claude":
            continue
        name = f"{provider}/{model}"
        try:
            limits = parse_spec(bc.budget_spec(routing, segment, provider, model))
            d, m = read(root, provider, model)
            fr, ft = inflight(root, provider, model)
            left = room(root, provider, model, limits, records_base=records_base)
        except Unknown as e:
            lines.append(f"{name}: budget_unknown ({e})")
            continue
        lines.append(f"{name}: per run {limits['run'][0]} requests {limits['run'][1]} prompt tokens;"
                     f" day {d['requests']}/{limits['day'][0]} requests {d['prompt_tokens']}/{limits['day'][1]} prompt tokens;"
                     f" month {m['requests']}/{limits['month'][0]} requests {m['prompt_tokens']}/{limits['month'][1]} prompt tokens;"
                     f" going on now {fr} requests {ft} prompt tokens; a run that starts now may use"
                     f" {left[0]} requests {left[1]} prompt tokens")
    return lines or ["no provider is set to run beside the Claude reviewer and nothing has been used"]


def way_out(reason):
    """What to do when a sum, a run file or a limit cannot be read: plain text for the refusal line."""
    reason = str(reason)
    if reason.startswith("io_"):
        return ("the usage folder (~/.local/state/cfgms/beside-usage) cannot be read or written (" + reason + "). "
                "Free disk space, or fix the owner and the mode of the folder, then start again")
    if reason == "sums_gone":
        return ("the sums of this month are gone but the records of runs are there. Run: "
                "agent-dispatch.sh beside-review --budget --rebuild (it adds the month up again from the records)")
    if reason == "unsettled":
        return ("a run that was killed could not be settled. Run: agent-dispatch.sh beside-review --budget, "
                "fix the file it names, then start again")
    return ("a sum, a run file or a limit cannot be read (" + reason + "). Run: agent-dispatch.sh beside-review --budget; "
            "it names the broken file. Fix or remove that file, then start again")


def _io(fn):
    """OSError (a full disk, a wrong owner) is Unknown with the reason, never a traceback."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except OSError as e:
            raise Unknown("io_" + errno.errorcode.get(e.errno, "error").lower()) from e
    return wrapper


def rebuild(root, records_base):
    """Add the sums up again from the records of the runs (state/<pr>/<head>/<time>-...json, `use` in each): for
    each model and provider, each day and month that has records, a sum is set to the larger of what is there and
    what the records give (use is never made smaller). Returns (records counted, records skipped)."""
    totals = {}
    counted = skipped = 0
    for f in sorted(glob.glob(os.path.join(glob.escape(records_base), "*", "*", "*.json"))):
        m = re.match(r"([0-9]{4})([0-9]{2})([0-9]{2})T[0-9]{6}Z-", os.path.basename(f))
        if not m:
            continue
        try:
            with open(f, encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            skipped += 1
            continue
        if not isinstance(rec, dict) or "use" not in rec:
            continue
        use = rec["use"]
        prov, model = rec.get("provider"), rec.get("model")
        vals = [use.get(k) if isinstance(use, dict) else None for k in ("requests", "prompt_tokens", "completion_tokens")]
        if (not isinstance(prov, str) or not isinstance(model, str) or prov == "claude"
                or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in vals)):
            skipped += 1
            continue
        day = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        for d in (model_dir(root, prov, model), provider_dir(root, prov)):
            for name in (f"day-{day}.json", f"month-{day[:7]}.json"):
                t = totals.setdefault(os.path.join(d, name), {k: 0 for k in KEYS})
                t["runs"] += 1
                for k, v in zip(KEYS[1:], vals):
                    t[k] += v
        counted += 1
    with locked(root):
        for path, t in sorted(totals.items()):
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            old = _load(path)
            _write(path, {k: max(old[k], t[k]) for k in KEYS})
    return counted, skipped


def new_run_id(pr, head):
    return f"{pr}-{head[:8]}-{secrets.token_hex(4)}"


for _name in ("read", "read_provider", "add", "finish", "reserve", "settle_dead", "room", "known_models", "rebuild"):
    globals()[_name] = _io(globals()[_name])

if __name__ == "__main__":
    # beside_usage.py show <provider> <model>: the sums of today and this month
    if len(sys.argv) != 4 or sys.argv[1] != "show":
        sys.exit(2)
    try:
        d, m = read(usage_root(), sys.argv[2], sys.argv[3])
    except Unknown:
        print("budget_unknown")
        sys.exit(3)
    print(json.dumps({"day": d, "month": m}))
