"""Issue, label, milestone and conversation-comment synchronization."""

from __future__ import annotations

import json
from typing import Any

from . import markers
from .errors import ApiError, is_systemic
from .forgejo_sync import RepoSession
from .runtime import Runtime


def issue_marker(repo_id: int, issue_id: int) -> str:
    return markers.make_marker("issue", github_repo_id=repo_id, github_issue_id=issue_id)


def comment_marker(repo_id: int, comment_id: int) -> str:
    return markers.make_marker("comment", github_repo_id=repo_id, github_comment_id=comment_id)


def _parent_number(comment: dict[str, Any]) -> int | None:
    url = comment.get("issue_url") or comment.get("html_url") or ""
    try:
        return int(url.rstrip("/").rsplit("/", 1)[-1])
    except (ValueError, IndexError):
        return None


def find_parent(session: RepoSession, number: int | None) -> dict[str, Any] | None:
    if number is None:
        return None
    for kind in ("issue", "pr"):
        obj = session.state.get_object_by_number(session.repo_id, kind, number)
        if obj and obj.get("dest_number"):
            return obj
    return None


def _apply_issue_fields(
    session: RepoSession,
    *,
    index: int,
    obj: dict[str, Any],
    gh_issue: dict[str, Any],
    desired_title: str,
    desired_body: str,
) -> str:
    rt = session.rt
    try:
        local = session.forgejo.get_issue(session.owner, session.name, index)
    except ApiError as exc:
        if exc.status != 404:
            raise
        rt.state.upsert_object(
            session.repo_id, "issue", int(gh_issue["id"]),
            status="local_missing", detail="mapped local issue not found; not recreating",
        )
        rt.state.add_conflict(
            session.repo_id, "issue", int(gh_issue["id"]), "local_missing",
            detail="local issue disappeared; human decision required",
        )
        return "local_missing"
    last = json.loads(obj.get("last_applied_json") or "{}")
    new_last = dict(last)
    outcome = "ok"

    changes, conflicted = session.merge_fields(
        "issue", int(gh_issue["id"]),
        [("title", local.get("title"), desired_title), ("body", local.get("body"), desired_body)],
        last, new_last,
    )
    if conflicted:
        outcome = "conflict"

    if changes and not rt.dry_run:
        session.forgejo.edit_issue(session.owner, session.name, index, changes)

    state_text = gh_issue.get("state") or "unknown"
    detail = [f"Actualizado en GitHub: `{gh_issue.get('updated_at')}`"]
    if gh_issue.get("state_reason"):
        detail.append(f"Motivo: `{gh_issue['state_reason']}`")
    if gh_issue.get("comments") is not None:
        detail.append(f"Comentarios en GitHub: {gh_issue['comments']}")
    if outcome == "conflict":
        detail.append("Hay un conflicto local registrado; los campos locales se conservan.")

    current_names = [label["name"] for label in (local.get("labels") or [])]
    if rt.config.sync.sync_labels:
        current_names = session.apply_labels(index, gh_issue.get("labels") or [], local.get("labels") or [])

    if rt.config.sync.sync_milestones and gh_issue.get("milestone"):
        if session.apply_milestone(
            "issue", int(gh_issue["id"]), index, gh_issue["milestone"], local, new_last
        ):
            outcome = "conflict"

    if rt.config.sync.sync_labels:
        session.reconcile_state_label(index, current_names, state_text)

    session.update_state_comment(
        index,
        marker_kind="issue",
        source_id=int(gh_issue["id"]),
        remote_state=state_text,
        detail_lines=detail,
        updated_at=gh_issue.get("updated_at") or "",
        html_url=gh_issue.get("html_url") or "",
    )

    rt.state.upsert_object(
        session.repo_id, "issue", int(gh_issue["id"]),
        source_number=int(gh_issue["number"]),
        dest_number=index,
        last_applied_json=json.dumps(new_last, sort_keys=True),
        remote_state=state_text,
        remote_updated_at=gh_issue.get("updated_at"),
        status="conflict" if outcome == "conflict" else "active",
    )
    return outcome


