#!/usr/bin/env python3
"""Content-derived file times for the validator's candidate checkout.

Go's test cache keys a test result on the files the test opened: for a file it
hashes size, mode and modification time (not content), for a directory every
child's name, size, mode and time. A fresh checkout gives every file a new
time, so any test that opens any repository file misses the cache, however
little changed.

`apply(dest, tree)` gives every file, symlink and directory tracked in git
tree `tree` a time derived from its git object id: a file from its blob id, a
directory from its tree id. The same content always gets the same time, and a
different content gets a different time (about 58 bits of the id, with
sub-second digits), also when the size is the same. So the result of a test
that opened a file is reused only when that file's content is unchanged.

  - The times lie between 2000-01-01 and 2009-12-31: never in the future and
    never recent (Go does not cache a result when an opened file changed in
    the last 2 seconds).
  - Untracked and generated files (the tooling checkout, anything a build
    writes later) keep their real times.
  - A submodule path (gitlink) is a directory the checkout fills later: its
    time comes from the pinned commit id, its content keeps real times.
  - It changes only times: no content, no mode, no index entry is touched
    except the stat data that the new times make stale, which `refresh`
    rewrites.

Setting CFGMS_FSM_STABLE_MTIMES to 0, off, false or no turns it off.

What it does not give: a test that takes input Go cannot see (a subprocess
that reads repository files, the network, the clock) is cached on the inputs
Go sees. STABLE-MTIMES.md lists them. The one guard in this module is
`audit`: a candidate tree with a test file that starts a subprocess and is not
in stablemtime-exec-sites.txt (or has more such calls than listed) gets the
real times, so its tests run as before.
"""
import os
import re
import subprocess
import sys

ENV = "CFGMS_FSM_STABLE_MTIMES"
#: 2000-01-01T00:00:00Z
BASE_SECONDS = 946684800
#: The span the seconds fall in: 10 years, so the largest time is 2009-12-31.
SPAN_SECONDS = 10 * 365 * 24 * 3600

__all__ = ["enabled", "stable_ns", "apply", "refresh", "audit", "exec_sites"]

#: Where the reviewed list of subprocess-starting test files lives.
ALLOW_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stablemtime-exec-sites.txt")
#: A call that starts a process from a Go test file.
EXEC_PATTERN = r"exec\.(Command|CommandContext)\(|os\.StartProcess\(|syscall\.Exec\("


def enabled(environ=None):
    """True unless CFGMS_FSM_STABLE_MTIMES is 0, off, false or no."""
    env = os.environ if environ is None else environ
    return env.get(ENV, "1").strip().lower() not in ("0", "off", "false", "no")


def stable_ns(object_id):
    """The time, in ns since the epoch, for a git object id (40 or 64 hex digits).

    The first 8 digits choose the second, the next 8 the nanosecond. 2^32 values
    are folded onto 3.15e8 seconds and 1e9 nanoseconds: about 58 bits stay.
    """
    if len(object_id) < 16:
        raise ValueError(f"object id too short: {object_id!r}")
    sec = BASE_SECONDS + int(object_id[0:8], 16) % SPAN_SECONDS
    nsec = int(object_id[8:16], 16) % 1_000_000_000
    return sec * 1_000_000_000 + nsec


def _entries(git, tree):
    """(mode, type, object id, path) of every entry below `tree`, trees included."""
    raw = git("ls-tree", "-r", "-t", "-z", "--full-tree", tree)
    out = []
    for rec in raw.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        mode, kind, oid = meta.decode("ascii").split()
        out.append((mode, kind, oid, os.fsdecode(path)))
    return out


def _is_plain_dir(path):
    return os.path.isdir(path) and not os.path.islink(path)


def apply(dest, tree, git):
    """Set the times of the tracked paths of `tree` under `dest`; return the count.

    `git(*args)` runs git against the clone's repository and returns stdout bytes.
    Files and symlinks first, then directories deepest first (a directory's own
    time is set after its children changed it), then `dest` itself.
    """
    dest = os.fspath(dest)
    entries = _entries(git, tree)
    files = [e for e in entries if e[1] == "blob"]
    dirs = [e for e in entries if e[1] in ("tree", "commit")]
    n = 0
    for _mode, _kind, oid, rel in files:
        path = os.path.join(dest, rel)
        if not _is_plain_dir(os.path.dirname(path)):
            continue
        ns = stable_ns(oid)
        try:
            os.utime(path, ns=(ns, ns), follow_symlinks=False)
            n += 1
        except FileNotFoundError:
            pass
    for _mode, _kind, oid, rel in sorted(dirs, key=lambda e: e[3].count("/"), reverse=True):
        path = os.path.join(dest, rel)
        if not _is_plain_dir(path):
            continue
        ns = stable_ns(oid)
        os.utime(path, ns=(ns, ns))
        n += 1
    root_ns = stable_ns(tree)
    os.utime(dest, ns=(root_ns, root_ns))
    return n + 1


def refresh(git):
    """Rewrite the index's stat data after the times changed (content is the same)."""
    git("update-index", "-q", "--refresh", "--really-refresh")


def exec_sites(git, tree):
    """{path: number of process-starting calls} for every *_test.go file of `tree`."""
    raw = git("grep", "-o", "-z", "-E", EXEC_PATTERN, tree, "--", ":(top,glob)**/*_test.go", check=False)
    sites = {}
    # git grep -o -z prints "<tree>:<path>\0<match>\n", one line per match
    for m in re.finditer(rb"([^\0\n]+)\0[^\n]*\n", raw):
        _, _, path = os.fsdecode(m.group(1)).partition(":")
        if path:
            sites[path] = sites.get(path, 0) + 1
    return sites


def load_allowed(path=None):
    """{path: most calls allowed} from the reviewed list ("<count> <path>" lines)."""
    allowed = {}
    with open(path or ALLOW_FILE, encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if line:
                count, _, name = line.partition(" ")
                allowed[name.strip()] = int(count)
    return allowed


def audit(git, tree, allow_path=None):
    """The test files of `tree` that start a process and are not on the reviewed
    list, or start more than listed: [(path, found, allowed)]. Empty means the
    times may be set. A file that cannot be listed fails closed (see apply's caller)."""
    allowed = load_allowed(allow_path)
    return [(p, n, allowed.get(p, 0)) for p, n in sorted(exec_sites(git, tree).items())
            if n > allowed.get(p, 0)]


def _main(argv):
    """python3 stablemtime.py <git dir> <work tree> <tree id>: apply by hand;
    python3 stablemtime.py sites <git dir> <tree id>: print the list lines for a tree."""
    def make(git_dir, dest):
        def git(*args, check=True):
            cmd = ["git", f"--git-dir={git_dir}", *([f"--work-tree={dest}"] if dest else []), *args]
            return subprocess.run(cmd, check=check, capture_output=True).stdout
        return git
    if argv and argv[0] == "sites":
        _, git_dir, tree = argv
        for path, n in sorted(exec_sites(make(git_dir, None), tree).items()):
            print(f"{n} {path}")
        return
    git_dir, dest, tree = argv
    git = make(git_dir, dest)
    print(apply(dest, tree, git))
    refresh(git)


if __name__ == "__main__":
    _main(sys.argv[1:])
