"""Security primitives shared by every subsystem.

Rules encoded here:

* Only allowlisted hosts/schemes may be contacted.
* GitHub is read-only: the HTTP layer refuses any non-GET/HEAD method.
* Secrets are wrapped so ``repr``/logs can never leak them.
* Git subprocesses never use a shell and always get a controlled environment.
"""

from __future__ import annotations

import os
import re
import stat
import urllib.parse
from dataclasses import dataclass

from .errors import ConfigError, SecurityError

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class Secret:
    """A string that must never be printed or logged."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        if not value:
            raise SecurityError("empty secret")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return "Secret(***)"

    __str__ = __repr__

    def __bool__(self) -> bool:
        return bool(self._value)


def read_secret_file(path: str, *, required: bool = True, max_bytes: int = 8192) -> Secret | None:
    """Read a token file, enforcing 0600-style permissions.

    Group/other permissions are rejected: a token readable by other users is a
    configuration error.  ``GITBRIDGE_ALLOW_INSECURE_SECRET_PERMS=1`` exists only
    for disposable test environments.
    """
    if not path:
        if required:
            raise ConfigError("token file path is empty")
        return None
    try:
        st = os.stat(path)
    except FileNotFoundError:
        if required:
            raise ConfigError(f"token file not found: {path}")
        return None
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"token file is not a regular file: {path}")
    if os.environ.get("GITBRIDGE_ALLOW_INSECURE_SECRET_PERMS") != "1":
        bad = st.st_mode & 0o077
        if bad:
            raise ConfigError(
                f"token file {path} has insecure permissions {oct(st.st_mode & 0o777)}; expected 0600"
            )
    with open(path, "rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ConfigError(f"token file too large: {path}")
    value = raw.decode("utf-8", "strict").strip()
    if not value:
        raise ConfigError(f"token file is empty: {path}")
    return Secret(value)


def redact(value: str | None, secrets: list[str] | None = None) -> str:
    """Redact known secrets plus anything that looks like a token."""
    text = value or ""
    for secret in secrets or []:
        if secret:
            text = text.replace(secret, "***")
    # GitHub tokens and generic bearer values.
    text = re.sub(r"\b(gh[pousr]_[A-Za-z0-9]{20,})\b", "***", text)
    text = re.sub(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b", "***", text)
    text = re.sub(
        r"(?i)(Authorization:\s*)(?:(?:Bearer|token|Basic)\s+)?[^\s\"',]+", r"\1***", text
    )
    text = re.sub(r"(?i)(token\s+)[A-Za-z0-9_\-]{20,}", r"\1***", text)
    return text


@dataclass(frozen=True)
class UrlPolicy:
    """Allowlist for outbound HTTP(S) and Git transports."""

    hosts: frozenset[str]
    allow_http_loopback: bool = False
    allow_file: bool = False

    def validate_http(self, url: str) -> urllib.parse.ParseResult:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("https", "http"):
            raise SecurityError(f"unsupported URL scheme: {parsed.scheme!r}")
        if parsed.username or parsed.password:
            raise SecurityError("credentials must not be embedded in URLs")
        host = (parsed.hostname or "").lower()
        if host not in self.hosts:
            raise SecurityError(f"host not allowlisted: {host!r}")
        if parsed.scheme == "http" and not (self.allow_http_loopback and host in LOOPBACK_HOSTS):
            raise SecurityError("plain HTTP is only allowed for loopback test instances")
        return parsed

    def validate_git_remote(self, url: str) -> urllib.parse.ParseResult | None:
        """Validate a Git remote URL. Returns parsed result for http(s), None for file."""
        if url.startswith("file://") or url.startswith("/"):
            if not self.allow_file:
                raise SecurityError("local file Git remotes are not allowed")
            return None
        parsed = self.validate_http(url)
        if parsed.path.endswith(".git") is False and not parsed.path.endswith("/"):
            # Git accepts either form; no restriction needed beyond host/scheme.
            pass
        return parsed


def is_loopback(host: str) -> bool:
    return host.lower() in LOOPBACK_HOSTS


def ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    st = os.stat(path)
    if st.st_mode & 0o077:
        os.chmod(path, 0o700)


def safe_ref_component(name: str) -> None:
    """Reject obviously dangerous ref names before they reach git."""
    if not name or name.startswith("-") or "\x00" in name or "\n" in name:
        raise SecurityError(f"unsafe ref name: {name!r}")
