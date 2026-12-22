#!/usr/bin/env python3
"""
safefs: filesystem access to directories an agent or candidate code can write.

The supervisor runs as the host user and holds the GitHub token. Any path an
agent container could have written to -- its session dir, `out/`, the
workspace `A`, a per-run cache -- may hold a symlink planted to redirect a
supervisor write onto a host file, or a read onto host data. Every write into
such a directory goes through `write_file`; every directory the supervisor
hands to a container is created fresh by `fresh_dir`; data the supervisor must
process from such a directory is first copied out by `copy_regular_tree`.

  write_file   open the directory O_DIRECTORY|O_NOFOLLOW, unlink a stale temp
               name, create it O_CREAT|O_EXCL|O_NOFOLLOW relative to that fd,
               write, then rename within the same directory fd.
  fresh_dir    remove whatever is at the path without following links (a
               symlink is unlinked, a directory removed with the fd-based
               rmtree), then mkdir(exist_ok=False).
  copy_regular_tree
               walk with lstat semantics and copy regular files only, each
               opened O_NOFOLLOW, under a total-size cap.
  trim_oldest  size limit of a cache dir: oldest-mtime regular files go first,
               never one changed in the last 2 hours, every step relative to a
               directory fd opened O_NOFOLLOW.
  remove_tree  fd-based removal that never follows a link and makes each
               read-only directory writable through its fd before emptying it.
"""

import errno
import os
import shutil
import stat
import time
from pathlib import Path


class UnsafePath(Exception):
    pass


def _open_dir(path):
    try:
        return os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise UnsafePath(f"{path}: not a plain directory ({exc.strerror})")


def write_file(dir_path, name, data, mode=0o600):
    """Atomically write `dir_path/name` without following any symlink."""
    if "/" in name or name in ("", ".", ".."):
        raise ValueError("name must be a plain file name")
    if isinstance(data, str):
        data = data.encode("utf-8")
    tmp = f".{name}.fsm-tmp"
    dfd = _open_dir(dir_path)
    try:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except FileNotFoundError:
            pass
        except IsADirectoryError:
            raise UnsafePath(f"{dir_path}/{tmp} is a directory")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dfd)
        try:
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        # rename(2) replaces a symlink at `name` with the new file; it never
        # writes through it.
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        os.close(dfd)


