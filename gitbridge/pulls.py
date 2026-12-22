"""Native Forgejo pull requests mirrored from GitHub PRs.

The PR head always comes from ``refs/pull/<n>/head`` of the *base* repository
(never from a fork URL) and is pushed to ``upstream/pr/<n>``.  The PR base is
the mirrored upstream branch, never the local working branch.
"""

from __future__ import annotations

import json
from typing import Any

from . import markers
from .errors import ApiError, is_systemic
from .forgejo_sync import RepoSession
from .git_sync import cache_repo, ensure_base_branch, fetch_pr_head, ref_exists_remotely, snapshot_ref, _push_managed
from .runtime import Runtime


def pr_marker(repo_id: int, pr_id: int) -> str:
    return markers.make_marker("pr", github_repo_id=repo_id, github_pr_id=pr_id)


def review_marker(repo_id: int, review_id: int) -> str:
    return markers.make_marker("review", github_repo_id=repo_id, github_review_id=review_id)


def _pr_body(marker: str, gh_pr: dict[str, Any], label: str) -> str:
    return markers.issue_body(
        marker=marker,
        html_url=gh_pr.get("html_url") or "",
        label=label,
        author=(gh_pr.get("user") or {}).get("login"),
        created_at=gh_pr.get("created_at"),
        original=gh_pr.get("body"),
    )


def _remote_state(gh_pr: dict[str, Any]) -> str:
    if gh_pr.get("merged_at") or gh_pr.get("merged"):
        return "merged"
    return gh_pr.get("state") or "unknown"


def _archive_unavailable(
    rt: Runtime, session: RepoSession, gh_pr: dict[str, Any], marker: str, reason: str, status: str
) -> str:
    pr_id = int(gh_pr["id"])
    rt.archive_json(session.repo_id, "pr", pr_id, gh_pr)
    existing = rt.state.get_object(session.repo_id, "pr", pr_id)
    rt.state.upsert_object(
        session.repo_id, "pr", pr_id,
        source_number=int(gh_pr["number"]),
        marker=marker,
        dest_number=(existing or {}).get("dest_number"),
        dest_id=(existing or {}).get("dest_id"),
        remote_state=_remote_state(gh_pr),
        remote_updated_at=gh_pr.get("updated_at"),
        status=status,
        detail=reason,
    )
    rt.stats.inc(f"pulls.{status}")
    return status


def _is_unchanged(rt: Runtime, repo_id: int, summary: dict[str, Any]) -> bool:
    """Decide from the list entry alone, without one API call per PR."""
    obj = rt.state.get_object(repo_id, "pr", int(summary["id"]))
    if not obj or obj.get("remote_updated_at") != summary.get("updated_at"):
        return False
    if obj.get("status") == "archived":
        return True
    if obj.get("status") != "active" or not obj.get("dest_number"):
        return False
    ref = rt.state.get_ref(repo_id, rt.mapper.pr_ref(int(summary["number"])))
    head = (summary.get("head") or {}).get("sha")
    return _remote_state(summary) == "merged" or bool(ref and ref.get("last_pushed_sha") == head)


