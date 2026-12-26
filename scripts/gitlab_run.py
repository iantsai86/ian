#!/usr/bin/env python3
"""Run a short script against the read-only `gitlab_ro` library and print only what it prints.

  python3 -E gitlab_run.py --host https://gitlab.example.com script.py
  python3 -E gitlab_run.py --host https://gitlab.example.com - <<'EOF'
  from gitlab_ro import list_pipelines
  for p in list_pipelines("group/project", status="failed"):
      print(p["id"], p["ref"], p["sha"][:8])
  EOF
  python3 -E gitlab_run.py --api          list the functions a script can call

It must be started with -E, and refuses otherwise. Without it, Python reads
PYTHONPATH, PYTHONHOME and other variables before the first line here runs, and they
can change the code that runs and what the sandbox lets the script read.

The script runs in a second process, `gitlab_child.py`, started with an empty
environment. That process has no token. This one keeps the token, makes every GET
through `gitlab_ro`, and keeps the ledger, so nothing the script does can change
where a request goes, what it asks for, or what the ledger says.

The script is also checked before it runs: it may import only ALLOWED_IMPORTS, and may
not use the names in FORBIDDEN_NAMES (open, exec, eval, getattr and their kin),
str.format, match, names that start with two underscores (read or defined), attributes
that start with one, or the attributes that lead from a generator to its frame. An imported module is a filtered view: its public
names, minus any that are themselves modules, so `json.decoder` does not exist.

The check is a seatbelt, not a boundary. It catches a script that does one of these
things by mistake and says so before anything runs. Reviews keep finding ways past it,
so nothing above relies on it: a script that gets past it is still in a process
without the token, and still cannot change what this process sends or reports.

What contains such a script is the operating system. The script's process is started
inside a sandbox (`gitlab_sandbox.py`: sandbox-exec on macOS, bubblewrap on Linux),
where it cannot read your files, write, use the network or see other processes. On a
machine with no working sandbox the script is not run at all, and no flag changes that.

A run has a deadline, --max-seconds, counted from the start: reading the hosts list
and the script, the check and the sandbox test all count against it. When it passes,
whether the script is still computing or a reply from GitLab is still arriving, the
script's process is killed and the run is an error. That process also has a CPU limit, CPU_HEADROOM_SECONDS past
the deadline, so it cannot go on computing after this one is gone. The limit is past
the deadline so that, while this process is alive, the deadline is what stops a script.

The token goes only to a host the user has listed in ~/.config/ian/gitlab_hosts, one
https://host per line. No flag and no environment variable moves or adds to that
list. A --host that is not on it is refused before anything is sent or run.

Output is the script's printed text with control characters removed, cut at
--max-output characters, then a ledger line and a line for each failed call or list
that hit its limit. The token value is replaced in anything printed. Reads the token
from GITLAB_TOKEN.

Exit codes: 0 complete; 3 incomplete (a call failed or was refused, a list hit its
limit, the call cap was reached, or output was cut); 1 error (script refused, script
raised, the script's process died, the deadline passed, no OS sandbox on this machine,
the script file cannot be read, bad host, a host the user has not allowed, bad or missing token); 2 bad usage,
including a start without -E.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import inspect
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import gitlab_ro
import gitlab_sandbox
from gitlab_child import ALLOWED_IMPORTS, receive, send

CHILD = Path(__file__).resolve().with_name("gitlab_child.py")
FORBIDDEN_NAMES = frozenset({
    "open", "exec", "eval", "compile", "input", "breakpoint", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "__import__", "__builtins__",
})
FORBIDDEN_ATTRIBUTES = frozenset({"format", "format_map"})
FRAME_ATTRIBUTE = re.compile(r"(gi|cr|ag|f|tb|co)_")
CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
MAX_DETAIL_LINES = 10
UNSENDABLE = (
    "an argument is not plain data: pass text, a number, True, False, None, or a list or dict of those; "
    'a time is text such as "2026-12-15T00:00:00Z"'
)
CHILD_EXIT_SECONDS = 5
MAX_SECONDS = 3600
CPU_HEADROOM_SECONDS = 2
NEEDS_DASH_E = (
    "error: start the runner as python3 -E gitlab_run.py. Without -E, Python reads PYTHONPATH, PYTHONHOME "
    "and other variables before the runner starts, and they can change the code that runs and what the "
    "sandbox lets the script read"
)
Result = Tuple[str, Optional[str]]


class _OutOfTime(BaseException):
    """The run reached its deadline. Not an Exception, so no handler for a failed read takes it for one."""


def _out_of_time(signum: int, frame: Any) -> None:
    raise _OutOfTime


def _attribute_problem(name: str, kind: str = "attribute") -> Optional[str]:
    if name.startswith("_"):
        return f"{kind} {name} is private"
    if name in FORBIDDEN_ATTRIBUTES:
        return f"{name} is not allowed, use an f-string"
    if FRAME_ATTRIBUTE.match(name):
        return f"{kind} {name} is not allowed"
    return None


def _name_problem(name: str) -> Optional[str]:
    if name in FORBIDDEN_NAMES:
        return f"{name} is not allowed"
    if name.startswith("__"):
        return f"name {name} is private"
    return None


def _names(node: ast.AST) -> List[str]:
    """Every name the node reads or binds: a variable, a def, a class, a parameter, an `as` name, a global."""
    if isinstance(node, (ast.Constant, ast.alias, ast.Attribute)):
        return []
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return [alias.asname for alias in node.names if alias.asname]
    values = [value for _, value in ast.iter_fields(node)]
    return [one for value in values for one in (value if isinstance(value, list) else [value]) if isinstance(one, str)]


def _problems(node: ast.AST) -> List[str]:
    found: List[Optional[str]] = [_name_problem(name) for name in _names(node)]
    if isinstance(node, ast.Import):
        found += [f"import of {alias.name} is not allowed" for alias in node.names if alias.name not in ALLOWED_IMPORTS]
    elif isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if node.level or module.split(".")[0] not in ALLOWED_IMPORTS:
            found.append(f"import of {'.' * node.level}{module} is not allowed")
        found += [_attribute_problem(alias.name, "name") for alias in node.names]
    elif isinstance(node, ast.Attribute):
        found.append(_attribute_problem(node.attr))
    elif isinstance(node, getattr(ast, "Match", ())):
        found.append("match is not allowed, use if")
    return [problem for problem in found if problem]


def check_script(source: str) -> List[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [f"line {error.lineno}: not valid Python"]
    problems = {(getattr(node, "lineno", 0), problem) for node in ast.walk(tree) for problem in _problems(node)}
    return [f"line {line}: {problem}" for line, problem in sorted(problems)]


def _answer(request: Dict[str, Any], ledger: gitlab_ro.Ledger) -> Dict[str, Any]:
    """Answer one read request from the script's process. Everything in it is untrusted."""
    name, args, kwargs = request.get("call"), request.get("args"), request.get("kwargs")
    if not isinstance(name, str) or name not in gitlab_ro.__all__:
        ledger.failed.append("a request for something that is not a read function")
        return {"error": ["GitLabReadError", "not a read function"]}
    try:
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise TypeError(UNSENDABLE)
        return {"result": getattr(gitlab_ro, name)(*args, **kwargs)}
    except (ValueError, TypeError, gitlab_ro.GitLabReadError) as error:
        kind, text = type(error).__name__, str(error)
    except Exception as error:  # noqa: BLE001 - a fault in the library is one failed read, not a dead runner
        kind, text = "GitLabReadError", f"the read failed inside the runner: {type(error).__name__}"
    ledger.failed.append(f"{name}: {kind}: {text[:200]}")
    return {"error": [kind, text]}


