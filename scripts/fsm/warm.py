#!/usr/bin/env python3
"""
warm: keep the owner's prompt cache warm while it waits, and compact its
session after a slice has merged (epic-mode design §2, "Warm calls";
founder decision 2026-12-21).

Between two turns the owner's `claude -p` has ended; the container waits.
The next turn resumes the session, and its first request reads the cached
prefix. The cache lives one hour after its last read. A wait longer than
that makes the resume write the whole context again (cold resume).

  keep-alive  one tiny request (fsm-owner-turn.sh keepalive) about
              KEEPALIVE_AFTER_SECS after the last request, with the flags of a
              real resume, and the transcript left as it was. Repeated, at
              most KEEPALIVE_CAP times per wait.
  compact     `/compact` with fixed instructions (fsm-owner-turn.sh compact),
              before the event turn that follows a merge, when the context is
              over COMPACT_MIN_CONTEXT, the cache is warm and every submitted
              slice has ended: no slice can still come back with a reject.

Prices (Opus 5.5/5.6 list, per MTok): cache read $0.20, 1 h cache write $8,
output $20. A cold resume of a context of C tokens costs C x $8 where a warm
one costs C x $0.20: C x $7.80 more. A keep-alive costs C x $0.20 plus a
write of about 200 tokens and a few output tokens (about $0.002). So one
saved cold resume pays for 39 keep-alives of the same context.
  KEEPALIVE_CAP 12: a wait of up to about 11 hours stays warm (12 x 50 min
    plus the last hour) (measured
    2026-12-16..21: the gap before a cold resume had p90 375 minutes). Twelve
    keep-alives cost C x $2.40 at most, under a third of one cold write, so
    the cap pays even when one wait in three ends without a resume.
  KEEPALIVE_MIN_CONTEXT 30000: twelve keep-alives of 30k cost $0.10 against
    $0.23 of extra write; the owner's tools and system alone are about 18k.

A warm call is not an owner turn: it uses no round, changes no slice or
turn state, writes no file in the workspace (its tool calls are stopped by a
hook) and runs only when no turn runs (the turn lock in the container, and a
turn waits for a running keep-alive, which has one minute, before it
starts). A keep-alive that misses the cache (it writes more than
KEEPALIVE_MISS_TOKENS) ends the keep-alives of that wait: at most one
expensive miss per wait. A failure (rate limit,
login, usage limit) is logged and skipped. Each call is one `owner_warm`
record and one log line, with its token numbers.

Settings: CFGMS_FSM_OWNER_KEEPALIVE=0 and CFGMS_FSM_OWNER_COMPACT=0 turn
each off.
"""

import json
import os
import threading
import time
from datetime import datetime

import owner_session
import slices as S

KEEPALIVE_AFTER_SECS = float(os.environ.get("CFGMS_FSM_OWNER_KEEPALIVE_AFTER_SECS", str(50 * 60)))
#: After this long without a read the cache is taken as gone: a keep-alive
#: then would write the whole context, which is what it is there to avoid.
CACHE_TTL_SECS = float(os.environ.get("CFGMS_FSM_OWNER_CACHE_TTL_SECS", str(58 * 60)))
KEEPALIVE_RETRY_SECS = float(os.environ.get("CFGMS_FSM_OWNER_KEEPALIVE_RETRY_SECS", "300"))
KEEPALIVE_CAP = 12
KEEPALIVE_MIN_CONTEXT = 30000
#: A keep-alive writes about 200 tokens. One that writes more than this
#: missed the cache (its prefix changed): it paid a whole write, and every
#: next one would too. No more keep-alives in that wait.
KEEPALIVE_MISS_TOKENS = 5000
#: How long a turn waits for a running keep-alive (the script stops one
#: after a minute). Past this the turn starts; the turn lock makes it wait
#: its usual busy retry.
KEEPALIVE_JOIN_SECS = 75
COMPACT_MIN_CONTEXT = 150000
#: How much of the transcript's end is read for the context size.
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
RECORD = "owner_warm"


