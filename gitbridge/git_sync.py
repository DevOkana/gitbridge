"""Git reference replication: branches, tags, PR heads, snapshot/leases.

Every refspec is explicit.  Managed refs are only rewritten with
``--force-with-lease`` after verifying that the destination still matches the
SHA GitBridge last wrote.  A locally edited managed ref produces a conflict and
is never overwritten.
"""

from __future__ import annotations

import os
from typing import Any

from .errors import GitBridgeError, GitError
from .protection import pr_rewrite_window
from .refs import encode_ref_component
from .runtime import Runtime
from .state import utcnow


def cache_repo(rt: Runtime, repo_row: dict[str, Any]) -> str:
    path = rt.cache_path(int(repo_row["gh_repo_id"]))
    rt.git.init_bare(path)
    return path


def _remote_refs(rt: Runtime, url: str, patterns: list[str], *, which: str) -> dict[str, str]:
    token_file = rt.token_file(which)
    username = rt.bot_login() if which == "forgejo" else "x-access-token"
    return rt.git.ls_remote(url, patterns or ["refs/heads/*", "refs/tags/*"], token_file=token_file, username=username)


def snapshot_ref(
    rt: Runtime,
    repo_row: dict[str, Any],
    cache: str,
    *,
    archive_ref: str,
    source_name: str,
    old_sha: str,
    local_ref: str,
) -> None:
    """Preserve a previous value of a managed ref before a forced rewrite."""
    if not old_sha:
        return
    existing = rt.state.get_ref(int(repo_row["gh_repo_id"]), archive_ref)
    if existing and existing.get("last_pushed_sha") == old_sha:
        return
    if rt.git.rev_parse_optional(cache, local_ref) is None:
        rt.git.run(["update-ref", local_ref, old_sha], cwd=cache)
    dest_url = rt.forgejo_git_url(repo_row["local_owner"], repo_row["local_name"])
    remote = rt.git.ls_remote(dest_url, [archive_ref], token_file=rt.token_file("forgejo"), username=rt.bot_login())
    if remote.get(archive_ref) == old_sha:
        return
    if rt.dry_run:
        rt.stats.inc("refs.snapshot.dry_run")
        return
    rt.git.push(
        dest_url,
        [f"{local_ref}:{archive_ref}"],
        cwd=cache,
        token_file=rt.token_file("forgejo"),
        username=rt.bot_login(),
    )
    rt.state.upsert_ref(
        int(repo_row["gh_repo_id"]),
        archive_ref,
        source_kind="snapshot",
        source_name=source_name,
        source_sha=old_sha,
        last_pushed_sha=old_sha,
        status="snapshot",
        pushed=True,
    )
    rt.stats.inc("refs.snapshot")


def _snapshot_branch(rt: Runtime, repo_row: dict[str, Any], cache: str, branch: str, old_sha: str) -> None:
    snapshot_ref(
        rt, repo_row, cache,
        archive_ref=rt.mapper.archive_branch_ref(branch, old_sha),
        source_name=branch,
        old_sha=old_sha,
        local_ref=f"refs/cache/archive/branches/{encode_ref_component(branch)}/{old_sha[:12]}",
    )