def sync_issue(rt: Runtime, session: RepoSession, gh_issue: dict[str, Any]) -> str:
    repo_id = session.repo_id
    if "pull_request" in gh_issue:
        return "skipped_pull"
    issue_id = int(gh_issue["id"])
    number = int(gh_issue["number"])
    marker = issue_marker(repo_id, issue_id)
    label = f"{rt.config.github.organization}/{session.repo_row['gh_name']}#{number}"
    desired_body = markers.issue_body(
        marker=marker,
        html_url=gh_issue.get("html_url") or "",
        label=label,
        author=(gh_issue.get("user") or {}).get("login"),
        created_at=gh_issue.get("created_at"),
        original=gh_issue.get("body"),
    )
    desired_title = gh_issue.get("title") or "(sin título)"

    obj = rt.state.get_object(repo_id, "issue", issue_id)
    if obj and obj.get("dest_number"):
        return _apply_issue_fields(
            session, index=int(obj["dest_number"]), obj=obj, gh_issue=gh_issue,
            desired_title=desired_title, desired_body=desired_body,
        )

    key = f"issue:{repo_id}:{issue_id}"
    pending = session.begin_pending(
        key, "issue", marker, {"title": desired_title, "body": desired_body}
    )
    if pending.get("state") == "done" and pending.get("dest_id"):
        matches = [
            m for m in session.find_issue_matches(marker)
            if int(m["id"]) == int(pending["dest_id"])
            and (m.get("user") or {}).get("login") == rt.bot_login()
        ]
        if len(matches) == 1:
            rt.state.upsert_object(
                repo_id, "issue", issue_id, source_number=number,
                dest_id=int(matches[0]["id"]), dest_number=int(matches[0]["number"]), marker=marker,
            )
            _apply_issue_fields(
                session, index=int(matches[0]["number"]),
                obj=rt.state.get_object(repo_id, "issue", issue_id) or {}, gh_issue=gh_issue,
                desired_title=desired_title, desired_body=desired_body,
            )
            return "recovered"
        rt.state.mark_pending(key, state="indeterminate", detail="done intent without unique local match")
        return "indeterminate"

    if pending.get("state") in ("intent", "retry"):
        matches = session.find_issue_matches(marker)
        adopted = session.adopt_pending(key, candidate_kind="issue", matches=matches)
        if adopted is not None:
            index = int(adopted["number"])
            rt.state.upsert_object(
                repo_id, "issue", issue_id, source_number=number,
                dest_id=int(adopted["id"]), dest_number=index, marker=marker,
            )
            obj = rt.state.get_object(repo_id, "issue", issue_id) or {}
            return _apply_issue_fields(
                session, index=index, obj=obj, gh_issue=gh_issue,
                desired_title=desired_title, desired_body=desired_body,
            )
    if pending.get("state") == "indeterminate":
        return "indeterminate"

    if rt.dry_run:
        rt.stats.inc("issues.dry_run")
        return "pending"

    created = session.forgejo.create_issue(session.owner, session.name, desired_title, desired_body)
    rt.state.finish_pending(key, dest_id=int(created["id"]))
    rt.state.upsert_object(
        repo_id, "issue", issue_id,
        source_number=number, dest_id=int(created["id"]), dest_number=int(created["number"]),
        marker=marker, last_applied_json=json.dumps({"title": desired_title, "body": desired_body}),
        remote_state=gh_issue.get("state"), remote_updated_at=gh_issue.get("updated_at"),
        status="active",
    )
    rt.stats.inc("issues.created")
    obj = rt.state.get_object(repo_id, "issue", issue_id) or {}
    _apply_issue_fields(
        session, index=int(created["number"]), obj=obj, gh_issue=gh_issue,
        desired_title=desired_title, desired_body=desired_body,
    )
    return "created"


