import http.client
import io
import json
import urllib.error

import pytest

import gitlab_ro

HOST = "https://gitlab.example.com"


class FakeResponse:
    def __init__(self, payload, headers=None, read_error=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self._stream = io.BytesIO(body)
        self.headers = headers or {}
        self._read_error = read_error

    def read(self, size=-1):
        if self._read_error:
            raise self._read_error
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeGitLab:
    """Stands in for the one network call. Records every request it is given."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def gitlab(monkeypatch):
    def install(*replies):
        fake = FakeGitLab(replies)
        monkeypatch.setattr(gitlab_ro, "_open", fake)
        monkeypatch.setenv("GITLAB_TOKEN", "test-token")
        gitlab_ro._configure(HOST)
        return fake

    return install


def http_error(code):
    return urllib.error.HTTPError(HOST, code, "error", {}, None)


def test_list_pipelines_sends_one_get_to_the_configured_host(gitlab):
    fake = gitlab(FakeResponse([{"id": 1, "status": "failed"}]))

    rows = gitlab_ro.list_pipelines(42, status="failed", ref="main")

    assert rows == [{"id": 1, "status": "failed"}]
    assert len(fake.requests) == 1
    request = fake.requests[0]
    assert request.get_method() == "GET"
    assert request.data is None
    assert request.full_url == f"{HOST}/api/v4/projects/42/pipelines?page=1&per_page=100&ref=main&status=failed"
    assert dict(request.header_items())["Private-token"] == "test-token"


def test_project_path_is_url_encoded(gitlab):
    fake = gitlab(FakeResponse([]))

    gitlab_ro.list_pipelines("group/sub/project")

    assert "/projects/group%2Fsub%2Fproject/pipelines?" in fake.requests[0].full_url


@pytest.mark.parametrize("path", [
    "projects/42/variables",
    "groups/7/variables",
    "projects/42/pipelines/9/retry",
    "projects/../pipelines",
    "projects/42/pipelines?x=1",
    "personal_access_tokens",
    "projects/42/pipelines/x/jobs",
    "projects/42/pipelines/9/jobs/1",
    "projects/42/pipelines/9/variables",
    "projects/42/jobs/9",
    "projects/42/jobs/9/retry",
    "projects/42/jobs/9/play",
    "projects/42/jobs/9/erase",
    "projects/42/jobs/9/artifacts",
    "projects/42/jobs/9/trace/x",
    "projects/42/jobs/x/trace",
])
def test_get_refuses_paths_outside_the_allowlist_without_calling(gitlab, path):
    fake = gitlab()

    with pytest.raises(gitlab_ro.GitLabReadError, match="not allowed"):
        gitlab_ro._get(path)

    assert fake.requests == []
    assert gitlab_ro._LEDGER.calls == 0


def test_pagination_follows_next_page_until_done(gitlab):
    fake = gitlab(
        FakeResponse([{"id": n} for n in range(100)], {"X-Next-Page": "2"}),
        FakeResponse([{"id": 100}], {"X-Next-Page": ""}),
    )

    rows = gitlab_ro.list_pipelines(42, limit=500)

    assert len(rows) == 101
    assert "page=2" in fake.requests[1].full_url
    assert gitlab_ro._LEDGER.cut_short == []


def test_limit_stops_early_and_is_recorded(gitlab):
    gitlab(FakeResponse([{"id": n} for n in range(100)], {"X-Next-Page": "2"}))

    rows = gitlab_ro.list_pipelines(42)

    assert len(rows) == 100
    assert gitlab_ro._LEDGER.cut_short == ["projects/42/pipelines: stopped at limit=100, more exist"]


def test_failed_call_is_recorded_and_returns_what_it_has(gitlab):
    gitlab(http_error(404))

    assert gitlab_ro.list_pipelines(42) == []
    assert gitlab_ro._LEDGER.failed == ["projects/42/pipelines: HTTP 404"]


def test_non_json_reply_is_a_failed_call(gitlab):
    gitlab(FakeResponse(b"<html>sign in</html>"))

    assert gitlab_ro.list_pipelines(42) == []
    assert gitlab_ro._LEDGER.failed == ["projects/42/pipelines: reply is not JSON"]


def test_json_reply_that_is_not_a_list_is_a_failed_call(gitlab):
    gitlab(FakeResponse({"message": "something else"}))

    assert gitlab_ro.list_pipelines(42) == []
    assert gitlab_ro._LEDGER.failed == ["projects/42/pipelines: reply is not a JSON list"]


def test_redirects_are_never_followed():
    assert gitlab_ro._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example") is None


def test_missing_token_names_the_variable(monkeypatch):
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)

    with pytest.raises(gitlab_ro.GitLabReadError, match="GITLAB_TOKEN is not set"):
        gitlab_ro._configure(HOST)


@pytest.mark.parametrize("token", ["test-token\r", "test-token\n", "test token", "t\u00e9st-token"])
def test_token_no_header_can_carry_is_refused_without_showing_it(monkeypatch, token):
    monkeypatch.setenv("GITLAB_TOKEN", token)

    with pytest.raises(gitlab_ro.GitLabReadError, match="GITLAB_TOKEN") as refused:
        gitlab_ro._configure(HOST)

    assert "st" not in str(refused.value) and "token" not in str(refused.value)


@pytest.mark.parametrize("failure, reason", [
    (FakeResponse([], read_error=http.client.IncompleteRead(b"[")), "IncompleteRead"),
    (http.client.BadStatusLine("garbage"), "BadStatusLine"),
    (ValueError("Invalid header value b'test-token\\r'"), "ValueError"),
    (FakeResponse(b"[" * 100000), "reply is not JSON"),
])
def test_any_failure_on_a_later_page_is_recorded_and_keeps_earlier_rows(gitlab, failure, reason):
    gitlab(FakeResponse([{"id": n} for n in range(100)], {"X-Next-Page": "2"}), failure)

    rows = gitlab_ro.list_pipelines(42, limit=300)

    assert len(rows) == 100
    assert gitlab_ro._LEDGER.failed == [f"projects/42/pipelines: {reason}"]


@pytest.mark.parametrize("host", [
    "http://gitlab.example.com",
    "gitlab.example.com",
    "https://user:pw@gitlab.example.com",
    "https://gitlab.example.com/api/v4",
    "https://gitlab.example.com?x=1",
    "https://",
    "https://gitlab.example.com:abc",
    "https://gitlab.example.com:99999",
    "https://[",
])
def test_host_must_be_a_bare_https_origin(host):
    with pytest.raises(gitlab_ro.GitLabReadError, match="host"):
        gitlab_ro._configure(host)


def test_call_cap_is_recorded_and_returns_what_it_has(gitlab):
    fake = gitlab(FakeResponse([{"id": n} for n in range(100)], {"X-Next-Page": "2"}))
    gitlab_ro._configure(HOST, max_calls=1)

    rows = gitlab_ro.list_pipelines(42, limit=300)

    assert len(rows) == 100
    assert len(fake.requests) == 1
    assert gitlab_ro._LEDGER.failed == ["projects/42/pipelines: call cap of 1 reached: narrow the script or raise --max-calls"]


@pytest.mark.parametrize("kwargs", [{"status": "exploded"}, {"sort": "sideways"}, {"limit": 0}, {"limit": "10"}])
def test_bad_arguments_are_rejected_before_any_call(gitlab, kwargs):
    fake = gitlab()

    with pytest.raises(ValueError):
        gitlab_ro.list_pipelines(42, **kwargs)

    assert fake.requests == []


def test_configure_resets_the_ledger(gitlab):
    gitlab(http_error(500))
    gitlab_ro.list_pipelines(42)

    gitlab_ro._configure(HOST)

    assert (gitlab_ro._LEDGER.calls, gitlab_ro._LEDGER.failed, gitlab_ro._LEDGER.fetched_bytes) == (0, [], 0)


def test_list_pipeline_jobs_sends_one_get_with_its_filters(gitlab):
    fake = gitlab(FakeResponse([{"id": 9, "name": "build", "status": "failed"}]))

    rows = gitlab_ro.list_pipeline_jobs("group/project", 7, scope=["failed", "canceled"], include_retried=True)

    assert rows == [{"id": 9, "name": "build", "status": "failed"}]
    request = fake.requests[0]
    assert request.get_method() == "GET"
    assert request.full_url == (
        f"{HOST}/api/v4/projects/group%2Fproject/pipelines/7/jobs"
        "?include_retried=true&page=1&per_page=100&scope%5B%5D=failed&scope%5B%5D=canceled"
    )


def test_list_pipeline_jobs_takes_one_scope_as_text_and_pages_like_any_list(gitlab):
    fake = gitlab(
        FakeResponse([{"id": n} for n in range(100)], {"X-Next-Page": "2"}),
        FakeResponse([{"id": 100}], {"X-Next-Page": ""}),
    )

    rows = gitlab_ro.list_pipeline_jobs(42, 7, scope="failed", limit=500)

    assert len(rows) == 101
    assert fake.requests[1].full_url == f"{HOST}/api/v4/projects/42/pipelines/7/jobs?page=2&per_page=100&scope%5B%5D=failed"
    assert gitlab_ro._LEDGER.cut_short == []


@pytest.mark.parametrize("args, kwargs", [
    ((42, "7"), {}),
    ((42, 0), {}),
    ((42, True), {}),
    ((42, 7), {"scope": "exploded"}),
    ((42, 7), {"scope": []}),
    ((42, 7), {"scope": ["failed", 3]}),
    ((42, 7), {"include_retried": "yes"}),
    ((42, 7), {"limit": 0}),
])
def test_list_pipeline_jobs_rejects_bad_arguments_before_any_call(gitlab, args, kwargs):
    fake = gitlab()

    with pytest.raises(ValueError):
        gitlab_ro.list_pipeline_jobs(*args, **kwargs)

    assert fake.requests == []


def test_get_job_log_returns_the_text_without_colour_codes(gitlab):
    raw = b"\x1b[0KRunning with gitlab-runner\n\x1b[31;1mERROR: Job failed: exit code 1\x1b[0;m\n"
    fake = gitlab(FakeResponse(raw))

    text = gitlab_ro.get_job_log(42, 9)

    assert text == "Running with gitlab-runner\nERROR: Job failed: exit code 1\n"
    request = fake.requests[0]
    assert request.get_method() == "GET"
    assert request.full_url == f"{HOST}/api/v4/projects/42/jobs/9/trace"
    assert (gitlab_ro._LEDGER.calls, gitlab_ro._LEDGER.fetched_bytes) == (1, len(raw))
    assert (gitlab_ro._LEDGER.failed, gitlab_ro._LEDGER.cut_short) == ([], [])


def test_get_job_log_keeps_the_end_of_a_long_log_and_records_the_cut(gitlab):
    raw = b"".join(b"line %05d\n" % n for n in range(30000))
    gitlab(FakeResponse(raw))

    text = gitlab_ro.get_job_log(42, 9, max_bytes=1000)

    assert text == raw[-1000:].decode()
    assert text.endswith("line 29999\n")
    assert gitlab_ro._LEDGER.fetched_bytes == len(raw)
    assert gitlab_ro._LEDGER.cut_short == ["projects/42/jobs/9/trace: kept the last 1000 bytes of a longer log"]


def test_get_job_log_of_exactly_max_bytes_is_not_cut(gitlab):
    gitlab(FakeResponse(b"x" * 1000))

    assert len(gitlab_ro.get_job_log(42, 9, max_bytes=1000)) == 1000
    assert gitlab_ro._LEDGER.cut_short == []


def test_get_job_log_that_fails_returns_nothing_and_is_recorded(gitlab):
    gitlab(http_error(404))

    assert gitlab_ro.get_job_log(42, 9) == ""
    assert gitlab_ro._LEDGER.failed == ["projects/42/jobs/9/trace: HTTP 404"]


def test_get_job_log_replaces_bytes_that_are_not_text(gitlab):
    gitlab(FakeResponse(b"ok \xff\xfe end\n"))

    assert gitlab_ro.get_job_log(42, 9) == "ok \ufffd\ufffd end\n"


@pytest.mark.parametrize("args, kwargs", [
    ((42, "9"), {}),
    ((42, -1), {}),
    ((42, 9), {"max_bytes": 0}),
    ((42, 9), {"max_bytes": 20_000_001}),
    ((42, 9), {"max_bytes": "all"}),
])
def test_get_job_log_rejects_bad_arguments_before_any_call(gitlab, args, kwargs):
    fake = gitlab()

    with pytest.raises(ValueError):
        gitlab_ro.get_job_log(*args, **kwargs)

    assert fake.requests == []
