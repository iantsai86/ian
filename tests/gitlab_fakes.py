"""Stand-ins for GitLab, and a way past the script check, shared by the gitlab_* tests.

ESCAPE gives a script `find(name)`, which returns any name from the `os` module of its process.
"""
import io
import json
import urllib.error

import pytest

import gitlab_sandbox

HOST = "https://gitlab.example.com"
ESCAPE = """
def find(name):
    for cls in ().__class__.__base__.__subclasses__():
        if cls.__name__ == "_wrap_close":
            return cls.__init__.__globals__[name]
"""


class FakeResponse:
    """One reply from the one network call: a body, its headers, or an error while reading."""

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
    """Stands in for the one network call. Records each request and answers it with the next reply."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def http_error(code):
    return urllib.error.HTTPError(HOST, code, "error", {}, None)


def _sandbox_works_here():
    try:
        gitlab_sandbox.contained(["-c", "pass"], [])
    except gitlab_sandbox.NoSandboxError:
        return False
    return True


needs_sandbox = pytest.mark.skipif(not _sandbox_works_here(), reason="no working OS sandbox on this machine")