def sync_pull(rt: Runtime, session: RepoSession, summary: dict[str, Any], *, force: bool = False) -> str:
    repo_id = session.repo_id
    owner, name = session.repo_row["gh_owner"], session.repo_row["gh_name"]
    number = int(summary["number"])
    if not force and _is_unchanged(rt, repo_id, summary):
        return "unchanged"
    pr = rt.github.get_pull(owner, name, number)
    pr_id = int(pr["id"])
    marker = pr_marker(repo_id, pr_id)
    obj = rt.state.get_object(repo_id, "pr", pr_id)

    label = f"{rt.config.github.organization}/{name}#{number}"
    desired_body = _pr_body(marker, pr, label)
    desired_title = pr.get("title") or f"PR #{number}"
    remote_state = _remote_state(pr)
    head_sha = (pr.get("head") or {}).get("sha") or ""
    base_branch = (pr.get("base") or {}).get("ref") or ""

    if not head_sha or not base_branch:
        return _archive_unavailable(rt, session, pr, marker, "PR payload without head/base", "archived")

    # A merged PR cannot be represented as a native PR (base contains head).
    if remote_state == "merged" and (obj is None or not obj.get("dest_number")):
        return _archive_unavailable(
            rt, session, pr, marker,
            "merged upstream: base already contains head; archived to avoid a fake merge",
            "archived",
        )

    cache = cache_repo(rt, session.repo_row)
    local_head_ref = fetch_pr_head(rt, session.repo_row, number, head_sha)
    if local_head_ref is None:
        return _archive_unavailable(
            rt, session, pr, marker,
            f"refs/pull/{number}/head unavailable or SHA did not match after retry",
            "head_unavailable",
        )
    fetched_sha = rt.git.rev_parse(cache, local_head_ref)
    if fetched_sha != head_sha:
        return _archive_unavailable(
            rt, session, pr, marker, "head SHA verification failed", "head_mismatch"
        )

    base_sha = ensure_base_branch(rt, session.repo_row, base_branch)
    if base_sha is None:
        return _archive_unavailable(
            rt, session, pr, marker, f"base branch {base_branch!r} unavailable", "base_unavailable"
        )

    dest_ref = rt.mapper.pr_ref(number)
    remote_sha = ref_exists_remotely(rt, session.repo_row, dest_ref)

    # Do not push into the head of an upstream-merged PR when a local PR
    # exists: a manual merge in Forgejo would auto-close it as merged, faking
    # history.  The mirror ref keeps its last verified value.
    ref_conflict = False
    skip_push = remote_state == "merged" and bool(obj and obj.get("dest_number"))
    if not skip_push:
        prior = rt.state.get_ref(repo_id, dest_ref)
        if (
            prior
            and prior.get("last_pushed_sha")
            and prior["last_pushed_sha"] != fetched_sha
            and remote_sha
            and not rt.git.is_ancestor(cache, prior["last_pushed_sha"], fetched_sha)
        ):
            snapshot_ref(
                rt, session.repo_row, cache,
                archive_ref=rt.mapper.archive_pr_ref(number, prior["last_pushed_sha"]),
                source_name=f"pr/{number}",
                old_sha=prior["last_pushed_sha"],
                local_ref=f"refs/cache/archive/pr/{number}/{prior['last_pushed_sha'][:12]}",
            )
        status = _push_managed(
            rt, session.repo_row, cache,
            src_ref=local_head_ref, dest_ref=dest_ref,
            source_kind="pr", source_name=str(number), source_sha=fetched_sha,
            remote_sha=remote_sha,
        )
        if status == "conflict":
            # The head cannot move, but title, labels and remote state still can.
            if not (obj and obj.get("dest_number")):
                return "ref_conflict"
            ref_conflict = True

    if obj and obj.get("dest_number"):
        return _update_pull(
            rt, session, pr, obj,
            index=int(obj["dest_number"]),
            desired_title=desired_title,
            desired_body=desired_body,
            base_branch=base_branch,
            head_sha=head_sha,
            remote_state=remote_state,
            ref_conflict=ref_conflict,
        )
    return _create_pull(
        rt, session, pr,
        marker=marker,
        desired_title=desired_title,
        desired_body=desired_body,
        base_branch=base_branch,
        head_sha=head_sha,
        remote_state=remote_state,
    )


