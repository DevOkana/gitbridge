import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gitbridge.errors import SecurityError
from gitbridge.github import GitHubClient
from gitbridge.http import ApiClient, READ_ONLY_METHODS
from gitbridge.security import Secret, UrlPolicy


class RecordingHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _record(self):
        self.server.requests.append((self.command, self.path, dict(self.headers)))
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = _record
    do_HEAD = _record
    do_POST = _record
    do_PATCH = _record
    do_PUT = _record
    do_DELETE = _record

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
    httpd.requests = []
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def test_mutating_methods_blocked_before_send(server):
    policy = UrlPolicy(hosts=frozenset({"127.0.0.1"}), allow_http_loopback=True)
    client = ApiClient(
        f"http://127.0.0.1:{server.server_port}",
        name="github",
        policy=policy,
        token=Secret("x"),
        allowed_methods=READ_ONLY_METHODS,
    )
    for method in ("POST", "PATCH", "PUT", "DELETE"):
        with pytest.raises(SecurityError):
            client.request(method, "/repos/o/r/issues")
    with pytest.raises(SecurityError):
        client.post("/graphql", json_body={"query": "mutation { deleteRepository }"})
    assert server.requests == []
    client.get("/repos/o/r")
    assert [r[0] for r in server.requests] == ["GET"]


def test_github_client_has_no_write_surface(server):
    policy = UrlPolicy(hosts=frozenset({"127.0.0.1"}), allow_http_loopback=True)
    client = GitHubClient(
        f"http://127.0.0.1:{server.server_port}", Secret("t"), policy=policy
    )
    assert client.api.allowed_methods == frozenset({"GET", "HEAD"})
    for name in ("post", "patch", "put", "delete"):
        assert not hasattr(client, name)
    with pytest.raises(SecurityError):
        client.api.post("/graphql", json_body={"query": "mutation { x }"})
    assert server.requests == []


def test_authorization_header_present_on_get(server):
    policy = UrlPolicy(hosts=frozenset({"127.0.0.1"}), allow_http_loopback=True)
    client = GitHubClient(
        f"http://127.0.0.1:{server.server_port}", Secret("supersecret"), policy=policy
    )
    client.get_authenticated_user()
    method, path, headers = server.requests[0]
    assert method == "GET"
    assert headers.get("Authorization") == "Bearer supersecret"
