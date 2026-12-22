"""Sync orchestration: per-repo isolation, checkpoints and interval gating."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .bootstrap import IN_PROGRESS, bootstrap_repo
from .config import repo_is_allowed
from .discovery import discover
from .errors import SecurityError
from .protection import destination_block, ensure_protection
from .git_sync import sync_refs
from .issues import sync_comment_stream, sync_issue_stream
from .log import log_event
from .pulls import sync_pull_stream
from .runtime import Runtime

OVERLAP_SECONDS = 180


def overlap(watermark: str | None, seconds: int = OVERLAP_SECONDS) -> str | None:
    if not watermark:
        return None
    try:
        moment = datetime.strptime(watermark, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return watermark
    return (moment - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extra(checkpoint: dict[str, Any] | None) -> dict[str, Any]:
    if not checkpoint or not checkpoint.get("extra"):
        return {}
    try:
        return json.loads(checkpoint["extra"])
    except (TypeError, ValueError):
        return {}


def _due(rt: Runtime, repo_id: int, stream: str, interval: int) -> bool:
    checkpoint = rt.state.get_checkpoint(repo_id, stream)
    last = int(_extra(checkpoint).get("last_attempt_epoch", 0))
    return time.time() - last >= interval


def _mark_attempt(rt: Runtime, repo_id: int, stream: str, updates: dict[str, Any] | None = None) -> None:
    checkpoint = rt.state.get_checkpoint(repo_id, stream)
    extra = _extra(checkpoint)
    extra["last_attempt_epoch"] = int(time.time())
    if updates:
        extra.update(updates)
    rt.state.set_checkpoint(
        repo_id, stream,
        watermark=checkpoint.get("watermark") if checkpoint else None,
        etag=checkpoint.get("etag") if checkpoint else None,
        extra=extra,
    )


def _set_watermark(
    rt: Runtime, repo_id: int, stream: str, watermark: str, updates: dict[str, Any] | None = None
) -> None:
    checkpoint = rt.state.get_checkpoint(repo_id, stream)
    # The overlap window must never push the checkpoint backwards.
    watermark = max(watermark, (checkpoint or {}).get("watermark") or "")
    extra = _extra(checkpoint)
    extra["last_attempt_epoch"] = int(time.time())
    if updates is not None:
        extra.update(updates)
    rt.state.set_checkpoint(repo_id, stream, watermark=watermark, extra=extra)


def sync_repo(
    rt: Runtime,
    repo_row: dict[str, Any],
    *,
    force: bool = False,
    reconcile_if_due: bool = True,
) -> dict[str, Any]:
    repo_id = int(repo_row["gh_repo_id"])
    if not repo_row.get("local_repo_id"):
        raise SecurityError(
            f"repository {repo_row['gh_name']!r} has no local mapping; bootstrap or adopt it first"
        )
    config = rt.config
    result: dict[str, Any] = {"repo": repo_row["gh_name"], "streams": {}}
    log_event("repo_sync_start", repo=repo_row["gh_name"], dry_run=rt.dry_run)

    block = destination_block(rt, repo_row)
    if block:
        rt.state.set_repo_error(repo_id, block[1])
        return {"repo": repo_row["gh_name"], "blocked": block[0], "errors": [block[1]]}

    errors: list[str] = []
    failed_before = rt.stats.counters.get("items.failed", 0)
    unprotected = ensure_protection(rt, repo_id, repo_row["local_owner"], repo_row["local_name"])
    if unprotected:
        errors.append(f"protection: could not protect {', '.join(unprotected)}")

    if force or _due(rt, repo_id, "refs", config.sync.code_interval_seconds):
        try:
            result["streams"]["refs"] = sync_refs(rt, repo_row)
        except Exception as exc:  # noqa: BLE001 - per-stream isolation
            errors.append(f"refs: {type(exc).__name__}: {exc}")
        _mark_attempt(rt, repo_id, "refs")

    if config.sync.sync_issues and (force or _due(rt, repo_id, "issues", config.sync.metadata_interval_seconds)):
        checkpoint = rt.state.get_checkpoint(repo_id, "issues")
        try:
            watermark, processed = sync_issue_stream(
                rt, repo_row, since=overlap((checkpoint or {}).get("watermark"))
            )
            if watermark:
                _set_watermark(rt, repo_id, "issues", watermark)
            else:
                _mark_attempt(rt, repo_id, "issues")
            result["streams"]["issues"] = {"processed": processed, "checkpoint": bool(watermark)}
        except Exception as exc:  # noqa: BLE001
            errors.append(f"issues: {type(exc).__name__}: {exc}")
            _mark_attempt(rt, repo_id, "issues")

    if config.sync.sync_pull_requests and (
        force or _due(rt, repo_id, "pulls", config.sync.metadata_interval_seconds)
    ):
        try:
            from .forgejo_sync import wait_repo_ready

            if not wait_repo_ready(rt, repo_row["local_owner"], repo_row["local_name"]):
                raise RuntimeError("Forgejo repository stayed empty after Git push; cannot list PRs")
            result["streams"]["pulls"] = sync_pull_stream(rt, repo_row)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"pulls: {type(exc).__name__}: {exc}")
        _mark_attempt(rt, repo_id, "pulls")

    if config.sync.sync_conversation_comments and (
        force or _due(rt, repo_id, "comments", config.sync.metadata_interval_seconds)
    ):
        checkpoint = rt.state.get_checkpoint(repo_id, "comments")
        extra = _extra(checkpoint)
        try:
            watermark, processed, deferred = sync_comment_stream(
                rt, repo_row,
                since=overlap((checkpoint or {}).get("watermark")),
                deferred=extra.get("deferred_comments"),
            )
            if watermark:
                _set_watermark(
                    rt, repo_id, "comments", watermark,
                    updates={"deferred_comments": deferred},
                )
            else:
                _mark_attempt(rt, repo_id, "comments", updates={"deferred_comments": deferred})
            result["streams"]["comments"] = {
                "processed": processed, "deferred": len(deferred), "checkpoint": bool(watermark)
            }
        except Exception as exc:  # noqa: BLE001
            errors.append(f"comments: {type(exc).__name__}: {exc}")
            _mark_attempt(rt, repo_id, "comments")

    if config.sync.sync_releases and (
        force or _due(rt, repo_id, "releases", config.sync.release_interval_seconds)
    ):
        try:
            from .releases import sync_releases

            result["streams"]["releases"] = sync_releases(rt, repo_row)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"releases: {type(exc).__name__}: {exc}")
        _mark_attempt(rt, repo_id, "releases")

    if reconcile_if_due and _due(rt, repo_id, "reconcile", config.sync.reconcile_interval_seconds):
        try:
            from .reconcile import reconcile_repo

            result["streams"]["reconcile"] = reconcile_repo(rt, repo_row, apply=not rt.dry_run)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"reconcile: {type(exc).__name__}: {exc}")
        _mark_attempt(rt, repo_id, "reconcile")

    failed = rt.stats.counters.get("items.failed", 0) - failed_before
    if failed:
        errors.append(f"items: {failed} failed; see `gitbridge conflicts`")
    if errors:
        rt.state.set_repo_error(repo_id, "; ".join(errors)[:1000])
    else:
        rt.state.set_repo_error(repo_id, None)
    result["errors"] = errors
    log_event(
        "repo_sync_done",
        repo=repo_row["gh_name"],
        level="error" if errors else "info",
        errors=len(errors),
        streams=sorted(result["streams"]),
    )
    return result


def sync_all(rt: Runtime, *, force: bool = False) -> dict[str, Any]:
    if not rt.config.safety.allow_all:
        raise SecurityError("sync --all requires safety.allow_all=true")
    return sync_selected(rt, force=force)


def sync_selected(rt: Runtime, *, force: bool = False) -> dict[str, Any]:
    """Sync every authorized repository: the allowlist, or all with allow_all."""
    results: dict[str, Any] = {}
    last_discovery = rt.state.get_meta("last_discovery_epoch")
    if force or not last_discovery or time.time() - int(last_discovery) >= rt.config.sync.discovery_interval_seconds:
        try:
            discover(rt)
            rt.state.set_meta("last_discovery_epoch", str(int(time.time())))
        except Exception as exc:  # noqa: BLE001 - keep working from the last complete inventory
            log_event("discovery_failed", level="error", error=f"{type(exc).__name__}: {exc}")
            rt.state.set_meta("last_discovery_error", f"{type(exc).__name__}: {exc}")
            results["(inventario)"] = {"error": f"{type(exc).__name__}: {exc}"}
    for row in rt.state.list_repos():
        name = row["gh_name"]
        if not repo_is_allowed(rt.config, name):
            continue
        try:
            if not row.get("local_repo_id") or row["mapping_state"] in IN_PROGRESS:
                if not rt.config.safety.auto_create_new_repos:
                    continue
                if row["mapping_state"] == "missing_inventory":
                    continue
                ours = rt.state.get_meta(f"create_intent:{row['gh_repo_id']}")
                # Reviewed and accepted one by one in the console.
                adopt = name.lower() in {n.lower() for n in rt.config.safety.adopt_repos}
                if row["mapping_state"] in ("adoption_candidate", "blocked_collision") and not ours and not adopt:
                    # Never taken over automatically; not an error either.
                    results[name] = {
                        "repo": name,
                        "skipped": "ya existe un repositorio con ese nombre en Forgejo; elige qué hacer en `gitbridge config`",
                    }
                    continue
                if rt.dry_run:
                    results[name] = {"repo": name, "would_create": True}
                    continue
                log_event("repo_create", repo=name)
                bootstrap_repo(
                    rt, name, apply=True, adopt_confirm=adopt, make_private=adopt, accept_webhooks=adopt
                )
                row = rt.state.get_repo(int(row["gh_repo_id"])) or row
            results[name] = sync_repo(rt, row, force=force)
        except Exception as exc:  # noqa: BLE001 - one repo never stops the others
            message = f"{type(exc).__name__}: {exc}"
            rt.state.set_repo_error(int(row["gh_repo_id"]), message[:1000])
            results[name] = {"error": message}
    return results


def has_errors(results: dict[str, Any]) -> bool:
    return any(r.get("error") or r.get("errors") or r.get("blocked") for r in results.values())
