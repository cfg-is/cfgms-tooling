"""Secrets for test-cell tools, read from the OS credential store into memory only.

No secret is ever kept in a cleartext file. A tool names its secret with one of:

  {"windows_target": NAME}      a generic credential in the Windows Credential
                                Manager of the account the tool runs as (CredReadW)
  {"systemd_credential": NAME}  a file in $CREDENTIALS_DIRECTORY, which systemd fills
                                from an encrypted credential (LoadCredentialEncrypted=)
                                for the unit's lifetime only

load_secret returns the value as text with surrounding whitespace removed. It is not
cached, written, logged or put in an error message; error messages name the source,
never the value. Used by the scrape relay (scrape_relay.py) and the load driver's
grant credential (load/grant.py).
"""

from __future__ import annotations

import os
import re
import stat
import sys

KINDS = ("windows_target", "systemd_credential")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")   # used with fullmatch
MAX_SECRET_BYTES = 4096


class CredentialError(Exception):
    """The secret source is malformed, missing or unreadable. Never holds the value."""


def parse_source(cred):
    """(kind, name) from {"windows_target": NAME} or {"systemd_credential": NAME}."""
    if not isinstance(cred, dict) or len(cred) != 1:
        raise CredentialError("credential must name exactly one of windows_target or systemd_credential")
    (kind, name), = cred.items()
    if kind not in KINDS or not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise CredentialError("credential must be {\"windows_target\": NAME} or {\"systemd_credential\": NAME}")
    return kind, name


def read_windows_credential(target):
    """The blob of a generic Windows credential, as text. Windows only."""
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    p = ctypes.POINTER(CREDENTIAL)()
    if not advapi.CredReadW(target, 1, 0, ctypes.byref(p)):
        raise CredentialError(f"credential {target!r} not found in the Windows Credential Manager "
                              f"(error {ctypes.get_last_error()})")
    try:
        c = p.contents
        raw = bytes(c.CredentialBlob[:c.CredentialBlobSize])
    finally:
        advapi.CredFree(p)
    return _text(raw, target, "utf-16-le")


# How systemd delivers a credential (systemd main, src/core/exec-credential.c,
# write_credential and credentials_dir_finalize_permissions; systemd.exec(5),
# "Credentials": "The data is only accessible to the user associated with the unit,
# via the User=/DynamicUser= settings (as well as the superuser)"):
# - The service manager creates each file 0600 and then fchmod()s it to 0400. Its
#   owner is the manager's uid: root for a system unit, the user for a user unit.
# - System unit with User=<x>: the file stays owned by root and gets an ACL entry
#   "user:<x>:r". With an ACL, the group bits of st_mode show the ACL mask, so the
#   file reads as 0440. Only where the file system cannot hold ACLs (ramfs) is the
#   file chown()ed to <x> instead (still 0400, and the directory is remounted read-only).
# - System unit running as root, and any user unit: owner = the process's uid, 0400.
# - The directory is created 0700, its "w" bits are removed (0500), and for User=<x>
#   it gets "user:<x>:r-x" (shown as 0550) or, without ACL support, a chown to <x>.
# So a credential file is accepted when it is a regular file owned by the effective
# uid or by root, has no "other" bits, and either has no group bits or has them only
# through an ACL that grants nothing to any group and names no user but this one.
# The directory must be a directory that nobody can write to, its owner included:
# credentials_dir_finalize_permissions() takes the "w" bits away (0500) in every
# case, also when systemd lacks the privilege to mount a tmpfs/ramfs and "falls back
# to plain directory" (exec-credential.c, setup_credentials_plain_dir) — so a statfs check
# would refuse a real systemd delivery and is deliberately not made.
_ACL_XATTR = "system.posix_acl_access"
_ACL_USER_OBJ, _ACL_USER, _ACL_GROUP_OBJ, _ACL_GROUP, _ACL_MASK, _ACL_OTHER = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20


def acl_grants_only(blob, uid):
    """True when a POSIX access ACL (the Linux xattr encoding: a 4-byte version 2
    header, then 8-byte entries of tag, permissions, id) is a complete ACL (it has
    the owner, owning-group and other entries, and a mask when it names a user or
    group) that gives no permission to the owning group or any named group, and names
    no user other than uid. A header with no or missing entries is never accepted."""
    if len(blob) < 4 or int.from_bytes(blob[:4], "little") != 2 or (len(blob) - 4) % 8:
        return False
    tags = {int.from_bytes(blob[off:off + 2], "little") for off in range(4, len(blob), 8)}
    if not {_ACL_USER_OBJ, _ACL_GROUP_OBJ, _ACL_OTHER} <= tags:
        return False
    if tags & {_ACL_USER, _ACL_GROUP} and _ACL_MASK not in tags:
        return False
    for off in range(4, len(blob), 8):
        tag = int.from_bytes(blob[off:off + 2], "little")
        perm = int.from_bytes(blob[off + 2:off + 4], "little")
        qual = int.from_bytes(blob[off + 4:off + 8], "little")
        if tag in (_ACL_GROUP_OBJ, _ACL_GROUP) and perm:
            return False
        if tag == _ACL_USER and qual != uid:
            return False
    return True


