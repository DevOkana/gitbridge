import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gitbridge.errors import ApiError
from gitbridge.http import ApiClient
from gitbridge.security import UrlPolicy


class FlakyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        server = self.server
        server.calls += 1
        status = server.responses.pop(0) if server.responses else 200
        body = b"{}"
        self.send_response(status)
        if status == 429:
            self.send_header("Retry-After", "2")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def flaky():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FlakyHandler)
    httpd.calls = 0
    httpd.responses = []
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def make_client(server, sleeps):
    return ApiClient(
        f"http://127.0.0.1:{server.server_port}",
        name="github",
        policy=UrlPolicy(hosts=frozenset({"127.0.0.1"}), allow_http_loopback=True),
        max_retries=3,
        sleep=sleeps.append,
    )


def test_retries_on_5xx_with_backoff(flaky):
    flaky.responses = [503, 502, 200]
    sleeps = []
    response = make_client(flaky, sleeps).get("/x")
    assert response.status == 200
    assert flaky.calls == 3
    assert len(sleeps) == 2


def test_honors_retry_after(flaky):
    flaky.responses = [429, 200]
    sleeps = []
    make_client(flaky, sleeps).get("/x")
    assert sleeps == [2.0]


def test_permission_error_is_not_retried(flaky):
    flaky.responses = [403, 200]
    sleeps = []
    with pytest.raises(ApiError) as info:
        make_client(flaky, sleeps).get("/x")
    assert info.value.status == 403
    assert sleeps == []
    assert flaky.calls == 1


def test_exhausted_retries_raise(flaky):
    flaky.responses = [503, 503, 503, 503]
    sleeps = []
    with pytest.raises(ApiError):
        make_client(flaky, sleeps).get("/x")
    assert flaky.calls == 4