def sync_issue_stream(rt: Runtime, repo_row: dict[str, Any], *, since: str | None, force_full: bool = False) -> tuple[str | None, int]:
    """Sync all issues updated since ``since``. Returns (new checkpoint, processed)."""
    session = RepoSession(rt, repo_row)
    processed = 0
    watermark = since
    complete = True
    frozen = False
    try:
        for gh_issue in rt.github.iter_issues(
            repo_row["gh_owner"], repo_row["gh_name"], since=None if force_full else since
        ):
            source_id = int(gh_issue.get("id") or 0)
            try:
                sync_issue(rt, session, gh_issue)
            except Exception as exc:  # noqa: BLE001 - per-item isolation
                rt.state.add_conflict(
                    session.repo_id, "issue", source_id, "sync",
                    detail=f"{type(exc).__name__}: {exc}",
                )
                rt.stats.inc("items.failed")
                frozen = True  # the checkpoint never moves past a failure
                if is_systemic(exc):
                    break
                continue
            rt.state.clear_conflicts(session.repo_id, "issue", source_id, "sync")
            processed += 1
            if not frozen:
                watermark = gh_issue.get("updated_at") or watermark
    except Exception as exc:  # noqa: BLE001 - incomplete inventory
        rt.state.add_conflict(
            session.repo_id, "stream", None, "issues",
            detail=f"enumeration failed: {type(exc).__name__}: {exc}",
        )
        rt.stats.inc("items.failed")
        complete = False
    else:
        rt.state.clear_conflicts(session.repo_id, "stream", None, "issues")
    return (watermark if complete else None), processed


# ----------------------------------------------------------------- comments

def _parent_is_archived(session: RepoSession, number: int | None) -> bool:
    """The parent is known but has no native counterpart in Forgejo."""
    return number is not None and any(
        session.state.get_object_by_number(session.repo_id, kind, number) for kind in ("issue", "pr")
    )


def _archive_comment(
    rt: Runtime, session: RepoSession, gh_comment: dict[str, Any],
    parent_number: int | None, obj: dict[str, Any] | None,
) -> None:
    """Keep the comment as JSON.  If its parent ever becomes native, the next
    reconciliation creates it."""
    updated_at = gh_comment.get("updated_at")
    if obj and obj.get("status") == "archived" and obj.get("remote_updated_at") == updated_at:
        return
    comment_id = int(gh_comment["id"])
    rt.archive_json(session.repo_id, "comment", comment_id, gh_comment)
    rt.state.upsert_object(
        session.repo_id, "comment", comment_id, parent_source_id=parent_number,
        status="archived", remote_state="present", remote_updated_at=updated_at,
        detail="parent has no native object in Forgejo",
    )
    rt.stats.inc("comments.archived")


