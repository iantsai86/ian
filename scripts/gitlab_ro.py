#!/usr/bin/env python3
"""Read-only GitLab client for scripts run by `gitlab_run.py`.

Every function here goes through `_get`, the only code that touches the network.
`_get` sends GET and nothing else, refuses any path outside ALLOWED_PATHS, never
follows a redirect, and uses the token `_configure` read from GITLAB_TOKEN. The host
comes from the runner, not from the script. `gitlab_run.py` calls these functions in
its own process, on behalf of a script that runs in another one.

A call that fails does not raise, whatever the failure: an HTTP error, a broken
connection, a reply that is not JSON, or the call cap. It is recorded in the ledger,
the function returns what it has, and the runner reports it and exits 3. Bad
arguments and a refused path do raise.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

__all__ = ["list_pipelines", "list_pipeline_jobs", "get_job_log"]

PROJECT = r"projects/(?!\.{1,2}/)[A-Za-z0-9_.%~-]+"
ALLOWED_PATHS = (
    re.compile(PROJECT + r"/pipelines"),
    re.compile(PROJECT + r"/pipelines/[0-9]+/jobs"),
    re.compile(PROJECT + r"/jobs/[0-9]+/trace"),
)
PIPELINE_STATUSES = frozenset({
    "created", "waiting_for_resource", "preparing", "pending", "running", "success",
    "failed", "canceling", "canceled", "skipped", "manual", "scheduled",
})
JOB_STATUSES = frozenset({
    "canceled", "canceling", "created", "failed", "manual", "pending", "preparing", "running",
    "scheduled", "skipped", "success", "waiting_for_callback", "waiting_for_resource",
})
PIPELINE_SCOPES = frozenset({"running", "pending", "finished", "branches", "tags"})
PIPELINE_ORDER = frozenset({"id", "status", "ref", "updated_at", "user_id"})
SORTS = frozenset({"asc", "desc"})
PAGE_SIZE = 100
MAX_LIMIT = 5000
DEFAULT_LOG_BYTES = 1_000_000
MAX_LOG_BYTES = 20_000_000
CHUNK_BYTES = 65536
TIMEOUT_SECONDS = 30
ANSI_CODES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
TOKEN_FORMAT = re.compile(r"[\x21-\x7e]+")


class GitLabReadError(Exception):
    """The read cannot be attempted: bad host, bad or missing token, or a refused path."""


class _CallFailed(Exception):
    pass


class _Ledger:
    def __init__(self) -> None:
        self.calls = 0
        self.fetched_bytes = 0
        self.failed: List[str] = []
        self.cut_short: List[str] = []


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102 - urllib's signature
        return None


_LEDGER = _Ledger()
_CONFIG: Dict[str, Any] = {"host": None, "token": None, "max_calls": 500}


def _parse_host(host: str) -> str:
    try:
        parts = urllib.parse.urlsplit(host)
        parts.port  # noqa: B018 - reading it is the check: urlsplit raises on a port that is not a number in range
        bare = parts.scheme == "https" and parts.hostname and "@" not in parts.netloc
        bare = bare and parts.path in ("", "/") and not parts.query and not parts.fragment
    except ValueError:
        bare = False
    if not bare:
        raise GitLabReadError(f"host must look like https://gitlab.example.com, got {host!r}")
    return f"https://{parts.netloc}"


def _parse_token(token: Optional[str]) -> str:
    if not token:
        raise GitLabReadError("GITLAB_TOKEN is not set")
    if not TOKEN_FORMAT.fullmatch(token):
        raise GitLabReadError(
            "GITLAB_TOKEN holds a space, a line ending, or another character no header can carry: export it again"
        )
    return token


def _configure(host: str, max_calls: int = 500) -> None:
    global _LEDGER
    _CONFIG["host"] = _parse_host(host)
    _CONFIG["token"] = _parse_token(os.environ.get("GITLAB_TOKEN"))
    _CONFIG["max_calls"] = max_calls
    _LEDGER = _Ledger()


def _open(request: urllib.request.Request, timeout: int):
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


def _read(response, keep_last: Optional[int]) -> Tuple[bytes, int]:
    if keep_last is None:
        body = response.read()
        return body, len(body)
    kept, total = bytearray(), 0
    while True:
        chunk = response.read(CHUNK_BYTES)
        if not chunk:
            return bytes(kept), total
        total += len(chunk)
        kept += chunk
        del kept[:max(0, len(kept) - keep_last)]


def _get(path: str, params: Optional[Dict[str, Any]] = None, keep_last: Optional[int] = None) -> Tuple[bytes, Dict[str, str], int]:
    """Send one GET. Returns the body (its last `keep_last` bytes, if given), the headers, and the reply's full size."""
    if not any(allowed.fullmatch(path) for allowed in ALLOWED_PATHS):
        raise GitLabReadError(f"path not allowed: {path}")
    if _CONFIG["host"] is None or _CONFIG["token"] is None:
        raise GitLabReadError("no host is set: run the script through gitlab_run.py --host")
    if _LEDGER.calls >= _CONFIG["max_calls"]:
        raise _CallFailed(f"call cap of {_CONFIG['max_calls']} reached: narrow the script or raise --max-calls")
    query = urllib.parse.urlencode(sorted((params or {}).items()), doseq=True)
    url = f"{_CONFIG['host']}/api/v4/{path}" + (f"?{query}" if query else "")
    _LEDGER.calls += 1
    try:
        request = urllib.request.Request(
            url, method="GET", headers={"PRIVATE-TOKEN": _CONFIG["token"], "Accept": "application/json"}
        )
        with _open(request, TIMEOUT_SECONDS) as response:
            body, total = _read(response, keep_last)
            headers = {key.lower(): value for key, value in response.headers.items()}
    except urllib.error.HTTPError as error:
        raise _CallFailed(f"HTTP {error.code}") from None
    except Exception as error:  # noqa: BLE001 - any failure is a failed call, named by type: its text can hold the token
        raise _CallFailed(type(error).__name__) from None
    _LEDGER.fetched_bytes += total
    return body, headers, total


