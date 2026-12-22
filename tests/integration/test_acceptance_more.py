"""Additional acceptance scenarios against the disposable Forgejo."""

from __future__ import annotations

import json
import os

import pytest

from gitbridge.errors import ApiError, GitBridgeError, GitError
from gitbridge.doctor import run_doctor
from gitbridge.reconcile import reconcile_repo
from gitbridge.runtime import ProcessLock


def _setup(env):
    env.fake.fake.add_repo(env.repo_name)
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
    return env


def _url(rt, env):
    return rt.forgejo_git_url(env.org, env.repo_name)


def _push_from_work(rt, env, refspec, *, token_file=None, username=None):
    return rt.git.push(
        _url(rt, env), [refspec], cwd=str(env.work),
        token_file=token_file or rt.token_file("forgejo"),
        username=username or rt.bot_login(),
    )


def test_force_push_snapshots_and_reports_conflict(env):
    _setup(env)
    with env.runtime() as rt:
        url = _url(rt, env)
        env._git(env.work, "checkout", "-q", "--orphan", "rewrite")
        (env.work / "rewrite.txt").write_text("rewrite\n")
        env._git(env.work, "add", "rewrite.txt")
        env._git(env.work, "commit", "-qm", "rewrite")
        rewrite = env._git(env.work, "rev-parse", "HEAD")
        env._git(env.work, "checkout", "-q", "main")
        env.publish_branch("main", rewrite, force=True)

        env.sync(rt)

        remote = rt.git.ls_remote(
            url,
            ["refs/heads/upstream/branches/main", "refs/heads/upstream-history/branches/main/*"],
            token_file=rt.token_file("forgejo"), username=rt.bot_login(),
        )
        # Forgejo 17 cannot force-push protected branches: the mirror keeps the
        # last verified SHA and the old value is snapshotted, never lost.
        assert remote["refs/heads/upstream/branches/main"] == env.base_sha
        snapshots = {sha for ref, sha in remote.items() if ref.startswith("refs/heads/upstream-history/")}
        assert env.base_sha in snapshots, remote
        conflicts = rt.state.list_conflicts()
        assert any(c["field"] == "refs/heads/upstream/branches/main" for c in conflicts), conflicts
        record = rt.state.get_ref(rt.state.get_repo_by_gh_name("Acme", env.repo_name)["gh_repo_id"], "refs/heads/upstream/branches/main")
        assert record["status"] == "protected_rewrite"


def test_local_edit_of_managed_ref_is_not_overwritten(env):
    _setup(env)
    with env.runtime() as rt:
        url = _url(rt, env)
        tree = env._git(env.work, "rev-parse", "main^{tree}")
        local_edit = env._git(env.work, "commit-tree", tree, "-p", env.base_sha, "-m", "local edit")
        env._git(env.work, "branch", "-f", "local-edit", local_edit)
        _push_from_work(rt, env, "refs/heads/local-edit:refs/heads/upstream/branches/main")

        next_sha = env.commit("next.txt", "next\n", "next upstream")
        env.publish_branch("main", next_sha)
        env.sync(rt)

        after = rt.git.ls_remote(
            url, ["refs/heads/upstream/branches/main"],
            token_file=rt.token_file("forgejo"), username=rt.bot_login(),
        )
        assert after["refs/heads/upstream/branches/main"] == local_edit, "local edit overwritten"
        conflicts = rt.state.list_conflicts()
        assert any(c["kind"] == "ref" and c["field"] == "refs/heads/upstream/branches/main" for c in conflicts), conflicts


def test_tags_and_local_refs_persist(env):
    _setup(env)
    with env.runtime() as rt:
        env.publish_tag("v1.0", env.base_sha)
        env._git(env.work, "tag", "-f", "reviewer-local", env.base_sha)
        _push_from_work(rt, env, "refs/tags/reviewer-local:refs/tags/reviewer-local")
        env.sync(rt)
        url = _url(rt, env)
        refs = rt.git.ls_remote(
            url, ["refs/tags/upstream/*", "refs/tags/reviewer-local"],
            token_file=rt.token_file("forgejo"), username=rt.bot_login(),
        )
        source = rt.git.ls_remote(f"file://{env.source}", ["refs/tags/v1.0"])
        assert refs["refs/tags/upstream/v1.0"] == source["refs/tags/v1.0"]
        assert refs["refs/tags/reviewer-local"] == env.base_sha