def _create_pull(
    rt: Runtime,
    session: RepoSession,
    gh_pr: dict[str, Any],
    *,
    marker: str,
    desired_title: str,
    desired_body: str,
    base_branch: str,
    head_sha: str,
    remote_state: str,
) -> str:
    repo_id = session.repo_id
    pr_id = int(gh_pr["id"])
    number = int(gh_pr["number"])
    key = f"pr:{repo_id}:{pr_id}"
    pending = session.begin_pending(
        key, "pr", marker,
        {"title": desired_title, "head": rt.mapper.pr_branch_name(number),
         "base": rt.mapper.branch_name_for_pr_base(base_branch)},
    )

    def recovered(index: int) -> str:
        _update_pull(
            rt, session, gh_pr, rt.state.get_object(repo_id, "pr", pr_id) or {},
            index=index, desired_title=desired_title, desired_body=desired_body,
            base_branch=base_branch, head_sha=head_sha, remote_state=remote_state,
        )
        return "recovered"

    if pending.get("state") == "done" and pending.get("dest_id"):
        matches = [
            m for m in session.find_pull_matches(marker)
            if int(m["id"]) == int(pending["dest_id"])
            and (m.get("user") or {}).get("login") == rt.bot_login()
        ]
        if len(matches) == 1:
            rt.state.upsert_object(
                repo_id, "pr", pr_id, source_number=number, dest_id=int(matches[0]["id"]),
                dest_number=int(matches[0]["number"]), marker=marker,
            )
            return recovered(int(matches[0]["number"]))
        rt.state.mark_pending(key, state="indeterminate", detail="done intent without unique local match")
        return "indeterminate"
    # "done" without an object id: a creation whose reply was lost.
    if pending.get("state") in ("intent", "retry", "done"):
        matches = session.find_pull_matches(marker)
        adopted = session.adopt_pending(key, candidate_kind="pr", matches=matches)
        if adopted is not None:
            rt.state.upsert_object(
                repo_id, "pr", pr_id, source_number=number, dest_id=int(adopted["id"]),
                dest_number=int(adopted["number"]), marker=marker,
            )
            return recovered(int(adopted["number"]))
    if pending.get("state") == "indeterminate":
        return "indeterminate"
    if rt.dry_run:
        rt.stats.inc("pulls.dry_run")
        return "pending"

    try:
        created = session.forgejo.create_pull(
            session.owner, session.name,
            title=desired_title,
            body=desired_body,
            head=rt.mapper.pr_branch_name(number),
            base=rt.mapper.branch_name_for_pr_base(base_branch),
        )
    except ApiError as exc:
        # The PR may exist despite the error: the next cycle looks for its
        # marker before trying again.
        rt.state.mark_pending(
            key, state="retry", detail=f"create failed: {exc.status}", increment_retry=True
        )
        if is_systemic(exc):
            raise
        rt.archive_json(repo_id, "pr", pr_id, gh_pr)
        rt.state.upsert_object(
            repo_id, "pr", pr_id, source_number=number, marker=marker,
            remote_state=remote_state, remote_updated_at=gh_pr.get("updated_at"),
            status="create_failed", detail=f"Forgejo rejected native PR: {exc.status} {exc}",
        )
        rt.state.add_conflict(
            repo_id, "pr", pr_id, "create",
            detail=f"native PR creation failed: HTTP {exc.status}",
        )
        return "create_failed"

    rt.state.finish_pending(key, dest_id=int(created["id"]))
    rt.state.clear_conflicts(repo_id, "pr", pr_id, "create")
    applied = {
        "title": desired_title, "body": desired_body,
        "base": rt.mapper.branch_name_for_pr_base(base_branch),
    }
    created_head = ((created.get("head") or {}).get("sha")) or ""
    created_base = ((created.get("base") or {}).get("ref")) or ""
    status = "created"
    detail = None
    if created_head and created_head != head_sha:
        status = "head_mismatch"
        detail = f"Forgejo PR head {created_head} != GitHub head {head_sha}"
        rt.state.add_conflict(repo_id, "pr", pr_id, "head", remote_value=head_sha, local_value=created_head, detail=detail)
    if created_base and created_base != rt.mapper.branch_name_for_pr_base(base_branch):
        status = "base_mismatch"
        detail = f"Forgejo PR base {created_base} != expected"
        rt.state.add_conflict(repo_id, "pr", pr_id, "base", remote_value=base_branch, local_value=created_base, detail=detail)
    rt.state.upsert_object(
        repo_id, "pr", pr_id,
        source_number=number, dest_id=int(created["id"]), dest_number=int(created["number"]),
        marker=marker, last_applied_json=json.dumps(applied, sort_keys=True),
        remote_state=remote_state, remote_updated_at=gh_pr.get("updated_at"),
        status=status, detail=detail,
    )
    rt.stats.inc("pulls.created")
    _sync_pull_metadata(rt, session, gh_pr, int(created["number"]), remote_state, applied)
    rt.state.upsert_object(
        repo_id, "pr", pr_id, last_applied_json=json.dumps(applied, sort_keys=True)
    )
    return status


