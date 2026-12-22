"""Integration harness: disposable Forgejo + fake GitHub + local Git fixtures."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import subprocess
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest

from gitbridge import bootstrap as bootstrap_mod
from gitbridge import discovery as discovery_mod
from gitbridge import service as service_mod
from gitbridge.config import load_config
from gitbridge.forgejo import ForgejoClient
from gitbridge.runtime import Runtime
from gitbridge.security import Secret, UrlPolicy

from .fake_github import FakeGitHubServer

FORGEJO_URL = os.environ.get("FORGEJO_TEST_URL", "http://127.0.0.1:33000")
FORGEJO_TOKEN = os.environ.get("FORGEJO_TEST_TOKEN", "")
ORG = os.environ.get("FORGEJO_TEST_ORG", "gitbridge-itest")
REVIEWER_LOGIN = "reviewer-itest"
REVIEWER_PASSWORD = "ReviewerPass123!"


def _reachable() -> bool:
    if not FORGEJO_TOKEN:
        return False
    try:
        with urllib.request.urlopen(FORGEJO_URL + "/api/v1/version", timeout=3) as resp:
            return resp.status == 200
    except OSError:
        return False


pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
def forgejo_available():
    if not _reachable():
        pytest.skip(
            "disposable Forgejo not available (set FORGEJO_TEST_URL/FORGEJO_TEST_TOKEN)"
        )
    return True


def _policy() -> UrlPolicy:
    host = FORGEJO_URL.split("//", 1)[1].split(":")[0].split("/")[0]
    return UrlPolicy(hosts=frozenset({host}), allow_http_loopback=True, allow_file=True)


def _http_json(method: str, url: str, *, token: str = "", basic: tuple[str, str] | None = None,
               payload: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"token {token}"
    if basic:
        raw = base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
        headers["Authorization"] = f"Basic {raw}"
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=20) as resp:
        body = resp.read()
    return json.loads(body) if body else {}


@pytest.fixture(scope="session")
def admin_client(forgejo_available) -> ForgejoClient:
    return ForgejoClient(FORGEJO_URL, Secret(FORGEJO_TOKEN), policy=_policy())


@pytest.fixture(scope="session")
def itest_org(admin_client, forgejo_available) -> str:
    try:
        _http_json(
            "POST", f"{FORGEJO_URL}/api/v1/orgs", token=FORGEJO_TOKEN,
            payload={"username": ORG, "visibility": "private"},
        )
    except Exception:
        pass
    return ORG


@pytest.fixture(scope="session")
def reviewer(forgejo_available) -> dict[str, str]:
    try:
        _http_json(
            "POST", f"{FORGEJO_URL}/api/v1/admin/users", token=FORGEJO_TOKEN,
            payload={
                "username": REVIEWER_LOGIN, "password": REVIEWER_PASSWORD,
                "email": f"{REVIEWER_LOGIN}@example.test", "must_change_password": False,
            },
        )
    except Exception:
        pass
    token = _http_json(
        "POST", f"{FORGEJO_URL}/api/v1/users/{REVIEWER_LOGIN}/tokens",
        basic=(REVIEWER_LOGIN, REVIEWER_PASSWORD),
        payload={"name": f"reviewer-{uuid.uuid4().hex[:8]}", "scopes": ["all"]},
    )["sha1"]
    return {"login": REVIEWER_LOGIN, "token": token}


class FileGitRuntime(Runtime):
    """Runtime whose GitHub Git URL is a local bare repository (tests only)."""

    source_git_dir: str = ""

    def github_git_url(self, owner: str, name: str) -> str:
        return f"file://{self.source_git_dir}"


class Env:
    def __init__(self, tmp_path: Path, org: str, reviewer: dict[str, str], admin: ForgejoClient,
                 fake: FakeGitHubServer):
        self.tmp = tmp_path
        self.org = org
        self.reviewer = reviewer
        self.admin = admin
        self.fake = fake
        self.repo_name = f"repo-{uuid.uuid4().hex[:8]}"
        self.source = tmp_path / "source.git"
        self.work = tmp_path / "work"
        self.config_path = tmp_path / "config.toml"
        self.gh_token = tmp_path / "gh-token"
        self.fj_token = tmp_path / "fj-token"
        self.gh_token.write_text("ghp_integrationtoken\n")
        self.fj_token.write_text(FORGEJO_TOKEN + "\n")
        os.chmod(self.gh_token, 0o600)
        os.chmod(self.fj_token, 0o600)
        self._write_config()
        self._init_git()

    # ------------------------------------------------------------- config
    def _write_config(self) -> None:
        storage = self.tmp / "storage"
        storage.mkdir(exist_ok=True)
        self.config_path.write_text(
            f"""
