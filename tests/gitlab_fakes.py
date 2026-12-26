"""Stand-ins for GitLab, and a way past the script check, shared by the gitlab_* tests.

ESCAPE gives a script `find(name)`, which returns any name from the `os` module of its process.
"""
import http.server
import io
import json
import os
import threading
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


class Listener:
    """An HTTP server on 127.0.0.1 that gives every GET the same answer and records the path and token of each."""

    def __init__(self, status=200, headers=None, body=b"[]"):
        self.requests = []
        listener = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server's name
                listener.requests.append((self.path, self.headers.get("PRIVATE-TOKEN")))
                self.send_response(status)
                for name, value in {"Content-Length": str(len(body)), **(headers or {})}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


def _why_there_is_no_sandbox():
    try:
        gitlab_sandbox.contained(["-c", "pass"], [])
    except gitlab_sandbox.NoSandboxError as error:
        return str(error)
    return None


NO_SANDBOX = _why_there_is_no_sandbox()
SANDBOX_REQUIRED = os.environ.get("REQUIRE_SANDBOX") == "1"
needs_sandbox = pytest.mark.skipif(
    bool(NO_SANDBOX) and not SANDBOX_REQUIRED, reason=f"no working OS sandbox on this machine: {NO_SANDBOX}"
)