def _group_bits_ok(fd, mode, uid):
    if not mode & 0o070:
        return True
    try:
        blob = os.getxattr(fd, _ACL_XATTR)
    except (AttributeError, OSError):
        return False   # group bits without an ACL: the group can read it
    return acl_grants_only(blob, uid)


def _check_credentials_dir(d):
    try:
        st = os.stat(d)
    except OSError as e:
        raise CredentialError(f"cannot use CREDENTIALS_DIRECTORY: {e.strerror or e}") from None
    if not stat.S_ISDIR(st.st_mode):
        raise CredentialError("CREDENTIALS_DIRECTORY is not a directory")
    if st.st_mode & 0o222:
        # A directory anyone (its owner included) can write to is not one systemd made:
        # an operator who exports CREDENTIALS_DIRECTORY by hand over a cleartext file
        # is refused here.
        raise CredentialError("CREDENTIALS_DIRECTORY is writable; systemd delivers credentials in a "
                              "read-only directory (mode 0500). Run under a unit with "
                              "LoadCredentialEncrypted=, or by hand with systemd-run --uid=<account> "
                              "--pipe --wait -p LoadCredentialEncrypted=...")


def _check_credential_file(fd, name):
    st = os.fstat(fd)
    uid = os.geteuid()
    if not stat.S_ISREG(st.st_mode):
        raise CredentialError(f"credential {name!r} is not a regular file")
    if st.st_uid not in (uid, 0):
        raise CredentialError(f"credential {name!r} is owned by another user")
    if st.st_mode & 0o007 or not _group_bits_ok(fd, st.st_mode, uid):
        raise CredentialError(f"credential {name!r} is readable by group or others: a cleartext file is "
                              "not a credential. Deliver it with systemd LoadCredentialEncrypted=, which "
                              "creates it mode 0400 for the unit's user only")


def read_systemd_credential(name, env=os.environ):
    d = env.get("CREDENTIALS_DIRECTORY")
    if not d:
        raise CredentialError("CREDENTIALS_DIRECTORY is not set; run the tool from a unit with "
                              "LoadCredentialEncrypted=")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise CredentialError("credential must be {\"windows_target\": NAME} or {\"systemd_credential\": NAME}")
    _check_credentials_dir(d)
    # O_NOFOLLOW refuses a symlink; O_NONBLOCK keeps a FIFO from blocking the open or
    # the read (it is then refused as not a regular file).
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(os.path.join(d, name), flags)
    except OSError as e:
        raise CredentialError(f"cannot read credential {name!r}: {e.strerror or e}") from None
    try:
        _check_credential_file(fd, name)
        chunks, size = [], 0
        while size <= MAX_SECRET_BYTES:
            b = os.read(fd, MAX_SECRET_BYTES + 1 - size)
            if not b:
                break
            chunks.append(b)
            size += len(b)
        raw = b"".join(chunks)
    except OSError as e:
        raise CredentialError(f"cannot read credential {name!r}: {e.strerror or e}") from None
    finally:
        os.close(fd)
    if len(raw) > MAX_SECRET_BYTES:
        raise CredentialError(f"credential {name!r} is larger than {MAX_SECRET_BYTES} bytes")
    return _text(raw, name, "utf-8")


def disable_core_dumps():
    """No core file can carry a secret held in memory. POSIX only; a no-op elsewhere."""
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, ValueError, OSError):
        pass


def _text(raw, name, encoding):
    """raw decoded, or a CredentialError raised outside any except block, so no
    exception chain keeps a UnicodeDecodeError that holds the secret's bytes."""
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError:
        pass
    raise CredentialError(f"credential {name!r} is not text")


PLATFORM = sys.platform   # tests set it to "win32" with a stand-in read_windows_credential


def load_secret(source, env=None, platform=None):
    """The secret named by source ((kind, name) or the config dict), stripped. env
    defaults to os.environ and platform to PLATFORM, both read at call time."""
    env = os.environ if env is None else env
    platform = PLATFORM if platform is None else platform
    kind, name = parse_source(source) if isinstance(source, dict) else source
    if kind == "windows_target":
        if platform != "win32":
            raise CredentialError("a windows_target credential needs the Windows Credential Manager; "
                                  "use systemd_credential on this host")
        value = read_windows_credential(name)
    elif kind == "systemd_credential":
        value = read_systemd_credential(name, env)
    else:
        raise CredentialError("credential must be {\"windows_target\": NAME} or {\"systemd_credential\": NAME}")
    return value.strip()
