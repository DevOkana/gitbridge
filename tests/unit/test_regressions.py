"""One test per defect found in the December 2026 review."""

import json
import os
import subprocess
import threading
from dataclasses import replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace as NS

import pytest

from gitbridge import bootstrap, cli, git_sync, issues, markers, pulls, reconcile, service
from gitbridge.config import load_config
from gitbridge.errors import ApiError, SecurityError, StateError
from gitbridge.forgejo import ForgejoClient
from gitbridge.forgejo_sync import RepoSession, managed_label_name, managed_state_label
from gitbridge.http import ApiClient, iter_github_pages
from gitbridge.report import write_report
from gitbridge.runtime import Runtime
from gitbridge.security import Secret, UrlPolicy, redact

from .test_config import write_config


def git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def commit(src, message="c"):
    git(src, "commit", "-q", "--allow-empty", "-m", message)
    return git(src, "rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path):
    """Runtime wired to two local Git repositories and stub API clients."""
    src, dst = tmp_path / "src", tmp_path / "dst.git"
    git(tmp_path, "init", "-q", "-b", "main", str(src))
    commit(src, "first")
    git(tmp_path, "init", "-q", "--bare", str(dst))
    rt = Runtime(load_config(write_config(tmp_path)), sleep=lambda s: None, allow_file_remotes=True)
    rt._bot_login = "bot"
    rt.github_git_url = lambda owner, name: str(src)
    rt.forgejo_git_url = lambda owner, name: str(dst)
    rt.state.upsert_repo(gh_repo_id=1, gh_full_name="Acme/r", gh_name="r", gh_owner="Acme",
                         gh_private=True, gh_default_branch="main")
    rt.state.set_repo_mapping(1, local_owner="Acme", local_name="r", local_repo_id=9,
                              mapping_state="bootstrapped")
    yield NS(rt=rt, src=src, dst=dst, row=rt.state.get_repo(1), state=rt.state)
    rt.close()


def dest_refs(world):
    out = git(world.dst, "for-each-ref", "--format=%(refname) %(objectname)")
    return dict(line.split() for line in out.splitlines())


# ------------------------------------------------------------------ security
def test_git_reads_github_but_can_only_push_to_forgejo(tmp_path):
    with Runtime(load_config(write_config(tmp_path))) as rt:
        rt.git.validate_remote(rt.github_git_url("Acme", "r"))
        with pytest.raises(SecurityError, match="github.com"):
            rt.git.push(rt.github_git_url("Acme", "r"), ["refs/heads/a:refs/heads/a"], cwd=str(tmp_path))
        with pytest.raises(SecurityError):
            rt.github.api.get("https://forgejo.example.lan/api/v1/user")


@pytest.mark.parametrize("scheme", ["token", "Bearer", "Basic"])
def test_redact_hides_any_authorization_value(scheme):
    secret = "a1b2" * 10
    assert secret not in redact(f'{{"h": "Authorization: {scheme} {secret}"}}')


def test_private_outputs_are_owner_only(world, tmp_path):
    old = os.umask(0o022)
    try:
        world.state.backup(str(tmp_path / "copy.db"))
        write_report({}, str(tmp_path / "report.json"))
    finally:
        os.umask(old)
    for name in ("copy.db", "report.json"):
        assert (tmp_path / name).stat().st_mode & 0o777 == 0o600


def test_pasted_state_marker_does_not_hijack_a_comment(world):
    state_marker = markers.make_marker("state", github_repo_id=1, github_kind="issue", github_id=600)
    imported = markers.comment_body(marker=issues.comment_marker(1, 77), html_url="", label="",
                                    author="x", created_at="", original="hi " + state_marker)
    comments = [{"id": 1, "body": imported, "user": {"login": "bot"}}]

    def create(owner, name, index, body):
        comments.append({"id": 2, "body": body, "user": {"login": "bot"}})
        return comments[-1]

    world.rt.forgejo = NS(list_issue_comments=lambda *a: comments, create_issue_comment=create)
    result = RepoSession(world.rt, world.row).update_state_comment(
        1, marker_kind="issue", source_id=600, remote_state="open", detail_lines=[], updated_at="")
    assert result == "created"
    assert comments[0]["body"] == imported


@pytest.mark.parametrize("repo,code", [
    ({"private": False}, "destination_public"),
    ({"private": True, "has_actions": True}, "actions_enabled"),
    ({"private": True, "mirror": True}, "push_mirror"),
])
def test_sync_and_reconcile_share_the_destination_gate(world, repo, code):
    # Any write or GitHub read would fail: the stub has no such methods.
    world.rt.forgejo = NS(get_repo=lambda *a: repo, list_push_mirrors=lambda *a: [1] if repo.get("mirror") else [])
    world.rt.github = NS()
    result = service.sync_repo(world.rt, world.row, force=True)
    assert result["blocked"] == code and service.has_errors({"r": result})
    with pytest.raises(SecurityError):
        reconcile.reconcile_repo(world.rt, world.row)


def test_adoption_privatizes_and_disables_actions(world):
    repo = {"id": 3, "name": "r", "private": False, "full_name": "Acme/r", "has_actions": True}
    world.rt.config = replace(world.rt.config, safety=replace(world.rt.config.safety, allow_adoption=True))
    world.rt.forgejo = NS(get_repo=lambda *a: dict(repo), list_push_mirrors=lambda *a: [],
                          list_hooks=lambda *a: [], edit_repo=lambda o, n, changes: repo.update(changes))
    local, mode = bootstrap._ensure_repo(world.rt, world.row, adopt_confirm=True, make_private=True)
    assert (mode, local["private"], local["has_actions"]) == ("adopted", True, False)


# ---------------------------------------------------------------------- http
@pytest.fixture
def broken_server():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(self.command)
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(self.server.status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.status = 502
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd, hits
    httpd.shutdown()
    httpd.server_close()


def test_post_is_never_repeated_blindly(broken_server):
    httpd, hits = broken_server
    client = ApiClient(f"http://127.0.0.1:{httpd.server_port}", name="forgejo",
                       policy=UrlPolicy(frozenset({"127.0.0.1"}), allow_http_loopback=True),
                       allowed_methods=frozenset({"POST"}), sleep=lambda s: None, max_retries=2)
    with pytest.raises(ApiError):
        client.post("issues", json_body={})
    assert len(hits) == 1
    httpd.status = 429  # rejected before doing anything: safe
    with pytest.raises(ApiError):
        client.post("issues", json_body={})
    assert len(hits) == 1 + 3


def test_api_budget_and_page_limit_fail_loudly():
    client = ApiClient("https://api.github.com", name="github",
                       policy=UrlPolicy(frozenset({"api.github.com"})), max_requests=0)
    with pytest.raises(ApiError, match="budget"):
        client.get("user")
    page = NS(json=lambda: [1], header=lambda n: '<https://x/next>; rel="next"', status=200, url="")
    with pytest.raises(ApiError, match="pages"):
        list(iter_github_pages(NS(get=lambda *a, **k: page), "x", max_pages=3))


# ----------------------------------------------------------------------- git
def test_fast_forward_creates_no_snapshot_but_rewrite_does(world):
    git_sync.sync_refs(world.rt, world.row)
    for i in range(3):
        old = commit(world.src, str(i))
        git_sync.sync_refs(world.rt, world.row)
    assert not [r for r in dest_refs(world) if "upstream-history" in r]
    git(world.src, "commit", "-q", "--amend", "--allow-empty", "-m", "rewritten")
    git_sync.sync_refs(world.rt, world.row)
    refs = dest_refs(world)
    assert refs[f"refs/heads/upstream-history/branches/main/{old[:12]}"] == old
    assert refs["refs/heads/upstream/branches/main"] == git(world.src, "rev-parse", "HEAD")


def test_moved_tag_does_not_stop_other_refs(world):
    git(world.src, "tag", "a-moved")
    git_sync.sync_refs(world.rt, world.row)
    kept = dest_refs(world)["refs/tags/upstream/a-moved"]
    commit(world.src)
    git(world.src, "tag", "-f", "a-moved")
    git(world.src, "tag", "z-new")
    stats = git_sync.sync_refs(world.rt, world.row)
    refs = dest_refs(world)
    assert refs["refs/tags/upstream/a-moved"] == kept
    assert "refs/tags/upstream/z-new" in refs
    assert (stats["conflicts"], stats["failed"]) == (1, 0)


def test_crash_between_push_and_commit_recovers(world):
    git_sync.sync_refs(world.rt, world.row)
    commit(world.src)
    git(world.src, "push", "-q", str(world.dst), "main:refs/heads/upstream/branches/main")
    git_sync.sync_refs(world.rt, world.row)
    head = commit(world.src)
    assert git_sync.sync_refs(world.rt, world.row)["conflicts"] == 0
    assert dest_refs(world)["refs/heads/upstream/branches/main"] == head


def test_ref_limit_does_not_mark_branches_deleted(world):
    for name in "abc":
        git(world.src, "branch", name)
    git_sync.sync_refs(world.rt, world.row)
    git_sync.sync_refs(world.rt, world.row, max_refs=2)
    assert {r["status"] for r in world.state.list_refs(1)} == {"synced"}


def test_unchanged_refs_are_not_fetched_again(world, monkeypatch):
    git_sync.sync_refs(world.rt, world.row)
    monkeypatch.setattr(world.rt.git, "fetch", lambda *a, **k: pytest.fail("needless fetch"))
    assert git_sync.sync_refs(world.rt, world.row)["skipped"] == 1


# ------------------------------------------------------------- pull requests
def gh_pr(sha="", **extra):
    return {"id": 11, "number": 1, "title": "t", "body": "b", "state": "open",
            "updated_at": "2026-01-01T00:00:00Z", "head": {"sha": sha}, "base": {"ref": "main"},
            "user": {"login": "u"}, **extra}


def test_unchanged_pulls_cost_no_api_calls(world):
    world.state.upsert_object(1, "pr", 11, source_number=1, dest_number=1,
                              remote_updated_at="2026-01-01T00:00:00Z", status="active")
    world.state.upsert_object(1, "pr", 12, source_number=2, remote_updated_at="2026-01-01T00:00:00Z",
                              status="archived")
    world.state.upsert_ref(1, "refs/heads/upstream/pr/1", source_kind="pr", source_name="1",
                           source_sha="s", last_pushed_sha="s")
    listed = [gh_pr("s"), gh_pr("x", id=12, number=2, merged_at="2026")]
    world.rt.github = NS(iter_pulls=lambda *a, **k: iter(listed), get_pull=lambda *a: pytest.fail("API call"))
    assert pulls.sync_pull_stream(world.rt, world.row)["unchanged"] == 2


def test_pull_created_with_lost_reply_is_adopted(world):
    git(world.src, "checkout", "-q", "-b", "feature")
    sha = commit(world.src)
    git(world.src, "update-ref", "refs/pull/1/head", sha)
    local = []

    def create(owner, name, *, title, body, head, base):
        assert not local, "duplicated PR"
        local.append({"id": 1, "number": 1, "title": title, "body": body, "state": "open",
                      "head": {"sha": sha}, "base": {"ref": base}, "user": {"login": "bot"}})
        raise ApiError("timeout", retryable=True)

    comments = []
    world.rt.forgejo = NS(
        create_pull=create, get_pull=lambda *a: local[0], get_issue=lambda *a: {"labels": []},
        find_pull_by_marker=lambda o, n, m: [p for p in local if markers.has_marker(p["body"], m)],
        list_issue_comments=lambda *a: comments, list_labels=lambda *a: [],
        create_label=lambda *a: {"id": 1}, add_issue_labels=lambda *a: None,
        create_issue_comment=lambda o, n, i, b: {"id": 1})
    world.rt.github = NS(iter_pulls=lambda *a, **k: iter([gh_pr(sha)]), get_pull=lambda *a: gh_pr(sha))
    pulls.sync_pull_stream(world.rt, world.row)
    assert world.rt.stats.counters["items.failed"] == 1
    assert pulls.sync_pull_stream(world.rt, world.row)["created"] == 1
    obj = world.state.get_object(1, "pr", 11)
    assert (obj["dest_number"], obj["status"]) == (1, "active")
    assert json.loads(obj["last_applied_json"])["title"] == "t", "needs a baseline for later updates"


def test_one_broken_pull_does_not_stop_the_rest(world, monkeypatch):
    seen = []

    def sync(rt, session, summary, force=False):
        seen.append(summary["id"])
        if summary["id"] == 1:
            raise ValueError("boom")
        return "ok"

    monkeypatch.setattr(pulls, "sync_pull", sync)
    world.rt.github = NS(iter_pulls=lambda *a, **k: iter([{"id": 1}, {"id": 2}]))
    pulls.sync_pull_stream(world.rt, world.row)
    assert seen == [1, 2]


# -------------------------------------------------------- issues and comments
def stamp(i):
    return (datetime(2026, 1, 1) + timedelta(seconds=30 * i)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_comments_on_archived_pulls_do_not_block(world):
    world.state.upsert_object(1, "pr", 500, source_number=5, status="archived")
    world.state.upsert_object(1, "issue", 600, source_number=6, dest_number=1, dest_id=1)
    remote = [{"id": i, "issue_url": f"x/issues/{5 if i < 9 else 6}", "updated_at": stamp(i),
               "created_at": "", "body": "b", "user": {"login": "u"}} for i in range(1, 10)]
    made = []
    world.rt.github = NS(iter_issue_comments_repo=lambda o, n, since=None: iter(remote))
    world.rt.forgejo = NS(list_issue_comments=lambda *a: [],
                          create_issue_comment=lambda *a: made.append(a) or {"id": 1})
    watermark, processed, deferred = issues.sync_comment_stream(world.rt, world.row, since=None)
    assert (len(made), processed, deferred, watermark) == (1, 9, {}, stamp(9))


def test_unknown_parent_holds_checkpoint_not_other_comments(world):
    world.state.upsert_object(1, "issue", 600, source_number=6, dest_number=1, dest_id=1)
    remote = [{"id": 1, "issue_url": "x/issues/99", "updated_at": stamp(1), "body": "", "user": None},
              {"id": 2, "issue_url": "x/issues/6", "updated_at": stamp(2), "body": "", "user": None}]
    made = []
    world.rt.github = NS(iter_issue_comments_repo=lambda o, n, since=None: iter(remote))
    world.rt.forgejo = NS(
        list_issue_comments=lambda *a: made,
        create_issue_comment=lambda o, n, i, b: made.append({"id": 1, "body": b}) or made[-1])
    watermark, _, deferred = issues.sync_comment_stream(world.rt, world.row, since=None)
    assert (len(made), watermark, deferred) == (1, None, {"1": {"count": 1}})
    for _ in range(4):
        watermark, _, deferred = issues.sync_comment_stream(world.rt, world.row, since=None, deferred=deferred)
    assert (len(made), watermark, deferred) == (1, stamp(2), {})


def test_checkpoint_never_moves_backwards(world):
    service._set_watermark(world.rt, 1, "issues", stamp(9))
    service._set_watermark(world.rt, 1, "issues", stamp(1))
    assert world.state.get_checkpoint(1, "issues")["watermark"] == stamp(9)


def test_failed_issue_freezes_checkpoint_but_not_the_stream(world, monkeypatch):
    done = []

    def sync(rt, session, issue):
        if issue["id"] == 2:
            raise ValueError("boom")
        done.append(issue["id"])

    monkeypatch.setattr(issues, "sync_issue", sync)
    world.rt.github = NS(iter_issues=lambda *a, **k: iter([{"id": i, "updated_at": stamp(i)} for i in (1, 2, 3)]))
    assert issues.sync_issue_stream(world.rt, world.row, since=None) == (stamp(1), 2)
    assert done == [1, 3]


# ------------------------------------------------------------ merge/conflicts
def merge(world, last, local, desired):
    new_last = dict(last)
    changes, conflicted = RepoSession(world.rt, world.row).merge_fields(
        "issue", 5, [("title", local, desired)], last, new_last)
    return changes, conflicted, new_last


def test_recovered_object_gets_a_baseline(world):
    _, _, last = merge(world, {}, "t", "t")
    assert merge(world, last, "t", "t2")[0] == {"title": "t2"}


@pytest.mark.parametrize("accept", ["local", "remote"])
def test_resolving_a_conflict_is_effective(world, accept):
    last = {"title": "old"}
    assert merge(world, last, "mine", "theirs")[1] is True
    (conflict,) = world.state.list_conflicts()
    world.state.resolve_conflict(conflict["id"], "decided", accept)
    changes, conflicted, new_last = merge(world, last, "mine", "theirs")
    assert conflicted is False and world.state.list_conflicts() == []
    assert changes == ({"title": "theirs"} if accept == "remote" else {})
    assert new_last == {"title": "theirs"}


def test_accept_remote_ignores_later_local_edits(world):
    merge(world, {"title": "old"}, "mine", "theirs")
    world.state.resolve_conflict(world.state.list_conflicts()[0]["id"], "x", "remote")
    changes, conflicted, _ = merge(world, {"title": "old"}, "edited after deciding", "theirs")
    assert changes == {} and conflicted is True


def test_resolve_rejects_unknown_or_unsupported(world):
    with pytest.raises(StateError):
        world.state.resolve_conflict(99, "x")
    number = world.state.add_conflict(1, "ref", None, "refs/heads/x")
    with pytest.raises(StateError):
        world.state.resolve_conflict(number, "x", "remote")


def test_github_state_label_cannot_collide_with_managed_one():
    assert managed_label_name("state:open") != managed_state_label("open")


def test_old_database_is_migrated(tmp_path):
    import sqlite3
    from gitbridge.state import _SCHEMA_V1, State
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.executescript(_SCHEMA_V1 + ";PRAGMA user_version=1;"
                       "INSERT INTO conflicts (gh_repo_id,kind,field,created_at) VALUES (1,'issue','title','x');")
    conn.close()
    with State(str(tmp_path / "old.db")) as state:
        assert state.list_conflicts()[0]["decision"] is None


# ----------------------------------------------------------- cli and accounts
def test_failed_sync_exits_non_zero(tmp_path, monkeypatch, capsys):
    path = write_config(tmp_path)
    monkeypatch.setattr(cli, "sync_selected", lambda rt, force=False: {"r": {"errors": ["refs: boom"]}})
    assert cli.main(["-c", path, "sync", "--selected", "--apply", "--json"]) == 1
    with Runtime(load_config(path)) as rt:
        assert rt.state.last_runs(1)[0]["status"] == "error"


def test_selected_only_touches_the_allowlist(world, monkeypatch):
    for i, name in ((2, "demo-repo"), (3, "other")):
        world.state.upsert_repo(gh_repo_id=i, gh_full_name=name, gh_name=name, gh_owner="Acme",
                                gh_private=True, gh_default_branch="main")
    created = []
    monkeypatch.setattr(service, "discover", lambda rt: None)
    monkeypatch.setattr(service, "bootstrap_repo", lambda rt, name, **options: created.append(name))
    monkeypatch.setattr(service, "sync_repo", lambda rt, row, force=False: {"errors": []})
    assert service.sync_selected(world.rt) == {}, "creation needs auto_create_new_repos"
    world.rt.config = replace(world.rt.config, safety=replace(world.rt.config.safety, auto_create_new_repos=True))
    assert list(service.sync_selected(world.rt)) == ["demo-repo"]
    assert created == ["demo-repo"]


@pytest.mark.parametrize("login,expected", [("Acme", "user/repos"), ("other", "users/Acme/repos")])
def test_personal_accounts_are_listed(world, login, expected):
    asked = []

    def get(path, params=None, **kwargs):
        asked.append(path)
        body = {"users/Acme": {"type": "User"}, "user": {"login": login}}.get(path, [{"name": "r"}])
        return NS(json=lambda: body, header=lambda n: "", status=200, url=path)

    world.rt.github.api = NS(get=get)
    assert [r["name"] for r in world.rt.github.iter_owner_repos("Acme")] == ["r"]
    assert asked[-1] == expected


def test_forgejo_comments_are_read_once():
    client = ForgejoClient("https://forgejo.example.lan", Secret("x"), policy=UrlPolicy(frozenset({"forgejo.example.lan"})))
    calls = []
    client.api = NS(get=lambda path, **k: calls.append(path) or NS(json=lambda: [{"id": i} for i in range(60)]))
    assert len(client.list_issue_comments("o", "r", 1)) == 60 and len(calls) == 1
