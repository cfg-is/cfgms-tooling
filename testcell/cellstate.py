"""Local state of a test-cell deploy agent: locks, the kill switch and the
deploy state file.

- exclusive_lock: a blocking advisory lock for short critical sections (sink
  appends, state writes).
- DeployLock: a non-blocking lock that makes the agent run one deploy at a time.
  A second run that finds it held exits instead of queueing; the next run picks
  the newest green revision anyway, so nothing is lost by not waiting.
- KillSwitch: a file whose presence stops the agent before its next step. Any
  entry at the path counts, a dangling symlink included, and so does a path that
  cannot be checked; the load driver reads the same switch the same way.
- DeployState: the running revisions and the no-retry record, written
  atomically (temp file, fsync, rename).
- DeployMarker: a file a deploy path writes when it starts changing the cell
  and removes when it is done; the unattended load cycle skips while it is
  present (load/driver.py cycle).
- read_jsonl / append_jsonl: the append-only JSON Lines files (the alert sink,
  the load baseline store): fsync per line, torn lines skipped and reported.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# Not every platform has O_NOFOLLOW (Windows does not); there it is 0.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

if os.name == "nt":  # pragma: no cover - the agent runs on Linux; Windows is for local tests
    import msvcrt

    def _lock(fd: int, blocking: bool) -> bool:
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, mode, 1)
            return True
        except OSError:
            if blocking:
                raise
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(fd: int, blocking: bool) -> bool:
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(fd, flags)
            return True
        except BlockingIOError:
            return False

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextlib.contextmanager
def exclusive_lock(path: str | os.PathLike):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        _lock(fd, blocking=True)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


class DeployLock:
    """Held for the whole of one deploy run."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        if not _lock(fd, blocking=False):
            os.close(fd)
            return False
        self._fd = fd
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"pid={os.getpid()} since={_now()}\n".encode())
        return True

    def release(self) -> None:
        if self._fd is not None:
            _unlock(self._fd)
            os.close(self._fd)
            self._fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