def _push_managed(
    rt: Runtime,
    repo_row: dict[str, Any],
    cache: str,
    *,
    src_ref: str,
    dest_ref: str,
    source_kind: str,
    source_name: str,
    source_sha: str,
    remote_sha: str | None,
) -> str:
    """Push one managed ref. Returns resulting status."""
    repo_id = int(repo_row["gh_repo_id"])
    record = rt.state.get_ref(repo_id, dest_ref)
    last = record.get("last_pushed_sha") if record else None

    if remote_sha == source_sha:
        if (
            not record
            or record.get("source_sha") != source_sha
            or record.get("last_pushed_sha") != source_sha
            or record.get("status") != "synced"
        ):
            # Also the recovery path for a crash between push and commit: the
            # destination is right, so it becomes the new lease baseline.
            rt.state.upsert_ref(
                repo_id, dest_ref, source_kind=source_kind, source_name=source_name,
                source_sha=source_sha, last_pushed_sha=source_sha, status="synced", pushed=False,
            )
            rt.state.clear_conflicts(repo_id, "ref", None, dest_ref)
        return "synced"

    if record is None and remote_sha is not None:
        rt.state.upsert_ref(
            repo_id, dest_ref, source_kind=source_kind, source_name=source_name,
            source_sha=source_sha, status="conflict",
            detail=f"destination ref exists ({remote_sha}) without state mapping",
        )
        rt.state.add_conflict(
            repo_id, "ref", None, dest_ref,
            remote_value=remote_sha, local_value=remote_sha,
            detail="managed ref exists locally without a mapping; refusing to overwrite",
        )
        rt.stats.inc("refs.conflict")
        return "conflict"

    if record is not None and last and remote_sha and remote_sha != last:
        rt.state.upsert_ref(
            repo_id, dest_ref, source_kind=source_kind, source_name=source_name,
            source_sha=source_sha, status="conflict",
            detail=f"destination ref changed locally: expected {last}, found {remote_sha}",
        )
        rt.state.add_conflict(
            repo_id, "ref", None, dest_ref,
            local_value=remote_sha, remote_value=source_sha, last_applied=last,
            detail="managed ref was edited locally; not overwritten",
        )
        rt.stats.inc("refs.conflict")
        return "conflict"

    if source_kind == "tag" and remote_sha:
        rt.state.upsert_ref(
            repo_id, dest_ref, source_kind=source_kind, source_name=source_name,
            source_sha=source_sha, status="conflict",
            detail="tag moved upstream; tags are never force-updated",
        )
        rt.state.add_conflict(
            repo_id, "ref", None, dest_ref,
            local_value=remote_sha, remote_value=source_sha, last_applied=last,
            detail="tag moved upstream; the first mirrored value is kept",
        )
        rt.stats.inc("refs.conflict")
        return "conflict"

    if rt.dry_run:
        rt.stats.inc("refs.push.dry_run")
        return "pending"

    lease = {dest_ref: last} if (last and remote_sha) else {}

    def push() -> None:
        rt.git.push(
            rt.forgejo_git_url(repo_row["local_owner"], repo_row["local_name"]),
            [f"{src_ref}:{dest_ref}"],
            cwd=cache,
            token_file=rt.token_file("forgejo"),
            username=rt.bot_login(),
            force_with_lease=lease,
        )

    try:
        try:
            push()
        except GitError as exc:
            rewritten = "protected" in (exc.stderr or "").lower() and bool(lease)
            if not (rewritten and source_kind == "pr" and rt.config.safety.allow_pr_rewrite):
                raise
            with pr_rewrite_window(rt, repo_row["local_owner"], repo_row["local_name"]):
                push()
            rt.stats.inc("refs.pr_rewritten")
    except GitError as exc:
        if "protected" in (exc.stderr or "").lower():
            # Forgejo 17 has no force-push allowlist for protected branches.
            # Keep the verified local mirror intact and require a human decision.
            rt.state.upsert_ref(
                repo_id, dest_ref, source_kind=source_kind, source_name=source_name,
                source_sha=source_sha, status="protected_rewrite",
                detail="upstream rewrote history but the protected mirror ref cannot be force-pushed",
            )
            rt.state.add_conflict(
                repo_id, "ref", None, dest_ref,
                local_value=remote_sha, remote_value=source_sha, last_applied=last,
                detail="force-push blocked by Forgejo branch protection; snapshot kept, ref not overwritten",
            )
            rt.stats.inc("refs.protected_rewrite")
            return "conflict"
        raise
    verified = _remote_refs(
        rt,
        rt.forgejo_git_url(repo_row["local_owner"], repo_row["local_name"]),
        [dest_ref],
        which="forgejo",
    ).get(dest_ref)
    if verified != source_sha:
        rt.state.upsert_ref(
            repo_id, dest_ref, source_kind=source_kind, source_name=source_name,
            source_sha=source_sha, status="conflict",
            detail=f"post-push verification failed: dest={verified}",
        )
        rt.stats.inc("refs.verify_failed")
        return "conflict"
    rt.state.upsert_ref(
        repo_id, dest_ref, source_kind=source_kind, source_name=source_name,
        source_sha=source_sha, last_pushed_sha=source_sha, status="synced", pushed=True,
    )
    rt.state.clear_conflicts(repo_id, "ref", None, dest_ref)
    rt.stats.inc("refs.pushed")
    return "synced"


