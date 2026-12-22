import os
import subprocess

import pytest

from gitbridge.errors import SecurityError
from gitbridge.git_ops import GitRunner
from gitbridge.security import UrlPolicy


@pytest.fixture
def runner(tmp_path):
    return GitRunner(
        policy=UrlPolicy(hosts=frozenset({"127.0.0.1"}), allow_http_loopback=True, allow_file=True),
        runtime_dir=str(tmp_path / "runtime"),
    )


@pytest.fixture
def bare(tmp_path):
    path = tmp_path / "repo.git"
    subprocess.run(["git", "init", "--bare", "-q", str(path)], check=True)
    return str(path)


def test_file_remote_rejected_without_policy(tmp_path):
    runner = GitRunner(
        policy=UrlPolicy(hosts=frozenset()), runtime_dir=str(tmp_path / "rt")
    )
    with pytest.raises(SecurityError):
        runner.ls_remote(f"file://{tmp_path}/x.git", [])


def test_fetch_requires_explicit_cache_refspec(runner, bare):
    with pytest.raises(SecurityError):
        runner.fetch(f"file://{bare}", ["refs/heads/main:refs/heads/main"], cwd=bare)
    with pytest.raises(SecurityError):
        runner.fetch(f"file://{bare}", ["refs/heads/*:refs/cache/x/*"], cwd=bare)


def test_push_rejects_global_refspecs(runner, bare):
    for refspec in (
        "+refs/heads/main:refs/heads/main",
        "refs/heads/*:refs/heads/*",
    ):
        with pytest.raises(SecurityError):
            runner.push(f"file://{bare}", [refspec], cwd=bare)


def test_push_and_fetch_roundtrip(runner, bare, tmp_path):
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    (work / "a.txt").write_text("hello\n")
    subprocess.run(["git", "-C", str(work), "add", "a.txt"], check=True, env=env)
    subprocess.run(["git", "-C", str(work), "commit", "-qm", "init"], check=True, env=env)
    sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(work), "push", "-q", f"file://{bare}", "main:refs/heads/main"], check=True)

    cache = tmp_path / "cache.git"
    subprocess.run(["git", "init", "--bare", "-q", str(cache)], check=True)
    runner.fetch(f"file://{bare}", ["+refs/heads/main:refs/cache/github/heads/main"], cwd=str(cache))
    assert runner.rev_parse(str(cache), "refs/cache/github/heads/main") == sha
    runner.push(
        f"file://{bare}", ["refs/cache/github/heads/main:refs/heads/upstream/branches/main"],
        cwd=str(cache),
    )
    assert runner.ls_remote(f"file://{bare}", ["refs/heads/upstream/branches/main"]) == {
        "refs/heads/upstream/branches/main": sha
    }


def test_askpass_never_contains_token(runner, tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("tok-value\n")
    os.chmod(token_file, 0o600)
    env = {
        **os.environ,
        "GITBRIDGE_ASKPASS_TOKEN_FILE": str(token_file),
        "GITBRIDGE_ASKPASS_USERNAME": "bot",
    }
    askpass = os.path.join(runner.runtime_dir, "askpass.py")
    assert "tok-value" not in open(askpass).read()
    user = subprocess.check_output([askpass, "Username for 'https://example.com': "], env=env, text=True).strip()
    password = subprocess.check_output([askpass, "Password for 'https://bot@example.com': "], env=env, text=True).strip()
    assert user == "bot"
    assert password == "tok-value"


def test_check_ref_format(runner):
    assert runner.check_ref_format("refs/heads/upstream/branches/main")
    assert not runner.check_ref_format("refs/heads/bad..name")
