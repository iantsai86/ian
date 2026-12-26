#!/usr/bin/env python3
"""Build the command that runs Python inside an operating-system sandbox. Used by `gitlab_run.py`.

The script check in `gitlab_run.py` reads a script's text, so a clever script can get
past it. A sandbox is enforced by the kernel on the whole process, whatever code it
runs. Inside one, a process can compute and use the pipes it was started with. It
cannot read your files, write a file, use the network, or see another process.

  macOS   sandbox-exec, with a profile that denies everything, then adds Apple's base
          rules (system.sb) and reading the Python install. The base rules let it read
          some system files, such as /etc/passwd, and any file's size and dates, but
          not a file in a home folder or a temporary folder. Starting another program
          and signalling another process are denied.
  Linux   bubblewrap (bwrap), when it is installed: new namespaces in which only
          LINUX_SYSTEM_PATHS, the Python install and the files named are visible,
          read-only, plus a fresh /dev. A program under /usr can still be started,
          but it is inside the same sandbox.

The tool is looked for in TOOL_FOLDERS only, never on PATH, so a program of the same
name somewhere else is not used. Before the command is handed back it is tried once:
Python is started inside the sandbox and told to read a file that was just made
outside it. The sandbox counts as working only if Python starts and that read is
refused. A tool that runs Python without containing it fails this test.

Anywhere else, or when the tool is missing, cannot start Python here, or does not
contain it, there is no sandbox. `contained` then raises NoSandboxError with the
reason. It never hands back a command that would run outside a sandbox.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from typing import Callable, Dict, List, Optional, Sequence, Tuple

PROBE_SECONDS = 10
TOOL_FOLDERS = ("/usr/bin", "/bin")
NOT_CONTAINED = 3
PROBE = f"""import sys
try:
    open(sys.argv[1]).close()
except OSError:
    sys.exit(0)
sys.exit({NOT_CONTAINED})
"""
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


def _exit_code(command: Sequence[str]) -> Optional[int]:
    try:
        probe = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={}, timeout=PROBE_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return probe.returncode


def _try(name: str, command: Sequence[str]) -> None:
    """Run PROBE with `command` on a file made outside the sandbox. Raises unless Python starts and the read is refused."""
    try:
        with tempfile.NamedTemporaryFile() as outside:
            outcome = _exit_code([*command, "-I", "-c", PROBE, outside.name])
    except OSError:
        raise NoSandboxError("cannot make the file the sandbox is tested with") from None
    if outcome == NOT_CONTAINED:
        raise NoSandboxError(f"{name} ran Python but did not stop it reading a file")
    if outcome != 0:
        raise NoSandboxError(f"{name} could not start Python here")


def contained(arguments: Sequence[str], readable: Sequence[str]) -> List[str]:
    """The command that runs this Python with `arguments` inside a sandbox.

    `readable` names the files the process must be able to read besides the Python
    install. Raises NoSandboxError when this machine has no working sandbox.
    """
    if sys.platform not in TOOLS:
        raise NoSandboxError(f"there is no sandbox for {sys.platform}")
    name, build = TOOLS[sys.platform]
    tool = shutil.which(name, path=os.pathsep.join(TOOL_FOLDERS))
    if not tool:
        raise NoSandboxError(f"{name} is not in {' or '.join(TOOL_FOLDERS)}")
    python = os.path.realpath(sys.executable)
    install = sorted({os.path.realpath(path) for path in (sys.base_prefix, sys.base_exec_prefix)})
    sandbox = build(tool, install, [os.path.realpath(path) for path in readable])
    _try(name, [*sandbox, python])
    return [*sandbox, python, *arguments]
