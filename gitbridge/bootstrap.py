"""Repository bootstrap and explicit adoption.

Creates *normal* editable private Forgejo repositories (never mirrors), disables
Actions, protects the upstream namespace and initializes the local default
branch exactly once.  Existing repositories are only touched after an explicit
adoption command.
"""

from __future__ import annotations

import os
from typing import Any

from .errors import ApiError, GitBridgeError, SecurityError
from .forgejo import ForgejoClient
from .git_sync import cache_repo, sync_refs
from .protection import ensure_protection
from .refs import encode_ref_component
from .runtime import Runtime
from .state import utcnow


IN_PROGRESS = ("bootstrapping", "adopting")


def require_discovered(rt: Runtime, repo_name: str) -> dict[str, Any]:
    row = rt.state.get_repo_by_gh_name(rt.config.github.organization, repo_name)
    if row is None:
        raise GitBridgeError(
            f"repository {repo_name!r} is not in the local inventory; run `gitbridge discover` first",
            code="not_discovered",
        )
    return row


def _get_local_repo(rt: Runtime, name: str) -> dict[str, Any] | None:
    try:
        return rt.forgejo.get_repo(rt.config.forgejo.organization, name)
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise


def audit_existing_repo(forgejo: ForgejoClient, owner: str, name: str) -> dict[str, Any]:
    repo = forgejo.get_repo(owner, name)
    mirrors = forgejo.list_push_mirrors(owner, name)
    hooks = forgejo.list_hooks(owner, name)
    problem = ""
    if repo.get("mirror"):
        problem = "it is a pull mirror; convert it to a regular repository first"
    elif repo.get("archived"):
        problem = "it is archived; unarchive it first"
    elif mirrors:
        problem = "it has push mirrors; retire them (authorized) before adoption"
    active_hooks = [h for h in hooks if h.get("active") and (h.get("config") or {}).get("url")]
    return {
        "repo": repo,
        "push_mirrors": len(mirrors),
        "webhooks": len(active_hooks),
        "private": bool(repo.get("private")),
        "blocked": problem,
    }


def plan_repo(rt: Runtime, repo_name: str) -> dict[str, Any]:
    row = require_discovered(rt, repo_name)
    gh = rt.github.get_repo(row["gh_owner"], row["gh_name"])
    local_name = rt.config.local_name(row["gh_name"])
    local = _get_local_repo(rt, local_name)
    actions: list[dict[str, Any]] = []
    if row.get("local_repo_id"):
        actions.append({"action": "already_mapped", "note": "nothing to bootstrap"})
    elif local is not None:
        audit = audit_existing_repo(rt.forgejo, rt.config.forgejo.organization, local_name)
        actions.append(
            {
                "action": "adopt_required",
                "private": audit["private"],
                "push_mirrors": audit["push_mirrors"],
                "webhooks": audit["webhooks"],
                "blocked": bool(audit["blocked"]) or audit["webhooks"] > 0,
                "reason": audit["blocked"],
            }
        )
    else:
        actions.append(
            {
                "action": "create_repo",
                "owner": rt.config.forgejo.organization,
                "name": local_name,
                "private": True,
                "disable_actions": True,
            }
        )
    actions.append({"action": "mirror_refs", "namespace": rt.config.refs.branch_prefix + "*, " + rt.config.refs.pr_prefix + "*"})
    actions.append({"action": "import_metadata", "issues": rt.config.sync.sync_issues, "pull_requests": rt.config.sync.sync_pull_requests})
    return {
        "repo": repo_name,
        "github_id": gh["id"],
        "github_private": bool(gh["private"]),
        "github_default_branch": gh.get("default_branch"),
        "local_mapping": {
            "repo_id": row.get("local_repo_id"),
            "name": row.get("local_name"),
            "state": row.get("mapping_state"),
        },
        "actions": actions,
        "allowed": _allowed(rt, repo_name),
        "writes_destination": False,
    }


def _allowed(rt: Runtime, repo_name: str) -> bool:
    if rt.config.safety.allow_all:
        return True
    return repo_name.lower() in {r.lower() for r in rt.config.safety.repo_allowlist}


