#!/usr/bin/env python3
"""The process that runs the script for `gitlab_run.py`. Not run by hand.

`gitlab_run.py` starts this file with an empty environment, so this process has no
token. It holds no network code of ours, no allowlist and no ledger: those stay in
the runner. The runner sends the script on stdin. Each read function the script
calls becomes one request line on stdout, and the runner's answer comes back on
stdin. The last line sent is the script's printed text and its error, if any.

The runner also passes the read end of a pipe it never writes to. When the runner
ends, for any reason, that pipe closes and this process exits, so a stopped runner
does not leave a script running. The thread that watches the pipe cannot run while
the script is inside one long call into C, so the runner also passes a number of
seconds, a little more than its own deadline, and this process sets that as its CPU
limit. The kernel enforces the limit whatever the script is doing, and this process
cannot raise it again.

The script gets a short list of builtins and filtered views of the allowed modules.
That is a seatbelt. What a script cannot reach from here is what the design relies on:
this process has no token, and the runner only ever starts it inside an OS sandbox.
"""
from __future__ import annotations

import builtins
import contextlib
import inspect
import io
import json
import os
import resource
import sys
import threading
import traceback
import types
from typing import Any, Dict, List, Optional, Sequence, Tuple

ALLOWED_IMPORTS = frozenset({"gitlab_ro", "json", "re", "collections", "datetime", "itertools", "math", "statistics"})
SAFE_BUILTINS = frozenset("""
    abs all any ascii bin bool bytearray bytes callable chr classmethod complex dict dir divmod enumerate
    filter float format frozenset hasattr hash hex id int isinstance issubclass iter len list map max min
    next object oct ord pow print property range repr reversed round set slice sorted staticmethod str sum
    super tuple type zip NotImplemented Ellipsis __build_class__
""".split())
SCRIPT_NAME = "<script>"
RAISED_BY_NAME = {"ValueError": ValueError, "TypeError": TypeError}


class GitLabReadError(Exception):
    """The runner refused the read: a path outside the allowlist, or a request it does not know."""


def send(channel, message: Dict[str, Any]) -> None:
    """Write one message as one line of JSON. Both processes speak this, in both directions."""
    channel.write(json.dumps(message).encode("utf-8") + b"\n")
    channel.flush()


def receive(channel) -> Any:
    """Read one message, or None when the other process has closed the channel."""
    line = channel.readline()
    return json.loads(line) if line else None


def _from_runner(answers) -> Dict[str, Any]:
    message = receive(answers)
    if message is None:
        raise SystemExit(1)
    return message


def _remote(name: str, requests, answers):
    def read(*args, **kwargs):
        try:
            send(requests, {"call": name, "args": args, "kwargs": kwargs})
        except (TypeError, ValueError, RecursionError):
            send(requests, {"call": name})
        answer = _from_runner(answers)
        if "error" in answer:
            kind, text = answer["error"]
            raise RAISED_BY_NAME.get(kind, GitLabReadError)(text)
        return answer["result"]

    read.__name__ = read.__qualname__ = name
    return read


def _library(names: Sequence[str], requests, answers) -> types.ModuleType:
    view = types.ModuleType("gitlab_ro")
    for name in names:
        setattr(view, name, _remote(name, requests, answers))
    view.__all__ = list(names)
    return view


def _public_view(module: types.ModuleType) -> types.ModuleType:
    names = getattr(module, "__all__", None) or list(vars(module))
    view = types.ModuleType(f"{module.__name__} (public names only)")
    exported: List[str] = []
    for name in names:
        value = getattr(module, name, None)
        if not name.startswith("_") and not inspect.ismodule(value):
            setattr(view, name, value)
            exported.append(name)
    view.__all__ = exported
    return view


def _guarded_import(library: types.ModuleType):
    def guarded(name: str, globals_: Any = None, locals_: Any = None, fromlist: Sequence[str] = (), level: int = 0):
        if level or name.split(".")[0] not in ALLOWED_IMPORTS:
            raise ImportError(f"import of {name} is not allowed")
        view = library if name == "gitlab_ro" else _public_view(builtins.__import__(name, globals_, locals_, fromlist, level))
        for wanted in fromlist or ():
            if wanted != "*" and wanted not in view.__all__:
                raise ImportError(f"cannot import name {wanted!r} from {name}")
        return view

    return guarded


def _script_builtins(library: types.ModuleType) -> Dict[str, Any]:
    allowed = {
        name: value for name, value in vars(builtins).items()
        if name in SAFE_BUILTINS or (isinstance(value, type) and issubclass(value, BaseException))
    }
    allowed["__import__"] = _guarded_import(library)
    return allowed


def run_script(source: str, library: types.ModuleType) -> Tuple[str, Optional[str]]:
    printed = io.StringIO()
    scope = {"__name__": "__main__", "__builtins__": _script_builtins(library)}
    error: Optional[str] = None
    try:
        with contextlib.redirect_stdout(printed):
            exec(compile(source, SCRIPT_NAME, "exec"), scope)  # noqa: S102 - the point of this tool
    except BaseException as raised:  # noqa: BLE001 - every way a script can stop is reported to the runner
        lines = [frame.lineno for frame in traceback.extract_tb(raised.__traceback__) if frame.filename == SCRIPT_NAME]
        where = f"line {lines[-1]}: " if lines else ""
        error = f"{where}{type(raised).__name__}: {raised}"
    return printed.getvalue(), error


def _exit_when_the_runner_is_gone(alive: int) -> None:
    os.read(alive, 1)
    os._exit(1)


def _limit_cpu(seconds: int) -> None:
    ceiling = resource.getrlimit(resource.RLIMIT_CPU)[1]
    limit = seconds if ceiling == resource.RLIM_INFINITY else min(seconds, ceiling)
    resource.setrlimit(resource.RLIMIT_CPU, (limit, limit))


def main() -> int:
    _limit_cpu(int(sys.argv[2]))
    threading.Thread(target=_exit_when_the_runner_is_gone, args=(int(sys.argv[1]),), daemon=True).start()
    answers, requests = sys.stdin.buffer, sys.stdout.buffer
    job = _from_runner(answers)
    printed, error = run_script(job["source"], _library(job["api"], requests, answers))
    send(requests, {"done": True, "output": printed, "error": error})
    return 0


if __name__ == "__main__":
    sys.exit(main())
