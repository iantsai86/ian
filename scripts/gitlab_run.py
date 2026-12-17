#!/usr/bin/env python3
"""Run a short script against the read-only `gitlab_ro` library and print only what it prints.

  gitlab_run.py --host https://gitlab.example.com script.py
  gitlab_run.py --host https://gitlab.example.com - <<'EOF'
  from gitlab_ro import list_pipelines
  for p in list_pipelines("group/project", status="failed"):
      print(p["id"], p["ref"], p["sha"][:8])
  EOF
  gitlab_run.py --api          list the functions a script can call

The script is checked before it runs: it may import only ALLOWED_IMPORTS, and may not
use open, exec, eval, getattr, str.format, or names and attributes that start with an
underscore. An imported module is a filtered view: its public names, minus any that are
themselves modules, so `gitlab_ro.os` does not exist. The token value is replaced in
anything printed. These are a seatbelt for honest mistakes, not a sandbox.

Output is the script's printed text with control characters removed, cut at
--max-output characters, then a ledger line and one line per failed call or list
that hit its limit. Reads the token from GITLAB_TOKEN.

Exit codes: 0 complete; 3 incomplete (a call failed, a list hit its limit, or output
was cut); 1 error (script refused, script raised, bad host, no token); 2 bad usage.
"""
from __future__ import annotations

import argparse
import ast
import builtins
import contextlib
import inspect
import io
import os
import re
import sys
import traceback
import types
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import gitlab_ro

ALLOWED_IMPORTS = frozenset({"gitlab_ro", "json", "re", "collections", "datetime", "itertools", "math", "statistics"})
FORBIDDEN_NAMES = frozenset({
    "open", "exec", "eval", "compile", "input", "breakpoint", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "__import__", "__builtins__",
})
FORBIDDEN_ATTRIBUTES = frozenset({"format", "format_map"})
REMOVED_BUILTINS = FORBIDDEN_NAMES | {"exit", "quit", "help"}
CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
SCRIPT_NAME = "<script>"
MAX_DETAIL_LINES = 10