def enabled(name):
    return os.environ.get(name, "1") != "0"


def _ts(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def context_tokens(path):
    """The size of the context in the last request of the session's main
    chain (input + cache read + cache write), from the end of its transcript,
    or 0. The transcript is written in the owner's container: it is read with
    no link followed, and only three numbers are taken from it."""
    if not path:
        return 0
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return 0
    try:
        size = os.fstat(fd).st_size
        os.lseek(fd, max(0, size - TRANSCRIPT_TAIL_BYTES), os.SEEK_SET)
        data = b""
        while len(data) < TRANSCRIPT_TAIL_BYTES:
            chunk = os.read(fd, TRANSCRIPT_TAIL_BYTES - len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    for raw in reversed(data.splitlines()):
        if b'"usage"' not in raw and b"compact_boundary" not in raw:
            continue
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(r, dict) or r.get("isSidechain"):
            continue
        if r.get("subtype") == "compact_boundary":
            # compacted since the last request: the size after the compact
            m = r.get("compactMetadata")
            post = m.get("postTokens") if isinstance(m, dict) else None
            return post if isinstance(post, int) and not isinstance(post, bool) and post >= 0 else 0
        if r.get("type") != "assistant":
            continue
        u = (r.get("message") or {}).get("usage") if isinstance(r.get("message"), dict) else None
        if not isinstance(u, dict):
            continue
        return sum(v for v in (u.get("input_tokens"), u.get("cache_read_input_tokens"),
                               u.get("cache_creation_input_tokens"))
                   if isinstance(v, int) and not isinstance(v, bool) and v >= 0)
    return 0


def missed(usage):
    """The keep-alive wrote more than a tiny tail: its prefix was not cached."""
    w = (usage or {}).get("cache_write") if isinstance(usage, dict) else None
    return isinstance(w, int) and not isinstance(w, bool) and w > KEEPALIVE_MISS_TOKENS


def keepalive_due(*, now, last_read, last_try, count, context):
    """A keep-alive is due: the cache is still there, its hour is nearly up,
    the cap of this wait is not reached and the context is worth it."""
    age = now - last_read
    return (last_read > 0 and KEEPALIVE_AFTER_SECS <= age < CACHE_TTL_SECS
            and now - last_try >= KEEPALIVE_RETRY_SECS and count < KEEPALIVE_CAP
            and context >= KEEPALIVE_MIN_CONTEXT)


def compact_due(*, now, last_read, context, merged, compacted_at, states):
    """A compact is due: a slice merged since the last compact, the context
    is over COMPACT_MIN_CONTEXT, the cache is warm, and every submitted slice
    has ended (none can still come back with a reject)."""
    return (merged > compacted_at and context > COMPACT_MIN_CONTEXT
            and last_read > 0 and now - last_read < CACHE_TTL_SECS
            and bool(states) and all(s in S.TERMINAL for s in states))


class Warmer:
    """The warm calls of one epic run. `docker`, `name`: the owner
    container; `transcript()` gives the host path of the session transcript;
    `log(text)` writes the supervisor log."""

    def __init__(self, run, docker, name, transcript, log, stopped=None):
        self.run, self.docker, self.name = run, docker, name
        self.stopped = stopped or threading.Event()   # set when the run ends
        self.transcript, self.log = transcript, log
        self.keepalive_on = enabled("CFGMS_FSM_OWNER_KEEPALIVE")
        self.compact_on = enabled("CFGMS_FSM_OWNER_COMPACT")
        self.last_read = 0.0      # the last request that read the cache
        self.last_try = 0.0       # the last keep-alive tried
        self.count = 0            # keep-alives in this wait
        self.compacted_at = 0     # merged slices at the last compact tried
        self.context = 0
        self._job = None
        self._lock = threading.Lock()
        for rec in run.records():
            t = rec.get("type")
            if t == "owner_turn_end":
                self.last_read, self.count = _ts(rec.get("ts")), 0
            elif t == RECORD:
                if rec.get("kind") == owner_session.KEEPALIVE:
                    self.count += 1
                    self.last_try = _ts(rec.get("ts"))
                    if missed(rec.get("usage")):
                        self.count = KEEPALIVE_CAP
                else:
                    self.compacted_at = max(self.compacted_at, int(rec.get("merged") or 0))
                if rec.get("ok"):
                    self.last_read = _ts(rec.get("ts"))
                if isinstance(rec.get("context"), int):
                    self.context = rec["context"]
        # a restart in a wait: the size from the transcript, when it is there
        self.context = context_tokens(transcript()) or self.context

    def turn_ended(self, now=None):
        """A turn has ended: a new wait begins, the cache was just read."""
        self.join()
        self.last_read, self.count = now or time.time(), 0
        self.context = context_tokens(self.transcript()) or self.context

    def busy(self):
        return self._job is not None and self._job.is_alive()

    def join(self, timeout=None):
        """Wait for a running keep-alive (a turn calls this before it starts)."""
        job = self._job
        if job is not None:
            job.join(KEEPALIVE_JOIN_SECS if timeout is None else timeout)

    def tick(self, now=None):
        """The run waits: start a keep-alive when one is due."""
        now = now or time.time()
        if not self.keepalive_on or self.busy() or self.stopped.is_set():
            return False
        if not keepalive_due(now=now, last_read=self.last_read, last_try=self.last_try,
                             count=self.count, context=self.context):
            return False
        self.last_try = now
        self._job = threading.Thread(target=self._call, args=(owner_session.KEEPALIVE, 0),
                                     name="fsm-owner-keepalive", daemon=True)
        self._job.start()
        return True

    def compact_if_due(self, merged, states, now=None):
        """Before an event turn, in the turn's thread: compact when due."""
        now = now or time.time()
        if not self.compact_on or not compact_due(
                now=now, last_read=self.last_read, context=self.context, merged=merged,
                compacted_at=self.compacted_at, states=states):
            return None
        # tried once per merge count: a failed compact is not tried again
        # until another slice merges
        self.compacted_at = merged
        return self._call(owner_session.COMPACT, merged)

    def _call(self, kind, merged):
        with self._lock:
            res = owner_session.run_warm(self.docker, self.name, kind)
        u = res["usage"]
        if res["busy"] or res["no_session"] or self.stopped.is_set():
            # nothing ran, or the run has ended: not counted, not recorded
            return res
        now = time.time()
        if kind == owner_session.COMPACT and not u.get("post_tokens"):
            # no compact boundary was read: not a compact, whatever the exit
            res = dict(res, ok=False)
        context = self.context        # a keep-alive does not change it
        if res["ok"]:
            self.last_read = now
            if kind == owner_session.COMPACT:
                context = u["post_tokens"]
        miss = kind == owner_session.KEEPALIVE and res["ok"] and missed(u)
        if kind == owner_session.KEEPALIVE:
            self.count = KEEPALIVE_CAP if miss else self.count + 1
        self.context = context
        try:
            self.run.append(RECORD, kind=kind, ok=res["ok"], exit_code=res["exit_code"],
                            seconds=res["seconds"], context=context, merged=merged,
                            usage=u, error=res["error"][:200])
        except OSError:
            pass
        self.log(f"owner {kind}: {'ok' if res['ok'] else 'failed'} exit={res['exit_code']} "
                 f"seconds={res['seconds']} context={context} "
                 + " ".join(f"{k}={u[k]}" for k in sorted(u) if k != "error"))
        if miss:
            self.log(f"owner keepalive: cache miss (cache_write={u.get('cache_write')}); "
                     "no more keep-alives in this wait")
        return res
