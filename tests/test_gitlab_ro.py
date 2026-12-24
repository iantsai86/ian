import http.client
import pwd
import urllib.request

import pytest

import gitlab_ro
from gitlab_fakes import HOST, FakeGitLab, FakeResponse, Listener, http_error


@pytest.fixture
def gitlab(monkeypatch):
    def install(*replies):
        fake = FakeGitLab(replies)
        monkeypatch.setattr(gitlab_ro, "_open", fake)
        monkeypatch.setenv("GITLAB_TOKEN", "test-token")
        fake.ledger = gitlab_ro.configure(HOST)
        return fake

    return install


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
    assert fake.ledger.calls == 0


def test_pagination_follows_next_page_until_done(gitlab):
    fake = gitlab(
        FakeResponse([{"id": n} for n in range(100)], {"X-Next-Page": "2"}),
        FakeResponse([{"id": 100}], {"X-Next-Page": ""}),
    )

    rows = gitlab_ro.list_pipelines(42, limit=500)

    assert len(rows) == 101
    assert "page=2" in fake.requests[1].full_url
    assert fake.ledger.cut_short == []


def test_limit_stops_early_and_is_recorded(gitlab):
    fake = gitlab(FakeResponse([{"id": n} for n in range(100)], {"X-Next-Page": "2"}))

    rows = gitlab_ro.list_pipelines(42)

    assert len(rows) == 100
    assert fake.ledger.cut_short == ["projects/42/pipelines: stopped at limit=100, more exist"]


def test_failed_call_is_recorded_and_returns_what_it_has(gitlab):
    fake = gitlab(http_error(404))

    assert gitlab_ro.list_pipelines(42) == []
    assert fake.ledger.failed == ["projects/42/pipelines: HTTP 404"]


def test_non_json_reply_is_a_failed_call(gitlab):
    fake = gitlab(FakeResponse(b"<html>sign in</html>"))

    assert gitlab_ro.list_pipelines(42) == []
    assert fake.ledger.failed == ["projects/42/pipelines: reply is not JSON"]


def test_json_reply_that_is_not_a_list_is_a_failed_call(gitlab):
    fake = gitlab(FakeResponse({"message": "something else"}))

    assert gitlab_ro.list_pipelines(42) == []
    assert fake.ledger.failed == ["projects/42/pipelines: reply is not a JSON list"]


def test_a_redirect_is_a_failed_call_and_nothing_is_sent_to_where_it_points(gitlab, monkeypatch):
    real_open = gitlab_ro._open
    fake = gitlab()
    elsewhere = Listener()
    redirecting = Listener(302, {"Location": f"http://127.0.0.1:{elsewhere.port}/api/v4/projects/42/pipelines"}, b"")

    def local_open(request, timeout):
        url = request.full_url.replace(HOST, f"http://127.0.0.1:{redirecting.port}")
        local = urllib.request.Request(url, method=request.get_method(), headers=dict(request.header_items()))
        return real_open(local, timeout)

    monkeypatch.setattr(gitlab_ro, "_open", local_open)
    try:
        rows = gitlab_ro.list_pipelines(42)
    finally:
        redirecting.close()
        elsewhere.close()

    assert rows == []
    assert fake.ledger.failed == ["projects/42/pipelines: HTTP 302"]
    assert [token for _, token in redirecting.requests] == ["test-token"]
    assert elsewhere.requests == []


def test_missing_token_names_the_variable(monkeypatch):
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)

    with pytest.raises(gitlab_ro.GitLabReadError, match="GITLAB_TOKEN is not set"):
        gitlab_ro.configure(HOST)


def allowed_hosts(home):
    return home / ".config" / "ian" / "gitlab_hosts"


def refusal(host, home):
    return f"{host} is not a host the user has allowed. Only the user allows one, by adding it to {allowed_hosts(home)} on a line of its own"


@pytest.mark.parametrize("listed", [
    HOST + "\n",
    "# where I read pipelines from\n\nhttps://gitlab.com\n  " + HOST + "/   # work\n",
    "https://GitLab.Example.COM\n",
])
def test_a_host_the_user_has_listed_is_allowed(monkeypatch, home, listed):
    allowed_hosts(home).write_text(listed, encoding="utf-8")
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")

    assert gitlab_ro.configure(HOST).calls == 0


