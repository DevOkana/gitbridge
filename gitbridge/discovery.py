"""Organization inventory discovery (read-only against both services)."""

from __future__ import annotations

from typing import Any

from .errors import ApiError
from .runtime import Runtime


def discover(rt: Runtime) -> dict[str, Any]:
    org = rt.config.github.organization
    local_owner = rt.config.forgejo.organization

    gh_repos = list(
        rt.github.iter_owner_repos(org, include_private=rt.config.github.include_private)
    )
    local_repos = list(rt.forgejo.iter_owner_repos(local_owner))
    local_by_lower_name = {repo["name"].lower(): repo for repo in local_repos}
    local_by_id = {int(repo["id"]): repo for repo in local_repos}

    seen: set[int] = set()
    stats = {
        "github_repos": len(gh_repos),
        "local_repos": len(local_repos),
        "new": 0,
        "collisions": 0,
        "adoption_candidates": 0,
        "renames": 0,
        "missing_inventory": 0,
    }

    for gh in gh_repos:
        repo_id = int(gh["id"])
        seen.add(repo_id)
        rt.state.upsert_repo(
            gh_repo_id=repo_id,
            gh_full_name=gh["full_name"],
            gh_name=gh["name"],
            gh_owner=gh["owner"]["login"],
            gh_private=bool(gh["private"]),
            gh_default_branch=gh.get("default_branch"),
            gh_archived=bool(gh.get("archived")),
        )
        row = rt.state.get_repo(repo_id) or {}

        if row.get("local_repo_id"):
            if int(row["local_repo_id"]) not in local_by_id:
                rt.state.set_repo_error(
                    repo_id,
                    "mapped local repository not found in Forgejo inventory "
                    "(never deleted automatically; restore from backup if needed)",
                )
            if (row.get("local_name") or "").lower() not in (
                gh["name"].lower(), rt.config.local_name(gh["name"]).lower()
            ):
                rt.state.add_conflict(
                    repo_id, "repo", None, "rename",
                    local_value=row.get("local_name"), remote_value=gh["name"],
                    detail="GitHub name differs from mapped local name; human decision required",
                )
                stats["renames"] += 1
            continue

        existing = local_by_lower_name.get(rt.config.local_name(gh["name"]).lower())
        if existing is not None:
            mapped = rt.state.get_repo_by_local(local_owner, existing["name"])
            if mapped and int(mapped["gh_repo_id"]) != repo_id:
                if row.get("mapping_state") != "blocked_collision":
                    rt.state.set_repo_mapping(
                        repo_id, local_owner=None, local_name=None, local_repo_id=None,
                        mapping_state="blocked_collision",
                        last_error=f"name collides with local repo mapped to GitHub id {mapped['gh_repo_id']}",
                    )
                rt.state.add_conflict(
                    repo_id, "repo", None, "name_collision",
                    local_value=existing["name"], remote_value=gh["name"],
                    detail="local repository name already mapped to another GitHub repository",
                )
                stats["collisions"] += 1
            else:
                rt.state.set_repo_mapping(
                    repo_id, local_owner=None, local_name=None, local_repo_id=None,
                    mapping_state="adoption_candidate",
                    last_error="a local repository with this name exists; explicit adoption required",
                )
                stats["adoption_candidates"] += 1
        else:
            if row.get("mapping_state") in (None, "discovered", "missing_inventory"):
                rt.state.set_repo_mapping(
                    repo_id, local_owner=None, local_name=None, local_repo_id=None,
                    mapping_state="discovered", last_error=None,
                )
            stats["new"] += 1

    for row in rt.state.list_repos():
        if int(row["gh_repo_id"]) in seen:
            continue
        if row.get("mapping_state") == "missing_inventory":
            continue
        if row.get("local_repo_id"):
            rt.state.set_repo_error(
                row["gh_repo_id"],
                "not present in latest GitHub inventory (permissions lost or deleted); local replica preserved",
            )
        else:
            rt.state.set_repo_mapping(
                row["gh_repo_id"], local_owner=None, local_name=None, local_repo_id=None,
                mapping_state="missing_inventory",
                last_error="not present in latest GitHub inventory",
            )
        stats["missing_inventory"] += 1

    return stats


def list_repo_names(rt: Runtime) -> list[str]:
    return sorted({row["gh_name"] for row in rt.state.list_repos()})