def sync_refs(rt: Runtime, repo_row: dict[str, Any], *, max_refs: int | None = None) -> dict[str, int]:
    repo_id = int(repo_row["gh_repo_id"])
    owner, name = repo_row["gh_owner"], repo_row["gh_name"]
    local_owner, local_name = repo_row["local_owner"], repo_row["local_name"]
    cache = cache_repo(rt, repo_row)
    source_url = rt.github_git_url(owner, name)
    dest_url = rt.forgejo_git_url(local_owner, local_name)
    limit = max_refs or rt.config.sync.max_refs_per_repo

    source = _remote_refs(rt, source_url, ["refs/heads/*", "refs/tags/*"], which="github")
    destination = _remote_refs(rt, dest_url, ["refs/heads/*", "refs/tags/*"], which="forgejo")

    heads = sorted((ref for ref in source if ref.startswith("refs/heads/")), key=str)
    tags = sorted((ref for ref in source if ref.startswith("refs/tags/") and not ref.endswith("^{}")), key=str)
    if len(heads) + len(tags) > limit:
        rt.state.add_conflict(
            repo_id, "repo", None, "ref_limit", remote_value=str(len(heads) + len(tags)),
            detail=f"upstream has more than {limit} refs; raise sync.max_refs_per_repo after review",
        )
        rt.stats.inc("refs.limit")
        heads = heads[: max(0, limit - len(tags))]
        tags = tags[:limit]

    stats = {"branches": 0, "tags": 0, "skipped": 0, "conflicts": 0, "failed": 0}

    def mirror(ref: str, kind: str, source_name: str, dest_ref: str, cache_ref: str) -> None:
        record = rt.state.get_ref(repo_id, dest_ref)
        last = record.get("last_pushed_sha") if record else None
        if (
            record
            and record["status"] == "synced"
            and source[ref] == last == destination.get(dest_ref)
        ):
            stats["skipped"] += 1
            return
        rt.git.fetch(
            source_url,
            [f"+{ref}:{cache_ref}"],
            cwd=cache,
            token_file=rt.token_file("github"),
            username="x-access-token",
        )
        sha = rt.git.rev_parse(cache, cache_ref)
        if source.get(ref) != sha:
            rt.stats.inc("refs.source_moved")
            return
        if (
            kind == "branch" and last and last != sha and destination.get(dest_ref)
            and not rt.git.is_ancestor(cache, last, sha)
        ):
            _snapshot_branch(rt, repo_row, cache, source_name, last)
        status = _push_managed(
            rt, repo_row, cache,
            src_ref=cache_ref, dest_ref=dest_ref,
            source_kind=kind, source_name=source_name, source_sha=sha,
            remote_sha=destination.get(dest_ref),
        )
        if status == "conflict":
            stats["conflicts"] += 1

    for kind, refs in (("branch", heads), ("tag", tags)):
        for ref in refs:
            source_name = ref.split("/", 2)[2]
            try:
                encoded = encode_ref_component(source_name)
                if kind == "branch":
                    mirror(ref, kind, source_name, rt.mapper.branch_ref(source_name), f"refs/cache/github/heads/{encoded}")
                else:
                    mirror(ref, kind, source_name, rt.mapper.tag_ref(source_name), f"refs/cache/github/tags/{encoded}")
            except GitBridgeError as exc:  # one bad ref never stops the others
                stats["failed"] += 1
                rt.stats.inc("items.failed")
                rt.state.add_conflict(
                    repo_id, "ref_sync", None, ref,
                    detail=f"{type(exc).__name__}: {exc} {getattr(exc, 'stderr', '')[-300:]}".strip(),
                )
                continue
            stats["branches" if kind == "branch" else "tags"] += 1
            rt.state.clear_conflicts(repo_id, "ref_sync", None, ref)

    # Use the full upstream list: refs left out by the limit still exist.
    seen_branches = {ref[len("refs/heads/"):] for ref in source if ref.startswith("refs/heads/")}
    for record in rt.state.list_refs(repo_id):
        if record["source_kind"] != "branch" or record["status"] == "source_deleted":
            continue
        if record["source_name"] not in seen_branches:
            rt.state.upsert_ref(
                repo_id, record["dest_ref"], source_kind="branch",
                source_name=record["source_name"], source_sha=record.get("source_sha"),
                status="source_deleted",
                detail="branch no longer present upstream; local mirror preserved",
            )
            rt.stats.inc("refs.source_deleted")

    return stats


