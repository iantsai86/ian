#!/usr/bin/env python3
"""Read-only GitLab client for scripts run by `gitlab_run.py`.

Every function here goes through `_get`, the only code that touches the network.
`_get` sends GET and nothing else, refuses any path outside ALLOWED_PATHS, never
follows a redirect, and uses the token `configure` read from GITLAB_TOKEN. The host
comes from the runner, not from the script. `gitlab_run.py` calls these functions in
its own process, on behalf of a script that runs in another one.

The token goes only to a host the user has listed in HOSTS_FILE, under their home
folder: one https://host per line, with # for a comment. The home folder is the one
the system has on record for the user. Nothing on a command line moves or adds to
the list: not a flag, and not HOME, XDG_CONFIG_HOME or any other variable, because
whoever writes the command writes those too. A host that is not listed is refused
before anything is sent.

The names in `__all__` are what a script can call. `configure`, `redact` and `Ledger`
are for the runner.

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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import pwd
except ImportError:  # not POSIX: there is no home folder on record there, so no host is allowed
    pwd = None

__all__ = ["list_pipelines", "list_pipeline_jobs", "get_job_log"]

HOSTS_FILE = (".config", "ian", "gitlab_hosts")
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


class _CallError(Exception):
    def __init__(self, reason: str, partial: bytes = b"") -> None:
        super().__init__(reason)
        self.partial = partial


@dataclass
class Ledger:
    """What one run asked GitLab for, and every reason its answer is incomplete."""

    calls: int = 0
    fetched_bytes: int = 0
    failed: List[str] = field(default_factory=list)
    cut_short: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Target:
    host: str
    token: str
    max_calls: int


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102 - urllib's signature
        return None


_LEDGER = Ledger()
_TARGET: Optional[_Target] = None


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


def _hosts_file() -> Path:
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir).joinpath(*HOSTS_FILE)
    except (AttributeError, KeyError):
        raise GitLabReadError("this user has no home folder on record, so no list of allowed hosts") from None


def _allowed_hosts(path: Path) -> List[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        raise GitLabReadError(f"cannot read {path}") from None
    hosts = []
    for number, line in enumerate(lines, start=1):
        entry = line.split("#", 1)[0].strip()
        if not entry:
            continue
        try:
            hosts.append(_parse_host(entry).lower())
        except GitLabReadError:
            raise GitLabReadError(f"{path} line {number} is not a host: write it like https://gitlab.example.com") from None
    return hosts


def _allowed_host(host: str) -> str:
    """The host as the user's list spells it, in lower case. The list is a file only the user's own edits change."""
    origin, path = _parse_host(host).lower(), _hosts_file()
    if origin not in _allowed_hosts(path):
        raise GitLabReadError(
            f"{origin} is not a host the user has allowed. Only the user allows one, by adding it to {path} on a line of its own"
        )
    return origin


def _parse_token(token: Optional[str]) -> str:
    if not token:
        raise GitLabReadError("GITLAB_TOKEN is not set")
    if not TOKEN_FORMAT.fullmatch(token):
        raise GitLabReadError(
            "GITLAB_TOKEN holds a space, a line ending, or another character no header can carry: export it again"
        )
    return token


def configure(host: str, max_calls: int = 500) -> Ledger:
    """Set where reads go and start a new ledger. The token is read here, once, from GITLAB_TOKEN."""
    global _TARGET, _LEDGER
    _TARGET = _Target(_allowed_host(host), _parse_token(os.environ.get("GITLAB_TOKEN")), max_calls)
    _LEDGER = Ledger()
    return _LEDGER


def redact(text: str) -> str:
    """The text with the token's value replaced, so that it is never printed."""
    return text.replace(_TARGET.token, "[GITLAB_TOKEN]") if _TARGET else text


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
    if _TARGET is None:
        raise GitLabReadError("no host is set: run the script through gitlab_run.py --host")
    if _LEDGER.calls >= _TARGET.max_calls:
        raise _CallError(f"call cap of {_TARGET.max_calls} reached: narrow the script or raise --max-calls")
    query = urllib.parse.urlencode(sorted((params or {}).items()), doseq=True)
    url = f"{_TARGET.host}/api/v4/{path}" + (f"?{query}" if query else "")
    _LEDGER.calls += 1
    try:
        request = urllib.request.Request(
            url, method="GET", headers={"PRIVATE-TOKEN": _TARGET.token, "Accept": "application/json"}
        )
        with _open(request, TIMEOUT_SECONDS) as response:
            body, total = _read(response, keep_last)
            headers = {key.lower(): value for key, value in response.headers.items()}
    except urllib.error.HTTPError as error:
        raise _CallError(f"HTTP {error.code}") from None
    except Exception as error:  # noqa: BLE001 - any failure is a failed call, named by type: its text can hold the token
        raise _CallError(type(error).__name__) from None
    _LEDGER.fetched_bytes += total
    expected = headers.get("content-length", "")
    if expected.isdigit() and total < int(expected):
        raise _CallError(f"the reply stopped early, {total} of {expected} bytes arrived", body)
    return body, headers, total


