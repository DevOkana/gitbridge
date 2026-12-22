"""Shared runtime: clients, state, git, lock and per-run statistics."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

from .config import Config
from .errors import ConfigError, GitBridgeError
from .forgejo import ForgejoClient
from .git_ops import GitRunner
from .github import GitHubClient
from .http import ApiClient
from .refs import RefMapper
from .security import Secret, UrlPolicy, ensure_private_dir
from .state import State, utcnow


class ProcessLock:
    """Exclusive advisory lock so two syncs never share state or cache."""

    def __init__(self, path: str):
        self.path = path
        self._fh = None

    def acquire(self, *, blocking: bool = False) -> None:
        ensure_private_dir(os.path.dirname(os.path.abspath(self.path)))
        self._fh = open(self.path, "a+")
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(self._fh.fileno(), flags)
        except BlockingIOError:
            self._fh.close()
            self._fh = None
            raise GitBridgeError(
                "another GitBridge process holds the state lock", code="locked"
            ) from None
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(f"{os.getpid()}\n")
        self._fh.flush()

    def release(self) -> None:
        if self._fh is not None:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None

    def __enter__(self) -> "ProcessLock":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


@dataclass
class Stats:
    counters: dict[str, int] = field(default_factory=dict)
    events: list[str] = field(default_factory=list)

    def inc(self, key: str, amount: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + amount

    def event(self, message: str) -> None:
        self.events.append(message)

    def as_dict(self) -> dict[str, Any]:
        return {"counters": dict(self.counters), "events": list(self.events[-200:])}


def _identity(token: Secret | None, fallback: str) -> str:
    if token is None:
        return fallback
    return hashlib.sha256(token.reveal().encode("utf-8")).hexdigest()[:16]


class Runtime:
    def __init__(
        self,
        config: Config,
        *,
        dry_run: bool = False,
        state: State | None = None,
        sleep=time.sleep,
        allow_file_remotes: bool = False,
        require_tokens: bool = True,
        with_clients: bool = True,
    ):
        self.config = config
        self.dry_run = dry_run
        self.stats = Stats()
        self._sleep = sleep


        def policy(*hosts: str) -> UrlPolicy:
            return UrlPolicy(
                hosts=frozenset(h.lower() for h in hosts),
                allow_http_loopback=config.allow_http_loopback,
                allow_file=allow_file_remotes,
            )

        # One allowlist per channel: Git may read from GitHub, but only the
        # Forgejo host is ever a valid push destination.
        self.github_api_policy = policy(config.github_host)
        self.forgejo_policy = policy(config.forgejo_host)
        self.git_read_policy = policy(config.github.git_host, config.forgejo_host)
        self.state = state or State(config.storage.state_db)
        self._owns_state = state is None
        ensure_private_dir(config.storage.git_cache)
        ensure_private_dir(config.storage.archive_dir)
        ensure_private_dir(os.path.join(os.path.dirname(config.storage.state_db), "runtime"))
        self.runtime_dir = os.path.join(os.path.dirname(config.storage.state_db), "runtime")

        if not with_clients:
            self.github = None  # type: ignore[assignment]
            self.forgejo = None  # type: ignore[assignment]
            self.git = None  # type: ignore[assignment]
            self.mapper = RefMapper(config.refs)
            self._bot_login = None
            self._github_token = None
            self._forgejo_token = None
            return

        github_token = config.github_token(required=require_tokens)
        forgejo_token = config.forgejo_token(required=require_tokens)
        if config.forgejo.ca_file and not os.path.isfile(config.forgejo.ca_file):
            raise ConfigError(f"CA file not found: {config.forgejo.ca_file}")
        self.github = GitHubClient(
            config.github.api_url,
            github_token,
            policy=self.github_api_policy,
            max_requests=config.sync.max_api_calls_per_cycle,
            timeout=config.sync.http_timeout_seconds,
            etag_cache=self.state,
            identity=_identity(github_token, "github-anon"),
            sleep=sleep,
        )
        self.forgejo = ForgejoClient(
            config.forgejo.url,
            forgejo_token,
            policy=self.forgejo_policy,
            ca_file=config.forgejo.ca_file,
            timeout=config.sync.http_timeout_seconds,
            sleep=sleep,
        )
        self.git = GitRunner(
            policy=self.git_read_policy,
            push_policy=self.forgejo_policy,
            runtime_dir=self.runtime_dir,
            ca_file=config.forgejo.ca_file,
            timeout=max(300, config.sync.http_timeout_seconds * 10),
        )
        self.mapper = RefMapper(config.refs)
        self._bot_login: str | None = None
        self._github_token = github_token
        self._forgejo_token = forgejo_token

    # ------------------------------------------------------------- helpers
    def bot_login(self) -> str:
        if self.forgejo is None:
            raise GitBridgeError("runtime built without API clients", code="no_clients")
        if self._bot_login is None:
            self._bot_login = self.forgejo.get_authenticated_user()["login"]
        return self._bot_login

    def sleep(self, seconds: float) -> None:
        self._sleep(seconds)

    def github_git_url(self, owner: str, name: str) -> str:
        return f"https://{self.config.github.git_host}/{owner}/{name}.git"

    def forgejo_git_url(self, owner: str, name: str) -> str:
        return f"{self.config.forgejo.url.rstrip('/')}/{owner}/{name}.git"

    def cache_path(self, gh_repo_id: int) -> str:
        return os.path.join(self.config.storage.git_cache, f"{gh_repo_id}.git")

    def archive_path(self, gh_repo_id: int, kind: str, source_id: int, suffix: str = ".json") -> str:
        directory = os.path.join(self.config.storage.archive_dir, str(gh_repo_id), kind)
        ensure_private_dir(directory)
        return os.path.join(directory, f"{source_id}{suffix}")

    def archive_json(self, gh_repo_id: int, kind: str, source_id: int, payload: dict[str, Any]) -> str:
        path = self.archive_path(gh_repo_id, kind, source_id)
        if self.dry_run:
            return path
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return path

    def token_file(self, which: str) -> str:
        return (
            self.config.github.token_file if which == "github" else self.config.forgejo.token_file
        )

    def close(self) -> None:
        if self._owns_state:
            self.state.close()

    def __enter__(self) -> "Runtime":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


@contextmanager
def locked_runtime(rt: Runtime) -> Iterator[Runtime]:
    lock = ProcessLock(rt.config.storage.state_db + ".lock")
    lock.acquire()
    try:
        yield rt
    finally:
        lock.release()


def now() -> str:
    return utcnow()
