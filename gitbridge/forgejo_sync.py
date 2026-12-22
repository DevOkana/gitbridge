"""Helpers shared by issue and pull-request synchronization.

Everything here operates on the *Forgejo* side: labels, milestones, state
comments, crash-safe creation via pending operations and marker-based
recovery.  Nothing in this module can write to GitHub.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from . import markers
from .errors import ApiError, ConflictError
from .merge import three_way
from .runtime import Runtime
from .state import utcnow

MAX_LABEL_NAME = 50
MAX_MILESTONE_TITLE = 100


def _managed_name(base: str, gh_name: str) -> str:
    if len(base) <= MAX_LABEL_NAME:
        return base
    digest = hashlib.sha256(gh_name.encode("utf-8")).hexdigest()[:8]
    return base[: MAX_LABEL_NAME - 9] + "~" + digest


def managed_label_name(gh_name: str) -> str:
    # ``github:state:*`` is reserved for GitBridge's own remote-state label.
    prefix = "github:~" if gh_name.startswith("state:") else "github:"
    return _managed_name(prefix + gh_name, gh_name)


def managed_state_label(state: str) -> str:
    return _managed_name(f"github:state:{state}", f"state:{state}")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


class RepoSession:
    """Per-repository Forgejo view with lazy caches and provenance helpers."""

    def __init__(self, rt: Runtime, repo_row: dict[str, Any]):
        self.rt = rt
        self.repo_row = repo_row
        self.repo_id = int(repo_row["gh_repo_id"])
        self.owner = repo_row["local_owner"]
        self.name = repo_row["local_name"]
        self.forgejo = rt.forgejo
        self.state = rt.state
        self._labels: list[dict[str, Any]] | None = None
        self._milestones: list[dict[str, Any]] | None = None
        self._comments: dict[int, list[dict[str, Any]]] = {}

    # ----------------------------------------------------------------- repo
    def local_repo(self) -> dict[str, Any]:
        return self.forgejo.get_repo(self.owner, self.name)

    def invalidate(self) -> None:
        self._labels = None
        self._milestones = None
        self._comments.clear()

    # --------------------------------------------------------------- labels
    def labels(self) -> list[dict[str, Any]]:
        if self._labels is None:
            self._labels = self.forgejo.list_labels(self.owner, self.name)
        return self._labels

    def ensure_label_named(self, name: str, color: str, description: str = "") -> int:
        for label in self.labels():
            if label["name"] == name:
                return int(label["id"])
        if self.rt.dry_run:
            return 0
        created = self.forgejo.create_label(self.owner, self.name, name, color, description[:100])
        self._labels = None
        self.rt.stats.inc("labels.created")
        return int(created["id"])

    def ensure_label(self, gh_label: dict[str, Any]) -> int:
        name = managed_label_name(gh_label["name"])
        for label in self.labels():
            if label["name"] == name:
                return int(label["id"])
        if self.rt.dry_run:
            return 0
        color = (gh_label.get("color") or "ededed").lstrip("#")[:6] or "ededed"
        description = (gh_label.get("description") or "")[:100]
        created = self.forgejo.create_label(self.owner, self.name, name, color, description)
        self._labels = None
        self.state.upsert_object(
            self.repo_id, "label", int(gh_label["id"]),
            dest_id=int(created["id"]), remote_hash=_json(gh_label), status="active",
        )
        self.rt.stats.inc("labels.created")
        return int(created["id"])

    def ensure_state_label(self, state: str) -> int:
        return self.ensure_label_named(managed_state_label(state), "bfd4f2", "GitHub remote state (managed)")

    def reconcile_state_label(self, index: int, current: list[str], state: str) -> None:
        if self.rt.dry_run:
            return
        desired = managed_state_label(state)
        wanted_id = self.ensure_state_label(state)
        to_remove = [n for n in current if n.startswith("github:state:") and n != desired]
        for name in to_remove:
            try:
                self.forgejo.remove_issue_label(self.owner, self.name, index, name)
            except ApiError as exc:
                if exc.status != 404:
                    raise
        if desired not in current and wanted_id:
            self.forgejo.add_issue_labels(self.owner, self.name, index, [wanted_id])

    # --------------------------------------------------------- merged fields
    def merge_fields(
        self,
        kind: str,
        source_id: int,
        values: list[tuple[str, Any, Any]],
        last: dict[str, Any],
        new_last: dict[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        """Three-way merge of ``(field, local, desired)`` values.

        Returns the changes to write and whether a conflict remains.
        ``new_last`` receives the new baseline of every settled field.
        """
        changes: dict[str, Any] = {}
        conflicted = False

        def text(value: Any) -> str | None:
            return None if value is None else str(value)

        for field, local, desired in values:
            key = "milestone_id" if field == "milestone" else field
            action = "settled" if local == desired else three_way(last.get(key), local, desired).action
            if action == "conflict":
                decision = self.state.conflict_decision(
                    self.repo_id, kind, source_id, field,
                    local_value=text(local), remote_value=text(desired),
                )
                action = {"local": "settled", "remote": "apply"}.get(decision or "", "conflict")
            if action == "conflict":
                conflicted = True
                self.state.add_conflict(
                    self.repo_id, kind, source_id, field,
                    local_value=text(local), remote_value=text(desired), last_applied=text(last.get(key)),
                    detail="local edit and remote change diverged; local preserved",
                )
                continue
            if action == "apply":
                changes[field] = desired
            if action in ("apply", "settled"):
                new_last[key] = desired
                self.state.clear_conflicts(self.repo_id, kind, source_id, field)
        return changes, conflicted

    def apply_labels(self, index: int, gh_labels: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[str]:
        """Add missing managed labels. Returns the resulting label names."""
        names = [label["name"] for label in current]
        ids = {int(label["id"]) for label in current}
        for gh_label in gh_labels:
            try:
                label_id = self.ensure_label(gh_label)
            except ApiError as exc:
                self.state.add_conflict(
                    self.repo_id, "label", int(gh_label.get("id") or 0), "create",
                    detail=f"label not created: {exc.status}",
                )
                continue
            if label_id and label_id not in ids:
                if not self.rt.dry_run:
                    self.forgejo.add_issue_labels(self.owner, self.name, index, [label_id])
                ids.add(label_id)
                names.append(managed_label_name(gh_label["name"]))
        return names

    def apply_milestone(
        self, kind: str, source_id: int, index: int, gh_milestone: dict[str, Any],
        local: dict[str, Any], new_last: dict[str, Any],
    ) -> bool:
        """Assign the mapped milestone. Returns True when a conflict remains."""
        milestone_id = self.ensure_milestone(gh_milestone)
        if milestone_id is None:
            return False
        changes, conflicted = self.merge_fields(
            kind, source_id,
            [("milestone", (local.get("milestone") or {}).get("id"), milestone_id)],
            dict(new_last), new_last,
        )
        if changes and not self.rt.dry_run:
            self.forgejo.edit_issue(self.owner, self.name, index, changes)
        return conflicted

    # ----------------------------------------------------------- milestones
    def milestones(self) -> list[dict[str, Any]]:
        if self._milestones is None:
            self._milestones = self.forgejo.list_milestones(self.owner, self.name)
        return self._milestones

    def ensure_milestone(self, gh_milestone: dict[str, Any]) -> int | None:
        title = (gh_milestone.get("title") or "sin título")[:MAX_MILESTONE_TITLE]
        obj = self.state.get_object(self.repo_id, "milestone", int(gh_milestone["id"]))
        if obj and obj.get("dest_id"):
            return int(obj["dest_id"])
        for milestone in self.milestones():
            if milestone.get("title") == title:
                self.state.upsert_object(
                    self.repo_id, "milestone", int(gh_milestone["id"]),
                    dest_id=int(milestone["id"]), remote_hash=_json(gh_milestone),
                )
                return int(milestone["id"])
        if self.rt.dry_run:
            return None
        try:
            created = self.forgejo.create_milestone(
                self.owner, self.name, title,
                description=(gh_milestone.get("description") or "")[:500],
                due_on=gh_milestone.get("due_on") or "",
            )
        except ApiError as exc:
            self.rt.state.add_conflict(
                self.repo_id, "milestone", int(gh_milestone["id"]), "create",
                detail=f"could not create milestone: {exc}",
            )
            return None
        self._milestones = None
        self.state.upsert_object(
            self.repo_id, "milestone", int(gh_milestone["id"]),
            dest_id=int(created["id"]), remote_hash=_json(gh_milestone),
        )
        return int(created["id"])

    # ------------------------------------------------------------- comments
    def comments(self, index: int) -> list[dict[str, Any]]:
        if index not in self._comments:
            self._comments[index] = self.forgejo.list_issue_comments(self.owner, self.name, index)
        return self._comments[index]

    # -------------------------------------------------------------- markers
    def find_issue_matches(self, marker: str) -> list[dict[str, Any]]:
        return self.forgejo.find_issue_by_marker(self.owner, self.name, marker)

    def find_pull_matches(self, marker: str) -> list[dict[str, Any]]:
        return self.forgejo.find_pull_by_marker(self.owner, self.name, marker)

    # ------------------------------------------------------- state comments
    def update_state_comment(
        self,
        index: int,
        *,
        marker_kind: str,
        source_id: int,
        remote_state: str,
        detail_lines: list[str],
        updated_at: str,
        html_url: str = "",
    ) -> str:
        if self.rt.dry_run:
            return "dry_run"
        marker = markers.make_marker(
            "state", github_repo_id=self.repo_id, github_kind=marker_kind, github_id=source_id
        )
        body = markers.state_comment(
            marker=marker,
            remote_state=remote_state,
            detail_lines=detail_lines,
            updated_at=updated_at,
            html_url=html_url,
        )
        bot = self.rt.bot_login()
        matches = [
            c for c in self.comments(index)
            if markers.has_marker(c.get("body"), marker) and (c.get("user") or {}).get("login") == bot
        ]
        obj = self.state.get_object(self.repo_id, "state_comment", index)
        last_applied = None
        if obj and obj.get("last_applied_json"):
            last_applied = json.loads(obj["last_applied_json"]).get("body")
        if not matches:
            created = self.forgejo.create_issue_comment(self.owner, self.name, index, body)
            self._comments.pop(index, None)
            self.state.upsert_object(
                self.repo_id, "state_comment", index,
                dest_id=int(created["id"]), last_applied_json=_json({"body": body}),
                remote_state=remote_state, remote_updated_at=updated_at,
            )
            return "created"
        if len(matches) > 1:
            self.state.add_conflict(
                self.repo_id, "state_comment", source_id, "duplicate",
                detail=f"{len(matches)} bot state comments found; not touching them",
            )
            return "conflict"
        comment = matches[0]
        if (comment.get("body") or "") == body:
            return "unchanged"
        if last_applied is None or (comment.get("body") or "") == last_applied:
            self.forgejo.edit_issue_comment(self.owner, self.name, int(comment["id"]), body)
            self._comments.pop(index, None)
            self.state.upsert_object(
                self.repo_id, "state_comment", index,
                last_applied_json=_json({"body": body}),
                remote_state=remote_state, remote_updated_at=updated_at,
            )
            return "updated"
        self.state.add_conflict(
            self.repo_id, "state_comment", source_id, "body",
            local_value=(comment.get("body") or "")[:500], remote_value=body[:500],
            last_applied=last_applied[:500] if last_applied else None,
            detail="state comment edited locally; preserved",
        )
        return "conflict"

    # ------------------------------------------------------- pending ops
    def begin_pending(self, key: str, kind: str, marker: str, intended: dict[str, Any]) -> dict[str, Any]:
        return self.state.create_pending(key, self.repo_id, kind, marker, intended)

    def adopt_pending(
        self,
        key: str,
        *,
        candidate_kind: str,
        matches: list[dict[str, Any]],
        expected_index: int | None = None,
    ) -> dict[str, Any] | None:
        """Resolve an intent left after a crash.

        Only a unique bot-authored marker match is adopted.
        """
        bot = self.rt.bot_login()
        unique = [m for m in matches if (m.get("user") or {}).get("login") == bot]
        if len(unique) > 1:
            self.state.mark_pending(key, state="indeterminate", detail="multiple marker matches")
            self.state.add_conflict(
                self.repo_id, candidate_kind, None, "marker_ambiguity",
                detail=f"{len(unique)} objects carry the same marker",
            )
            return None
        if len(unique) == 1:
            match = unique[0]
            self.state.finish_pending(key, dest_id=int(match["id"]), detail="adopted after crash")
            return match
        self.state.mark_pending(key, state="retry", detail="no marker match; safe to retry")
        return None


def wait_repo_ready(rt: Runtime, owner: str, name: str, *, timeout: float = 30.0) -> bool:
    """Forgejo updates ``empty``/default branch asynchronously after a Git push;
    the pulls API returns 404 until that state settles."""
    deadline = time.monotonic() + timeout
    while True:
        repo = rt.forgejo.get_repo(owner, name)
        if not repo.get("empty"):
            return True
        if time.monotonic() >= deadline:
            return False
        rt.sleep(1.0)


def require_private_repo(repo: dict[str, Any]) -> None:
    if not repo.get("private"):
        raise ConflictError(
            f"destination repository {repo.get('full_name')} is public; GitBridge requires private"
        )
