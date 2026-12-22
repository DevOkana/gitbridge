"""Typed errors used across GitBridge.

Every error carries a machine-readable ``code`` so the CLI and the reports can
classify failures without parsing messages.  Messages must never contain
tokens or private payload content.
"""

from __future__ import annotations


class GitBridgeError(Exception):
    code = "gitbridge_error"

    def __init__(self, message: str, *, code: str | None = None, detail: dict | None = None):
        super().__init__(message)
        if code:
            self.code = code
        self.detail = detail or {}


class ConfigError(GitBridgeError):
    code = "config_error"


class SecurityError(GitBridgeError):
    code = "security_error"


class ApiError(GitBridgeError):
    code = "api_error"

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        url: str | None = None,
        retryable: bool = False,
        headers: dict | None = None,
        code: str | None = None,
    ):
        super().__init__(message, code=code)
        self.status = status
        self.url = url
        self.retryable = retryable
        self.headers = headers or {}


def is_systemic(exc: BaseException) -> bool:
    """True when the failure affects the whole service, not one object.

    Streams stop on these (outage, bad token, exhausted budget) and carry on
    with the remaining objects for anything else.
    """
    return isinstance(exc, ApiError) and (exc.retryable or exc.status is None or exc.status == 401)


class GitError(GitBridgeError):
    code = "git_error"

    def __init__(self, message: str, *, args: list[str] | None = None, stderr: str = ""):
        super().__init__(message, code="git_error")
        self.args_ = args or []
        self.stderr = stderr


class ConflictError(GitBridgeError):
    code = "conflict"


class StateError(GitBridgeError):
    code = "state_error"