def _serve(process: subprocess.Popen, source: str, ledger: gitlab_ro.Ledger) -> Optional[Result]:
    """Send the script, answer its read requests, and return what it printed. None if it never finished."""
    try:
        send(process.stdin, {"source": source, "api": list(gitlab_ro.__all__)})
        while True:
            message = receive(process.stdout)
            if not isinstance(message, dict):
                return None
            if message.get("done"):
                error = message.get("error")
                return str(message.get("output") or ""), (str(error) if error else None)
            send(process.stdin, _answer(message, ledger))
    except (OSError, ValueError, RecursionError):
        return None


def _stop(process: subprocess.Popen) -> None:
    for pipe in (process.stdin, process.stdout):
        with contextlib.suppress(OSError):
            pipe.close()
    try:
        process.wait(timeout=CHILD_EXIT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def run_script(source: str, command: Sequence[str], ledger: gitlab_ro.Ledger, max_seconds: int) -> Result:
    """Run the script with `command`, in a process that has no token, and answer its read requests from this one.

    The caller has set the alarm for the deadline, `max_seconds` from the start of the run. It interrupts
    this process wherever it is waiting, on the script or on GitLab, and the script's process is then
    killed. The alarm is cancelled here once the script has finished.
    """
    child_end, alive = os.pipe()
    process: Optional[subprocess.Popen] = None
    try:
        try:
            process = subprocess.Popen(
                [*command, str(child_end), str(max_seconds + CPU_HEADROOM_SECONDS)], pass_fds=[child_end],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={},
            )
        finally:
            os.close(child_end)
        try:
            result = _serve(process, source, ledger)
        finally:
            signal.alarm(0)
    except _OutOfTime:
        if process is not None:
            process.kill()
        result = ("", f"stopped at the {max_seconds}-second deadline: narrow the script or raise --max-seconds")
    finally:
        if process is not None:
            _stop(process)
        os.close(alive)
    return result or ("", f"the script's process ended early (exit code {process.returncode})")


def clean(text: str) -> str:
    return CONTROL_CHARACTERS.sub("", gitlab_ro.redact(text))


def size(count: int) -> str:
    return f"{count} B" if count < 1000 else f"{count / 1000:.1f} KB"


def api() -> str:
    lines = []
    for name in gitlab_ro.__all__:
        function = getattr(gitlab_ro, name)
        lines.append(f"{name}{inspect.signature(function)}")
        lines.extend(f"    {line}" for line in inspect.getdoc(function).splitlines())
    lines.append(f"A script may import: {', '.join(sorted(ALLOWED_IMPORTS))}.")
    return "\n".join(lines)


def read_script(path: str) -> str:
    return sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")


def parse_arguments(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a read-only GitLab script and print only what it prints.")
    parser.add_argument("script", nargs="?", help="path to the script, or - for stdin")
    parser.add_argument("--host", help="GitLab origin, for example https://gitlab.com. It must be listed in ~/.config/ian/gitlab_hosts")
    parser.add_argument("--max-output", type=int, default=8000, help="characters of script output to keep (default 8000)")
    parser.add_argument("--max-calls", type=int, default=500, help="GitLab requests the script may make (default 500)")
    parser.add_argument("--max-seconds", type=int, default=25, help=f"seconds the whole run may take (default 25, at most {MAX_SECONDS})")
    parser.add_argument("--api", action="store_true", help="list the functions a script can call, then exit")
    args = parser.parse_args(argv)
    if not args.api and not (args.host and args.script):
        parser.error("--host and a script are required")
    if args.max_output < 1 or args.max_calls < 1:
        parser.error("--max-output and --max-calls must be at least 1")
    if not 1 <= args.max_seconds <= MAX_SECONDS:
        parser.error(f"--max-seconds must be from 1 to {MAX_SECONDS}")
    return args


def _details(label: str, items: List[str]) -> List[str]:
    lines = [f"-- {label}: {clean(item)}" for item in items[:MAX_DETAIL_LINES]]
    if len(items) > MAX_DETAIL_LINES:
        lines.append(f"-- {label}: and {len(items) - MAX_DETAIL_LINES} more")
    return lines


def report(result: Result, ledger: gitlab_ro.Ledger, max_output: int) -> int:
    """Print the script's output and the ledger, and return the exit code."""
    printed, error = result
    output = clean(printed)
    shown = output[:max_output]
    was_cut = len(output) > len(shown)
    if shown:
        print(shown, end="" if shown.endswith("\n") else "\n")
    if was_cut:
        print(f"-- output cut: {len(shown)} of {len(output)} characters shown")
    print(
        f"-- ledger: {ledger.calls} GET, {len(ledger.failed)} failed, {len(ledger.cut_short)} lists cut short, "
        f"fetched {size(ledger.fetched_bytes)}, printed {size(len(shown))} of {size(max_output)} cap"
    )
    for line in _details("failed", ledger.failed) + _details("cut short", ledger.cut_short):
        print(line)
    if error:
        print(f"-- script error: {clean(error)[:300]}")
        return 1
    return 3 if ledger.failed or ledger.cut_short or was_cut else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_arguments(argv)
    if args.api:
        print(api())
        return 0
    before = signal.signal(signal.SIGALRM, _out_of_time)
    signal.alarm(args.max_seconds)
    try:
        return _run(args)
    except _OutOfTime:
        print(f"error: stopped at the {args.max_seconds}-second deadline before the script started: nothing was executed")
        return 1
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


def _run(args: argparse.Namespace) -> int:
    """Everything from reading the list of hosts to the report. The deadline is already set."""
    try:
        ledger = gitlab_ro.configure(args.host, args.max_calls)
        source = read_script(args.script)
    except gitlab_ro.GitLabReadError as error:
        print(f"error: {error}")
        return 1
    except OSError as error:
        print(f"error: cannot read the script: {error.strerror}")
        return 1
    problems = check_script(source)
    if problems:
        print("-- script refused, nothing was executed")
        for line in _details("refused", problems):
            print(line)
        return 1
    try:
        command = gitlab_sandbox.contained(["-I", str(CHILD)], readable=[str(CHILD)])
    except gitlab_sandbox.NoSandboxError as error:
        print(f"error: no OS sandbox to run the script in ({error}): nothing was executed")
        return 1
    return report(run_script(source, command, ledger, args.max_seconds), ledger, args.max_output)


if __name__ == "__main__":
    if not sys.flags.ignore_environment:
        print(NEEDS_DASH_E, file=sys.stderr)
        sys.exit(2)
    sys.exit(main())