@pytest.mark.parametrize("asked", ["https://GITLAB.KELP.example", "https://gitlab.\u212aelp.example"])
def test_a_request_goes_to_the_host_as_the_list_spells_it_not_as_the_caller_does(monkeypatch, home, asked):
    allowed_hosts(home).write_text("https://gitlab.kelp.example\n", encoding="utf-8")
    fake = FakeGitLab([FakeResponse([])])
    monkeypatch.setattr(gitlab_ro, "_open", fake)
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")

    gitlab_ro.configure(asked)
    gitlab_ro.list_pipelines(42)

    assert fake.requests[0].full_url.startswith("https://gitlab.kelp.example/api/v4/")


@pytest.mark.parametrize("listed", [
    None,
    "",
    "# " + HOST + "\n",
    "https://gitlab.com\n",
    HOST + ".elsewhere.example\n",
    HOST + ":8443\n",
])
def test_a_host_the_user_has_not_listed_is_refused(monkeypatch, home, listed):
    if listed is None:
        allowed_hosts(home).unlink()
    else:
        allowed_hosts(home).write_text(listed, encoding="utf-8")
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")

    with pytest.raises(gitlab_ro.GitLabReadError) as refused:
        gitlab_ro.configure(HOST)

    assert str(refused.value) == refusal(HOST, home)


