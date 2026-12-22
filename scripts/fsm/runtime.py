#!/usr/bin/env python3
"""
runtime: the container program is rootless podman. The Python twin of
scripts/lib/container-runtime.sh.

Docker is not supported: a host that still selects it (CFGMS_CONTAINER_RUNTIME,
or the first word of ~/.config/cfgms/container-runtime) gets UnknownRuntime.
Command entry points call exit_if_unsupported() first: one error line, exit 2,
the same as the shell library.

The file is read exactly as the shell's `read -r word _` does after the shell
drops one trailing CR: the first line, split on spaces and tabs only.

Rootless podman and users: the host user is root inside the container and the
image's `agent` user (uid 1000) is some other, unprivileged host id, so
bind-mounted host folders would be unwritable for `agent`.
`--userns=keep-id:uid=1000,gid=1000` makes the host user and `agent` the same
user; `--user 0` keeps the container starting as its own root, which every
entrypoint needs for the firewall setup before it drops to `agent`.
"""

import os
import re
import sys
from pathlib import Path

PODMAN = "podman"

#: uid and gid of `agent` in the cfg-agent image (devcontainer/Dockerfile).
AGENT_UID = 1000
AGENT_GID = 1000


class UnknownRuntime(ValueError):
    pass


def setting_file():
    return Path(os.environ.get("CFGMS_CONTAINER_RUNTIME_FILE")
                or Path.home() / ".config" / "cfgms" / "container-runtime")


def first_word(text):
    """The setting in the host file: the first line without one trailing CR,
    then its first word split on spaces and tabs (bash `read -r word _`)."""
    line = text.split("\n", 1)[0]
    if line.endswith("\r"):
        line = line[:-1]
    words = re.split(r"[ \t]+", line.strip(" \t"))
    return words[0]


def name():
    """"podman". Raises UnknownRuntime when the host selects anything else."""
    value = os.environ.get("CFGMS_CONTAINER_RUNTIME", "")
    if not value:
        try:
            value = first_word(setting_file().read_bytes().decode("utf-8", "replace"))
        except OSError:
            value = ""
    if value and value != PODMAN:
        raise UnknownRuntime(f"container runtime {value!r} is not supported; "
                             "the tooling runs on podman only")
    return PODMAN


def exit_if_unsupported():
    """For a command's main(): print the one error line and exit 2 when the
    host selects a runtime other than podman."""
    try:
        name()
    except UnknownRuntime as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)


def binary():
    """The program to execute."""
    return name()


def agent_run_args():
    """Options every `run` and `create` gets.

    `--user 0` and keep-id: the container drops to the `agent` user and writes
    bind-mounted host folders. `--init`: PID 1 is then podman's init, which
    reaps orphaned processes. Without it PID 1 is the entrypoint's `runuser`,
    which never reaps, and a long owner run fills the container with zombies
    until podman's pids limit stops every fork."""
    return ["--init", "--user", "0", f"--userns=keep-id:uid={AGENT_UID},gid={AGENT_GID}"]


def with_agent_run_args(argv):
    """`argv` (starting with `run` or `create`) with agent_run_args() inserted
    after the subcommand. Any other argv is returned unchanged."""
    argv = list(argv)
    if argv and argv[0] in ("run", "create"):
        return argv[:1] + agent_run_args() + argv[1:]
    return argv
