import pwd
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for folder in ("scripts", "hooks"):
    sys.path.insert(0, str(ROOT / folder))


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    """The home folder the system has on record for the user, for the length of one test.

    Its list of allowed GitLab hosts holds the host the tests read from, and nothing else.
    """
    from gitlab_fakes import HOST

    folder = tmp_path / "home"
    (folder / ".config" / "ian").mkdir(parents=True)
    (folder / ".config" / "ian" / "gitlab_hosts").write_text(HOST + "\n", encoding="utf-8")
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_dir=str(folder)))
    return folder


@pytest.fixture
def run(monkeypatch, tmp_path, capsys):
    """Run a script through gitlab_run.main. Gives the exit code, the output, and the requests the fake got.

    GitLab is faked: each request takes the next of `replies`. When `opener` is given, requests go to
    it and the fake gets none.
    `checked=False` turns the script check off. Unless `sandbox=True`, the OS sandbox is replaced by
    the plain command, so that a result does not depend on the machine the tests run on.
    """
    import gitlab_ro
    import gitlab_run
    import gitlab_sandbox
    from gitlab_fakes import HOST, FakeGitLab

    def go(source, *replies, args=(), token="test-token", opener=None, checked=True, sandbox=False):
        fake = FakeGitLab(replies)
        monkeypatch.setattr(gitlab_ro, "_open", opener or fake)
        if not checked:
            monkeypatch.setattr(gitlab_run, "check_script", lambda source: [])
        if not sandbox:
            monkeypatch.setattr(gitlab_sandbox, "contained", lambda arguments, readable: [sys.executable, *arguments])
        monkeypatch.setenv("GITLAB_TOKEN", token)
        script = tmp_path / "script.py"
        script.write_text(source, encoding="utf-8")
        code = gitlab_run.main(["--host", HOST, *args, str(script)])
        return code, capsys.readouterr().out, fake.requests

    return go
