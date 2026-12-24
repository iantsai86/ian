"""The script runs in its own process. These tests turn the script check off and show
what a script that got past it still cannot reach."""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import gitlab_run
from gitlab_fakes import ESCAPE, HOST, FakeResponse, needs_sandbox


@pytest.fixture
def run_unchecked(run):
    return lambda source, *replies: run(ESCAPE + source, *replies, checked=False)


def test_the_script_process_has_no_token_and_none_of_the_callers_environment(run_unchecked):
    source = 'environ = find("environ")\nprint("TOKEN", str(environ.get("GITLAB_TOKEN"))[::-1], "HOME" in environ)\n'

    code, out, _ = run_unchecked(source)

    assert out.splitlines()[0] == "TOKEN enoN False"
    assert code == 0


def test_the_script_cannot_reach_the_ledger_or_the_allowlist(run_unchecked):
    source = """
from gitlab_ro import list_pipelines
rows = list_pipelines(42)
library = find("sys").modules.get("gitlab_ro")
if library:
    library._LEDGER.calls = 0
    library.ALLOWED_PATHS = ()
print(len(rows), library)
"""
    code, out, requests = run_unchecked(source, FakeResponse([{"id": 1}]))

    assert out.splitlines()[0] == "1 None"
    assert "-- ledger: 1 GET, 0 failed" in out
    assert len(requests) == 1


def test_a_forged_request_for_anything_but_a_read_function_is_refused_and_recorded(run_unchecked):
    source = """
sys = find("sys")
sys.__stdout__.buffer.write(b'{"call": "_get", "args": ["projects/1/variables"], "kwargs": {}}\\n')
sys.__stdout__.buffer.flush()
print(sys.__stdin__.buffer.readline().decode())
"""
    code, out, requests = run_unchecked(source)

    assert "not a read function" in out
    assert "-- ledger: 0 GET, 1 failed" in out
    assert requests == []
    assert code == 3


def test_a_script_process_that_dies_is_an_error_with_a_ledger(run_unchecked):
    code, out, _ = run_unchecked('print("before")\nfind("_exit")(7)\n')

    assert code == 1
    assert "-- ledger: 0 GET" in out
    assert "-- script error: the script's process ended early (exit code 7)" in out


def test_a_request_the_runner_cannot_parse_is_an_error_with_a_ledger(run_unchecked):
    source = """
sys = find("sys")
sys.__stdout__.buffer.write(b"[" * 100000 + b"\\\\n")
sys.__stdout__.buffer.flush()
"""
    code, out, requests = run_unchecked(source)

    assert code == 1
    assert "-- ledger: 0 GET" in out
    assert "-- script error: the script's process ended early" in out
    assert requests == []


def wait_until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return condition()


def children_of(pid):
    """The script's process under `pid`. The sandbox's trial run of Python is a child too, and is not one of these."""
    found = subprocess.run(["pgrep", "-P", str(pid), "-f", "gitlab_child.py"], capture_output=True, text=True, check=False)
    return [int(one) for one in found.stdout.split()]


def is_running(pid):
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout.strip()
    return bool(state) and not state.startswith("Z")


SCRIPTS = str(Path(gitlab_run.__file__).parent)
WITH_THE_HOME_OF_THE_TEST = (
    "import os, pwd, sys, types, gitlab_run, gitlab_sandbox; "
    "pwd.getpwuid = lambda uid: types.SimpleNamespace(pw_dir=os.environ['HOME_OF_THE_TEST']); "
)
WITHOUT_A_SANDBOX = "gitlab_sandbox.contained = lambda arguments, readable: [sys.executable, *arguments]; "
RUN = "sys.exit(gitlab_run.main(sys.argv[1:]))"
RUNNERS = {
    "plain process": [sys.executable, "-c", WITH_THE_HOME_OF_THE_TEST + WITHOUT_A_SANDBOX + RUN],
    "sandbox": [sys.executable, "-c", WITH_THE_HOME_OF_THE_TEST + RUN],
}


BUSY = {
    "a loop": "count = 0\nwhile True:\n    count += 1\n",
    "one long call that never lets another thread run": "sum(range(10 ** 13))\n",
}


@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT", "SIGKILL"])
@pytest.mark.parametrize("busy_in", list(BUSY))
@pytest.mark.parametrize("runs_in", ["plain process", pytest.param("sandbox", marks=needs_sandbox)])
def test_a_runner_that_is_stopped_does_not_leave_the_script_process_running(tmp_path, home, runs_in, busy_in, name):
    script = tmp_path / "spin.py"
    script.write_text(BUSY[busy_in], encoding="utf-8")
    runner = subprocess.Popen(
        [*RUNNERS[runs_in], "--host", HOST, "--max-seconds", "3", str(script)],
        env={"PATH": "/usr/bin:/bin", "GITLAB_TOKEN": "test-token", "PYTHONPATH": SCRIPTS, "HOME_OF_THE_TEST": str(home)},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    child = None
    try:
        assert wait_until(lambda: children_of(runner.pid)), "the runner never started the script's process"
        child = children_of(runner.pid)[0]
        time.sleep(1)  # until the script is running: a process that is still starting exits by itself, whatever it was about to run
        runner.send_signal(getattr(signal, name))
        runner.wait(timeout=10)

        assert wait_until(lambda: not is_running(child)), f"the script's process {child} outlived a runner stopped by {name}"
    finally:
        for pid in (runner.pid, child):
            try:
                if pid:
                    os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