def _update_pull(
    rt: Runtime,
    session: RepoSession,
    gh_pr: dict[str, Any],
    obj: dict[str, Any],
    *,
    index: int,
    desired_title: str,
    desired_body: str,
    base_branch: str,
    head_sha: str,
    remote_state: str,
    ref_conflict: bool = False,
) -> str:
    repo_id = session.repo_id
    pr_id = int(gh_pr["id"])
    try:
        local = session.forgejo.get_pull(session.owner, session.name, index)
    except ApiError as exc:
        if exc.status != 404:
            raise
        rt.state.upsert_object(
            repo_id, "pr", pr_id,
            status="local_missing", detail="mapped local PR not found; not recreating",
        )
        rt.state.add_conflict(
            repo_id, "pr", pr_id, "local_missing",
            detail="local PR disappeared; human decision required",
        )
        return "local_missing"
    if local.get("merged") or local.get("merged_at"):
        rt.state.upsert_object(
            repo_id, "pr", pr_id, remote_state=remote_state,
            remote_updated_at=gh_pr.get("updated_at"), status="local_merged_preserved",
        )
        _sync_pull_metadata(rt, session, gh_pr, index, remote_state, None)
        return "local_merged_preserved"

    last = json.loads(obj.get("last_applied_json") or "{}")
    new_last = dict(last)
    changes, conflicted = session.merge_fields(
        "pr", pr_id,
        [
            ("title", local.get("title"), desired_title),
            ("body", local.get("body"), desired_body),
            ("base", (local.get("base") or {}).get("ref"), rt.mapper.branch_name_for_pr_base(base_branch)),
        ],
        last, new_last,
    )
    outcome = "conflict" if conflicted or ref_conflict else "ok"

    local_state = local.get("state")
    if local_state == "closed" and remote_state == "open":
        rt.state.add_conflict(
            repo_id, "pr", pr_id, "state",
            local_value="closed", remote_value="open",
            detail="PR closed locally while open upstream; not reopening",
        )
        outcome = "conflict_state"

    if changes and not rt.dry_run:
        session.forgejo.edit_pull(session.owner, session.name, index, changes)

    if not rt.dry_run and not ref_conflict and remote_state != "merged":
        # Forgejo refreshes the PR head asynchronously after a push.
        for attempt in range(5):
            refreshed = session.forgejo.get_pull(session.owner, session.name, index)
            local_head = (refreshed.get("head") or {}).get("sha")
            if not local_head or local_head == head_sha:
                break
            if attempt < 4:
                rt.sleep(1.0)
        if not local_head or local_head == head_sha:
            rt.state.clear_conflicts(repo_id, "pr", pr_id, "head_sha")
        else:
            rt.state.add_conflict(
                repo_id, "pr", pr_id, "head_sha",
                local_value=local_head, remote_value=head_sha,
                detail="Forgejo PR head does not match mirrored branch after update",
            )
            outcome = "conflict"

    if _sync_pull_metadata(rt, session, gh_pr, index, remote_state, new_last) and outcome == "ok":
        outcome = "conflict"
    rt.state.upsert_object(
        repo_id, "pr", pr_id,
        dest_number=index, last_applied_json=json.dumps(new_last, sort_keys=True),
        remote_state=remote_state, remote_updated_at=gh_pr.get("updated_at"),
        status="conflict_state" if outcome == "conflict_state" else ("conflict" if outcome == "conflict" else "active"),
    )
    return outcome


def _sync_pull_metadata(
    rt: Runtime, session: RepoSession, gh_pr: dict[str, Any], index: int, remote_state: str,
    new_last: dict[str, Any] | None,
) -> bool:
    """Labels, milestone and remote state.  Returns True on a new conflict.

    ``new_last`` is None when the local PR is frozen (merged by a human).
    """
    detail = [f"Actualizado en GitHub: `{gh_pr.get('updated_at')}`"]
    if gh_pr.get("merged_at"):
        detail.append(f"Fusionado en GitHub: `{gh_pr['merged_at']}` (no se replica la fusión)")
    if gh_pr.get("base"):
        detail.append(f"Base remota: `{gh_pr['base'].get('ref')}`")
    if gh_pr.get("head"):
        detail.append(f"Head remoto: `{gh_pr['head'].get('sha')}`")
    session.update_state_comment(
        index,
        marker_kind="pr",
        source_id=int(gh_pr["id"]),
        remote_state=remote_state,
        detail_lines=detail,
        updated_at=gh_pr.get("updated_at") or "",
        html_url=gh_pr.get("html_url") or "",
    )
    local = session.forgejo.get_issue(session.owner, session.name, index)
    names = [label["name"] for label in local.get("labels") or []]
    conflicted = False
    if new_last is not None:
        if rt.config.sync.sync_labels:
            names = session.apply_labels(index, gh_pr.get("labels") or [], local.get("labels") or [])
        if rt.config.sync.sync_milestones and gh_pr.get("milestone"):
            conflicted = session.apply_milestone(
                "pr", int(gh_pr["id"]), index, gh_pr["milestone"], local, new_last
            )
    if rt.config.sync.sync_labels:
        session.reconcile_state_label(index, names, remote_state)
    return conflicted