def test_namespace_protection_blocks_other_users(env):
    _setup(env)
    with env.runtime() as rt:
        env.add_reviewer_collaborator("write")
        reviewer_token_file = env.tmp / "reviewer-git-token"
        reviewer_token_file.write_text(env.reviewer["token"] + "\n")
        os.chmod(reviewer_token_file, 0o600)
        tree = env._git(env.work, "rev-parse", "main^{tree}")
        intrusion = env._git(env.work, "commit-tree", tree, "-p", env.base_sha, "-m", "intrusion")
        env._git(env.work, "branch", "-f", "intrusion", intrusion)
        with pytest.raises(GitError):
            _push_from_work(
                rt, env, "refs/heads/intrusion:refs/heads/upstream/branches/main",
                token_file=str(reviewer_token_file), username=env.reviewer["login"],
            )
        # her own work branch is allowed
        env._git(env.work, "branch", "-f", "reviewer-work", env.base_sha)
        _push_from_work(
            rt, env, "refs/heads/reviewer-work:refs/heads/reviewer/work",
            token_file=str(reviewer_token_file), username=env.reviewer["login"],
        )
        refs = rt.git.ls_remote(
            _url(rt, env), ["refs/heads/reviewer/work"],
            token_file=rt.token_file("forgejo"), username=rt.bot_login(),
        )
        assert refs.get("refs/heads/reviewer/work")


def test_historical_pr_without_ref_is_archived(env):
    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    fake.add_pull(
        env.repo_name, 5, title="Old merged PR", head_sha="f" * 40,
        base_ref="main", base_sha=env.base_sha, state="closed", merged_at=fake.now(),
    )
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        env.sync(rt)
        pulls = list(rt.forgejo.iter_pulls(env.org, env.repo_name, state="all"))
        assert pulls == []
        obj = rt.state.get_object(rt.state.get_repo_by_gh_name("Acme", env.repo_name)["gh_repo_id"], "pr", 5005)
        assert obj["status"] == "archived"
        assert "merged upstream" in (obj["detail"] or "")
        archive = env.tmp / "storage" / "archive" / str(obj["gh_repo_id"]) / "pr" / "5005.json"
        assert archive.exists()
        assert json.loads(archive.read_text())["number"] == 5


def test_crash_after_create_before_state_commit_does_not_duplicate(env):
    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    fake.add_issue(env.repo_name, 1, title="Crash test", body="body")
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        original = rt.state.finish_pending
        fired = {"n": 0}

        def boom(*args, **kwargs):
            if fired["n"] == 0:
                fired["n"] += 1
                raise RuntimeError("simulated crash after POST")
            return original(*args, **kwargs)

        rt.state.finish_pending = boom  # type: ignore[method-assign]
        env.sync(rt)
        rt.state.finish_pending = original  # type: ignore[method-assign]
        env.sync(rt)

        issues = [
            i for i in rt.forgejo.iter_issues(env.org, env.repo_name)
            if "gitbridge:v1 issue" in (i.get("body") or "")
        ]
        assert len(issues) == 1, issues


def test_dry_run_makes_no_destination_changes(env):
    from gitbridge.state import State

    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    fake.add_issue(env.repo_name, 1, title="Dry", body="dry body")
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        before_state = rt.state.counts()
        temp_db = env.tmp / "dryrun.sqlite3"
        rt.state.backup(str(temp_db))
        dry_state = State(str(temp_db))
        try:
            with env.runtime(dry_run=True, state=dry_state) as dry:
                env.sync(dry)
        finally:
            dry_state.close()
        assert rt.state.counts() == before_state, "dry-run must not persist state"
        issues = [i for i in rt.forgejo.iter_issues(env.org, env.repo_name) if not i.get("pull_request")]
        assert [i for i in issues if i["title"] == "Dry"] == []


def test_process_lock_excludes_second_instance(env):
    lock_path = str(env.tmp / "lock")
    first = ProcessLock(lock_path)
    first.acquire()
    try:
        with pytest.raises(GitBridgeError, match="lock"):
            ProcessLock(lock_path).acquire()
    finally:
        first.release()
    ProcessLock(lock_path).acquire()


def test_discovery_pagination_and_private_repos(env):
    fake = env.fake.fake
    for i in range(120):
        fake.add_repo(f"bulk-{i}", private=(i % 2 == 0))
    with env.runtime() as rt:
        stats = env.discover(rt)
        assert stats["github_repos"] == 120
        assert len(rt.state.list_repos()) == 120
        assert rt.state.get_repo_by_gh_name("Acme", "bulk-0")["gh_private"] == 1


def test_collision_blocks_without_writes(env):
    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    env.admin.create_org_repo(
        env.org, {"name": env.repo_name, "private": True, "auto_init": True}
    )
    with env.runtime() as rt:
        env.discover(rt)
        row = rt.state.get_repo_by_gh_name("Acme", env.repo_name)
        assert row["mapping_state"] == "adoption_candidate"
        with pytest.raises(GitBridgeError, match="adoption"):
            env.bootstrap(rt)
        assert rt.state.get_repo_by_gh_name("Acme", env.repo_name)["local_repo_id"] is None


