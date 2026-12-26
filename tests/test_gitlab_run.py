import http.client
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

import gitlab_ro
import gitlab_run
import gitlab_sandbox
from gitlab_fakes import HOST, FakeGitLab, FakeResponse, http_error, needs_sandbox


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
    ("def table(function):\n    return {}\n@table\ndef __builtins__():\n    pass\n", "line 4: __builtins__ is not allowed"),
    ("class __builtins__:\n    pass\n", "line 1: __builtins__ is not allowed"),
    ("import json as __builtins__\n", "line 1: __builtins__ is not allowed"),
    ("from json import loads as __import__\n", "line 1: __import__ is not allowed"),
    ("def peek(__class__):\n    pass\n", "line 1: name __class__ is private"),
    ("try:\n    pass\nexcept Exception as __builtins__:\n    pass\n", "line 3: __builtins__ is not allowed"),
    ("def swap():\n    global __builtins__\n", "line 2: __builtins__ is not allowed"),
    ("from json import gi_frame\n", "line 1: name gi_frame is not allowed"),
    ("from json import f_back as value\n", "line 1: name f_back is not allowed"),
])
def test_refused_script_is_not_run(run, source, reason):
    code, out, requests = run(source + "print('ran')\n")

    assert code == 1
    assert f"-- refused: {reason}" in out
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
@pytest.mark.parametrize("pattern", ["object(__globals__=inside)", "Peek(inside)", "str(inside)"])
def test_a_match_statement_is_refused(run, pattern):
    source = f"from gitlab_ro import list_pipelines\nPeek = object\nmatch list_pipelines:\n    case {pattern}:\n        print('ran')\n"

    code, out, _ = run(source)

    assert code == 1
    assert "-- refused: line 3: match is not allowed, use if" in out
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
    code, out, _ = run(LIST_FAILED, token="test-token" + ending)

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


UNSENDABLE = """
import datetime
from gitlab_ro import list_pipelines, list_pipeline_jobs, get_job_log
since = datetime.datetime(2026, 12, 16, tzinfo=datetime.timezone.utc)
try:
    rows = %s
except Exception:
    rows = []
print("found", len(rows))
"""


@pytest.mark.parametrize("call, name", [
    ('list_pipelines(42, status="failed", updated_after=since)', "list_pipelines"),
    ('list_pipeline_jobs(42, 7, scope={"failed"})', "list_pipeline_jobs"),
    ('get_job_log(42, b"7")', "get_job_log"),
])
def test_a_call_with_an_argument_that_cannot_be_sent_is_recorded_even_when_caught(run, call, name):
    code, out, requests = run(UNSENDABLE % call)

    assert out.splitlines()[0] == "found 0"
    assert "-- ledger: 0 GET, 1 failed" in out
    assert f"-- failed: {name}: TypeError: an argument is not plain data" in out
    assert code == 3
    assert requests == []


def test_a_call_with_an_argument_that_cannot_be_sent_raises_in_the_script(run):
    code, out, _ = run("import datetime\nfrom gitlab_ro import list_pipelines\nlist_pipelines(42, updated_after=datetime.date(2026, 12, 16))\n")

    assert code == 1
    assert "-- script error: line 3: TypeError: an argument is not plain data" in out
    assert "a time is text such as" in out


def test_script_raising_a_base_exception_is_reported_like_any_other(run):
    source = "class Loud(BaseException):\n    pass\nprint('before')\nraise Loud('\\x1b[31m' + 'A' * 1000)\n"

    code, out, _ = run(source)

    assert code == 1
    assert out.splitlines()[0] == "before"
    assert "-- ledger: 0 GET" in out
    error = next(line for line in out.splitlines() if line.startswith("-- script error:"))
    assert "line 4: Loud" in error and "\x1b" not in error and len(error) < 320


def test_failed_call_exits_3_and_is_named(run):
    code, out, _ = run(LIST_FAILED, http_error(403))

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


def test_bad_host_exits_1_before_running(monkeypatch, capsys):
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")

    assert gitlab_run.main(["--host", "http://gitlab.example.com", "/nonexistent"]) == 1
    assert "error: host must look like https://gitlab.example.com" in capsys.readouterr().out


def test_a_host_the_user_has_not_allowed_gets_no_request_and_nothing_runs(monkeypatch, tmp_path, capsys, home):
    fake, started = FakeGitLab([]), []
    monkeypatch.setattr(gitlab_ro, "_open", fake)
    monkeypatch.setattr(gitlab_run.subprocess, "Popen", lambda *args, **kwargs: started.append(args))
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")
    script = tmp_path / "s.py"
    script.write_text(LIST_FAILED)

    code = gitlab_run.main(["--host", "https://elsewhere.example", str(script)])

    assert capsys.readouterr().out == (
        "error: https://elsewhere.example is not a host the user has allowed. Only the user allows one, "
        f"by adding it to {home / '.config' / 'ian' / 'gitlab_hosts'} on a line of its own\n"
    )
    assert code == 1
    assert fake.requests == [] and started == []


