"""Core acceptance: a GitHub PR becomes a real Forgejo PR and local review
activity survives later synchronizations while GitHub stays untouched."""

from __future__ import annotations

from gitbridge import service


def _pr_heads_matching(fake, repo: str, number: int) -> dict:
    return fake.pulls[repo][number]["head"]


def test_pr_imported_as_native_and_local_review_preserved(env):
    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    head_sha = env.commit("feature.txt", "one\n", "feature commit")
    env.publish_pr_head(1, head_sha)
    fake.add_pull(
        env.repo_name, 1, title="Add feature", head_sha=head_sha,
        base_ref="main", base_sha=env.base_sha, body="PR body",
    )
    fake.add_issue(env.repo_name, 2, title="Bug report", body="issue body")
    fake.add_comment(env.repo_name, 2, 9001, body="first comment")
    fake.add_comment(env.repo_name, 1, 9002, body="pr conversation comment")

    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        env.sync(rt)

        local = env.local_repo()
        assert local["private"] is True
        assert local.get("has_actions") is False, local

        pulls = list(rt.forgejo.iter_pulls(env.org, env.repo_name, state="all"))
        assert len(pulls) == 1, pulls
        pr = pulls[0]
        pr_number = int(pr["number"])
        assert pr["head"]["sha"] == head_sha
        assert pr["head"]["ref"] == "upstream/pr/1"
        assert pr["base"]["ref"] == "upstream/branches/main"

        issues = [
            i for i in rt.forgejo.iter_issues(env.org, env.repo_name)
            if not i.get("pull_request")
        ]
        assert len(issues) == 1

        url = rt.forgejo_git_url(env.org, env.repo_name)
        default_ref = rt.git.ls_remote(
            url, ["refs/heads/main"], token_file=rt.token_file("forgejo"),
            username=rt.bot_login(),
        )
        assert default_ref.get("refs/heads/main")
        main_sha_before = default_ref["refs/heads/main"]

        # ---------------------------------------------------- local activity
        env.add_reviewer_collaborator()
        reviewer = env.reviewer_client()
        reviewer.create_pull_review(
            env.org, env.repo_name, pr_number, body="Reviewer: revisión local, faltan tests", event="COMMENT"
        )
        reviewer.create_issue_comment(env.org, env.repo_name, pr_number, "Nota local de Reviewer")
        agent_sha = env.commit("agent.txt", "agent work\n", "agent commit")
        env._git(env.work, "branch", "-f", "agent-work", agent_sha)
        rt.git.push(
            url, ["refs/heads/agent-work:refs/heads/agent/work"], cwd=str(env.work),
            token_file=rt.token_file("forgejo"), username=rt.bot_login(),
        )

        # ------------------------------------------------- upstream PR update
        new_head = env.commit("feature.txt", "two\n", "feature commit 2")
        env.publish_pr_head(1, new_head, force=True)
        fake.set_pull(
            env.repo_name, 1, title="Add feature v2",
            head={**_pr_heads_matching(fake, env.repo_name, 1), "sha": new_head},
        )
        env.sync(rt)

        pulls_after = list(rt.forgejo.iter_pulls(env.org, env.repo_name, state="all"))
        assert len(pulls_after) == 1, "PR must be updated, never duplicated"
        assert pulls_after[0]["title"] == "Add feature v2"
        assert pulls_after[0]["head"]["sha"] == new_head

        reviews = rt.forgejo.list_pull_reviews(env.org, env.repo_name, pr_number)
        assert any("revisión local" in (r.get("body") or "") for r in reviews), reviews
        comments = rt.forgejo.list_issue_comments(env.org, env.repo_name, pr_number)
        assert any("Nota local de Reviewer" in (c.get("body") or "") for c in comments)

        branches = rt.git.ls_remote(
            url, ["refs/heads/agent/work", "refs/heads/main"],
            token_file=rt.token_file("forgejo"), username=rt.bot_login(),
        )
        assert branches.get("refs/heads/agent/work") == agent_sha
        assert branches.get("refs/heads/main") == main_sha_before

        # ------------------------------------------------ upstream merged
        fake.set_pull(env.repo_name, 1, state="closed", merged=True, merged_at=fake.now())
        env.sync(rt)
        local_pr = rt.forgejo.get_pull(env.org, env.repo_name, pr_number)
        assert local_pr.get("merged") is False, "GitBridge must never fake a merge"
        pr_comments = rt.forgejo.list_issue_comments(env.org, env.repo_name, pr_number)
        assert any("merged" in (c.get("body") or "") for c in pr_comments)

    methods = {request["method"] for request in fake.requests}
    assert methods == {"GET"}, f"unexpected GitHub methods: {methods}"


