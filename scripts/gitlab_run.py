#!/usr/bin/env python3
"""Run a short script against the read-only `gitlab_ro` library and print only what it prints.

  gitlab_run.py --host https://gitlab.example.com script.py
  gitlab_run.py --host https://gitlab.example.com - <<'EOF'
  from gitlab_ro import list_pipelines
  for p in list_pipelines("group/project", status="failed"):
      print(p["id"], p["ref"], p["sha"][:8])
  EOF
  gitlab_run.py --api          list the functions a script can call

The script runs in a second process, `gitlab_child.py`, started with an empty
environment. That process has no token. This one keeps the token, makes every GET
through `gitlab_ro`, and keeps the ledger, so nothing the script does can change
where a request goes, what it asks for, or what the ledger says.

The script is also checked before it runs: it may import only ALLOWED_IMPORTS, and may
not use open, exec, eval, getattr, str.format, names that start with two underscores,
attributes that start with one, or the attributes that lead from a generator to its
frame. An imported module is a filtered view: its public names, minus any that are
themselves modules, so `json.decoder` does not exist. The check is a seatbelt, not a
sandbox: a script that gets past it still runs as you, in a process without the token.

Output is the script's printed text with control characters removed, cut at
--max-output characters, then a ledger line and a line for each failed call or list
that hit its limit. The token value is replaced in anything printed. Reads the token
from GITLAB_TOKEN.

Exit codes: 0 complete; 3 incomplete (a call failed or was refused, a list hit its
limit, the call cap was reached, or output was cut); 1 error (script refused, script
raised, bad host, bad or missing token); 2 bad usage.
"""
from __future__ import annotations

import argparse
import ast
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import gitlab_ro
from gitlab_child import ALLOWED_IMPORTS

CHILD = Path(__file__).resolve().with_name("gitlab_child.py")
FORBIDDEN_NAMES = frozenset({
    "open", "exec", "eval", "compile", "input", "breakpoint", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "__import__", "__builtins__",
})
FORBIDDEN_ATTRIBUTES = frozenset({"format", "format_map"})
FRAME_ATTRIBUTE = re.compile(r"(gi|cr|ag|f|tb|co)_")
CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
MAX_DETAIL_LINES = 10
CHILD_EXIT_SECONDS = 5


def _attribute_problem(name: str) -> Optional[str]:
    if name.startswith("_"):
        return f"attribute {name} is private"
    if name in FORBIDDEN_ATTRIBUTES:
        return f"{name} is not allowed, use an f-string"
    if FRAME_ATTRIBUTE.match(name):
        return f"attribute {name} is not allowed"
    return None


def check_script(source: str) -> List[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [f"line {error.lineno}: not valid Python"]
    problems: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED_IMPORTS:
                    problems.append(f"line {node.lineno}: import of {alias.name} is not allowed")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level or module.split(".")[0] not in ALLOWED_IMPORTS:
                problems.append(f"line {node.lineno}: import of {'.' * node.level}{module} is not allowed")
            for alias in node.names:
                if alias.name.startswith("_"):
                    problems.append(f"line {node.lineno}: name {alias.name} is private")
        elif isinstance(node, ast.Attribute) or isinstance(node, getattr(ast, "MatchClass", ())):
            for name in [node.attr] if isinstance(node, ast.Attribute) else node.kwd_attrs:
                problem = _attribute_problem(name)
                if problem:
                    problems.append(f"line {node.lineno}: {problem}")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            problems.append(f"line {node.lineno}: {node.id} is not allowed")
        elif isinstance(node, ast.Name) and node.id.startswith("__"):
            problems.append(f"line {node.lineno}: name {node.id} is private")
    return sorted(set(problems), key=lambda text: int(text.split(":")[0].split()[1]))


def _send(process: subprocess.Popen, message: Dict[str, Any]) -> None:
    process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
    process.stdin.flush()


def _answer(request: Dict[str, Any]) -> Dict[str, Any]:
    """Answer one read request from the script's process. Everything in it is untrusted."""
    name, args, kwargs = request.get("call"), request.get("args"), request.get("kwargs")
    ledger = gitlab_ro._LEDGER
    if not isinstance(name, str) or name not in gitlab_ro.__all__ or not isinstance(args, list) or not isinstance(kwargs, dict):
        ledger.failed.append("a request for something that is not a read function")
        return {"error": ["GitLabReadError", "not a read function"]}
    try:
        return {"result": vars(gitlab_ro)[name](*args, **kwargs)}
    except (ValueError, TypeError, gitlab_ro.GitLabReadError) as error:
        kind, text = type(error).__name__, str(error)
    except Exception as error:  # noqa: BLE001 - a fault in the library is one failed read, not a dead runner
        kind, text = "GitLabReadError", f"the read failed inside the runner: {type(error).__name__}"
    ledger.failed.append(f"{name}: {kind}: {text[:200]}")
    return {"error": [kind, text]}


def run_script(source: str) -> Tuple[str, Optional[str]]:
    """Run the script in a process that has no token, and answer its read requests from this one."""
    process = subprocess.Popen(
        [sys.executable, "-I", str(CHILD)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={},
    )
    result: Optional[Tuple[str, Optional[str]]] = None
    try:
        _send(process, {"source": source, "api": list(gitlab_ro.__all__)})
        while result is None:
            line = process.stdout.readline()
            if not line:
                break
            message = json.loads(line)
            if not isinstance(message, dict):
                break
            if message.get("done"):
                error = message.get("error")
                result = str(message.get("output") or ""), (str(error) if error else None)
            else:
                _send(process, _answer(message))
    except (OSError, ValueError, RecursionError):
        pass
    for pipe in (process.stdin, process.stdout):
        try:
            pipe.close()
        except OSError:
            pass
    try:
        process.wait(timeout=CHILD_EXIT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    return result or ("", f"the script's process ended early (exit code {process.returncode})")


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