def _init_local_default(rt: Runtime, repo_row: dict[str, Any], cache: str) -> str:
    default = repo_row.get("gh_default_branch") or "main"
    dest_ref = f"refs/heads/{default}"
    local_owner, local_name = repo_row["local_owner"], repo_row["local_name"]
    dest_url = rt.forgejo_git_url(local_owner, local_name)
    existing = rt.git.ls_remote(dest_url, [dest_ref], token_file=rt.token_file("forgejo"), username=rt.bot_login())
    if existing.get(dest_ref):
        return "exists"
    upstream_ref = rt.mapper.branch_ref(default)
    record = rt.state.get_ref(int(repo_row["gh_repo_id"]), upstream_ref)
    src_ref = f"refs/cache/github/heads/{encode_ref_component(default)}"
    sha = rt.git.rev_parse_optional(cache, src_ref) or (record or {}).get("source_sha")
    if sha is None:
        sha = rt.git.empty_commit(cache, "GitBridge: baseline local para repositorio upstream vacío")
    if rt.dry_run:
        return "pending"
    baseline_ref = f"refs/cache/local-baseline/{sha[:12]}"
    if rt.git.rev_parse_optional(cache, baseline_ref) is None:
        rt.git.run(["update-ref", baseline_ref, sha], cwd=cache)
    rt.git.push(
        dest_url,
        [f"{baseline_ref}:{dest_ref}"],
        cwd=cache,
        token_file=rt.token_file("forgejo"),
        username=rt.bot_login(),
    )
    verified = rt.git.ls_remote(dest_url, [dest_ref], token_file=rt.token_file("forgejo"), username=rt.bot_login())
    if verified.get(dest_ref) != sha:
        raise GitBridgeError("local default branch initialization could not be verified", code="ref_verify")
    rt.state.upsert_ref(
        int(repo_row["gh_repo_id"]), dest_ref,
        source_kind="local_baseline", source_name=default,
        source_sha=sha, last_pushed_sha=sha, status="local", pushed=True,
    )
    return "initialized"


def _ensure_repo(
    rt: Runtime,
    repo_row: dict[str, Any],
    *,
    adopt_confirm: bool,
    make_private: bool,
    accept_webhooks: bool = False,
) -> tuple[dict[str, Any], str]:
    owner = rt.config.forgejo.organization
    name = rt.config.local_name(repo_row["gh_name"])
    intent = f"create_intent:{repo_row['gh_repo_id']}"
    description = f"Replica local de GitHub {repo_row['gh_full_name']}"
    local = _get_local_repo(rt, name)
    if (
        local is not None
        and rt.state.get_meta(intent) == name
        and local.get("empty")
        and local.get("description") == description
    ):
        # Our own creation, interrupted before the mapping was stored.
        rt.forgejo.edit_repo(owner, name, {"private": True, "has_actions": False})
        return rt.forgejo.get_repo(owner, name), "created"
    if local is not None:
        if not rt.config.safety.allow_adoption:
            raise GitBridgeError(
                f"repository {owner}/{name} already exists; adoption is disabled "
                "(safety.allow_adoption=false)",
                code="adoption_required",
            )
        if not adopt_confirm:
            raise GitBridgeError(
                f"repository {owner}/{name} already exists; re-run with --confirm-adopt "
                "after reviewing `gitbridge plan`",
                code="adoption_confirmation_required",
            )
        audit = audit_existing_repo(rt.forgejo, owner, name)
        if audit["blocked"]:
            raise SecurityError(f"existing repository cannot be adopted: {audit['blocked']}")
        if audit["webhooks"] and not accept_webhooks:
            raise SecurityError(
                "existing repository has active webhooks; review them and pass --accept-webhooks"
            )
        if not audit["private"]:
            if not make_private:
                raise SecurityError(
                    "existing repository is public; pass --make-private to adopt and privatize it"
                )
        backup_path = os.path.join(
            rt.config.storage.archive_dir,
            f"adoption-backup-{name}-{utcnow().replace(':', '')}.sqlite3",
        )
        rt.state.backup(backup_path)
        # Imported workflows must never run, also in repositories we did not create.
        rt.forgejo.edit_repo(owner, name, {"private": True, "has_actions": False})
        return rt.forgejo.get_repo(owner, name), "adopted"

    rt.state.set_meta(intent, name)
    created = rt.forgejo.create_repo(
        owner,
        {
            "name": name,
            "private": True,
            "auto_init": False,
            "default_branch": repo_row.get("gh_default_branch") or "main",
            "description": description,
        },
    )
    rt.forgejo.edit_repo(owner, name, {"private": True, "has_actions": False})
    return created, "created"