def remove_nofollow(path):
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        if not shutil.rmtree.avoids_symlink_attacks:
            raise UnsafePath("platform rmtree is not symlink-safe")
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _open_child_dir(dfd, name):
    """Open directory `name` under `dfd` without following a link. A directory
    with no read/search bit is made owner-accessible first (fchmodat with
    AT_SYMLINK_NOFOLLOW: a link swapped in is never chmod'ed through)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=dfd)
    except PermissionError:
        try:
            os.chmod(name, 0o700, dir_fd=dfd, follow_symlinks=False)
        except (OSError, NotImplementedError):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), name)
        return os.open(name, flags, dir_fd=dfd)


def _clear_dir_fd(dfd, errors, freed):
    """Empty the directory open at `dfd`. Every child is reached relative to a
    directory fd and opened O_NOFOLLOW: a symlink is unlinked, never followed.
    Each directory is made owner-writable through its fd first, so read-only
    trees (a Go module cache) can be emptied."""
    try:
        os.fchmod(dfd, 0o700)
    except OSError as exc:
        errors.append(f"fchmod: {exc.strerror}")
    try:
        names = os.listdir(dfd)
    except OSError as exc:
        errors.append(f"listdir: {exc.strerror}")
        return
    for name in names:
        try:
            st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{name}: {exc.strerror}")
            continue
        if stat.S_ISDIR(st.st_mode):
            try:
                cfd = _open_child_dir(dfd, name)
            except OSError as exc:
                errors.append(f"{name}: {exc.strerror}")
                continue
            try:
                _clear_dir_fd(cfd, errors, freed)
            finally:
                os.close(cfd)
            try:
                os.rmdir(name, dir_fd=dfd)
            except OSError as exc:
                errors.append(f"{name}: {exc.strerror}")
            continue
        try:
            os.unlink(name, dir_fd=dfd)
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{name}: {exc.strerror}")
            continue
        if stat.S_ISREG(st.st_mode):
            freed[0] += st.st_size


def remove_tree(path):
    """Remove `path` and everything under it without following any symlink.

    For trees candidate code or an agent wrote (a run's validator cache):
    read-only files and directories are removed (each directory is chmod'ed
    u+rwx through its own fd first), a symlink anywhere -- `path` itself
    included -- is unlinked and its target left alone. Never raises on a
    filesystem error. Returns (bytes_freed, errors); `path` is gone when
    `errors` is empty.
    """
    path = Path(path)
    errors, freed = [], [0]
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 0, []
    except OSError as exc:
        return 0, [f"lstat: {exc.strerror}"]
    if not stat.S_ISDIR(st.st_mode):
        try:
            os.unlink(path)
        except OSError as exc:
            errors.append(f"unlink: {exc.strerror}")
        return 0, errors
    try:
        dfd = _open_dir(path)
    except UnsafePath as exc:
        return 0, [str(exc)]
    try:
        _clear_dir_fd(dfd, errors, freed)
    finally:
        os.close(dfd)
    try:
        os.rmdir(path)
    except OSError as exc:
        errors.append(f"rmdir: {exc.strerror}")
    return freed[0], errors


def fresh_dir(path, mode=0o700):
    """Replace whatever is at `path` with a new, empty directory."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    remove_nofollow(path)
    path.mkdir(mode=mode, exist_ok=False)
    return path


def ensure_plain_dir(path):
    """`path` as a real directory (not a symlink); recreated when it is not."""
    path = Path(path)
    try:
        st = os.lstat(path)
        if stat.S_ISDIR(st.st_mode):
            return path
    except FileNotFoundError:
        pass
    return fresh_dir(path)


def copy_regular_tree(src, dst, max_total=512 * 1024 * 1024, max_files=20000):
    """Copy regular files under `src` into a fresh `dst`; never follows links.

    Returns the number of files copied. Stops copying at the caps.
    """
    fresh_dir(dst)
    total = files = 0
    try:
        root_fd = _open_dir(src)
    except UnsafePath:
        return 0
    os.close(root_fd)
    stack = [""]
    while stack:
        rel = stack.pop()
        sdir = os.path.join(str(src), rel) if rel else str(src)
        try:
            dfd = _open_dir(sdir)
        except UnsafePath:
            continue
        try:
            for name in os.listdir(dfd):
                try:
                    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                except OSError:
                    continue
                child = f"{rel}/{name}" if rel else name
                if stat.S_ISDIR(st.st_mode):
                    stack.append(child)
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if files >= max_files or total + st.st_size > max_total:
                    return files
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
                except OSError:
                    continue
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        continue
                    out = Path(dst) / child
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with open(out, "xb") as fh:
                        while True:
                            chunk = os.read(fd, 1 << 20)
                            if not chunk:
                                break
                            fh.write(chunk)
                finally:
                    os.close(fd)
                files += 1
                total += st.st_size
        finally:
            os.close(dfd)
    return files


def _scan_files(dfd, parts, out, errors):
    """Collect (mtime, size, parts) of the regular files under the directory
    open at `dfd`. A link is never followed and never counted; a directory is
    entered only through an O_NOFOLLOW open relative to its parent fd."""
    try:
        entries = list(os.scandir(dfd))
    except OSError as exc:
        errors.append(f"scandir: {exc.strerror}")
        return
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            out.append((st.st_mtime, st.st_size, parts + (entry.name,)))
        elif stat.S_ISDIR(st.st_mode):
            try:
                cfd = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
            except OSError as exc:
                errors.append(f"{entry.name}: {exc.strerror}")
                continue
            try:
                _scan_files(cfd, parts + (entry.name,), out, errors)
            finally:
                os.close(cfd)


def _unlink_old(root_fd, parts, cutoff):
    """Unlink the file at `parts` under `root_fd` when it is still a regular
    file older than `cutoff`. Every directory on the way is opened O_NOFOLLOW
    relative to its parent, so a directory swapped for a link after the scan
    is refused, not followed. Returns the bytes freed (0 when skipped)."""
    fds = []
    try:
        fd = root_fd
        for name in parts[:-1]:
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            fds.append(fd)
        st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
            return 0
        os.unlink(parts[-1], dir_fd=fd)
        return st.st_size
    finally:
        for f in fds:
            os.close(f)


def trim_oldest(path, limit, goal_fraction=0.8, min_age=2 * 3600, now=None, dry_run=False):
    """Keep the regular files under `path` to `limit` bytes.

    Over the limit, delete the files with the oldest mtime first until the
    total is at `goal_fraction` of the limit. A file changed less than
    `min_age` seconds ago is never deleted (Go refreshes the mtime of a cache
    entry on use only when it is older than 1 hour, so a running build must
    not lose an entry it just looked up); when only such files are left the
    cache stays over the limit. A folder is never removed. `limit` 0 (or less) is off. No symlink is
    followed or counted: `path` itself must be a real directory.

    Never raises on a filesystem error. Returns (bytes before, bytes after,
    errors). With `dry_run` nothing is deleted and `after` is what a run would
    leave."""
    now = time.time() if now is None else now
    try:
        dfd = _open_dir(path)
    except UnsafePath as exc:
        if not os.path.lexists(path):
            return 0, 0, []
        return 0, 0, [str(exc)]
    errors = []
    try:
        files = []
        _scan_files(dfd, (), files, errors)
        before = sum(size for _m, size, _p in files)
        if limit <= 0 or before <= limit:
            return before, before, errors
        goal, total, cutoff = limit * goal_fraction, before, now - min_age
        for mtime, size, parts in sorted(files, key=lambda f: f[0]):
            if total <= goal or mtime >= cutoff:
                break
            if dry_run:
                total -= size
                continue
            try:
                total -= _unlink_old(dfd, parts, cutoff)
            except FileNotFoundError:
                total -= size
            except OSError as exc:
                errors.append(f"{'/'.join(parts)}: {exc.strerror}")
        return before, total, errors
    finally:
        os.close(dfd)