NEEDS_DASH_E = (
    "error: start the runner as python3 -E gitlab_run.py. Without -E, Python reads PYTHONPATH, PYTHONHOME "
    "and other variables before the runner starts, and they can change the code that runs and what the "
    "sandbox lets the script read\n"
)


def test_a_runner_started_without_dash_e_is_bad_usage_and_nothing_runs(tmp_path):
    script = tmp_path / "s.py"
    script.write_text("print('the script ran')\n")

    done = subprocess.run(
        [sys.executable, gitlab_run.__file__, "--host", HOST, str(script)],
        env={"GITLAB_TOKEN": "test-token"}, capture_output=True, text=True, timeout=60,
    )

    assert (done.returncode, done.stdout, done.stderr) == (2, "", NEEDS_DASH_E)


def test_a_runner_started_with_dash_e_starts():
    done = subprocess.run([sys.executable, "-E", gitlab_run.__file__, "--api"], env={}, capture_output=True, text=True, timeout=60)

    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.startswith("list_pipelines(")


class StdinThatNeverEnds:
    """A stdin whose writer never closes it. It gives up after five seconds, so that without a deadline a test fails instead of hanging."""

    def read(self):
        time.sleep(5)
        return ""


def a_sandbox_test_that_never_ends(arguments, readable):
    time.sleep(5)
    raise gitlab_sandbox.NoSandboxError("the test stopped waiting")


@pytest.mark.parametrize("script", ["-", "script.py"], ids=["reading the script", "testing the sandbox"])
def test_a_start_that_never_finishes_is_stopped_at_the_deadline(monkeypatch, tmp_path, capsys, script):
    (tmp_path / "script.py").write_text("print('the script ran')\n")
    started = []
    monkeypatch.setattr(sys, "stdin", StdinThatNeverEnds())
    monkeypatch.setattr(gitlab_sandbox, "contained", a_sandbox_test_that_never_ends)
    monkeypatch.setattr(gitlab_run.subprocess, "Popen", lambda *args, **kwargs: started.append(args))
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")
    began = time.monotonic()

    code = gitlab_run.main(["--host", HOST, "--max-seconds", "1", script if script == "-" else str(tmp_path / script)])

    assert capsys.readouterr().out == "error: stopped at the 1-second deadline before the script started: nothing was executed\n"
    assert code == 1 and started == []
    assert time.monotonic() - began < 3


def test_unreadable_script_exits_1(monkeypatch, capsys):
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")

    assert gitlab_run.main(["--host", HOST, "/nonexistent/script.py"]) == 1
    assert "cannot read the script" in capsys.readouterr().out


def test_token_never_appears_in_output(run):
    code, out, _ = run(LIST_FAILED, http_error(401))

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

    code, out, _ = run(source, http_error(404), FakeResponse(b"0123456789"))

    assert code == 3
    assert out.splitlines()[0] == "0 5"
    assert "-- failed: projects/42/jobs/9/trace: HTTP 404" in out
    assert "-- cut short: projects/42/jobs/10/trace: kept the last 5 bytes of a longer log" in out


def serve_once(reply):
    """Answer one HTTP request on 127.0.0.1 with `reply`, then close the connection."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def answer():
        connection, _ = listener.accept()
        received = b""
        while b"\r\n\r\n" not in received:
            received += connection.recv(65536)
        connection.sendall(reply)
        connection.shutdown(socket.SHUT_WR)
        connection.close()
        listener.close()

    threading.Thread(target=answer, daemon=True).start()
    return listener.getsockname()[1]


@pytest.mark.parametrize("arrived, code, ledger", [
    (260000, 3, "-- ledger: 1 GET, 1 failed, 0 lists cut short, fetched 260.0 KB"),
    (1000000, 0, "-- ledger: 1 GET, 0 failed, 0 lists cut short, fetched 1000.0 KB"),
])
def test_a_job_log_cut_off_in_transit_is_not_a_complete_answer(run, arrived, code, ledger):
    head = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 1000000\r\nConnection: close\r\n\r\n"
    port = serve_once(head + b"line\n" * (arrived // 5))

    real_open = gitlab_ro._open

    def local_open(request, timeout):
        local = urllib.request.Request(request.full_url.replace(HOST, f"http://127.0.0.1:{port}"), method=request.get_method())
        return real_open(local, timeout)

    source = "from gitlab_ro import get_job_log\nprint('bytes', len(get_job_log(42, 9)))\n"
    exit_code, out, _ = run(source, opener=local_open)

    assert out.splitlines()[0] == f"bytes {arrived}"
    assert ledger in out
    assert exit_code == code
    assert ("-- failed: projects/42/jobs/9/trace: the reply stopped early, 260000 of 1000000 bytes arrived" in out) == (code == 3)


DEADLINE = "-- script error: stopped at the 1-second deadline: narrow the script or raise --max-seconds"


@pytest.mark.parametrize("sandbox", [False, pytest.param(True, marks=needs_sandbox)])
def test_a_script_that_never_returns_is_stopped_at_the_deadline(run, monkeypatch, sandbox):
    started = []
    real_popen = subprocess.Popen

    def popen(command, **kwargs):
        started.append(real_popen(command, **kwargs))
        return started[-1]

    monkeypatch.setattr(gitlab_run.subprocess, "Popen", popen)
    began = time.monotonic()

    code, out, _ = run("while True:\n    pass\n", args=["--max-seconds", "1"], sandbox=sandbox)

    assert out.splitlines() == ["-- ledger: 0 GET, 0 failed, 0 lists cut short, fetched 0 B, printed 0 B of 8.0 KB cap", DEADLINE]
    assert code == 1
    assert time.monotonic() - began < 5
    assert started[-1].returncode is not None, "the script's process is still running"


def serve_a_reply_that_never_finishes():
    """Answer one HTTP request on 127.0.0.1 one byte at a time, for as long as the other end listens."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def answer():
        connection, _ = listener.accept()
        received = b""
        while b"\r\n\r\n" not in received:
            received += connection.recv(65536)
        try:
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1000000\r\n\r\n")
            while True:
                connection.sendall(b" ")
                time.sleep(0.05)
        except OSError:
            pass
        finally:
            connection.close()
            listener.close()

    threading.Thread(target=answer, daemon=True).start()
    return listener.getsockname()[1]


