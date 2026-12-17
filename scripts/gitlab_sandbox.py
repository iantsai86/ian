#!/usr/bin/env python3
"""Build the command that runs Python inside an operating-system sandbox. Used by `gitlab_run.py`.

The script check in `gitlab_run.py` reads a script's text, so a clever script can get
past it. A sandbox is enforced by the kernel on the whole process, whatever code it
runs. Inside one, a process can compute and use the pipes it was started with. It
cannot read your files, write a file, use the network, or see another process.

  macOS   sandbox-exec, with a profile that denies everything and then allows reading
          the Python install. Starting another program and signalling another process
          are denied too.
  Linux   bubblewrap (bwrap), when it is installed: new namespaces in which only
          LINUX_SYSTEM_PATHS, the Python install and the files named are visible,
          read-only, plus a fresh /dev. A program under /usr can still be started,
          but it is inside the same sandbox.

Anywhere else, or when the tool is missing or cannot start Python here, there is no
sandbox. `contained` then raises NoSandboxError with the reason. It never hands back a
command that would run outside a sandbox.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Callable, Dict, List, Sequence, Tuple

PROBE_SECONDS = 10
MACOS_RULES = (
    "(version 1)",
    "(deny default)",
    '(import "system.sb")',
    "(deny process-info*)",
    "(allow process-info* (target self))",
    '(deny sysctl-read (sysctl-name-prefix "kern.proc"))',
    "(allow file-read-metadata)",
)
LINUX_SYSTEM_PATHS = ("/usr", "/lib", "/lib64", "/etc/ld.so.cache")
Builder = Callable[[str, Sequence[str], Sequence[str]], List[str]]


class NoSandboxError(Exception):
    """This machine cannot run the command inside a sandbox. The message says why."""


def _quoted(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _macos(tool: str, folders: Sequence[str], files: Sequence[str]) -> List[str]:
    rules = list(MACOS_RULES)
    rules += [f"(allow file-read* process-exec* (subpath {_quoted(path)}))" for path in folders]
    rules += [f"(allow file-read* (literal {_quoted(path)}))" for path in files]
    return [tool, "-p", "\n".join(rules)]


def _linux(tool: str, folders: Sequence[str], files: Sequence[str]) -> List[str]:
    command = [tool, "--unshare-all", "--die-with-parent", "--new-session", "--dev", "/dev"]
    for path in LINUX_SYSTEM_PATHS:
        command += ["--ro-bind-try", path, path]
    for path in (*folders, *files):
        command += ["--ro-bind", path, path]
    return command


TOOLS: Dict[str, Tuple[str, Builder]] = {"darwin": ("sandbox-exec", _macos), "linux": ("bwrap", _linux)}


def _starts(command: Sequence[str]) -> bool:
    try:
        probe = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={}, timeout=PROBE_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def contained(arguments: Sequence[str], readable: Sequence[str]) -> List[str]:
    """The command that runs this Python with `arguments` inside a sandbox.

    `readable` names the files the process must be able to read besides the Python
    install. Raises NoSandboxError when this machine has no working sandbox.
    """
    if sys.platform not in TOOLS:
        raise NoSandboxError(f"there is no sandbox for {sys.platform}")
    name, build = TOOLS[sys.platform]
    tool = shutil.which(name)
    if not tool:
        raise NoSandboxError(f"{name} is not installed")
    python = os.path.realpath(sys.executable)
    install = sorted({os.path.realpath(path) for path in (sys.base_prefix, sys.base_exec_prefix)})
    sandbox = build(tool, install, [os.path.realpath(path) for path in readable])
    if not _starts([*sandbox, python, "-I", "-c", "pass"]):
        raise NoSandboxError(f"{name} could not start Python here")
    return [*sandbox, python, *arguments]
