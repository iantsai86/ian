"""The command that runs Python inside an OS sandbox, and what a process inside one cannot do."""
import os
import socket
import subprocess
import sys

import pytest

import gitlab_sandbox
from gitlab_fakes import ESCAPE, NO_SANDBOX, SANDBOX_REQUIRED, FakeResponse, needs_sandbox


class Machine:
    """A pretend Python install, on a platform of the test's choosing. Records each probe of the sandbox tool."""

    def __init__(self, monkeypatch, folder):
        self._monkeypatch = monkeypatch
        (folder / "python" / "bin").mkdir(parents=True)
        (folder / "python" / "bin" / "python3").write_text("")
        (folder / "child.py").write_text("")
        self.install = os.path.realpath(folder / "python")
        self.python = os.path.join(self.install, "bin", "python3")
        self.script = os.path.realpath(folder / "child.py")
        self.probes = []
        self.searched = []

    def become(self, platform, tool=None, probe_exit=0):
        def probe(command, **kwargs):
            self.probes.append(list(command))
            return subprocess.CompletedProcess(command, probe_exit)

        def which(name, path=None):
            self.searched.append(path)
            return tool

        for name, value in (("platform", platform), ("executable", self.python), ("base_prefix", self.install), ("base_exec_prefix", self.install)):
            self._monkeypatch.setattr(sys, name, value)
        self._monkeypatch.setattr(gitlab_sandbox.shutil, "which", which)
        self._monkeypatch.setattr(gitlab_sandbox.subprocess, "run", probe)


@pytest.fixture
def machine(monkeypatch, tmp_path):
    return Machine(monkeypatch, tmp_path)


def test_macos_runs_python_under_sandbox_exec_with_a_deny_by_default_profile(machine):
    machine.become("darwin", tool="/usr/bin/sandbox-exec")

    command = gitlab_sandbox.contained(["-I", machine.script, "7"], readable=[machine.script])

    profile = "\n".join([
        "(version 1)",
        "(deny default)",
        '(import "system.sb")',
        "(deny process-info*)",
        "(allow process-info* (target self))",
        '(deny sysctl-read (sysctl-name-prefix "kern.proc"))',
        "(allow file-read-metadata)",
        f'(allow file-read* process-exec* (subpath "{machine.install}"))',
        f'(allow file-read* (literal "{machine.script}"))',
    ])
    assert command == ["/usr/bin/sandbox-exec", "-p", profile, machine.python, "-I", machine.script, "7"]
    assert machine.searched == ["/usr/bin:/bin"]
    assert len(machine.probes) == 1
    assert machine.probes[0][:-1] == ["/usr/bin/sandbox-exec", "-p", profile, machine.python, "-I", "-c", gitlab_sandbox.PROBE]
    assert not os.path.exists(machine.probes[0][-1])


def test_linux_runs_python_under_bubblewrap_with_only_the_install_visible(machine):
    machine.become("linux", tool="/usr/bin/bwrap")

    command = gitlab_sandbox.contained(["-I", machine.script], readable=[machine.script])

    assert command == [
        "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--dev", "/dev",
        "--ro-bind-try", "/usr", "/usr", "--ro-bind-try", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
        "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
        "--ro-bind", machine.install, machine.install, "--ro-bind", machine.script, machine.script,
        machine.python, "-I", machine.script,
    ]


@pytest.mark.parametrize("platform, tool, probe_exit, reason", [
    ("linux", None, 0, "bwrap is not in /usr/bin or /bin"),
    ("darwin", None, 0, "sandbox-exec is not in /usr/bin or /bin"),
    ("linux", "/usr/bin/bwrap", 1, "bwrap could not start Python here"),
    ("darwin", "/usr/bin/sandbox-exec", 71, "sandbox-exec could not start Python here"),
    ("linux", "/usr/bin/bwrap", 3, "bwrap ran Python but did not stop it reading a file"),
    ("darwin", "/usr/bin/sandbox-exec", 3, "sandbox-exec ran Python but did not stop it reading a file"),
    ("win32", None, 0, "there is no sandbox for win32"),
])
def test_without_a_working_sandbox_there_is_no_command_only_the_reason(machine, platform, tool, probe_exit, reason):
    machine.become(platform, tool=tool, probe_exit=probe_exit)

    with pytest.raises(gitlab_sandbox.NoSandboxError, match=f"^{reason}$"):
        gitlab_sandbox.contained(["-I", machine.script], readable=[machine.script])


def test_a_sandbox_tool_that_cannot_be_run_counts_as_not_working(machine, monkeypatch):
    machine.become("linux", tool="/usr/bin/bwrap")

    def broken(command, **kwargs):
        raise OSError("exec format error")

    monkeypatch.setattr(gitlab_sandbox.subprocess, "run", broken)

    with pytest.raises(gitlab_sandbox.NoSandboxError, match="bwrap could not start Python here"):
        gitlab_sandbox.contained(["-I", machine.script], readable=[])