def sync_one_comment(rt: Runtime, session: RepoSession, gh_comment: dict[str, Any]) -> str:
    repo_id = session.repo_id
    comment_id = int(gh_comment["id"])
    parent_number = _parent_number(gh_comment)
    parent = find_parent(session, parent_number)
    obj = rt.state.get_object(repo_id, "comment", comment_id)
    if parent is None:
        if (obj and obj.get("status") == "archived") or _parent_is_archived(session, parent_number):
            _archive_comment(rt, session, gh_comment, parent_number, obj)
            return "archived"
        return "deferred"
    parent_index = int(parent["dest_number"])
    marker = comment_marker(repo_id, comment_id)
    label = f"{rt.config.github.organization}/{session.repo_row['gh_name']}#{parent_number}"
    desired = markers.comment_body(
        marker=marker,
        html_url=gh_comment.get("html_url") or "",
        label=label,
        author=(gh_comment.get("user") or {}).get("login"),
        created_at=gh_comment.get("created_at"),
        original=gh_comment.get("body"),
    )

    if obj and obj.get("dest_id"):
        comments = session.comments(parent_index)
        local = next((c for c in comments if int(c["id"]) == int(obj["dest_id"])), None)
        if local is None:
            rt.state.add_conflict(
                repo_id, "comment", comment_id, "missing_local",
                remote_value=desired[:500],
                detail="managed comment no longer exists locally; not recreating",
            )
            rt.state.upsert_object(repo_id, "comment", comment_id, status="conflict")
            return "conflict"
        last = json.loads(obj.get("last_applied_json") or "{}")
        new_last = dict(last)
        changes, conflicted = session.merge_fields(
            "comment", comment_id, [("body", local.get("body"), desired)], last, new_last
        )
        if changes:
            if not rt.dry_run:
                session.forgejo.edit_issue_comment(session.owner, session.name, int(local["id"]), desired)
            session.invalidate()
        rt.state.upsert_object(
            repo_id, "comment", comment_id,
            last_applied_json=json.dumps(new_last),
            remote_state="present", remote_updated_at=gh_comment.get("updated_at"),
            status="conflict" if conflicted else "active",
        )
        return "conflict" if conflicted else ("updated" if changes else "unchanged")

    key = f"comment:{repo_id}:{comment_id}"
    pending = session.begin_pending(key, "comment", marker, {"body": desired, "parent": parent_index})
    if pending.get("state") == "done" and pending.get("dest_id"):
        matches = [
            c for c in session.comments(parent_index)
            if int(c["id"]) == int(pending["dest_id"])
            and markers.has_marker(c.get("body"), marker)
            and (c.get("user") or {}).get("login") == rt.bot_login()
        ]
        if len(matches) == 1:
            rt.state.upsert_object(
                repo_id, "comment", comment_id, parent_source_id=parent_number,
                dest_id=int(matches[0]["id"]), dest_number=parent_index, marker=marker,
                last_applied_json=json.dumps({"body": matches[0].get("body")}),
                remote_state="present", status="active",
            )
            return "recovered"
        rt.state.mark_pending(key, state="indeterminate", detail="done intent without unique local match")
        return "indeterminate"
    if pending.get("state") in ("intent", "retry"):
        matches = [
            c for c in session.comments(parent_index)
            if markers.has_marker(c.get("body"), marker)
        ]
        adopted = session.adopt_pending(key, candidate_kind="comment", matches=matches)
        if adopted is not None:
            rt.state.upsert_object(
                repo_id, "comment", comment_id, parent_source_id=parent_number,
                dest_id=int(adopted["id"]), dest_number=parent_index, marker=marker,
                last_applied_json=json.dumps({"body": adopted.get("body")}),
                remote_state="present", status="active",
            )
            return "recovered"
    if pending.get("state") == "indeterminate":
        return "indeterminate"
    if rt.dry_run:
        rt.stats.inc("comments.dry_run")
        return "pending"

    created = session.forgejo.create_issue_comment(session.owner, session.name, parent_index, desired)
    rt.state.finish_pending(key, dest_id=int(created["id"]))
    session.invalidate()
    rt.state.upsert_object(
        repo_id, "comment", comment_id,
        parent_source_id=parent_number, dest_id=int(created["id"]), dest_number=parent_index,
        marker=marker, last_applied_json=json.dumps({"body": desired}),
        remote_state="present", remote_updated_at=gh_comment.get("updated_at"), status="active",
    )
    rt.stats.inc("comments.created")
    return "created"


def sync_comment_stream(
    rt: Runtime,
    repo_row: dict[str, Any],
    *,
    since: str | None,
    deferred: dict[str, Any] | None = None,
    max_deferrals: int = 5,
) -> tuple[str | None, int, dict[str, Any]]:
    session = RepoSession(rt, repo_row)
    deferred = dict(deferred or {})
    processed = 0
    watermark = since
    frozen = False
    for gh_comment in rt.github.iter_issue_comments_repo(
        repo_row["gh_owner"], repo_row["gh_name"], since=since
    ):
        source_id = int(gh_comment["id"])
        comment_id = str(source_id)
        try:
            result = sync_one_comment(rt, session, gh_comment)
        except Exception as exc:  # noqa: BLE001 - isolate one comment
            rt.state.add_conflict(
                session.repo_id, "comment", source_id, "sync",
                detail=f"{type(exc).__name__}: {exc}",
            )
            rt.stats.inc("items.failed")
            frozen = True
            if is_systemic(exc):
                break
            continue
        if result == "deferred":
            count = int((deferred.get(comment_id) or {}).get("count", 0)) + 1
            if count < max_deferrals:
                # Its parent may still arrive: hold the checkpoint, not the
                # comments that come after it.
                deferred[comment_id] = {"count": count}
                frozen = True
                continue
            rt.state.add_conflict(
                session.repo_id, "comment", source_id, "parent_missing",
                detail=f"parent not importable after {count} attempts; payload archived",
            )
            _archive_comment(rt, session, gh_comment, _parent_number(gh_comment), None)
        else:
            rt.state.clear_conflicts(session.repo_id, "comment", source_id, "sync")
        deferred.pop(comment_id, None)
        processed += 1
        if not frozen:
            watermark = gh_comment.get("updated_at") or watermark
    return watermark, processed, deferred
