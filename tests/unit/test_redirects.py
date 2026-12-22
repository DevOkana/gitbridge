import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gitbridge.errors import ApiError
from gitbridge.http import ApiClient
from gitbridge.security import Secret, UrlPolicy


class TargetHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers)))
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class RedirectHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", self.server.target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def make_server(handler, **attrs):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.requests = []
    for key, value in attrs.items():
        setattr(httpd, key, value)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


@pytest.fixture
def servers():
    target = make_server(TargetHandler)
    redirect = make_server(RedirectHandler, target=f"http://localhost:{target.server_port}/secret")
    yield redirect, target
    redirect.shutdown(); redirect.server_close()
    target.shutdown(); target.server_close()


def test_cross_host_redirect_blocked_without_leak(servers):
    redirect, target = servers
    policy = UrlPolicy(hosts=frozenset({"127.0.0.1"}), allow_http_loopback=True)
    client = ApiClient(
        f"http://127.0.0.1:{redirect.server_port}", name="github", policy=policy,
        token=Secret("tok"),
    )
    with pytest.raises(ApiError, match="redirect blocked"):
        client.get("/start")
    assert target.requests == []


def test_cross_host_redirect_strips_authorization(servers):
    redirect, target = servers
    policy = UrlPolicy(hosts=frozenset({"127.0.0.1", "localhost"}), allow_http_loopback=True)
    client = ApiClient(
        f"http://127.0.0.1:{redirect.server_port}", name="github", policy=policy,
        token=Secret("tok"),
    )
    response = client.get("/start")
    assert response.status == 200
    assert len(target.requests) == 1
    _, headers = target.requests[0]
    assert "Authorization" not in headers


def test_redirect_to_non_allowlisted_host_blocked():
    target = make_server(TargetHandler)
    redirect = make_server(RedirectHandler, target=f"http://evil.invalid:{target.server_port}/x")
    try:
        policy = UrlPolicy(hosts=frozenset({"127.0.0.1"}), allow_http_loopback=True)
        client = ApiClient(
            f"http://127.0.0.1:{redirect.server_port}", name="github", policy=policy,
            token=Secret("tok"),
        )
        with pytest.raises(ApiError, match="redirect blocked"):
            client.get("/start")
        assert target.requests == []
    finally:
        redirect.shutdown(); redirect.server_close()
        target.shutdown(); target.server_close()