def check_script(source: str) -> List[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [f"line {error.lineno}: not valid Python"]
    problems: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in ALLOWED_IMPORTS:
                    problems.append(f"line {node.lineno}: import of {alias.name} is not allowed")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level or module.split(".")[0] not in ALLOWED_IMPORTS:
                problems.append(f"line {node.lineno}: import of {'.' * node.level}{module} is not allowed")
            for alias in node.names:
                if alias.name.startswith("_"):
                    problems.append(f"line {node.lineno}: name {alias.name} is private")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            problems.append(f"line {node.lineno}: attribute {node.attr} is private")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRIBUTES:
            problems.append(f"line {node.lineno}: {node.attr} is not allowed, use an f-string")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            problems.append(f"line {node.lineno}: {node.id} is not allowed")
    return sorted(set(problems), key=lambda text: int(text.split(":")[0].split()[1]))


def _guarded_import(name: str, globals_: Any = None, locals_: Any = None, fromlist: Sequence[str] = (), level: int = 0):
    if level or name.split(".")[0] not in ALLOWED_IMPORTS:
        raise ImportError(f"import of {name} is not allowed")
    return _public_view(builtins.__import__(name, globals_, locals_, fromlist, level))


def _public_view(module: types.ModuleType) -> types.ModuleType:
    names = getattr(module, "__all__", None) or [name for name in vars(module) if not name.startswith("_")]
    view = types.ModuleType(module.__name__)
    exported = []
    for name in names:
        value = getattr(module, name, None)
        if not name.startswith("_") and not inspect.ismodule(value):
            setattr(view, name, value)
            exported.append(name)
    view.__all__ = exported
    return view


def _script_builtins() -> Dict[str, Any]:
    allowed = {name: value for name, value in vars(builtins).items() if name not in REMOVED_BUILTINS}
    allowed["__import__"] = _guarded_import
    return allowed


def run_script(source: str) -> Tuple[str, Optional[str]]:
    printed = io.StringIO()
    scope = {"__name__": "__main__", "__builtins__": _script_builtins()}
    error: Optional[str] = None
    try:
        with contextlib.redirect_stdout(printed):
            exec(compile(source, SCRIPT_NAME, "exec"), scope)  # noqa: S102 - the point of this tool
    except (Exception, SystemExit) as raised:  # noqa: BLE001 - any script failure is reported, not raised
        lines = [frame.lineno for frame in traceback.extract_tb(raised.__traceback__) if frame.filename == SCRIPT_NAME]
        where = f"line {lines[-1]}: " if lines else ""
        error = f"{where}{type(raised).__name__}: {raised}"
    return printed.getvalue(), error


def clean(text: str) -> str:
    token = os.environ.get("GITLAB_TOKEN")
    if token:
        text = text.replace(token, "[GITLAB_TOKEN]")
    return CONTROL_CHARACTERS.sub("", text)


def size(count: int) -> str:
    return f"{count} B" if count < 1000 else f"{count / 1000:.1f} KB"


def api() -> str:
    lines = []
    for name in gitlab_ro.__all__:
        function = vars(gitlab_ro)[name]
        lines.append(f"{name}{inspect.signature(function)}")
        lines.extend(f"    {line}" for line in inspect.getdoc(function).splitlines())
    lines.append(f"A script may import: {', '.join(sorted(ALLOWED_IMPORTS))}.")
    return "\n".join(lines)


def read_script(path: str) -> str:
    return sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run a read-only GitLab script and print only what it prints.")
    parser.add_argument("script", nargs="?", help="path to the script, or - for stdin")
    parser.add_argument("--host", help="GitLab origin, for example https://gitlab.com")
    parser.add_argument("--max-output", type=int, default=8000, help="characters of script output to keep (default 8000)")
    parser.add_argument("--max-calls", type=int, default=500, help="GitLab requests the script may make (default 500)")
    parser.add_argument("--api", action="store_true", help="list the functions a script can call, then exit")
    args = parser.parse_args(argv)
    if args.api:
        print(api())
        return 0
    if not args.host or not args.script:
        parser.error("--host and a script are required")
    if args.max_output < 1 or args.max_calls < 1:
        parser.error("--max-output and --max-calls must be at least 1")
    try:
        gitlab_ro._configure(args.host, args.max_calls)
    except gitlab_ro.GitLabReadError as error:
        print(f"error: {error}")
        return 1
    if not os.environ.get("GITLAB_TOKEN"):
        print("error: GITLAB_TOKEN is not set")
        return 1
    try:
        source = read_script(args.script)
    except OSError as error:
        print(f"error: cannot read the script: {error.strerror}")
        return 1
    problems = check_script(source)
    if problems:
        print("-- script refused, nothing was executed")
        for problem in problems[:MAX_DETAIL_LINES]:
            print(f"-- refused: {problem}")
        return 1

    printed, error = run_script(source)
    ledger = gitlab_ro._LEDGER
    output = clean(printed)
    shown = output[:args.max_output]
    if shown:
        print(shown, end="" if shown.endswith("\n") else "\n")
    if len(output) > len(shown):
        print(f"-- output cut: {len(shown)} of {len(output)} characters shown")
    print(
        f"-- ledger: {ledger.calls} GET, {len(ledger.failed)} failed, {len(ledger.cut_short)} lists cut short, "
        f"fetched {size(ledger.fetched_bytes)}, printed {size(len(shown))} of {size(args.max_output)} cap"
    )
    for label, items in (("failed", ledger.failed), ("cut short", ledger.cut_short)):
        for item in items[:MAX_DETAIL_LINES]:
            print(f"-- {label}: {clean(item)}")
        if len(items) > MAX_DETAIL_LINES:
            print(f"-- {label}: and {len(items) - MAX_DETAIL_LINES} more")
    if error:
        print(f"-- script error: {clean(error)[:300]}")
        return 1
    if ledger.failed or ledger.cut_short or len(output) > len(shown):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
