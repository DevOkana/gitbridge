"""Behaviour that depends on a real Forgejo."""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from gitbridge import service
from gitbridge.errors import GitError


def _pr(env, number=1, **extra):
    sha = env.commit(f"f{number}.txt", "x\n", f"pr {number}")
    env.publish_pr_head(number, sha)
    env.fake.fake.add_pull(env.repo_name, number, title="PR", head_sha=sha, base_ref="main", base_sha=env.base_sha)
    env.fake.fake.pulls[env.repo_name][number].update(extra)
    return sha


def _rewrite(env, number=1):
    env._git(env.work, "commit", "-q", "--amend", "-m", "rebased")
    sha = env._git(env.work, "rev-parse", "HEAD")
    env.publish_pr_head(number, sha, force=True)
    pull = env.fake.fake.pulls[env.repo_name][number]
    env.fake.fake.set_pull(env.repo_name, number, title="After rebase", head={**pull["head"], "sha": sha})
    return sha


@pytest.mark.parametrize("allowed", [False, True])
def test_rebased_pull(env, allowed):
    env.fake.fake.add_repo(env.repo_name)
    old = _pr(env)
    with env.runtime() as rt:
        rt.config = replace(rt.config, safety=replace(rt.config.safety, allow_pr_rewrite=allowed))
        env.discover(rt)
        env.bootstrap(rt)
        env.sync(rt)
        rules = rt.forgejo.list_branch_protections(env.org, env.repo_name)
        new = _rewrite(env)
        env.sync(rt)
        (local,) = rt.forgejo.iter_pulls(env.org, env.repo_name)
        assert local["title"] == "After rebase", "metadata must follow even if the head cannot"
        assert local["head"]["sha"] == (new if allowed else old)
        snapshots = rt.git.ls_remote(
            rt.forgejo_git_url(env.org, env.repo_name), ["refs/heads/upstream-history/pr/1/*"],
            token_file=rt.token_file("forgejo"), username=rt.bot_login())
        assert old in snapshots.values()
        strip = lambda rs: sorted(({k: v for k, v in r.items() if not k.endswith("_at")} for r in rs), key=lambda r: r["rule_name"])  # noqa: E731
        assert strip(rt.forgejo.list_branch_protections(env.org, env.repo_name)) == strip(rules)


def test_pull_labels_and_milestone(env):
    env.fake.fake.add_repo(env.repo_name)
    _pr(env, labels=[{"id": 5, "name": "bug", "color": "ff0000"}], milestone={"id": 8, "title": "v1"})
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        env.sync(rt)
        (local,) = rt.forgejo.iter_pulls(env.org, env.repo_name)
        issue = rt.forgejo.get_issue(env.org, env.repo_name, local["number"])
        assert {"github:bug", "github:state:open"} <= {label["name"] for label in issue["labels"]}
        assert issue["milestone"]["title"] == "v1"


def test_snapshots_and_tags_are_protected_and_rules_come_back(env):
    env.fake.fake.add_repo(env.repo_name)
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        rt.forgejo.delete_branch_protection(env.org, env.repo_name, "upstream/pr/*")
        assert env.sync(rt)["errors"] == []
        rules = {r["rule_name"] for r in rt.forgejo.list_branch_protections(env.org, env.repo_name)}
        assert rules == {"upstream/branches/*", "upstream/pr/*", "upstream-history/**"}
        env.add_reviewer_collaborator("write")
        token = env.tmp / "reviewer"
        token.write_text(env.reviewer["token"])
        os.chmod(token, 0o600)
        env._git(env.work, "tag", "x")
        for dest in ("refs/heads/upstream-history/pr/1/x", "refs/tags/upstream/x"):
            with pytest.raises(GitError):
                rt.git.push(rt.forgejo_git_url(env.org, env.repo_name), [f"refs/heads/main:{dest}"],
                            cwd=str(env.work), token_file=str(token), username=env.reviewer["login"])