def fetch_pr_head(rt: Runtime, repo_row: dict[str, Any], number: int, expected_sha: str) -> str | None:
    """Fetch refs/pull/N/head from the base repo and verify the SHA.

    Returns the local ref or None when the ref is unavailable.  The fork URL is
    never contacted: pull refs are served by the base repository.
    """
    cache = cache_repo(rt, repo_row)
    source_url = rt.github_git_url(repo_row["gh_owner"], repo_row["gh_name"])
    local_ref = f"refs/cache/github/pr/{number}"
    try:
        rt.git.fetch(
            source_url,
            [f"+refs/pull/{number}/head:{local_ref}"],
            cwd=cache,
            token_file=rt.token_file("github"),
            username="x-access-token",
        )
    except GitError:
        return None
    sha = rt.git.rev_parse(cache, local_ref)
    if expected_sha and sha != expected_sha:
        # Source moved between the API read and the fetch: retry once.
        rt.git.fetch(
            source_url,
            [f"+refs/pull/{number}/head:{local_ref}"],
            cwd=cache,
            token_file=rt.token_file("github"),
            username="x-access-token",
        )
        sha = rt.git.rev_parse(cache, local_ref)
        if sha != expected_sha:
            return None
    return local_ref


def ref_exists_remotely(rt: Runtime, repo_row: dict[str, Any], dest_ref: str) -> str | None:
    refs = _remote_refs(
        rt,
        rt.forgejo_git_url(repo_row["local_owner"], repo_row["local_name"]),
        [dest_ref],
        which="forgejo",
    )
    return refs.get(dest_ref)


def ensure_base_branch(rt: Runtime, repo_row: dict[str, Any], base_branch: str) -> str | None:
    """Ensure the mirrored base branch exists. Returns its SHA or None."""
    dest_ref = rt.mapper.branch_ref(base_branch)
    remote = ref_exists_remotely(rt, repo_row, dest_ref)
    if remote:
        return remote
    cache = cache_repo(rt, repo_row)
    source_url = rt.github_git_url(repo_row["gh_owner"], repo_row["gh_name"])
    cache_ref = f"refs/cache/github/heads/{encode_ref_component(base_branch)}"
    try:
        rt.git.fetch(
            source_url,
            [f"+refs/heads/{base_branch}:{cache_ref}"],
            cwd=cache,
            token_file=rt.token_file("github"),
            username="x-access-token",
        )
    except GitError:
        return None
    sha = rt.git.rev_parse(cache, cache_ref)
    status = _push_managed(
        rt, repo_row, cache,
        src_ref=cache_ref, dest_ref=dest_ref,
        source_kind="branch", source_name=base_branch, source_sha=sha,
        remote_sha=None,
    )
    return sha if status in ("synced", "pending") else None