def test_rename_and_disappearance_preserve_local(env):
    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        repo_id = rt.state.get_repo_by_gh_name("Acme", env.repo_name)["gh_repo_id"]

        # rename upstream (same numeric id)
        fake.repos["renamed"] = fake.repos.pop(env.repo_name)
        fake.repos["renamed"]["name"] = "renamed"
        fake.repos["renamed"]["full_name"] = "Acme/renamed"
        fake.issues["renamed"] = fake.issues.pop(env.repo_name)
        fake.pulls["renamed"] = fake.pulls.pop(env.repo_name)
        fake.comments["renamed"] = fake.comments.pop(env.repo_name)
        env.discover(rt)
        row = rt.state.get_repo(repo_id)
        assert row["local_repo_id"] is not None, "mapping must survive a rename"
        assert rt.state.get_repo_by_local(env.org, env.repo_name)["gh_repo_id"] == repo_id
        assert any(c["field"] == "rename" for c in rt.state.list_conflicts())

        # disappearance from inventory: never delete local mapping
        fake.repos.pop("renamed")
        env.discover(rt)
        row = rt.state.get_repo(repo_id)
        assert row["local_repo_id"] is not None
        assert "not present" in (row["last_error"] or "")


def test_reconcile_detects_comment_edit_without_parent_updated_at(env):
    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    fake.add_issue(env.repo_name, 1, title="Issue", body="body")
    fake.add_comment(env.repo_name, 1, 777, body="v1")
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        env.sync(rt)
        parent_updated = fake.issues[env.repo_name][1]["updated_at"]
        fake.touch_comment(env.repo_name, 777, "v2-without-parent-touch")
        assert fake.issues[env.repo_name][1]["updated_at"] == parent_updated

        row = rt.state.get_repo_by_gh_name("Acme", env.repo_name)
        stats = reconcile_repo(rt, row, apply=True)
        assert stats["drifted"] >= 1
        managed = [
            c for c in rt.forgejo.list_issue_comments(env.org, env.repo_name, 1)
            if "gitbridge:v1 comment" in (c.get("body") or "")
        ]
        assert "v2-without-parent-touch" in managed[0]["body"]


def test_remote_comment_deleted_is_preserved_locally(env):
    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    fake.add_issue(env.repo_name, 1, title="Issue", body="body")
    fake.add_comment(env.repo_name, 1, 888, body="to be deleted upstream")
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        env.sync(rt)
        del fake.comments[env.repo_name][888]
        row = rt.state.get_repo_by_gh_name("Acme", env.repo_name)
        reconcile_repo(rt, row, apply=True)
        comments = rt.forgejo.list_issue_comments(env.org, env.repo_name, 1)
        assert any("to be deleted upstream" in (c.get("body") or "") for c in comments)
        obj = rt.state.get_object(int(row["gh_repo_id"]), "comment", 888)
        assert obj["status"] == "remote_deleted"


def test_imported_workflow_is_never_executed(env):
    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    sentinel = env.tmp / "pwned"
    workflow = (
        "name: evil\non: push\njobs:\n  x:\n    runs-on: ubuntu-latest\n    steps:\n"
        f"      - run: touch {sentinel}\n"
    )
    env.commit(".github/workflows/evil.yml", workflow, "add workflow")
    env.publish_branch("main", env._git(env.work, "rev-parse", "HEAD"))
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        env.sync(rt)
        assert not sentinel.exists(), "imported workflow must never run"
        local = rt.forgejo.get_repo(env.org, env.repo_name)
        assert local.get("has_actions") is False
        try:
            runs = rt.forgejo.api.get(f"repos/{env.org}/{env.repo_name}/actions/runs").json()
            assert runs.get("workflow_runs", []) == []
        except ApiError as exc:
            assert exc.status == 404, "Actions unit disabled"


def test_doctor_is_read_only_and_passes(env):
    env.fake.fake.add_repo(env.repo_name)
    with env.runtime() as rt:
        result = run_doctor(rt)
    assert result["ok"], result
    assert all(c["status"] != "fail" for c in result["checks"])
    assert {r["method"] for r in env.fake.fake.requests} == {"GET"}


def test_cli_discover_status_backup(env, capsys):
    from gitbridge.cli import main

    env.fake.fake.add_repo(env.repo_name)
    assert main(["-c", str(env.config_path), "discover", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["github_repos"] == 1

    assert main(["status", "-c", str(env.config_path), "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["counts"]["repos"] == 1

    backup = env.tmp / "cli-backup.sqlite3"
    assert main(["backup-state", "--output", str(backup), "-c", str(env.config_path), "--json"]) == 0
    assert backup.exists()
