"""Read-only environment diagnostics ("gitbridge doctor")."""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Callable

from .errors import GitBridgeError
from .runtime import Runtime

REQUIRED_FORGEJO_PATHS = {
    "/repos/{owner}/{repo}/pulls": ["get", "post"],
    "/repos/{owner}/{repo}/pulls/{index}": ["get", "patch"],
    "/repos/{owner}/{repo}/issues": ["get", "post"],
    "/repos/{owner}/{repo}/issues/{index}/comments": ["get", "post"],
    "/repos/migrate": ["post"],
    "/repos/{owner}/{repo}/branch_protections": ["get", "post"],
    "/repos/{owner}/{repo}/push_mirrors": ["get"],
}

WRITE_SCOPES = {
    "repo", "public_repo", "workflow", "admin:org", "write:org", "admin:repo_hook",
    "write:repo_hook", "admin:public_key", "delete_repo", "gist", "admin:gpg_key",
}


def _check(checks: list[dict[str, Any]], name: str, status: str, detail: str) -> None:
    checks.append({"name": name, "status": status, "detail": detail})


def run_doctor(rt: Runtime) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    config = rt.config

    if config.forgejo.ca_file:
        if os.path.isfile(config.forgejo.ca_file) and os.access(config.forgejo.ca_file, os.R_OK):
            _check(checks, "ca_file", "pass", "configured CA file is readable")
        else:
            _check(checks, "ca_file", "fail", "configured CA file is missing or unreadable")
    else:
        _check(checks, "ca_file", "warn", "no CA file configured; using system trust store")

    # GitHub -------------------------------------------------------------
    try:
        response = rt.github.get_authenticated_user_response()
        user = response.json()
        _check(checks, "github.auth", "pass", f"authenticated as {user.get('login')}")
        scopes = response.header("x-oauth-scopes")
        if scopes:
            granted = {s.strip() for s in scopes.split(",") if s.strip()}
            dangerous = sorted(granted & WRITE_SCOPES) + sorted(
                s for s in granted if s.startswith("write:") and s not in WRITE_SCOPES
            )
            if dangerous:
                _check(
                    checks, "github.token_scope", "fail",
                    f"classic token has write-capable scopes: {', '.join(dangerous)}; "
                    "GitBridge requires a read-only fine-grained PAT",
                )
            else:
                _check(checks, "github.token_scope", "pass", f"scopes: {', '.join(sorted(granted))}")
        else:
            _check(
                checks, "github.token_scope", "warn",
                "no x-oauth-scopes header (fine-grained token); verify manually that only "
                "Metadata/Contents/Issues/Pull requests (read) are granted",
            )
        rate = rt.github.get_rate_limit().get("resources", {}).get("core", {})
        _check(
            checks, "github.rate_limit", "pass",
            f"remaining={rate.get('remaining')} limit={rate.get('limit')}",
        )
    except GitBridgeError as exc:
        _check(checks, "github.auth", "fail", str(exc))
    except Exception as exc:  # noqa: BLE001
        _check(checks, "github.auth", "fail", f"{type(exc).__name__}: {exc}")

    try:
        kind = rt.github.account_type(config.github.organization)
        next(rt.github.iter_owner_repos(config.github.organization), None)
        _check(checks, "github.org", "pass", f"{kind.lower()} {config.github.organization} reachable")
    except Exception as exc:  # noqa: BLE001
        _check(checks, "github.org", "fail", f"account not reachable: {type(exc).__name__}")

    # Forgejo ------------------------------------------------------------
    try:
        version = rt.forgejo.version()
        _check(checks, "forgejo.version", "pass", f"Forgejo {version.get('version')}")
        user = rt.forgejo.get_authenticated_user()
        _check(checks, "forgejo.auth", "pass", f"authenticated as {user.get('login')}")
        kind = rt.forgejo.check_owner(config.forgejo.organization)
        _check(checks, "forgejo.org", "pass", f"{kind} {config.forgejo.organization} reachable")
    except Exception as exc:  # noqa: BLE001
        _check(checks, "forgejo.api", "fail", f"{type(exc).__name__}: {exc}")
        return {"checks": checks, "ok": False}

    try:
        raw = rt.forgejo.swagger()
        digest = hashlib.sha256(raw).hexdigest()
        paths = json.loads(raw).get("paths", {})
        missing = [
            path for path, methods in REQUIRED_FORGEJO_PATHS.items()
            if path not in paths or any(m not in paths.get(path, {}) for m in methods)
        ]
        if missing:
            _check(checks, "forgejo.swagger", "fail", f"missing API paths: {', '.join(missing)}")
        else:
            _check(
                checks, "forgejo.swagger", "pass",
                f"required paths present; swagger sha256={digest}",
            )
    except Exception as exc:  # noqa: BLE001
        _check(checks, "forgejo.swagger", "fail", f"{type(exc).__name__}")

    return {"checks": checks, "ok": not any(c["status"] == "fail" for c in checks)}