class KillSwitch:
    """Present means stop. The file holds who set it, when, and why."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)

    def probe(self) -> str | None:
        """None when released, else why the switch counts as engaged. Only a
        confirmed absence of any entry at the path means released. It is read with
        lstat, so a symlink there is engaged even when its target is missing, and
        any other failure to look (permission, a path component that is not a
        directory) is engaged too: an unknown state never reads as released."""
        try:
            os.lstat(self.path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            return f"kill switch state cannot be read ({type(e).__name__})"
        return "kill switch engaged"

    def engaged(self) -> bool:
        return self.probe() is not None

    def reason(self) -> dict | None:
        """None when released. When engaged, always a non-empty dict: a file that
        cannot be read or holds anything else still means stop (fail closed).
        Decide on engaged(), not on this value."""
        if not self.engaged():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and data:
            return data
        return {"by": "unknown", "reason": "kill switch file present but unreadable or empty"}

    def engage(self, by: str, reason: str) -> None:
        if not by or not reason:
            raise ValueError("engaging the kill switch needs both who and why")
        atomic_write_json(self.path, {"by": by, "reason": reason, "since": _now()})

    def release(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()


class DeployMarker:
    """Present while a deploy is changing the cell. The file holds the revision
    being deployed, who started it and when. A deploy path writes it before it
    touches a controller or steward ("testcell deploy begin") and removes it when
    it is done, also after a failure ("testcell deploy end"). It is read like the
    kill switch: any entry at the path counts, a symlink included. Its content is
    read only from a regular file of at most MAX_BYTES, opened without following a
    symlink and without blocking (a FIFO at the path would otherwise hang the
    reader); anything else is present but unreadable."""

    MAX_BYTES = 4096

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)

    def _read(self) -> bytes | None:
        try:
            fd = os.open(self.path, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK)
        except (OSError, ValueError):
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > self.MAX_BYTES:
                return None
            data = os.read(fd, self.MAX_BYTES + 1)
            return data if len(data) <= self.MAX_BYTES else None
        except OSError:
            return None
        finally:
            os.close(fd)

    def probe(self) -> dict | None:
        """None when no marker is present. Otherwise a dict: the marker's fields,
        or {} when the entry cannot be read or holds anything else, or
        {"error": ...} when the path cannot be checked at all. A present marker
        whose start time cannot be read is still present."""
        try:
            os.lstat(self.path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            return {"error": f"deploy marker state cannot be read ({type(e).__name__})"}
        raw = self._read()
        try:
            data = json.loads(raw.decode("utf-8")) if raw is not None else None
        except ValueError:
            data = None
        return data if isinstance(data, dict) else {}

    def begin(self, revision: str, by: str, generation: int | None = None) -> None:
        if not revision or not by:
            raise ValueError("a deploy marker needs both the revision and who started the deploy")
        data = {"revision": revision, "by": by, "since": _now()}
        if generation is not None:
            data["generation"] = generation
        atomic_write_json(self.path, data)

    def end(self) -> bool:
        """Remove the marker; True when one was there."""
        try:
            self.path.unlink()
        except FileNotFoundError:
            return False
        return True


def read_jsonl(path: str | os.PathLike) -> tuple[list[tuple[int, dict]], list[int]]:
    """Read an append-only JSON Lines file.

    Returns ([(line number, object)], [damaged line numbers]). Bytes are decoded
    per line, so one line with an invalid byte, or one torn by a crash
    mid-write, is reported on its own instead of making the file unreadable.
    Damaged lines are skipped, never rewritten. A missing file is empty."""
    p = Path(path)
    events: list[tuple[int, dict]] = []
    damaged: list[int] = []
    if not p.exists():
        return events, damaged
    with p.open("rb") as f:
        for lineno, raw in enumerate(f, 1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                damaged.append(lineno)
                continue
            if isinstance(ev, dict):
                events.append((lineno, ev))
            else:
                damaged.append(lineno)
    return events, damaged


def append_jsonl(path: str | os.PathLike, event: dict) -> None:
    """Append one event as one line and fsync it. The caller holds the file's
    lock. A torn last line has no newline; the new event then starts on a fresh
    line so it is not glued onto the torn one."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
    # O_NOFOLLOW: a symlink planted at the path is refused (OSError), never
    # followed to append somewhere else. A new file is created 0600.
    readable = True
    try:
        fd = os.open(p, os.O_RDWR | os.O_APPEND | os.O_CREAT | _O_NOFOLLOW, 0o600)
    except PermissionError:
        # A file this account may append to but not read: open write-only.
        # The torn-last-line check needs a read, so it is skipped; a torn line
        # may then get the new event glued on, and both lines read as damaged.
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | _O_NOFOLLOW)
        readable = False
    try:
        size = os.fstat(fd).st_size
        if readable and size > 0:
            os.lseek(fd, size - 1, os.SEEK_SET)
            if os.read(fd, 1) != b"\n":
                line = "\n" + line
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_json(path: str | os.PathLike, data) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


class DeployState:
    """running: what the cell runs now; no_retry: revisions that failed a deploy
    and must not be attempted again."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    def load(self) -> dict:
        if not self.path.exists():
            return {"running": {}, "no_retry": {}}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data.setdefault("running", {})
        data.setdefault("no_retry", {})
        return data

    def update(self, fn) -> dict:
        """Apply fn(state) -> None under the state lock and write the result."""
        with exclusive_lock(self.lock_path):
            state = self.load()
            fn(state)
            atomic_write_json(self.path, state)
            return state

    def mark_no_retry(self, revision: str, reason: str) -> None:
        def _f(s):
            s["no_retry"][revision] = {"reason": reason, "at": _now()}
        self.update(_f)

    def begin_deploy(self) -> int:
        """Count one more deploy and return the new generation. Called by
        "testcell deploy begin" before it writes the deploy marker; nothing resets
        it, so a deploy that begins and ends between two reads still changes it."""
        def _f(s):
            g = s.get("deploy_generation", 0)
            s["deploy_generation"] = (g if isinstance(g, int) and not isinstance(g, bool) else 0) + 1
        return self.update(_f)["deploy_generation"]

    def set_running(self, component: str, revision: str) -> None:
        def _f(s):
            s["running"][component] = {"revision": revision, "since": _now()}
        self.update(_f)
