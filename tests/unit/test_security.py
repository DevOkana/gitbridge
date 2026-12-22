import pytest

from gitbridge.errors import SecurityError
from gitbridge.security import Secret, UrlPolicy, redact


def policy(**kwargs):
    return UrlPolicy(hosts=frozenset({"api.github.com", "forgejo.example.lan"}), **kwargs)


def test_https_allowlisted_host():
    parsed = policy().validate_http("https://api.github.com/repos/x/y")
    assert parsed.hostname == "api.github.com"


def test_unknown_host_rejected():
    with pytest.raises(SecurityError):
        policy().validate_http("https://evil.example.com/")


def test_http_rejected_for_remote_host():
    with pytest.raises(SecurityError):
        policy().validate_http("http://api.github.com/")


def test_http_loopback_requires_flag():
    p = UrlPolicy(hosts=frozenset({"127.0.0.1"}))
    with pytest.raises(SecurityError):
        p.validate_http("http://127.0.0.1:8000/")
    p = UrlPolicy(hosts=frozenset({"127.0.0.1"}), allow_http_loopback=True)
    assert p.validate_http("http://127.0.0.1:8000/").hostname == "127.0.0.1"


def test_embedded_credentials_rejected():
    with pytest.raises(SecurityError):
        policy().validate_http("https://user:pass@api.github.com/")


def test_file_remote_requires_explicit_allow():
    with pytest.raises(SecurityError):
        policy().validate_git_remote("file:///tmp/repo.git")
    assert UrlPolicy(hosts=frozenset(), allow_file=True).validate_git_remote("file:///tmp/repo.git") is None


def test_unsupported_scheme_rejected():
    with pytest.raises(SecurityError):
        policy().validate_git_remote("ssh://github.com/org/repo.git")
    with pytest.raises(SecurityError):
        policy().validate_git_remote("ext::sh -c evil")


def test_redaction():
    token = "ghp_" + "a" * 36
    text = f"Authorization: Bearer {token} and github_pat_{'b' * 30}"
    cleaned = redact(text)
    assert token not in cleaned
    assert "github_pat_bbbb" not in cleaned
    assert redact("x", [token]) == "x"


def test_secret_repr_hides_value():
    secret = Secret("super-secret")
    assert "super-secret" not in repr(secret)
    assert "super-secret" not in str(secret)
    assert secret.reveal() == "super-secret"
