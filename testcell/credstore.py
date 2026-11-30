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


def read_systemd_credential(name, env=os.environ):
    d = env.get("CREDENTIALS_DIRECTORY")
    if not d:
        raise CredentialError("CREDENTIALS_DIRECTORY is not set; run the tool from a unit with "
                              "LoadCredentialEncrypted=")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise CredentialError("credential must be {\"windows_target\": NAME} or {\"systemd_credential\": NAME}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(os.path.join(d, name), flags)   # a symlink is refused
        with os.fdopen(fd, "rb") as f:
            raw = f.read(MAX_SECRET_BYTES + 1)
    except OSError as e:
        raise CredentialError(f"cannot read credential {name!r}: {e.strerror or e}") from None
    if len(raw) > MAX_SECRET_BYTES:
        raise CredentialError(f"credential {name!r} is larger than {MAX_SECRET_BYTES} bytes")
    return _text(raw, name, "utf-8")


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