def _get_json(path: str, params: Dict[str, Any]) -> Tuple[Any, Dict[str, str]]:
    body, headers, _ = _get(path, params)
    try:
        return json.loads(body), headers
    except Exception:  # noqa: BLE001 - a reply nested too deep raises RecursionError, not ValueError
        raise _CallFailed("reply is not JSON") from None


def _project_path(project: Any, tail: str) -> str:
    if isinstance(project, bool) or not isinstance(project, (int, str)) or project in ("", ".", ".."):
        raise ValueError(f"project must be a numeric id or a full path, got {project!r}")
    return f"projects/{urllib.parse.quote(str(project), safe='')}/{tail}"


def _positive(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive whole number, got {value!r}")
    return value


def _choice(name: str, value: Optional[str], allowed: frozenset) -> None:
    if value is not None and value not in allowed:
        raise ValueError(f"{name} must be one of {sorted(allowed)}, got {value!r}")


def _list(path: str, filters: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be a whole number from 1 to {MAX_LIMIT}, got {limit!r}")
    params = {key: value for key, value in filters.items() if value is not None}
    params["per_page"] = min(limit, PAGE_SIZE)
    rows: List[Dict[str, Any]] = []
    page = "1"
    while True:
        try:
            data, headers = _get_json(path, {**params, "page": page})
        except _CallFailed as failure:
            _LEDGER.failed.append(f"{path}: {failure}")
            return rows
        if not isinstance(data, list):
            _LEDGER.failed.append(f"{path}: reply is not a JSON list")
            return rows
        rows.extend(data)
        page = headers.get("x-next-page", "")
        if len(rows) >= limit:
            if page or len(rows) > limit:
                _LEDGER.cut_short.append(f"{path}: stopped at limit={limit}, more exist")
            return rows[:limit]
        if not page:
            return rows


def list_pipelines(project, *, status=None, ref=None, sha=None, source=None, scope=None, username=None,
                   updated_after=None, updated_before=None, order_by=None, sort=None, limit=100):
    """Pipelines of one project, newest first, as a list of dicts.

    project is a numeric id or a full path such as "group/sub/project". Times are
    ISO 8601, for example "2026-12-15T00:00:00Z". limit caps the rows returned.
    Each row has id, iid, project_id, status, source, ref, sha, name, web_url,
    created_at and updated_at.
    """
    _choice("status", status, PIPELINE_STATUSES)
    _choice("scope", scope, PIPELINE_SCOPES)
    _choice("order_by", order_by, PIPELINE_ORDER)
    _choice("sort", sort, SORTS)
    filters = {
        "status": status, "ref": ref, "sha": sha, "source": source, "scope": scope, "username": username,
        "updated_after": updated_after, "updated_before": updated_before, "order_by": order_by, "sort": sort,
    }
    return _list(_project_path(project, "pipelines"), filters, limit)


def list_pipeline_jobs(project, pipeline_id, *, scope=None, include_retried=None, limit=100):
    """Jobs of one pipeline, newest first, as a list of dicts.

    scope is one job status or a list of them, for example "failed" or
    ["failed", "canceled"]. include_retried=True adds the jobs that were retried.
    Each row has id, name, stage, status, failure_reason, allow_failure, ref,
    duration, started_at, finished_at and web_url, and nested pipeline, commit,
    user and runner. A row is about 3 KB, so print only the fields you need.
    """
    scopes = [scope] if isinstance(scope, str) else scope
    if scopes is not None:
        if not isinstance(scopes, (list, tuple)) or not scopes or not all(isinstance(one, str) for one in scopes):
            raise ValueError(f"scope must be a job status or a list of them, got {scope!r}")
        for one in scopes:
            _choice("scope", one, JOB_STATUSES)
    if include_retried is not None and not isinstance(include_retried, bool):
        raise ValueError(f"include_retried must be True or False, got {include_retried!r}")
    filters = {"scope[]": scopes, "include_retried": None if include_retried is None else str(include_retried).lower()}
    return _list(_project_path(project, f"pipelines/{_positive('pipeline_id', pipeline_id)}/jobs"), filters, limit)


def get_job_log(project, job_id, *, max_bytes=DEFAULT_LOG_BYTES):
    """The log of one job, as text, with terminal colour codes removed.

    job_id is the id of a row from list_pipeline_jobs. A log longer than max_bytes
    is cut to its last max_bytes bytes, and the cut is recorded. A job with no log
    gives "" and a failed call. Search the text in the script and print only the
    lines you need.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 1 <= max_bytes <= MAX_LOG_BYTES:
        raise ValueError(f"max_bytes must be a whole number from 1 to {MAX_LOG_BYTES}, got {max_bytes!r}")
    path = _project_path(project, f"jobs/{_positive('job_id', job_id)}/trace")
    try:
        body, _, total = _get(path, keep_last=max_bytes)
    except _CallFailed as failure:
        _LEDGER.failed.append(f"{path}: {failure}")
        return ""
    if total > len(body):
        _LEDGER.cut_short.append(f"{path}: kept the last {max_bytes} bytes of a longer log")
    return ANSI_CODES.sub("", body.decode("utf-8", "replace"))
