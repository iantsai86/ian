import json
import urllib.error

import pytest

import gitlab_ro
import gitlab_run

HOST = "https://gitlab.example.com"


class FakeResponse:
    def __init__(self, payload, headers=None):
        self._body = json.dumps(payload).encode()
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def run(monkeypatch, tmp_path, capsys):
    def go(source, *replies, args=()):
        pending = list(replies)
        requests = []

        def fake_open(request, timeout):
            requests.append(request)
            reply = pending.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        monkeypatch.setattr(gitlab_ro, "_open", fake_open)
        monkeypatch.setenv("GITLAB_TOKEN", "test-token")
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


def test_a_module_cannot_be_imported_from_an_allowed_module(run):
    code, out, _ = run("from gitlab_ro import os\n")

    assert code == 1
    assert "-- script error: line 1: ImportError" in out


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
if __name__ == "__main__":
    print(f"{len(rows)} rows")
"""
    code, out, _ = run(source, FakeResponse([{"id": 1, "status": "failed"}]))

    assert code == 0
    assert out.splitlines()[:2] == ['{"failed": 1} b 2 True 2 True 2026', "1 rows"]


def test_token_value_is_replaced_wherever_it_would_be_printed(run):
    code, out, _ = run(LIST_FAILED, FakeResponse([{"id": 7, "ref": "leak-test-token-here"}]))

    assert "test-token" not in out
    assert "7 leak-[GITLAB_TOKEN]-here" in out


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
    assert "_get" not in out
