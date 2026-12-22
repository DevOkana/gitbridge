"""Configuration loading and validation.

The schema follows ``config.example.toml``.  Values that would weaken the
security model (``allow_remote_writes = true``) are rejected at load time.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .background import validate_schedule
from .errors import ConfigError
from .security import Secret, is_loopback, read_secret_file


REPO_NAME_RE = re.compile(r"^(?!\.)[A-Za-z0-9._-]{1,100}(?<!\.git)$")


@dataclass(frozen=True)
class GitHubConfig:
    organization: str
    api_url: str = "https://api.github.com"
    git_host: str = "github.com"
    token_file: str = ""
    include_private: bool = True


@dataclass(frozen=True)
class ForgejoConfig:
    url: str
    organization: str
    token_file: str = ""
    ca_file: str = ""
    private_by_default: bool = True


@dataclass(frozen=True)
class StorageConfig:
    state_db: str
    git_cache: str
    archive_dir: str


@dataclass(frozen=True)
class SafetyConfig:
    allow_all: bool = False
    auto_create_new_repos: bool = False
    allow_adoption: bool = False
    allow_remote_writes: bool = False
    allow_deletes: bool = False
    allow_workflow_execution: bool = False
    require_private_destination: bool = True
    allow_pr_rewrite: bool = False
    repo_allowlist: tuple[str, ...] = ()
    adopt_repos: tuple[str, ...] = ()


@dataclass(frozen=True)
class SyncConfig:
    code_interval_seconds: int = 120
    metadata_interval_seconds: int = 120
    discovery_interval_seconds: int = 300
    release_interval_seconds: int = 900
    reconcile_interval_seconds: int = 86400
    max_concurrency: int = 1
    sync_issues: bool = True
    sync_pull_requests: bool = True
    sync_conversation_comments: bool = True
    sync_labels: bool = True
    sync_milestones: bool = True
    sync_reviews: bool = False
    sync_releases: bool = False
    sync_lfs: bool = False
    sync_wiki: bool = False
    sync_attachments: bool = False
    preserve_local_state: bool = True
    preserve_deleted_source_objects: bool = True
    max_refs_per_repo: int = 500
    max_api_calls_per_cycle: int = 5000
    http_timeout_seconds: int = 30


@dataclass(frozen=True)
class RefsConfig:
    branch_prefix: str = "upstream/branches/"
    pr_prefix: str = "upstream/pr/"
    tag_prefix: str = "upstream/"
    archive_prefix: str = "upstream-history/"


@dataclass(frozen=True)
class Config:
    github: GitHubConfig
    forgejo: ForgejoConfig
    storage: StorageConfig
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    refs: RefsConfig = field(default_factory=RefsConfig)
    schedule: str = "daily"
    local_names: dict[str, str] = field(default_factory=dict)
    path: str = ""

    def github_token(self, *, required: bool = True) -> Secret | None:
        return read_secret_file(self.github.token_file, required=required)

    def forgejo_token(self, *, required: bool = True) -> Secret | None:
        return read_secret_file(self.forgejo.token_file, required=required)

    def local_name(self, github_name: str) -> str:
        """Name in Forgejo for a GitHub repository (the same unless mapped)."""
        aliases = {k.lower(): v for k, v in self.local_names.items()}
        return aliases.get(github_name.lower(), github_name)

    @property
    def forgejo_host(self) -> str:
        return (urlsplit(self.forgejo.url).hostname or "").lower()

    @property
    def github_host(self) -> str:
        return (urlsplit(self.github.api_url).hostname or self.github.git_host).lower()

    @property
    def allow_http_loopback(self) -> bool:
        return is_loopback(self.forgejo_host) or is_loopback(self.github_host)


def _section(data: dict, name: str) -> dict:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a table")
    return value


def _get_str(section: dict, key: str, default: str = "", *, required: bool = False) -> str:
    value = section.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{key} must be a string")
    if required and not value:
        raise ConfigError(f"{key} is required")
    return value


def _get_bool(section: dict, key: str, default: bool) -> bool:
    value = section.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{key} must be a boolean")
    return value


def _get_int(section: dict, key: str, default: int, *, minimum: int = 0) -> int:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{key} must be an integer")
    if value < minimum:
        raise ConfigError(f"{key} must be >= {minimum}")
    return value


def _get_str_list(section: dict, key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    value = section.get(key, list(default))
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{key} must be a list of strings")
    return tuple(value)


def _validate_url(url: str, *, what: str, allow_loopback_http: bool) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in ("https", "http"):
        raise ConfigError(f"{what} must be an http(s) URL")
    if parsed.username or parsed.password:
        raise ConfigError(f"{what} must not embed credentials")
    if not parsed.hostname:
        raise ConfigError(f"{what} has no host")
    if parsed.scheme == "http" and not (allow_loopback_http and is_loopback(parsed.hostname)):
        raise ConfigError(f"{what} must use HTTPS")


def load_config(path: str) -> Config:
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}")
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}")

    gh = _section(data, "github")
    fj = _section(data, "forgejo")
    st = _section(data, "storage")
    sf = _section(data, "safety")
    sy = _section(data, "sync")
    rf = _section(data, "refs")

    github = GitHubConfig(
        organization=_get_str(gh, "organization", required=True),
        api_url=_get_str(gh, "api_url", "https://api.github.com"),
        git_host=_get_str(gh, "git_host", "github.com"),
        token_file=_get_str(gh, "token_file"),
        include_private=_get_bool(gh, "include_private", True),
    )
    forgejo = ForgejoConfig(
        url=_get_str(fj, "url", required=True),
        organization=_get_str(fj, "organization", required=True),
        token_file=_get_str(fj, "token_file"),
        ca_file=_get_str(fj, "ca_file"),
        private_by_default=_get_bool(fj, "private_by_default", True),
    )
    _validate_url(github.api_url, what="github.api_url", allow_loopback_http=True)
    _validate_url(forgejo.url, what="forgejo.url", allow_loopback_http=True)
    if not github.git_host or "/" in github.git_host:
        raise ConfigError("github.git_host must be a bare hostname")

    storage = StorageConfig(
        state_db=_get_str(st, "state_db", required=True),
        git_cache=_get_str(st, "git_cache", required=True),
        archive_dir=_get_str(st, "archive_dir", required=True),
    )

    safety = SafetyConfig(
        allow_all=_get_bool(sf, "allow_all", False),
        auto_create_new_repos=_get_bool(sf, "auto_create_new_repos", False),
        allow_adoption=_get_bool(sf, "allow_adoption", False),
        allow_remote_writes=_get_bool(sf, "allow_remote_writes", False),
        allow_deletes=_get_bool(sf, "allow_deletes", False),
        allow_workflow_execution=_get_bool(sf, "allow_workflow_execution", False),
        require_private_destination=_get_bool(sf, "require_private_destination", True),
        allow_pr_rewrite=_get_bool(sf, "allow_pr_rewrite", False),
        repo_allowlist=_get_str_list(sf, "repo_allowlist"),
        adopt_repos=_get_str_list(sf, "adopt_repos"),
    )
    if safety.allow_remote_writes:
        raise ConfigError(
            "safety.allow_remote_writes=true is forbidden: GitBridge never writes to GitHub"
        )
    if safety.allow_workflow_execution:
        raise ConfigError("safety.allow_workflow_execution=true is forbidden")
    if safety.allow_deletes:
        raise ConfigError("safety.allow_deletes=true is not supported")

    sync = SyncConfig(
        code_interval_seconds=_get_int(sy, "code_interval_seconds", 120, minimum=10),
        metadata_interval_seconds=_get_int(sy, "metadata_interval_seconds", 120, minimum=10),
        discovery_interval_seconds=_get_int(sy, "discovery_interval_seconds", 300, minimum=10),
        release_interval_seconds=_get_int(sy, "release_interval_seconds", 900, minimum=10),
        reconcile_interval_seconds=_get_int(sy, "reconcile_interval_seconds", 86400, minimum=60),
        max_concurrency=_get_int(sy, "max_concurrency", 1, minimum=1),
        sync_issues=_get_bool(sy, "sync_issues", True),
        sync_pull_requests=_get_bool(sy, "sync_pull_requests", True),
        sync_conversation_comments=_get_bool(sy, "sync_conversation_comments", True),
        sync_labels=_get_bool(sy, "sync_labels", True),
        sync_milestones=_get_bool(sy, "sync_milestones", True),
        sync_reviews=_get_bool(sy, "sync_reviews", False),
        sync_releases=_get_bool(sy, "sync_releases", False),
        sync_lfs=_get_bool(sy, "sync_lfs", False),
        sync_wiki=_get_bool(sy, "sync_wiki", False),
        sync_attachments=_get_bool(sy, "sync_attachments", False),
        preserve_local_state=_get_bool(sy, "preserve_local_state", True),
        preserve_deleted_source_objects=_get_bool(sy, "preserve_deleted_source_objects", True),
        max_refs_per_repo=_get_int(sy, "max_refs_per_repo", 500, minimum=1),
        max_api_calls_per_cycle=_get_int(sy, "max_api_calls_per_cycle", 5000, minimum=10),
        http_timeout_seconds=_get_int(sy, "http_timeout_seconds", 30, minimum=5),
    )
    refs = RefsConfig(
        branch_prefix=_get_str(rf, "branch_prefix", "upstream/branches/"),
        pr_prefix=_get_str(rf, "pr_prefix", "upstream/pr/"),
        tag_prefix=_get_str(rf, "tag_prefix", "upstream/"),
        archive_prefix=_get_str(rf, "archive_prefix", "upstream-history/"),
    )
    for name, prefix in (
        ("branch_prefix", refs.branch_prefix),
        ("pr_prefix", refs.pr_prefix),
        ("tag_prefix", refs.tag_prefix),
        ("archive_prefix", refs.archive_prefix),
    ):
        if not prefix or prefix.startswith("/") or ".." in prefix.split("/"):
            raise ConfigError(f"refs.{name} is invalid: {prefix!r}")

    local_names = _section(data, "local_names")
    for source, target in local_names.items():
        if not isinstance(target, str) or not REPO_NAME_RE.match(target):
            raise ConfigError(f"local_names.{source} is not a valid repository name: {target!r}")
    if len({t.lower() for t in local_names.values()}) != len(local_names):
        raise ConfigError("local_names maps two repositories to the same name")

    return Config(
        github=github,
        forgejo=forgejo,
        storage=storage,
        safety=safety,
        sync=sync,
        refs=refs,
        local_names=dict(local_names),
        schedule=validate_schedule(_get_str(_section(data, "schedule"), "every", "daily")),
        path=os.path.abspath(path),
    )


def resolve_repo_selector(config: Config, repo: str) -> str:
    """Return the allowlisted repository name or raise.

    ``repo`` may be ``name`` or ``owner/name``.  The org must match.
    """
    name = repo.strip()
    if "/" in name:
        owner, name = name.split("/", 1)
        if owner.lower() != config.github.organization.lower():
            raise ConfigError(f"repository owner {owner!r} is outside the configured organization")
    if not name or name.startswith("-") or "/" in name:
        raise ConfigError(f"invalid repository name: {repo!r}")
    return name


def repo_is_allowed(config: Config, repo_name: str) -> bool:
    if config.safety.allow_all:
        return True
    return repo_name.lower() in {r.lower() for r in config.safety.repo_allowlist}
