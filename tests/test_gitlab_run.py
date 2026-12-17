import http.client
import io
import json
import sys
import urllib.error

import pytest

import gitlab_ro
import gitlab_run

HOST = "https://gitlab.example.com"


class FakeResponse:
    def __init__(self, payload, headers=None):
        self._stream = io.BytesIO(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        self.headers = headers or {}

    def read(self, size=-1):
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def run(monkeypatch, tmp_path, capsys):
    def go(source, *replies, args=(), token="test-token", real_open=False):
        pending = list(replies)
        requests = []

        def fake_open(request, timeout):
            requests.append(request)
            reply = pending.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        if not real_open:
            monkeypatch.setattr(gitlab_ro, "_open", fake_open)
        monkeypatch.setenv("GITLAB_TOKEN", token)
        script = tmp_path / "script.py"
        script.write_text(source, encoding="utf-8")
        code = gitlab_run.main(["--host", HOST, *args, str(script)])
        return code, capsys.readouterr().out, requests

    return go


LIST_FAILED = """
from gitlab_ro import list_pipelines
for p in list_pipelines(42, status="failed"):
    print(p["id"], p["ref"])
"""


def test_prints_only_what_the_script_prints_plus_a_ledger(run):
    raw = [{"id": 7, "ref": "main", "sha": "a" * 40, "web_url": "https://gitlab.example.com/x/-/pipelines/7"}]

    code, out, requests = run(LIST_FAILED, FakeResponse(raw))

    assert code == 0
    fetched = len(json.dumps(raw).encode())
    assert out.splitlines() == ["7 main", f"-- ledger: 1 GET, 0 failed, 0 lists cut short, fetched {fetched} B, printed 7 B of 8.0 KB cap"]
    assert [r.get_method() for r in requests] == ["GET"]


def test_rerun_gives_the_same_result(run):
    first = run(LIST_FAILED, FakeResponse([{"id": 7, "ref": "main"}]))
    second = run(LIST_FAILED, FakeResponse([{"id": 7, "ref": "main"}]))

    assert first[:2] == second[:2]


@pytest.mark.parametrize("source, reason", [
    ("import os\n", "line 1: import of os is not allowed"),
    ("import urllib.request\n", "line 1: import of urllib.request is not allowed"),
    ("from subprocess import run\n", "line 1: import of subprocess is not allowed"),
    ("from gitlab_ro import _get\n", "line 1: name _get is private"),
    ("import gitlab_ro\ngitlab_ro._configure('https://evil.example')\n", "line 2: attribute _configure is private"),
    ("open('/etc/passwd')\n", "line 1: open is not allowed"),
    ("x = ().__class__\n", "line 1: attribute __class__ is private"),
    ("eval('1')\n", "line 1: eval is not allowed"),
    ("x = '{0.real}'.format(1)\n", "line 1: format is not allowed, use an f-string"),
    ("x = str.format_map('{a}', {'a': 1})\n", "line 1: format_map is not allowed, use an f-string"),
    ("def broken(:\n", "line 1: not valid Python"),
    ("def walk():\n    yield gen.gi_frame\ngen = walk()\n", "line 2: attribute gi_frame is not allowed"),
    ("x = None\ny = x.f_back\n", "line 2: attribute f_back is not allowed"),
    ("posix = __loader__.load_module('posix')\n", "line 1: name __loader__ is private"),
    ("x = __spec__\n", "line 1: name __spec__ is private"),
    ("import json.decoder as decoder\n", "line 1: import of json.decoder is not allowed"),
])
def test_refused_script_is_not_run(run, source, reason):
    code, out, requests = run(source + "print('ran')\n")

    assert code == 1
    assert reason in out
    assert "ran" not in out.replace(reason, "")
    assert requests == []


def test_removed_builtins_are_missing_when_the_script_runs(run):
    code, out, _ = run("print('before')\nexit(0)\n")

    assert code == 1
    assert "-- script error: line 2: NameError" in out


@pytest.mark.parametrize("source", [
    "import gitlab_ro\nprint(gitlab_ro.os.environ)\n",
    "import gitlab_ro as g\nm = g\nprint(m.urllib)\n",
    "import json\nprint(json.codecs)\n",
    "import gitlab_ro\nprint(gitlab_ro.GitLabReadError)\n",
])
def test_an_imported_module_exposes_no_modules_and_nothing_outside_its_api(run, source):
    code, out, requests = run(source)

    assert code == 1
    assert "-- script error: line " in out and ": AttributeError: module" in out
    assert "test-token" not in out
    assert requests == []


@pytest.mark.parametrize("source", [
    "from gitlab_ro import os\n",
    "from json import decoder\nprint(decoder.re.enum.sys.modules)\n",
    "from collections import abc\nprint(abc.sys)\n",
])
def test_a_module_cannot_be_imported_from_an_allowed_module(run, source):
    code, out, _ = run(source)

    assert code == 1
    assert "-- script error: line 1: ImportError" in out


@pytest.mark.skipif(sys.version_info < (3, 10), reason="match needs Python 3.10")
def test_a_match_pattern_cannot_name_a_private_attribute(run):
    source = "from gitlab_ro import list_pipelines\nmatch list_pipelines:\n    case object(__globals__=inside):\n        print('ran')\n"

    code, out, _ = run(source)

    assert code == 1
    assert "-- refused: line 3: attribute __globals__ is private" in out
    assert "ran" not in out


def test_allowed_modules_work_as_usual(run):
    source = """
import json, re, math, itertools, statistics
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from gitlab_ro import list_pipelines
rows = list_pipelines(42)
since = datetime(2026, 12, 15, tzinfo=timezone.utc) - timedelta(days=1)
print(json.dumps(Counter(p["status"] for p in rows)), re.sub("a", "b", "a"), math.ceil(1.5),
      list(itertools.islice(rows, 1)) == rows[:1], statistics.mean([1, 3]), isinstance({}, Mapping), since.year)
for _ in range(1):
    print(f"{len(rows)} rows")
"""
    code, out, _ = run(source, FakeResponse([{"id": 1, "status": "failed"}]))

    assert code == 0
    assert out.splitlines()[:2] == ['{"failed": 1} b 2 True 2 True 2026', "1 rows"]


def test_token_value_is_replaced_wherever_it_would_be_printed(run):
    code, out, _ = run(LIST_FAILED, FakeResponse([{"id": 7, "ref": "leak-test-token-here"}]))

    assert "test-token" not in out
    assert "7 leak-[GITLAB_TOKEN]-here" in out


@pytest.mark.parametrize("ending", ["\r", "\n"])
def test_token_with_a_line_ending_is_refused_and_never_printed(run, ending):
    code, out, _ = run(LIST_FAILED, token="test-token" + ending, real_open=True)

    assert code == 1
    assert "error: GITLAB_TOKEN" in out
    assert "test-token" not in out


SWALLOW = """
from gitlab_ro import list_pipelines
total = 0
for project in (1, 2, 3):
    try:
        rows = list_pipelines(project%s)
    except Exception:
        rows = []
    total += len(rows)
print("total", total)
"""


def test_a_call_cap_the_script_catches_still_exits_3(run):
    code, out, _ = run(SWALLOW % "", FakeResponse([{"id": 1}]), args=["--max-calls", "1"])

    assert code == 3
    assert out.splitlines()[0] == "total 1"
    assert "-- failed: projects/2/pipelines: call cap of 1 reached" in out


def test_a_transport_failure_the_script_catches_still_exits_3(run):
    code, out, _ = run(SWALLOW % "", FakeResponse([{"id": 1}]), http.client.BadStatusLine("garbage"), FakeResponse([{"id": 1}]))

    assert code == 3
    assert out.splitlines()[0] == "total 2"
    assert "-- failed: projects/2/pipelines: BadStatusLine" in out


def test_a_refused_call_the_script_catches_still_exits_3(run):
    code, out, requests = run(SWALLOW % ', status="exploded"')

    assert code == 3
    assert "-- ledger: 0 GET, 3 failed" in out
    assert "-- failed: list_pipelines: ValueError: status must be one of" in out
    assert requests == []


def test_script_raising_a_base_exception_is_reported_like_any_other(run):
    source = "class Loud(BaseException):\n    pass\nprint('before')\nraise Loud('\\x1b[31m' + 'A' * 1000)\n"

    code, out, _ = run(source)

    assert code == 1
    assert out.splitlines()[0] == "before"
    assert "-- ledger: 0 GET" in out
    error = [line for line in out.splitlines() if line.startswith("-- script error:")][0]
    assert "line 4: Loud" in error and "\x1b" not in error and len(error) < 320


def test_failed_call_exits_3_and_is_named(run):
    code, out, _ = run(LIST_FAILED, urllib.error.HTTPError(HOST, 403, "Forbidden", {}, None))

    assert code == 3
    assert "-- ledger: 1 GET, 1 failed, 0 lists cut short" in out
    assert "-- failed: projects/42/pipelines: HTTP 403" in out


def test_list_cut_short_exits_3_and_is_named(run):
    page = FakeResponse([{"id": n, "ref": "main"} for n in range(100)], {"X-Next-Page": "2"})

    code, out, _ = run(LIST_FAILED, page)

    assert code == 3
    assert "-- cut short: projects/42/pipelines: stopped at limit=100, more exist" in out


def test_output_over_the_cap_is_cut_and_exits_3(run):
    code, out, _ = run("print('x' * 500)\n", args=["--max-output", "100"])

    assert code == 3
    assert "x" * 100 in out and "x" * 101 not in out
    assert "-- output cut: 100 of 501 characters shown" in out


def test_control_characters_from_remote_text_are_stripped(run):
    raw = [{"id": 7, "ref": "main\x1b[31m\x07\r"}]

    code, out, _ = run(LIST_FAILED, FakeResponse(raw))

    assert code == 0
    assert out.splitlines()[0] == "7 main[31m"


def test_script_exception_exits_1_with_its_line(run):
    code, out, _ = run("x = 1\nraise KeyError('nope')\n")

    assert code == 1
    assert "-- script error: line 2: KeyError: 'nope'" in out


def test_missing_token_exits_1_and_names_the_variable(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    script = tmp_path / "s.py"
    script.write_text("print(1)\n")

    code = gitlab_run.main(["--host", HOST, str(script)])

    assert code == 1
    assert "GITLAB_TOKEN is not set" in capsys.readouterr().out


def test_bad_host_exits_1_before_running(run):
    code = gitlab_run.main(["--host", "http://gitlab.example.com", "/nonexistent"])

    assert code == 1


def test_unreadable_script_exits_1(monkeypatch, capsys):
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")

    assert gitlab_run.main(["--host", HOST, "/nonexistent/script.py"]) == 1
    assert "cannot read the script" in capsys.readouterr().out


def test_token_never_appears_in_output(run):
    code, out, _ = run(LIST_FAILED, urllib.error.HTTPError(HOST, 401, "Unauthorized", {}, None))

    assert "test-token" not in out


def test_api_lists_the_read_functions(capsys):
    assert gitlab_run.main(["--api"]) == 0

    out = capsys.readouterr().out
    assert "list_pipelines(project, *, status=None" in out
    assert "list_pipeline_jobs(project, pipeline_id, *, scope=None" in out
    assert "get_job_log(project, job_id, *, max_bytes=1000000)" in out
    assert "_get" not in out


def test_a_script_can_go_from_a_pipeline_to_the_failing_line_of_a_job_log(run):
    source = """
from gitlab_ro import list_pipeline_jobs, get_job_log
for job in list_pipeline_jobs(42, 7, scope="failed"):
    errors = [line for line in get_job_log(42, job["id"]).splitlines() if "ERROR" in line]
    print(job["name"], errors[-1])
"""
    jobs = FakeResponse([{"id": 9, "name": "build", "status": "failed", "pipeline": {"id": 7}}])
    log = FakeResponse(b"\x1b[0Kstep one\n" * 2000 + b"\x1b[31;1mERROR: Job failed: exit code 1\x1b[0;m\n")

    code, out, requests = run(source, jobs, log)

    assert code == 0
    assert out.splitlines()[0] == "build ERROR: Job failed: exit code 1"
    assert "-- ledger: 2 GET, 0 failed, 0 lists cut short" in out
    assert [request.full_url.split("/api/v4/")[1] for request in requests] == [
        "projects/42/pipelines/7/jobs?page=1&per_page=100&scope%5B%5D=failed",
        "projects/42/jobs/9/trace",
    ]
    assert {request.get_method() for request in requests} == {"GET"}


def test_a_job_log_that_fails_or_is_cut_exits_3(run):
    source = "from gitlab_ro import get_job_log\nprint(len(get_job_log(42, 9)), len(get_job_log(42, 10, max_bytes=5)))\n"

    code, out, _ = run(source, urllib.error.HTTPError(HOST, 404, "Not Found", {}, None), FakeResponse(b"0123456789"))

    assert code == 3
    assert out.splitlines()[0] == "0 5"
    assert "-- failed: projects/42/jobs/9/trace: HTTP 404" in out
    assert "-- cut short: projects/42/jobs/10/trace: kept the last 5 bytes of a longer log" in out
