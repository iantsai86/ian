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

__all__ = ["list_pipelines"]

ALLOWED_PATHS = (
    re.compile(r"projects/(?!\.{1,2}/)[A-Za-z0-9_.%~-]+/pipelines"),
)
PIPELINE_STATUSES = frozenset({
    "created", "waiting_for_resource", "preparing", "pending", "running", "success",
    "failed", "canceling", "canceled", "skipped", "manual", "scheduled",
})
PIPELINE_SCOPES = frozenset({"running", "pending", "finished", "branches", "tags"})
PIPELINE_ORDER = frozenset({"id", "status", "ref", "updated_at", "user_id"})
SORTS = frozenset({"asc", "desc"})
PAGE_SIZE = 100
MAX_LIMIT = 5000
TIMEOUT_SECONDS = 30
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


def _get(path: str, params: Optional[Dict[str, Any]] = None) -> Tuple[Any, Dict[str, str]]:
    if not any(allowed.fullmatch(path) for allowed in ALLOWED_PATHS):
        raise GitLabReadError(f"path not allowed: {path}")
    if _CONFIG["host"] is None or _CONFIG["token"] is None:
        raise GitLabReadError("no host is set: run the script through gitlab_run.py --host")
    if _LEDGER.calls >= _CONFIG["max_calls"]:
        raise _CallFailed(f"call cap of {_CONFIG['max_calls']} reached: narrow the script or raise --max-calls")
    query = urllib.parse.urlencode(sorted((params or {}).items()))
    url = f"{_CONFIG['host']}/api/v4/{path}" + (f"?{query}" if query else "")
    _LEDGER.calls += 1
    try:
        request = urllib.request.Request(
            url, method="GET", headers={"PRIVATE-TOKEN": _CONFIG["token"], "Accept": "application/json"}
        )
        with _open(request, TIMEOUT_SECONDS) as response:
            body = response.read()
            headers = {key.lower(): value for key, value in response.headers.items()}
    except urllib.error.HTTPError as error:
        raise _CallFailed(f"HTTP {error.code}") from None
    except Exception as error:  # noqa: BLE001 - any failure is a failed call, named by type: its text can hold the token
        raise _CallFailed(type(error).__name__) from None
    _LEDGER.fetched_bytes += len(body)
    try:
        return json.loads(body), headers
    except Exception:  # noqa: BLE001 - a reply nested too deep raises RecursionError, not ValueError
        raise _CallFailed("reply is not JSON") from None


def _project_path(project: Any, tail: str) -> str:
    if isinstance(project, bool) or not isinstance(project, (int, str)) or project in ("", ".", ".."):
        raise ValueError(f"project must be a numeric id or a full path, got {project!r}")
    return f"projects/{urllib.parse.quote(str(project), safe='')}/{tail}"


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
            data, headers = _get(path, {**params, "page": page})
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