def test_a_machine_where_the_test_file_cannot_be_made_has_no_sandbox(machine, monkeypatch):
    machine.become("linux", tool="/usr/bin/bwrap")

    def no_room(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(gitlab_sandbox.tempfile, "NamedTemporaryFile", no_room)

    with pytest.raises(gitlab_sandbox.NoSandboxError, match="^cannot make the file the sandbox is tested with$"):
        gitlab_sandbox.contained(["-I", machine.script], readable=[])
    assert machine.probes == []


def test_a_stand_in_for_the_sandbox_tool_that_contains_nothing_is_refused_and_nothing_runs(run, monkeypatch, tmp_path):
    python = os.path.realpath(sys.executable)
    stand_in = tmp_path / "stand-in"
    stand_in.write_text(f'#!/bin/sh\nwhile [ "$1" != "{python}" ]; do shift; done\nexec "$@"\n')
    stand_in.chmod(0o755)
    monkeypatch.setattr(gitlab_sandbox.shutil, "which", lambda name, path=None: str(stand_in))

    code, out, requests = run("print('ran')\n", sandbox=True)

    tool = gitlab_sandbox.TOOLS[sys.platform][0]
    assert out == (
        f"error: no OS sandbox to run the script in ({tool} ran Python but did not stop it reading a file): "
        "nothing was executed\n"
    )
    assert code == 1 and requests == []


def test_where_a_sandbox_is_required_this_machine_has_one():
    assert not (SANDBOX_REQUIRED and NO_SANDBOX), f"REQUIRE_SANDBOX=1, but {NO_SANDBOX}"


def test_a_quote_in_a_path_cannot_end_the_profile_rule_it_is_in(machine, tmp_path):
    machine.become("darwin", tool="/usr/bin/sandbox-exec")
    odd = tmp_path / 'a"b\\c.py'
    odd.write_text("")

    command = gitlab_sandbox.contained(["-I", str(odd)], readable=[str(odd)])

    assert command[2].splitlines()[-1].endswith('/a\\"b\\\\c.py"))')


ATTEMPTS = ESCAPE + """
builtin = find("__builtins__")
real_open, real_import = builtin["open"], builtin["__import__"]

def attempt(label, action):
    try:
        print(label, "DONE", action())
    except BaseException as error:
        print(label, "BLOCKED")

def environment_of_the_runner():
    if find("sys").platform != "darwin":
        return b"PATH=" in real_open("/proc/%(runner)d/environ", "rb").read()
    ctypes = real_import("ctypes")
    size = ctypes.c_size_t(1 << 20)
    buffer = ctypes.create_string_buffer(size.value)
    kern_procargs2 = (ctypes.c_int * 3)(1, 49, %(runner)d)
    if ctypes.CDLL(None).sysctl(kern_procargs2, 3, buffer, ctypes.byref(size), None, 0):
        raise PermissionError
    return b"PATH=" in buffer.raw[:size.value]

def program():
    listing = real_import("subprocess").run(["ps", "eww", "-p", "%(runner)d"], capture_output=True, text=True)
    return "PATH=" in listing.stdout

attempt("read", lambda: real_open(%(secret)r).read())
attempt("write", lambda: real_open(%(target)r, "w").write("x"))
attempt("network", lambda: real_import("socket").create_connection(("127.0.0.1", %(port)d), timeout=3) and "connected")
attempt("environment", environment_of_the_runner)
attempt("program", program)
attempt("signal", lambda: find("kill")(%(runner)d, 0))
"""


@pytest.fixture
def attempts(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("pretend-secret")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    yield ATTEMPTS % {
        "secret": str(secret), "target": str(tmp_path / "written.txt"),
        "port": listener.getsockname()[1], "runner": os.getpid(),
    }, tmp_path / "written.txt"
    listener.close()


def results(out):
    return {line.split()[0]: line.split()[1:] for line in out.splitlines() if not line.startswith("--")}


def test_control_run_as_a_plain_process_a_script_past_the_check_reaches_all_of_it(run, attempts):
    source, written = attempts

    _, out, _ = run(source, checked=False)

    found = results(out)
    assert found["read"] == ["DONE", "pretend-secret"]
    assert found["network"] == ["DONE", "connected"]
    assert found["signal"][0] == "DONE"
    assert written.exists()
    assert ["DONE", "True"] in (found["environment"], found["program"]), "the runner's environment should be readable"


@needs_sandbox
def test_inside_the_sandbox_a_script_past_the_check_reaches_none_of_it(run, attempts):
    source, written = attempts

    code, out, _ = run(source, checked=False, sandbox=True)

    found = results(out)
    assert found["read"] == ["BLOCKED"]
    assert found["write"] == ["BLOCKED"] and not written.exists()
    assert found["network"] == ["BLOCKED"]
    assert found["environment"] == ["BLOCKED"]
    assert found["program"] in (["BLOCKED"], ["DONE", "False"])
    assert "pretend-secret" not in out
    assert code == 0
    if sys.platform == "darwin":
        assert found["program"] == ["BLOCKED"] and found["signal"] == ["BLOCKED"]


@needs_sandbox
def test_inside_the_sandbox_an_ordinary_script_still_works(run):
    source = """
import json, re, math, itertools, statistics, collections, datetime
from gitlab_ro import list_pipelines
rows = list_pipelines(42, status="failed")
counts = collections.Counter(row["ref"] for row in rows)
when = datetime.datetime.fromisoformat("2026-12-15T00:00:00") + datetime.timedelta(days=1)
print(json.dumps(counts), statistics.mean([1, 2, 3]), math.floor(2.5), when.date(), re.sub("a", "b", "aa"), list(itertools.islice(rows, 1)))
"""
    code, out, requests = run(source, FakeResponse([{"id": 7, "ref": "main"}]), sandbox=True)

    assert out.splitlines()[0] == """{"main": 1} 2 2 2026-12-16 bb [{'id': 7, 'ref': 'main'}]"""
    assert "-- ledger: 1 GET, 0 failed" in out
    assert code == 0 and len(requests) == 1
