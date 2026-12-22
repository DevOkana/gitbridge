"""Release metadata synchronization (assets are archived, not downloaded)."""

from __future__ import annotations

from typing import Any

from .forgejo_sync import RepoSession
from .runtime import Runtime


def sync_releases(rt: Runtime, repo_row: dict[str, Any]) -> dict[str, int]:
    session = RepoSession(rt, repo_row)
    stats = {"seen": 0, "created": 0, "archived": 0}
    existing_tags = {
        (release.get("tag_name") or "") for release in session.forgejo.list_releases(session.owner, session.name)
    }
    for release in rt.github.iter_releases(repo_row["gh_owner"], repo_row["gh_name"]):
        stats["seen"] += 1
        release_id = int(release["id"])
        rt.state.store_payload(session.repo_id, "release", release_id, release)
        rt.archive_json(session.repo_id, "release", release_id, release)
        tag = release.get("tag_name") or ""
        local_tag = rt.mapper.tag_ref(tag) if tag else ""
        if not local_tag:
            stats["archived"] += 1
            continue
        tag_name_short = local_tag[len("refs/tags/"):]
        obj = rt.state.get_object(session.repo_id, "release", release_id)
        if obj and obj.get("dest_id"):
            continue
        if tag_name_short in existing_tags:
            rt.state.upsert_object(
                session.repo_id, "release", release_id,
                marker=f"tag:{tag_name_short}", status="exists",
            )
            continue
        if rt.dry_run:
            rt.stats.inc("releases.dry_run")
            continue
        try:
            created = session.forgejo.create_release(
                session.owner, session.name,
                {
                    "tag_name": tag_name_short,
                    "target_commitish": release.get("target_commitish") or "",
                    "name": release.get("name") or tag,
                    "body": release.get("body") or "",
                    "draft": bool(release.get("draft")),
                    "prerelease": bool(release.get("prerelease")),
                },
            )
        except Exception as exc:  # noqa: BLE001
            rt.state.add_conflict(
                session.repo_id, "release", release_id, "create",
                detail=f"{type(exc).__name__}: tag may not exist locally",
            )
            stats["archived"] += 1
            continue
        rt.state.upsert_object(
            session.repo_id, "release", release_id,
            dest_id=int(created["id"]), marker=f"tag:{tag_name_short}", status="active",
        )
        existing_tags.add(tag_name_short)
        stats["created"] += 1
    return stats