def test_a_reply_that_never_finishes_is_stopped_at_the_deadline(run):
    port = serve_a_reply_that_never_finishes()
    real_open = gitlab_ro._open

    def local_open(request, timeout):
        local = urllib.request.Request(request.full_url.replace(HOST, f"http://127.0.0.1:{port}"), method=request.get_method())
        return real_open(local, timeout)

    began = time.monotonic()

    code, out, _ = run(LIST_FAILED, opener=local_open, args=["--max-seconds", "1"])

    assert out.splitlines() == ["-- ledger: 1 GET, 0 failed, 0 lists cut short, fetched 0 B, printed 0 B of 8.0 KB cap", DEADLINE]
    assert code == 1
    assert time.monotonic() - began < 5


@pytest.mark.parametrize("flag, value, reason", [
    ("--max-seconds", "0", "--max-seconds must be from 1 to 3600"),
    ("--max-seconds", "3601", "--max-seconds must be from 1 to 3600"),
    ("--max-seconds", "99999999999999999999", "--max-seconds must be from 1 to 3600"),
    ("--max-calls", "0", "--max-output and --max-calls must be at least 1"),
    ("--max-output", "0", "--max-output and --max-calls must be at least 1"),
])
def test_a_limit_out_of_range_is_bad_usage_and_nothing_runs(run, capsys, flag, value, reason):
    with pytest.raises(SystemExit) as stopped:
        run("print('ran')\n", args=[flag, value])

    captured = capsys.readouterr()
    assert stopped.value.code == 2
    assert captured.err.splitlines()[-1].endswith(f"error: {reason}")
    assert captured.out == ""


def test_without_a_sandbox_the_script_is_not_run(run, monkeypatch):
    def no_sandbox(arguments, readable):
        raise gitlab_sandbox.NoSandboxError("bwrap is not installed")

    started = []
    monkeypatch.setattr(gitlab_sandbox, "contained", no_sandbox)
    monkeypatch.setattr(gitlab_run.subprocess, "Popen", lambda *args, **kwargs: started.append(args))

    code, out, requests = run(LIST_FAILED, FakeResponse([{"id": 7, "ref": "main"}]), sandbox=True)

    assert out == "error: no OS sandbox to run the script in (bwrap is not installed): nothing was executed\n"
    assert code == 1
    assert started == [] and requests == []


def test_the_script_runs_with_exactly_the_command_the_sandbox_gave(run, monkeypatch):
    asked, started = [], []
    real_popen = subprocess.Popen

    def sandbox(arguments, readable):
        asked.append((list(arguments), list(readable)))
        return [sys.executable, "-B", *arguments]

    def popen(command, **kwargs):
        started.append(list(command))
        return real_popen(command, **kwargs)

    monkeypatch.setattr(gitlab_sandbox, "contained", sandbox)
    monkeypatch.setattr(gitlab_run.subprocess, "Popen", popen)

    code, out, _ = run(LIST_FAILED, FakeResponse([{"id": 7, "ref": "main"}]), sandbox=True)

    child = str(gitlab_run.CHILD)
    assert asked == [(["-I", child], [child])]
    assert len(started) == 1 and started[0][:-2] == [sys.executable, "-B", "-I", child]
    assert started[0][-1] == "27", "the script's CPU limit sits past the default deadline, so the deadline is reached first"
    assert out.splitlines()[0] == "7 main" and code == 0


def test_more_refusals_than_fit_are_counted_not_dropped(run):
    code, out, _ = run("".join(f"import os{n}\n" for n in range(12)))

    assert code == 1
    assert out.count("-- refused: line") == 10
    assert out.splitlines()[-1] == "-- refused: and 2 more"
