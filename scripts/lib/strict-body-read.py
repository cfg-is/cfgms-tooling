#!/usr/bin/env python3
"""Read a strict-filing body file once, without following symbolic links.

Used by pipeline-helper.sh strict_stage_body (create-tooling-issue, file-fix).

  strict-body-read.py <verb> <scratch_dir> <relative_path> <dest> <limit> <shown_name>

Opens <scratch_dir> and walks <relative_path> one component at a time with
O_NOFOLLOW (a component that became a symbolic link after the caller resolved
the path is refused), checks the open file is a regular, readable, non-empty
file of at most <limit> bytes, and writes its bytes into the existing file
<dest>. On refusal prints one `ERROR: <verb> refused — ...` line and exits 1.
"""
import errno, os, stat, sys
verb, scratch, rel, dst, limit, shown = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]), sys.argv[6]
def refuse(why):
    print(f"ERROR: {verb} refused — body_file {why}: {shown}")
    sys.exit(1)
# The walk needs O_DIRECTORY, O_NOFOLLOW and dir_fd opens. Native Windows Python
# has none of them, and a read without them could follow a symbolic link swapped
# in after the caller resolved the path, so such a host refuses plainly instead.
if not (getattr(os, "O_DIRECTORY", 0) and getattr(os, "O_NOFOLLOW", 0) and os.open in os.supports_dir_fd):
    print(f"ERROR: {verb} refused — this host's Python cannot open files without following "
          f"symbolic links (no O_NOFOLLOW/dir_fd, e.g. native Windows); file from a Linux or macOS host")
    sys.exit(1)
dflags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
fflags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_NOCTTY", 0)
parts = rel.split("/")
if not rel or any(p in ("", ".", "..") for p in parts):
    refuse("has an unexpected path")
try:
    fd = os.open(scratch, dflags)
    for p in parts[:-1]:
        nfd = os.open(p, dflags, dir_fd=fd)
        os.close(fd)
        fd = nfd
    ffd = os.open(parts[-1], fflags, dir_fd=fd)
except FileNotFoundError:
    refuse("does not exist")
except PermissionError:
    refuse("is not readable")
except OSError as e:
    if e.errno in (errno.ELOOP, errno.ENOTDIR):
        refuse("changed into a symbolic link while it was read")
    refuse(f"cannot be opened ({errno.errorcode.get(e.errno, e.errno)})")
st = os.fstat(ffd)
if not stat.S_ISREG(st.st_mode):
    refuse("is not a regular file")
data = b""
while len(data) <= limit:
    chunk = os.read(ffd, limit + 1 - len(data))
    if not chunk:
        break
    data += chunk
if not data:
    refuse("is empty")
if len(data) > limit:
    refuse(f"is larger than the limit of {limit} bytes")
out = os.open(dst, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
view = memoryview(data)
while view:
    view = view[os.write(out, view):]
os.close(out)
