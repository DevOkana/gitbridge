import os

import pytest

from gitbridge.config import load_config, repo_is_allowed, resolve_repo_selector
from gitbridge.errors import ConfigError


def write_config(tmp_path, *, overrides: dict | None = None, extra: str = "") -> str:
    gh = tmp_path / "gh-token"
    fj = tmp_path / "fj-token"
    gh.write_text("ghp_testtoken\n")
    fj.write_text("forgejo_testtoken\n")
    os.chmod(gh, 0o600)
    os.chmod(fj, 0o600)
    values = {
        "gh_url": "https://api.github.com",
        "fj_url": "https://forgejo.example.lan",
        "allow_remote_writes": "false",
        "allow_workflow_execution": "false",
        "repo_allowlist": '["demo-repo"]',
        "allow_all": "false",
        "sync_reviews": "false",
    }
    values.update(overrides or {})
    text = f"""
[github]
organization = "Acme"
api_url = "{values['gh_url']}"
git_host = "github.com"
token_file = "{gh}"
include_private = true

[forgejo]
url = "{values['fj_url']}"
organization = "Acme"
token_file = "{fj}"
private_by_default = true

[storage]
state_db = "{tmp_path / 'state.sqlite3'}"
git_cache = "{tmp_path / 'git'}"
archive_dir = "{tmp_path / 'archive'}"

[safety]
allow_all = {values['allow_all']}
auto_create_new_repos = false
allow_adoption = false
allow_remote_writes = {values['allow_remote_writes']}
allow_deletes = false
allow_workflow_execution = {values['allow_workflow_execution']}
require_private_destination = true
repo_allowlist = {values['repo_allowlist']}

[sync]
sync_issues = true
sync_pull_requests = true
sync_conversation_comments = true
sync_labels = true
sync_milestones = true
sync_reviews = {values['sync_reviews']}

[refs]
branch_prefix = "upstream/branches/"
pr_prefix = "upstream/pr/"
tag_prefix = "upstream/"
archive_prefix = "upstream-history/"
{extra}
"""
    path = tmp_path / "config.toml"
    path.write_text(text)
    return str(path)


def test_load_minimal_config(tmp_path):
    config = load_config(write_config(tmp_path))
    assert config.github.organization == "Acme"
    assert config.forgejo.url == "https://forgejo.example.lan"
    assert config.safety.allow_remote_writes is False
    assert config.sync.sync_pull_requests is True
    token = config.github_token()
    assert token is not None and token.reveal() == "ghp_testtoken"
    assert "ghp_testtoken" not in repr(token)


def test_allow_remote_writes_rejected(tmp_path):
    with pytest.raises(ConfigError, match="never writes to GitHub"):
        load_config(write_config(tmp_path, overrides={"allow_remote_writes": "true"}))


def test_allow_workflow_execution_rejected(tmp_path):
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, overrides={"allow_workflow_execution": "true"}))


def test_plain_http_non_loopback_rejected(tmp_path):
    with pytest.raises(ConfigError, match="HTTPS"):
        load_config(write_config(tmp_path, overrides={"fj_url": "http://forgejo.example.com"}))


def test_loopback_http_allowed(tmp_path):
    config = load_config(write_config(tmp_path, overrides={"fj_url": "http://127.0.0.1:33000"}))
    assert config.forgejo.url.startswith("http://127.0.0.1")


def test_embedded_credentials_rejected(tmp_path):
    with pytest.raises(ConfigError, match="credentials"):
        load_config(write_config(tmp_path, overrides={"fj_url": "https://user:pass@forgejo.example.lan"}))


def test_insecure_token_permissions_rejected(tmp_path, monkeypatch):
    path = write_config(tmp_path)
    config = load_config(path)
    os.chmod(config.forgejo.token_file, 0o644)
    with pytest.raises(ConfigError, match="permissions"):
        config.forgejo_token()
    monkeypatch.setenv("GITBRIDGE_ALLOW_INSECURE_SECRET_PERMS", "1")
    assert config.forgejo_token().reveal() == "forgejo_testtoken"


def test_missing_token_file(tmp_path):
    config = load_config(write_config(tmp_path))
    os.unlink(config.github.token_file)
    with pytest.raises(ConfigError, match="not found"):
        config.github_token()


def test_repo_selector_and_allowlist(tmp_path):
    config = load_config(write_config(tmp_path))
    assert resolve_repo_selector(config, "demo-repo") == "demo-repo"
    assert resolve_repo_selector(config, "Acme/demo-repo") == "demo-repo"
    with pytest.raises(ConfigError):
        resolve_repo_selector(config, "OtherOrg/demo-repo")
    with pytest.raises(ConfigError):
        resolve_repo_selector(config, "-evil")
    assert repo_is_allowed(config, "demo-repo")
    assert not repo_is_allowed(config, "other-repo")


def test_invalid_refs_prefix(tmp_path):
    path = write_config(tmp_path)
    text = open(path).read().replace('branch_prefix = "upstream/branches/"', 'branch_prefix = "../bad"')
    open(path, "w").write(text)
    with pytest.raises(ConfigError, match="refs.branch_prefix"):
        load_config(path)
