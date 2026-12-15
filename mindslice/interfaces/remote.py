"""A workspace on another machine, named ``ssh://[user@]host[:port]/path[?engine=COMMAND]``.

The workspace stays on that host, the only place its files are opened: its lock and SQLite index never
cross machines. ``mindslice -w ssh://... <command>`` runs the same command there through the system
``ssh`` client (key-based, non-interactive) and relays its stdin, stdout, stderr and exit code, so
``mcp`` and ``boot`` work from any agent harness that can start a local command.

Two things are added on the way: ``-w`` becomes the remote path and ``--cwd`` this process's working
directory (unless the command gives one), which decides the project-bound always-loaded cards. A local
file named by ``write --content-file`` or ``--also`` is sent on stdin. Commands that approve, mount,
bake, roll back, collect or back up memory are refused: they run on the host itself. The engine there
is started through a login shell (``sh -lc``) so that a user-installed ``mindslice`` is on PATH; name
another one with ``?engine=``.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence
from urllib.parse import parse_qs, unquote, urlsplit

from ..errors import InvalidArgumentsError, RemoteWorkspaceError

SCHEME = "ssh://"
# Commands that change what is approved or mounted, or that act on whole directories: only on the host.
HOST_ONLY = frozenset({"apply", "discard", "review", "bake", "mount", "unmount", "rollback", "gc",
                       "backup", "restore", "init"})
SSH_OPTIONS = ("-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30")
SSH_FAILED = 255  # the exit code ssh itself uses for connection and authentication errors


def is_remote(workspace: str | None) -> bool:
    return bool(workspace) and workspace.startswith(SCHEME)


@dataclass(frozen=True)
class Remote:
    destination: str  # [user@]host
    port: int | None
    path: str  # workspace on the host, as the engine there reads it (~ allowed)
    engine: str  # command that starts mindslice on the host

    @classmethod
    def parse(cls, url: str) -> "Remote":
        parts = urlsplit(url)
        host = parts.hostname
        try:
            port = parts.port
        except ValueError as exc:
            raise RemoteWorkspaceError(f"{url}: invalid port") from exc
        path = unquote(parts.path)
        if path.startswith("/~"):  # ssh://host/~/mindslice: relative to the remote home
            path = path[1:]
        if parts.scheme != "ssh" or not host or host.startswith("-") or path in ("", "/"):
            raise RemoteWorkspaceError(f"{url}: expected ssh://[user@]host[:port]/path/to/workspace")
        query = parse_qs(parts.query)
        unknown = set(query) - {"engine"}
        if unknown:
            raise RemoteWorkspaceError(f"{url}: unknown parameter {', '.join(sorted(unknown))} (only engine=)")
        user = unquote(parts.username) if parts.username else None
        return cls(f"{user}@{host}" if user else host, port, path, query.get("engine", ["mindslice"])[-1])

    def command(self, args: Sequence[str], cwd: str | None) -> list[str]:
        """The ssh command line that runs ``mindslice <args>`` on this workspace for a session in ``cwd``
        (None: the command's own ``--cwd``, or the host's directory)."""
        return self.ssh_command(["-w", self.path, *(["--cwd", cwd] if cwd is not None else []), *args])

    def ssh_command(self, engine_args: Sequence[str]) -> list[str]:
        remote = "sh -lc 'exec \"$0\" \"$@\"' " + " ".join(shlex.quote(a) for a in [self.engine, *engine_args])
        port = ["-p", str(self.port)] if self.port else []
        return ["ssh", *SSH_OPTIONS, *port, "--", self.destination, remote]


def _option_value(token: str, name: str, following: str | None) -> tuple[str | None, int]:
    """``(value, tokens used)`` when ``token`` is option ``name`` (``--name X`` or ``--name=X``)."""
    if token == name:
        return following, 2
    if token.startswith(name + "="):
        return token[len(name) + 1:], 1
    return None, 0


def _strip_workspace(argv: Sequence[str]) -> list[str]:
    """``argv`` without ``-w``/``--workspace`` (the remote path takes their place)."""
    out: list[str] = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--":
            out.extend(argv[i:])
            break
        name = token.split("=", 1)[0]
        if token == "-w" or (len(name) > 3 and "--workspace".startswith(name)):
            i += 1 if "=" in token else 2
            continue
        if token.startswith("-w") and not token.startswith("--"):  # -wPATH
            i += 1
            continue
        out.append(token)
        i += 1
    return out


def _local_inputs(argv: list[str], content_file: str | None, also: str | None) -> tuple[list[str], bytes | None]:
    """Replace a local file named by ``--content-file`` or ``--also`` with ``-`` and return its bytes for stdin."""
    if content_file is not None and also is not None:
        raise InvalidArgumentsError("with a remote workspace, --content-file and --also cannot both be given: "
                                    "only one input can travel on stdin")
    wanted = {name: value for name, value in (("--content-file", content_file), ("--also", also))
              if value is not None and value != "-"}
    if not wanted:
        return argv, None
    [(name, value)] = wanted.items()
    out = list(argv)
    for i, token in enumerate(out):
        found, used = _option_value(token, name, out[i + 1] if i + 1 < len(out) else None)
        if found is not None:
            out[i:i + used] = [name, "-"]
            return out, Path(value).expanduser().read_bytes()
    raise InvalidArgumentsError(f"with a remote workspace, spell out {name} in full")


def run(url: str, argv: Sequence[str], command: str, *, has_cwd: bool, content_file: str | None = None,
        also: str | None = None) -> int:
    """Run ``mindslice <argv>`` on the host of ``url`` and relay its streams; return its exit code."""
    remote = Remote.parse(url)
    if command in HOST_ONLY:
        raise RemoteWorkspaceError(f"`mindslice {command}` runs only on {remote.destination}, the host that holds "
                                   "the workspace", host=remote.destination, command=command)
    args, payload = _local_inputs(_strip_workspace(argv), content_file, also)
    ssh = remote.command(args, None if has_cwd else os.getcwd())
    try:
        if payload is not None:
            done = subprocess.run(ssh, input=payload)
        else:  # only a command that reads stdin inherits it; ssh would otherwise consume the caller's input
            reads_stdin = command == "mcp" or "-" in args
            done = subprocess.run(ssh, stdin=None if reads_stdin else subprocess.DEVNULL)
    except FileNotFoundError as exc:
        raise RemoteWorkspaceError("no `ssh` client on PATH; a remote workspace needs one") from exc
    if done.returncode == SSH_FAILED:
        sys.stderr.write(f"mindslice: could not run the engine on {remote.destination} over SSH "
                         "(see ssh's message above)\n")
    return done.returncode