def test_interrupted_bootstrap_resumes(env, monkeypatch):
    from gitbridge import bootstrap

    env.fake.fake.add_repo(env.repo_name)
    with env.runtime() as rt:
        env.discover(rt)
        # crash right after creating the repository
        original = rt.state.set_repo_mapping
        monkeypatch.setattr(rt.state, "set_repo_mapping", lambda *a, **k: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            env.bootstrap(rt)
        monkeypatch.setattr(rt.state, "set_repo_mapping", original)
        # crash while mirroring refs
        real = bootstrap.sync_refs
        monkeypatch.setattr(bootstrap, "sync_refs", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            env.bootstrap(rt)
        assert env.sync(rt)["blocked"] == "bootstrap_incomplete"
        monkeypatch.setattr(bootstrap, "sync_refs", real)
        assert env.bootstrap(rt)["mode"] == "created"
        local = env.local_repo()
        assert (local["default_branch"], local["private"], local["has_actions"]) == ("main", True, False)


def test_adoption_keeps_default_branch_and_disables_actions(env):
    from gitbridge.bootstrap import bootstrap_repo

    env.fake.fake.add_repo(env.repo_name)
    env.admin.create_org_repo(env.org, {"name": env.repo_name, "private": False, "auto_init": True, "default_branch": "develop"})
    env.admin.edit_repo(env.org, env.repo_name, {"has_actions": True})
    with env.runtime() as rt:
        rt.config = replace(rt.config, safety=replace(rt.config.safety, allow_adoption=True))
        env.discover(rt)
        assert bootstrap_repo(rt, env.repo_name, apply=True, adopt_confirm=True, make_private=True)["mode"] == "adopted"
        local = env.local_repo()
        assert (local["default_branch"], local["private"], local["has_actions"]) == ("develop", True, False)
        assert env.sync(rt)["errors"] == []


def test_personal_account_end_to_end(env):
    env.fake.fake.account_type = "User"
    env.fake.fake.add_repo(env.repo_name)
    env.fake.fake.add_issue(env.repo_name, 1, title="hello")
    with env.runtime() as rt:
        rt.config = replace(rt.config, safety=replace(rt.config.safety, auto_create_new_repos=True))
        results = service.sync_selected(rt, force=True)
        assert not service.has_errors(results), results
        assert [i["title"] for i in rt.forgejo.iter_issues(env.org, env.repo_name)] == ["hello"]
        again = service.sync_selected(rt, force=True)
        assert not service.has_errors(again)
        assert len(list(rt.forgejo.iter_issues(env.org, env.repo_name))) == 1
    assert {r["method"] for r in env.fake.fake.requests} == {"GET"}


def _safety(rt, **changes):
    rt.config = replace(rt.config, safety=replace(rt.config.safety, auto_create_new_repos=True, **changes))


def test_whole_organization_including_later_repositories(env):
    first, later, taken = (f"{env.repo_name}-{s}" for s in ("a", "later", "taken"))
    env.fake.fake.add_repo(first)
    env.fake.fake.add_repo(taken)
    env.admin.create_org_repo(env.org, {"name": taken, "private": True, "auto_init": True})
    with env.runtime() as rt:
        _safety(rt)
        assert rt.config.safety.allow_all
        results = service.sync_selected(rt, force=True)
        assert not service.has_errors(results), results
        assert "skipped" in results[taken] and "streams" in results[first]
        env.fake.fake.add_repo(later)
        results = service.sync_selected(rt, force=True)
        assert not service.has_errors(results) and "streams" in results[later]
        for name in (first, later):
            assert rt.forgejo.get_repo(env.org, name)["private"] is True


def test_personal_destination_with_another_name_and_case(env):
    login = env.admin.get_authenticated_user()["login"]
    env.fake.fake.add_repo(env.repo_name)
    _pr(env)
    with env.runtime() as rt:
        rt.config = replace(
            rt.config,
            github=replace(rt.config.github, organization="acme"),
            forgejo=replace(rt.config.forgejo, organization=login.upper()),
            local_names={env.repo_name: f"{env.repo_name}-copy"},
        )
        _safety(rt)
        for _ in range(2):
            results = service.sync_selected(rt, force=True)
            assert not service.has_errors(results), results
        assert rt.state.get_repo_by_gh_name("acme", env.repo_name.upper())
        assert len(list(rt.forgejo.iter_pulls(login, f"{env.repo_name}-copy"))) == 1
        assert rt.state.list_conflicts() == [], "a chosen name is not a rename"


def test_reviewed_repository_is_linked_and_keeps_local_work(env):
    env.fake.fake.add_repo(env.repo_name)
    env.fake.fake.add_issue(env.repo_name, 1, title="from github")
    env.admin.create_org_repo(env.org, {"name": env.repo_name, "private": False, "auto_init": True, "default_branch": "trunk"})
    env.admin.create_issue(env.org, env.repo_name, "mine", "local")
    env.admin.api.post(f"repos/{env.org}/{env.repo_name}/hooks", json_body={
        "type": "forgejo", "active": True, "events": ["push"],
        "config": {"url": "http://127.0.0.1:9/none", "content_type": "json"}})
    with env.runtime() as rt:
        _safety(rt, allow_adoption=True)
        env.discover(rt)
        with pytest.raises(Exception, match="webhooks"):
            from gitbridge.bootstrap import bootstrap_repo
            bootstrap_repo(rt, env.repo_name, apply=True, adopt_confirm=True, make_private=True)
        _safety(rt, adopt_repos=(env.repo_name,))
        results = service.sync_selected(rt, force=True)
        assert not service.has_errors(results), results
        local = env.local_repo()
        assert (local["default_branch"], local["private"], local["has_actions"]) == ("trunk", True, False)
        assert {i["title"] for i in rt.forgejo.iter_issues(env.org, env.repo_name)} == {"mine", "from github"}