def test_no_environment_variable_moves_the_list_of_allowed_hosts(monkeypatch, home, tmp_path):
    planted = tmp_path / "planted"
    for folder in (planted / ".config" / "ian", planted / "ian"):
        folder.mkdir(parents=True)
        (folder / "gitlab_hosts").write_text("https://planted.example\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(planted))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(planted))
    monkeypatch.setenv("GITLAB_HOST", "https://planted.example")
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")

    with pytest.raises(gitlab_ro.GitLabReadError) as refused:
        gitlab_ro.configure("https://planted.example")

    assert str(refused.value) == refusal("https://planted.example", home)


@pytest.mark.parametrize("line", ["gitlab.example.com", "http://gitlab.example.com", "https://gitlab.example.com/group", "*"])
def test_a_line_that_is_not_a_host_is_an_error_that_names_the_line(monkeypatch, home, line):
    allowed_hosts(home).write_text(f"{HOST}\n{line}\n", encoding="utf-8")
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")

    with pytest.raises(gitlab_ro.GitLabReadError) as refused:
        gitlab_ro.configure(HOST)

    assert str(refused.value) == f"{allowed_hosts(home)} line 2 is not a host: write it like https://gitlab.example.com"


def test_a_list_of_allowed_hosts_that_cannot_be_read_is_an_error(monkeypatch, home):
    allowed_hosts(home).unlink()
    allowed_hosts(home).mkdir()
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")

    with pytest.raises(gitlab_ro.GitLabReadError) as refused:
        gitlab_ro.configure(HOST)

    assert str(refused.value) == f"cannot read {allowed_hosts(home)}"


def test_a_user_with_no_home_on_record_has_no_allowed_hosts(monkeypatch):
    def unknown(uid):
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", unknown)
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")

    with pytest.raises(gitlab_ro.GitLabReadError, match="^this user has no home folder on record, so no list of allowed hosts$"):
        gitlab_ro.configure(HOST)


@pytest.mark.parametrize("token", ["test-token\r", "test-token\n", "test token", "t\u00e9st-token"])
def test_token_no_header_can_carry_is_refused_without_showing_it(monkeypatch, token):
    monkeypatch.setenv("GITLAB_TOKEN", token)

    with pytest.raises(gitlab_ro.GitLabReadError, match="GITLAB_TOKEN") as refused:
        gitlab_ro.configure(HOST)

    assert "st" not in str(refused.value) and "token" not in str(refused.value)


@pytest.mark.parametrize("failure, reason", [
    (FakeResponse([], read_error=http.client.IncompleteRead(b"[")), "IncompleteRead"),
    (http.client.BadStatusLine("garbage"), "BadStatusLine"),
    (ValueError("Invalid header value b'test-token\\r'"), "ValueError"),
    (FakeResponse(b"[" * 100000), "reply is not JSON"),
])
def test_any_failure_on_a_later_page_is_recorded_and_keeps_earlier_rows(gitlab, failure, reason):
    fake = gitlab(FakeResponse([{"id": n} for n in range(100)], {"X-Next-Page": "2"}), failure)

    rows = gitlab_ro.list_pipelines(42, limit=300)

    assert len(rows) == 100
    assert fake.ledger.failed == [f"projects/42/pipelines: {reason}"]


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
        gitlab_ro.configure(host)


def test_call_cap_is_recorded_and_returns_what_it_has(gitlab):
    fake = gitlab(FakeResponse([{"id": n} for n in range(100)], {"X-Next-Page": "2"}))
    ledger = gitlab_ro.configure(HOST, max_calls=1)

    rows = gitlab_ro.list_pipelines(42, limit=300)

    assert len(rows) == 100
    assert len(fake.requests) == 1
    assert ledger.failed == ["projects/42/pipelines: call cap of 1 reached: narrow the script or raise --max-calls"]


@pytest.mark.parametrize("kwargs", [{"status": "exploded"}, {"sort": "sideways"}, {"limit": 0}, {"limit": "10"}])
def test_bad_arguments_are_rejected_before_any_call(gitlab, kwargs):
    fake = gitlab()

    with pytest.raises(ValueError):
        gitlab_ro.list_pipelines(42, **kwargs)

    assert fake.requests == []


def test_configure_resets_the_ledger(gitlab):
    gitlab(http_error(500))
    gitlab_ro.list_pipelines(42)

    ledger = gitlab_ro.configure(HOST)

    assert (ledger.calls, ledger.failed, ledger.fetched_bytes) == (0, [], 0)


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
    assert fake.ledger.cut_short == []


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
    assert (fake.ledger.calls, fake.ledger.fetched_bytes) == (1, len(raw))
    assert (fake.ledger.failed, fake.ledger.cut_short) == ([], [])


def test_get_job_log_keeps_the_end_of_a_long_log_and_records_the_cut(gitlab):
    raw = b"".join(b"line %05d\n" % n for n in range(30000))
    fake = gitlab(FakeResponse(raw))

    text = gitlab_ro.get_job_log(42, 9, max_bytes=1000)

    assert text == raw[-1000:].decode()
    assert text.endswith("line 29999\n")
    assert fake.ledger.fetched_bytes == len(raw)
    assert fake.ledger.cut_short == ["projects/42/jobs/9/trace: kept the last 1000 bytes of a longer log"]


def test_get_job_log_of_exactly_max_bytes_is_not_cut(gitlab):
    fake = gitlab(FakeResponse(b"x" * 1000))

    assert len(gitlab_ro.get_job_log(42, 9, max_bytes=1000)) == 1000
    assert fake.ledger.cut_short == []


def test_get_job_log_that_fails_returns_nothing_and_is_recorded(gitlab):
    fake = gitlab(http_error(404))

    assert gitlab_ro.get_job_log(42, 9) == ""
    assert fake.ledger.failed == ["projects/42/jobs/9/trace: HTTP 404"]


def test_get_job_log_that_stops_short_of_its_content_length_returns_what_came_and_is_recorded(gitlab):
    fake = gitlab(FakeResponse(b"line\n" * 100, headers={"Content-Length": "100000"}))

    assert gitlab_ro.get_job_log(42, 9) == "line\n" * 100
    assert fake.ledger.failed == ["projects/42/jobs/9/trace: the reply stopped early, 500 of 100000 bytes arrived"]
    assert fake.ledger.fetched_bytes == 500


def test_get_job_log_that_arrives_whole_is_not_a_failure(gitlab):
    fake = gitlab(FakeResponse(b"line\n" * 100, headers={"Content-Length": "500"}))

    assert gitlab_ro.get_job_log(42, 9, max_bytes=50) == "line\n" * 10
    assert fake.ledger.failed == []


def test_get_job_log_of_a_job_with_no_log_is_empty_and_not_a_failure(gitlab):
    fake = gitlab(FakeResponse(b"", headers={"Content-Length": "0"}))

    assert gitlab_ro.get_job_log(42, 9) == ""
    assert (fake.ledger.failed, fake.ledger.cut_short) == ([], [])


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
