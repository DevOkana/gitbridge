"""Destination safety: write gate and protection of the managed namespaces."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from .errors import ApiError
from .runtime import Runtime

# Fields accepted by CreateBranchProtectionOption (Forgejo 17 Swagger).
_RULE_FIELDS = (
    "apply_to_admins", "approvals_whitelist_teams", "approvals_whitelist_username",
    "block_on_official_review_requests", "block_on_outdated_branch", "block_on_rejected_reviews",
    "dismiss_stale_approvals", "enable_approvals_whitelist", "enable_merge_whitelist",
    "enable_push", "enable_push_whitelist", "enable_status_check", "ignore_stale_approvals",
    "merge_whitelist_teams", "merge_whitelist_usernames", "protected_file_patterns",
    "push_whitelist_deploy_keys", "push_whitelist_teams", "push_whitelist_usernames",
    "require_signed_commits", "required_approvals", "rule_name", "status_check_contexts",
    "unprotected_file_patterns",
)


def destination_block(rt: Runtime, repo_row: dict[str, Any]) -> tuple[str, str] | None:
    """Return (code, explanation) when nothing may be written to the repo."""
    owner, name = repo_row["local_owner"], repo_row["local_name"]
    if repo_row.get("mapping_state") in ("bootstrapping", "adopting"):
        return "bootstrap_incomplete", "bootstrap was interrupted; run it again before syncing"
    local = rt.forgejo.get_repo(owner, name)
    if rt.config.safety.require_private_destination and not local.get("private"):
        return "destination_public", "destination repository is public; refusing to sync"
    if local.get("has_actions"):
        return (
            "actions_enabled",
            "Actions are enabled on destination; imported workflows could run. Disable them first",
        )
    if rt.forgejo.list_push_mirrors(owner, name):
        return (
            "push_mirror",
            "push mirror detected on destination; sync blocked to avoid exporting activity",
        )
    return None


def pr_pattern(rt: Runtime) -> str:
    return rt.config.refs.pr_prefix.rstrip("/") + "/*"


def _rule(rt: Runtime, pattern: str) -> dict[str, Any]:
    return {
        "rule_name": pattern,
        "enable_push": True,
        "enable_push_whitelist": True,
        "push_whitelist_usernames": [rt.bot_login()],
        "apply_to_admins": True,
        "enable_merge_whitelist": True,
        "merge_whitelist_usernames": [rt.bot_login()],
    }


def ensure_protection(rt: Runtime, repo_id: int, owner: str, name: str) -> list[str]:
    """Create missing protection rules. Returns the patterns that failed."""
    if rt.dry_run:
        return []
    refs = rt.config.refs
    branch_patterns = [
        refs.branch_prefix.rstrip("/") + "/*",
        pr_pattern(rt),
        refs.archive_prefix.rstrip("/") + "/**",
    ]
    tag_pattern = refs.tag_prefix.rstrip("/") + "/*"
    failed: list[str] = []

    def create(pattern: str, call, options: dict[str, Any]) -> None:
        try:
            call(owner, name, options)
        except ApiError as exc:
            failed.append(pattern)
            rt.state.add_conflict(
                repo_id, "repo", None, "branch_protection", remote_value=pattern,
                detail=f"could not protect {pattern}: HTTP {exc.status}",
            )

    present = {r.get("rule_name") for r in rt.forgejo.list_branch_protections(owner, name) or []}
    for pattern in branch_patterns:
        if pattern not in present:
            create(pattern, rt.forgejo.create_branch_protection, _rule(rt, pattern))
    tags = {r.get("name_pattern") for r in rt.forgejo.list_tag_protections(owner, name)}
    if tag_pattern not in tags:
        create(
            tag_pattern, rt.forgejo.create_tag_protection,
            {"name_pattern": tag_pattern, "whitelist_usernames": [rt.bot_login()]},
        )
    if not failed:
        rt.state.clear_conflicts(repo_id, "repo", None, "branch_protection")
    return failed


@contextmanager
def pr_rewrite_window(rt: Runtime, owner: str, name: str) -> Iterator[None]:
    """Lift only the PR-head rule while one leased rewrite is pushed.

    The rule is restored exactly as it was, even if the push fails.  If the
    process dies in between, ``ensure_protection`` recreates it next cycle.
    """
    pattern = pr_pattern(rt)
    rules = [
        r for r in rt.forgejo.list_branch_protections(owner, name) or []
        if r.get("rule_name") == pattern
    ]
    restore = {k: rules[0][k] for k in _RULE_FIELDS if rules[0].get(k) is not None} if rules else _rule(rt, pattern)
    if rules:
        rt.forgejo.delete_branch_protection(owner, name, pattern)
    try:
        yield
    finally:
        rt.forgejo.create_branch_protection(owner, name, restore)
