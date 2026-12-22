"""TLS must be verified; a wrong CA fails closed."""

import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gitbridge.errors import ApiError
from gitbridge.http import ApiClient
from gitbridge.security import UrlPolicy


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        body = b'{"version":"test"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def make_cert(directory, name: str) -> tuple[str, str]:
    key = directory / f"{name}.key"
    cert = directory / f"{name}.crt"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    return str(cert), str(key)


@pytest.fixture
def https_server(tmp_path):
    cert, key = make_cert(tmp_path, "server")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd, cert
    httpd.shutdown()
    httpd.server_close()


def client(server, ca_file="") -> ApiClient:
    return ApiClient(
        f"https://127.0.0.1:{server.server_port}",
        name="forgejo",
        policy=UrlPolicy(hosts=frozenset({"127.0.0.1"})),
        ca_file=ca_file,
        max_retries=0,
    )


def test_correct_ca_succeeds(https_server):
    server, cert = https_server
    assert client(server, cert).get("/api/v1/version").json() == {"version": "test"}


def test_system_trust_does_not_accept_private_cert(https_server):
    server, _ = https_server
    with pytest.raises(ApiError):
        client(server).get("/api/v1/version")


def test_wrong_ca_fails_closed(https_server, tmp_path):
    server, _ = https_server
    other_cert, _ = make_cert(tmp_path, "other")
    with pytest.raises(ApiError):
        client(server, other_cert).get("/api/v1/version")