def sync_reviews(rt: Runtime, session: RepoSession, gh_pr: dict[str, Any], index: int) -> int:
    """Archive reviews and inline comments; optionally post a summary comment.

    Never creates APPROVE / REQUEST_CHANGES events.
    """
    owner, name = session.repo_row["gh_owner"], session.repo_row["gh_name"]
    number = int(gh_pr["number"])
    archived = 0
    reviews = list(rt.github.iter_pull_reviews(owner, name, number))
    inline = list(rt.github.iter_pull_review_comments(owner, name, number))
    for review in reviews:
        review_id = int(review["id"])
        rt.state.store_payload(session.repo_id, "review", review_id, review)
        rt.archive_json(session.repo_id, "review", review_id, review)
        archived += 1
        if not rt.config.sync.sync_reviews:
            continue
        marker = review_marker(session.repo_id, review_id)
        obj = rt.state.get_object(session.repo_id, "review", review_id)
        if obj and obj.get("dest_id"):
            continue
        body = (
            f"{marker}\n> Revisión de GitHub archivada · autor `{(review.get('user') or {}).get('login')}`"
            f" · estado `{review.get('state')}` · `{review.get('submitted_at')}`\n\n"
            f"{review.get('body') or ''}\n"
        )
        if not rt.dry_run:
            # Reuse a comment whose creation was interrupted before the commit.
            created = next(
                (
                    c for c in session.comments(index)
                    if markers.has_marker(c.get("body"), marker)
                    and (c.get("user") or {}).get("login") == rt.bot_login()
                ),
                None,
            ) or session.forgejo.create_issue_comment(session.owner, session.name, index, body)
            rt.state.upsert_object(
                session.repo_id, "review", review_id, parent_source_id=number,
                dest_id=int(created["id"]), dest_number=index, marker=marker,
                last_applied_json=json.dumps({"body": body}), status="active",
            )
        rt.stats.inc("reviews.commented")
    for comment in inline:
        comment_id = int(comment["id"])
        rt.state.store_payload(session.repo_id, "review_comment", comment_id, comment)
        rt.archive_json(session.repo_id, "review_comment", comment_id, comment)
        archived += 1
    return archived


def sync_pull_stream(rt: Runtime, repo_row: dict[str, Any], *, force: bool = False) -> dict[str, int]:
    session = RepoSession(rt, repo_row)
    stats = {"processed": 0, "unchanged": 0, "created": 0, "updated": 0, "archived": 0, "conflicts": 0}
    for summary in rt.github.iter_pulls(repo_row["gh_owner"], repo_row["gh_name"], state="all"):
        source_id = int(summary.get("id") or 0)
        try:
            result = sync_pull(rt, session, summary, force=force)
            if rt.config.sync.sync_reviews and result != "unchanged":
                obj = rt.state.get_object(session.repo_id, "pr", source_id)
                if obj and obj.get("dest_number"):
                    sync_reviews(rt, session, summary, int(obj["dest_number"]))
        except Exception as exc:  # noqa: BLE001 - isolate one PR
            rt.state.add_conflict(
                session.repo_id, "pr", source_id, "sync",
                detail=f"{type(exc).__name__}: {exc}",
            )
            rt.stats.inc("items.failed")
            stats["conflicts"] += 1
            if is_systemic(exc):
                break
            continue
        if result == "unchanged":
            stats["unchanged"] += 1
            continue
        rt.state.clear_conflicts(session.repo_id, "pr", source_id, "sync")
        stats["processed"] += 1
        if result in ("created", "recovered"):
            stats["created"] += 1
        elif result in ("conflict", "conflict_state", "ref_conflict", "head_mismatch", "base_mismatch"):
            stats["conflicts"] += 1
        elif result in ("archived", "head_unavailable", "base_unavailable", "create_failed", "indeterminate"):
            stats["archived"] += 1
        else:
            stats["updated"] += 1
    return stats
