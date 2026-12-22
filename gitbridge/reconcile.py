"""Full, non-destructive reconciliation.

Remote absence is never proof of deletion, so missing upstream objects are
marked ``remote_deleted`` and preserved locally.  This pass also re-checks
managed comment bodies because updating a comment does not necessarily change
the parent's ``updated_at``.
"""

from __future__ import annotations

from typing import Any

from .errors import ApiError, SecurityError, is_systemic
from .forgejo_sync import RepoSession
from .issues import sync_issue, sync_one_comment
from .protection import destination_block
from .pulls import sync_pull, sync_reviews
from .runtime import Runtime


def _mark_remote_deleted(rt: Runtime, repo_id: int, obj: dict[str, Any], reason: str) -> None:
    rt.state.upsert_object(
        repo_id, obj["kind"], int(obj["source_id"]),
        status="remote_deleted", remote_state="deleted", detail=reason,
    )
    rt.state.add_conflict(
        repo_id, obj["kind"], int(obj["source_id"]), "remote_deleted",
        detail=f"{reason}; local copy preserved",
    )


def _check_local(rt: Runtime, session: RepoSession, obj: dict[str, Any]) -> bool:
    index = obj.get("dest_number")
    if not index:
        return False
    try:
        if obj["kind"] == "pr":
            session.forgejo.get_pull(session.owner, session.name, int(index))
        else:
            session.forgejo.get_issue(session.owner, session.name, int(index))
        return True
    except ApiError as exc:
        if exc.status != 404:
            raise
        rt.state.upsert_object(
            session.repo_id, obj["kind"], int(obj["source_id"]),
            status="local_missing", detail="mapped local object not found; preserved in state only",
        )
        rt.state.add_conflict(
            session.repo_id, obj["kind"], int(obj["source_id"]), "local_missing",
            detail="local object disappeared; human decision required before recreating",
        )
        return False


def reconcile_repo(rt: Runtime, repo_row: dict[str, Any], *, apply: bool = True) -> dict[str, int]:
    if not repo_row.get("local_repo_id"):
        raise SecurityError(f"repository {repo_row['gh_name']!r} has no local mapping")
    block = destination_block(rt, repo_row)
    if block:
        raise SecurityError(block[1])
    session = RepoSession(rt, repo_row)
    repo_id = session.repo_id
    owner, name = repo_row["gh_owner"], repo_row["gh_name"]
    stats = {
        "issues": 0, "pulls": 0, "comments": 0,
        "remote_deleted": 0, "local_missing": 0, "drifted": 0, "imported": 0, "failed": 0,
    }

    def guarded(kind: str, source_id: int, call) -> str | None:
        try:
            result = call()
        except Exception as exc:  # noqa: BLE001 - per-item isolation
            if is_systemic(exc):
                raise
            stats["failed"] += 1
            rt.stats.inc("items.failed")
            rt.state.add_conflict(
                repo_id, kind, source_id, "sync", detail=f"{type(exc).__name__}: {exc}"
            )
            return None
        rt.state.clear_conflicts(repo_id, kind, source_id, "sync")
        return result

    def pull(summary: dict[str, Any]) -> str:
        result = sync_pull(rt, session, summary, force=True)
        if rt.config.sync.sync_reviews:
            obj = rt.state.get_object(repo_id, "pr", int(summary["id"]))
            if obj and obj.get("dest_number"):
                sync_reviews(rt, session, summary, int(obj["dest_number"]))
        return result

    issue_numbers: set[int] = set()
    for gh_issue in rt.github.iter_issues(owner, name, state="all"):
        if "pull_request" in gh_issue:
            continue
        issue_numbers.add(int(gh_issue["number"]))
        stats["issues"] += 1
        if apply:
            guarded("issue", int(gh_issue["id"]), lambda: sync_issue(rt, session, gh_issue))

    pull_numbers: set[int] = set()
    for summary in rt.github.iter_pulls(owner, name, state="all"):
        pull_numbers.add(int(summary["number"]))
        stats["pulls"] += 1
        if apply:
            guarded("pr", int(summary["id"]), lambda: pull(summary))

    comment_index: dict[int, dict[str, Any]] = {}
    for comment in rt.github.iter_issue_comments_repo(owner, name):
        comment_index[int(comment["id"])] = comment
        stats["comments"] += 1

    known = rt.state.list_objects(repo_id)
    if apply:
        known_comments = {int(o["source_id"]) for o in known if o["kind"] == "comment"}
        for source_id, comment in comment_index.items():
            if source_id not in known_comments:
                if guarded("comment", source_id, lambda: sync_one_comment(rt, session, comment)) == "created":
                    stats["imported"] += 1

    for obj in known:
        kind = obj["kind"]
        if kind in ("issue", "pr"):
            numbers = issue_numbers if kind == "issue" else pull_numbers
            if obj.get("source_number") not in numbers:
                _mark_remote_deleted(rt, repo_id, obj, "not present in complete upstream enumeration")
                stats["remote_deleted"] += 1
                continue
            if obj.get("dest_number") and not _check_local(rt, session, obj):
                stats["local_missing"] += 1
        elif kind == "comment":
            source_id = int(obj["source_id"])
            remote = comment_index.get(source_id)
            if remote is None:
                _mark_remote_deleted(rt, repo_id, obj, "comment absent upstream")
                stats["remote_deleted"] += 1
                continue
            if apply:
                result = guarded("comment", source_id, lambda: sync_one_comment(rt, session, remote))
                if result in ("updated", "conflict"):
                    stats["drifted"] += 1

    return stats