[github]
organization = "Acme"
api_url = "{self.fake.url}"
git_host = "github.com"
token_file = "{self.gh_token}"
include_private = true

[forgejo]
url = "{FORGEJO_URL}"
organization = "{self.org}"
token_file = "{self.fj_token}"
private_by_default = true

[storage]
state_db = "{storage / 'state.sqlite3'}"
git_cache = "{storage / 'git'}"
archive_dir = "{storage / 'archive'}"

[safety]
allow_all = true
auto_create_new_repos = false
allow_adoption = false
allow_remote_writes = false
allow_deletes = false
allow_workflow_execution = false
require_private_destination = true
repo_allowlist = ["{self.repo_name}"]

[sync]
code_interval_seconds = 10
metadata_interval_seconds = 10
discovery_interval_seconds = 10
release_interval_seconds = 10
reconcile_interval_seconds = 60
sync_reviews = true
sync_releases = false

[refs]
branch_prefix = "upstream/branches/"
pr_prefix = "upstream/pr/"
tag_prefix = "upstream/"
archive_prefix = "upstream-history/"
"""
        )

    @property
    def config(self):
        return load_config(str(self.config_path))

    def runtime(self, *, dry_run: bool = False, state=None) -> FileGitRuntime:
        FileGitRuntime.source_git_dir = str(self.source)
        return FileGitRuntime(
            self.config, dry_run=dry_run, allow_file_remotes=True, state=state
        )

    # ---------------------------------------------------------------- git
    def _git(self, cwd: Path | None, *args: str, env: dict | None = None) -> str:
        merged = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.test",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.test",
        }
        if env:
            merged.update(env)
        proc = subprocess.run(
            ["git", *args], cwd=str(cwd) if cwd else None, env=merged,
            capture_output=True, text=True, check=True,
        )
        return proc.stdout.strip()

    def _init_git(self) -> None:
        self._git(None, "init", "--bare", "-q", str(self.source))
        self._git(None, "init", "-q", "-b", "main", str(self.work))
        (self.work / "README.md").write_text("fixture\n")
        self._git(self.work, "add", "README.md")
        self._git(self.work, "commit", "-qm", "initial")
        self.base_sha = self._git(self.work, "rev-parse", "HEAD")
        self._git(self.work, "push", "-q", str(self.source), "main:refs/heads/main")

    def commit(self, filename: str, content: str, message: str) -> str:
        path = self.work / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        self._git(self.work, "add", filename)
        self._git(self.work, "commit", "-qm", message)
        return self._git(self.work, "rev-parse", "HEAD")

    def publish_pr_head(self, number: int, sha: str, *, force: bool = False) -> None:
        self._git(
            self.work, "push", "-q", *(["--force"] if force else []), str(self.source),
            f"{sha}:refs/pull/{number}/head",
        )

    def publish_branch(self, branch: str, sha: str, *, force: bool = False) -> None:
        self._git(
            self.work, "push", "-q", *(["--force"] if force else []), str(self.source),
            f"{sha}:refs/heads/{branch}",
        )

    def publish_tag(self, tag: str, sha: str) -> None:
        self._git(self.work, "tag", "-f", "-a", tag, "-m", tag, sha)
        self._git(self.work, "push", "-q", str(self.source), f"refs/tags/{tag}")

    # ------------------------------------------------------------- actions
    def discover(self, rt: FileGitRuntime) -> dict:
        return discovery_mod.discover(rt)

    def bootstrap(self, rt: FileGitRuntime) -> dict:
        return bootstrap_mod.bootstrap_repo(rt, self.repo_name, apply=True)

    def sync(self, rt: FileGitRuntime, *, force: bool = True) -> dict:
        row = rt.state.get_repo_by_gh_name("Acme", self.repo_name)
        return service_mod.sync_repo(rt, row, force=force)

    def add_reviewer_collaborator(self, permission: str = "read") -> None:
        _http_json(
            "PUT",
            f"{FORGEJO_URL}/api/v1/repos/{self.org}/{self.repo_name}/collaborators/{self.reviewer['login']}",
            token=FORGEJO_TOKEN, payload={"permission": permission},
        )

    def reviewer_client(self) -> ForgejoClient:
        return ForgejoClient(FORGEJO_URL, Secret(self.reviewer["token"]), policy=_policy())

    def local_repo(self) -> dict[str, Any]:
        return self.admin.get_repo(self.org, self.repo_name)


@pytest.fixture
def env(tmp_path, itest_org, reviewer, admin_client, forgejo_available) -> Env:
    fake = FakeGitHubServer()
    try:
        yield Env(tmp_path, itest_org, reviewer, admin_client, fake)
    finally:
        fake.stop()