def bootstrap_repo(
    rt: Runtime,
    repo_name: str,
    *,
    apply: bool = False,
    adopt_confirm: bool = False,
    make_private: bool = False,
    accept_webhooks: bool = False,
) -> dict[str, Any]:
    if not apply:
        return plan_repo(rt, repo_name)
    if rt.dry_run:
        raise GitBridgeError(
            "bootstrap --apply cannot run in dry-run mode", code="dry_run_conflict"
        )
    if not _allowed(rt, repo_name):
        raise SecurityError(
            f"repository {repo_name!r} is not allowlisted (safety.repo_allowlist/allow_all)"
        )
    repo_row = require_discovered(rt, repo_name)
    resuming = bool(repo_row.get("local_repo_id")) and repo_row.get("mapping_state") in IN_PROGRESS
    if repo_row.get("local_repo_id") and not resuming:
        raise GitBridgeError(f"repository {repo_name!r} is already mapped", code="already_mapped")

    gh = rt.github.get_repo(repo_row["gh_owner"], repo_row["gh_name"])
    rt.state.upsert_repo(
        gh_repo_id=int(gh["id"]), gh_full_name=gh["full_name"], gh_name=gh["name"],
        gh_owner=gh["owner"]["login"], gh_private=bool(gh["private"]),
        gh_default_branch=gh.get("default_branch"), gh_archived=bool(gh.get("archived")),
    )
    repo_row = rt.state.get_repo(int(gh["id"])) or repo_row

    if resuming:
        mode = "adopted" if repo_row["mapping_state"] == "adopting" else "created"
        local = rt.forgejo.get_repo(repo_row["local_owner"], repo_row["local_name"])
        if int(local["id"]) != int(repo_row["local_repo_id"]):
            raise SecurityError("the mapped local repository was replaced by another one")
        if local.get("has_actions"):
            raise SecurityError("Actions are enabled on the destination repository; disable them first")
    else:
        local, mode = _ensure_repo(
            rt, repo_row, adopt_confirm=adopt_confirm, make_private=make_private,
            accept_webhooks=accept_webhooks,
        )
    if rt.config.safety.require_private_destination and not local.get("private"):
        raise SecurityError("destination repository is not private")
    rt.state.set_repo_mapping(
        int(repo_row["gh_repo_id"]),
        local_owner=rt.config.forgejo.organization,
        local_name=local["name"],
        local_repo_id=int(local["id"]),
        mapping_state="adopting" if mode == "adopted" else "bootstrapping",
    )
    rt.state.delete_meta(f"create_intent:{repo_row['gh_repo_id']}")
    repo_row = rt.state.get_repo(int(repo_row["gh_repo_id"])) or repo_row

    failed = ensure_protection(
        rt, int(repo_row["gh_repo_id"]), repo_row["local_owner"], repo_row["local_name"]
    )
    if failed:
        raise GitBridgeError(
            f"could not protect the managed namespace: {', '.join(failed)}", code="protection_failed"
        )
    ref_stats = sync_refs(rt, repo_row)
    # An adopted repository with content keeps its own default branch.
    own_default = (
        mode == "adopted"
        and not local.get("empty")
        and not (local.get("default_branch") or "").startswith(rt.config.refs.branch_prefix)
    )
    if own_default:
        baseline = "kept"
    else:
        baseline = _init_local_default(rt, repo_row, cache_repo(rt, repo_row))
        # Forgejo may have switched the default branch to the first pushed ref;
        # the local working branch must stay the default.
        default = repo_row.get("gh_default_branch") or "main"
        rt.forgejo.edit_repo(repo_row["local_owner"], repo_row["local_name"], {"default_branch": default})
    rt.state.set_repo_mapping(
        int(repo_row["gh_repo_id"]),
        local_owner=repo_row["local_owner"], local_name=repo_row["local_name"],
        local_repo_id=int(local["id"]),
        mapping_state="adopted" if mode == "adopted" else "bootstrapped",
    )
    return {
        "repo": repo_name,
        "mode": mode,
        "local": {
            "owner": repo_row["local_owner"],
            "name": repo_row["local_name"],
            "id": repo_row["local_repo_id"],
            "private": bool(local.get("private")),
        },
        "branch_protection": "protected",
        "refs": ref_stats,
        "local_default_branch": baseline,
    }