def _get_json(path: str, params: Dict[str, Any]) -> Tuple[Any, Dict[str, str]]:
    body, headers, _ = _get(path, params)
    try:
        return json.loads(body), headers
    except Exception:  # noqa: BLE001 - a reply nested too deep raises RecursionError, not ValueError
        raise _CallError("reply is not JSON") from None


def _project_path(project: Any, tail: str) -> str:
    if isinstance(project, bool) or not isinstance(project, (int, str)) or project in ("", ".", ".."):
        raise ValueError(f"project must be a numeric id or a full path, got {project!r}")
    return f"projects/{urllib.parse.quote(str(project), safe='')}/{tail}"


def _whole_number(name: str, value: Any, most: Optional[int] = None) -> int:
    allowed = "a positive whole number" if most is None else f"a whole number from 1 to {most}"
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or (most is not None and value > most):
        raise ValueError(f"{name} must be {allowed}, got {value!r}")
    return value


def _choice(name: str, value: Optional[str], allowed: frozenset) -> None:
    if value is not None and value not in allowed:
        raise ValueError(f"{name} must be one of {sorted(allowed)}, got {value!r}")


def _job_scopes(scope: Any) -> Optional[List[str]]:
    if scope is None:
        return None
    scopes = [scope] if isinstance(scope, str) else scope
    if not isinstance(scopes, (list, tuple)) or not scopes or not all(isinstance(one, str) for one in scopes):
        raise ValueError(f"scope must be a job status or a list of them, got {scope!r}")
    for one in scopes:
        _choice("scope", one, JOB_STATUSES)
    return list(scopes)


def _list(path: str, filters: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
    _whole_number("limit", limit, MAX_LIMIT)
    params = {key: value for key, value in filters.items() if value is not None}
    params["per_page"] = min(limit, PAGE_SIZE)
    rows: List[Dict[str, Any]] = []
    page = "1"
    while True:
        try:
            data, headers = _get_json(path, {**params, "page": page})
        except _CallError as failure:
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
    Each row has id, name, stage, status, allow_failure, ref, duration,
    started_at, finished_at and web_url, and nested pipeline, commit, user and
    runner. Only a failed job has failure_reason, so read it with
    row.get("failure_reason"). runner, duration and started_at are None on a job
    that never ran. A row is about 3 KB, so print only the fields you need.
    """
    if include_retried is not None and not isinstance(include_retried, bool):
        raise ValueError(f"include_retried must be True or False, got {include_retried!r}")
    filters = {
        "scope[]": _job_scopes(scope),
        "include_retried": None if include_retried is None else str(include_retried).lower(),
    }
    path = _project_path(project, f"pipelines/{_whole_number('pipeline_id', pipeline_id)}/jobs")
    return _list(path, filters, limit)


def get_job_log(project, job_id, *, max_bytes=DEFAULT_LOG_BYTES):
    """The log of one job, as text, with terminal colour codes removed.

    job_id is the id of a row from list_pipeline_jobs. A log longer than max_bytes
    is cut to its last max_bytes bytes, and the cut is recorded. A job with no log,
    such as a skipped or manual one, gives "" and that is not a failure. A log that
    stops arriving part way gives the part that came, and a failed call. Search the
    text in the script and print only the lines you need.
    """
    _whole_number("max_bytes", max_bytes, MAX_LOG_BYTES)
    path = _project_path(project, f"jobs/{_whole_number('job_id', job_id)}/trace")
    try:
        body, _, total = _get(path, keep_last=max_bytes)
    except _CallError as failure:
        _LEDGER.failed.append(f"{path}: {failure}")
        body, total = failure.partial, len(failure.partial)
    if total > len(body):
        _LEDGER.cut_short.append(f"{path}: kept the last {max_bytes} bytes of a longer log")
    return ANSI_CODES.sub("", body.decode("utf-8", "replace"))