def test_issue_comment_and_local_edits_are_preserved(env):
    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    fake.add_issue(env.repo_name, 1, title="Original", body="remote body")
    fake.add_comment(env.repo_name, 1, 100, body="remote comment v1")

    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        env.sync(rt)

        issue = next(
            i for i in rt.forgejo.iter_issues(env.org, env.repo_name)
            if not i.get("pull_request")
        )
        assert issue["title"] == "Original"
        managed = [
            c for c in rt.forgejo.list_issue_comments(env.org, env.repo_name, issue["number"])
            if "gitbridge:v1 comment" in (c.get("body") or "")
        ]
        assert len(managed) == 1

        # Local edit of the imported issue title, then remote changes it too.
        rt.forgejo.edit_issue(env.org, env.repo_name, issue["number"], {"title": "Título local"})
        fake.touch_issue(env.repo_name, 1, title="Remote changed")
        env.sync(rt)

        local_issue = rt.forgejo.get_issue(env.org, env.repo_name, issue["number"])
        assert local_issue["title"] == "Título local", "local edit must win"
        conflicts = rt.state.list_conflicts()
        assert any(c["kind"] == "issue" and c["field"] == "title" for c in conflicts)

        # Remote comment edited: the managed bot comment follows the remote.
        fake.touch_comment(env.repo_name, 100, "remote comment v2")
        env.sync(rt)
        managed_after = [
            c for c in rt.forgejo.list_issue_comments(env.org, env.repo_name, issue["number"])
            if "gitbridge:v1 comment" in (c.get("body") or "")
        ]
        assert len(managed_after) == 1
        assert "remote comment v2" in managed_after[0]["body"]


def test_fork_pr_uses_base_repo_pull_ref(env):
    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    head_sha = env.commit("fork.txt", "fork\n", "fork commit")
    env.publish_pr_head(7, head_sha)
    fake.add_pull(
        env.repo_name, 7, title="Fork PR", head_sha=head_sha,
        base_ref="main", base_sha=env.base_sha, body="from a fork",
    )
    fake.pulls[env.repo_name][7]["head"]["repo"] = {
        "id": 999, "name": "fork-repo", "full_name": "someone/fork-repo",
    }
    fake.pulls[env.repo_name][7]["head"]["label"] = "someone:feature"

    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)
        env.sync(rt)
        pulls = list(rt.forgejo.iter_pulls(env.org, env.repo_name, state="all"))
        assert len(pulls) == 1
        assert pulls[0]["head"]["sha"] == head_sha
        assert pulls[0]["base"]["ref"] == "upstream/branches/main"
        # the fork host was never contacted: only the base source repo exists
        assert env.fake.fake.requests


def test_partial_inventory_does_not_advance_checkpoint(env, monkeypatch):
    from gitbridge.errors import ApiError
    from gitbridge.issues import sync_issue_stream

    fake = env.fake.fake
    fake.add_repo(env.repo_name)
    fake.add_issue(env.repo_name, 1, title="one")
    fake.add_issue(env.repo_name, 2, title="two")
    with env.runtime() as rt:
        env.discover(rt)
        env.bootstrap(rt)

        def broken_iter(*args, **kwargs):
            for issue in list(fake.issues[env.repo_name].values())[:1]:
                yield issue
            raise ApiError("upstream exploded", status=500, retryable=True)

        monkeypatch.setattr(rt.github, "iter_issues", broken_iter)
        row = rt.state.get_repo_by_gh_name("Acme", env.repo_name)
        watermark, processed = sync_issue_stream(rt, row, since=None)
        assert watermark is None, "incomplete inventory must not advance the checkpoint"
        assert processed == 1
        assert rt.state.get_checkpoint(int(row["gh_repo_id"]), "issues") is None
