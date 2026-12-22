"""Typed Forgejo REST client.

Only this client is allowed to perform mutating HTTP methods, and only against
the configured Forgejo host (enforced by the shared :class:`ApiClient`).
"""

from __future__ import annotations

import time
import urllib.parse
from typing import Any, Callable, Iterator

from .errors import ApiError
from .markers import has_marker
from .http import ApiClient, iter_forgejo_pages
from .security import Secret, UrlPolicy

ALL_METHODS = frozenset({"GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"})


def _q(value: str) -> str:
    return urllib.parse.quote(value, safe="")


class ForgejoClient:
    def __init__(
        self,
        url: str,
        token: Secret | None = None,
        *,
        policy: UrlPolicy,
        ca_file: str = "",
        timeout: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 4,
    ):
        self.base_url = url.rstrip("/")
        self._login: str | None = None
        self.api = ApiClient(
            self.base_url + "/api/v1",
            name="forgejo",
            policy=policy,
            token=token,
            auth_scheme="token",
            allowed_methods=ALL_METHODS,
            ca_file=ca_file,
            timeout=timeout,
            sleep=sleep,
            max_retries=max_retries,
        )

    # ------------------------------------------------------------------ meta
    def version(self) -> dict[str, Any]:
        return self.api.get("version").json()

    def get_authenticated_user(self) -> dict[str, Any]:
        return self.api.get("user").json()

    def get_org(self, org: str) -> dict[str, Any]:
        return self.api.get(f"orgs/{_q(org)}").json()

    def list_user_orgs(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for page in iter_forgejo_pages(self.api, "user/orgs"):
            result.extend(page)
        return result

    def create_org(self, name: str) -> dict[str, Any]:
        return self.api.post("orgs", json_body={"username": name, "visibility": "private"}).json()

    def swagger(self) -> bytes:
        return self.api.get(self.base_url + "/swagger.v1.json").body

    # ----------------------------------------------------------------- repos
    def _is_self(self, owner: str) -> bool:
        if self._login is None:
            self._login = self.get_authenticated_user()["login"]
        return self._login.lower() == owner.lower()

    def check_owner(self, owner: str) -> str:
        """Verify the destination: the token's own account or an organization."""
        if self._is_self(owner):
            return "user"
        self.get_org(owner)
        return "organization"

    def iter_owner_repos(self, owner: str) -> Iterator[dict[str, Any]]:
        if not self._is_self(owner):
            yield from self.iter_org_repos(owner)
            return
        for page in iter_forgejo_pages(self.api, f"users/{_q(owner)}/repos"):
            yield from page

    def create_repo(self, owner: str, options: dict[str, Any]) -> dict[str, Any]:
        if self._is_self(owner):
            return self.api.post("user/repos", json_body=options).json()
        return self.create_org_repo(owner, options)

    def iter_org_repos(self, org: str) -> Iterator[dict[str, Any]]:
        for page in iter_forgejo_pages(self.api, f"orgs/{_q(org)}/repos"):
            yield from page

    def get_repo(self, owner: str, repo: str) -> dict[str, Any]:
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}").json()

    def create_org_repo(self, org: str, options: dict[str, Any]) -> dict[str, Any]:
        return self.api.post(f"orgs/{_q(org)}/repos", json_body=options).json()

    def edit_repo(self, owner: str, repo: str, options: dict[str, Any]) -> dict[str, Any]:
        return self.api.patch(f"repos/{_q(owner)}/{_q(repo)}", json_body=options).json()

    def list_push_mirrors(self, owner: str, repo: str) -> list[dict[str, Any]]:
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}/push_mirrors").json()

    def list_hooks(self, owner: str, repo: str) -> list[dict[str, Any]]:
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}/hooks").json()

    # ---------------------------------------------------------------- labels
    def list_labels(self, owner: str, repo: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for page in iter_forgejo_pages(self.api, f"repos/{_q(owner)}/{_q(repo)}/labels", limit=50):
            result.extend(page)
        return result

    def create_label(self, owner: str, repo: str, name: str, color: str, description: str = "") -> dict[str, Any]:
        return self.api.post(
            f"repos/{_q(owner)}/{_q(repo)}/labels",
            json_body={"name": name, "color": color.lstrip("#"), "description": description[:100]},
        ).json()

    # ------------------------------------------------------------ milestones
    def list_milestones(self, owner: str, repo: str, state: str = "all") -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for page in iter_forgejo_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/milestones", params={"state": state}
        ):
            result.extend(page)
        return result

    def create_milestone(self, owner: str, repo: str, title: str, description: str = "", due_on: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {"title": title[:100], "description": description}
        if due_on:
            body["due_on"] = due_on
        return self.api.post(f"repos/{_q(owner)}/{_q(repo)}/milestones", json_body=body).json()

    # ---------------------------------------------------------------- issues
    def iter_issues(self, owner: str, repo: str, *, state: str = "all") -> Iterator[dict[str, Any]]:
        for page in iter_forgejo_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/issues", params={"state": state}
        ):
            yield from page

    def get_issue(self, owner: str, repo: str, index: int) -> dict[str, Any]:
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}/issues/{index}").json()

    def create_issue(self, owner: str, repo: str, title: str, body: str) -> dict[str, Any]:
        return self.api.post(
            f"repos/{_q(owner)}/{_q(repo)}/issues", json_body={"title": title, "body": body}
        ).json()

    def edit_issue(self, owner: str, repo: str, index: int, options: dict[str, Any]) -> dict[str, Any]:
        return self.api.patch(
            f"repos/{_q(owner)}/{_q(repo)}/issues/{index}", json_body=options
        ).json()

    def add_issue_labels(self, owner: str, repo: str, index: int, label_ids: list[int]) -> None:
        if label_ids:
            self.api.post(
                f"repos/{_q(owner)}/{_q(repo)}/issues/{index}/labels",
                json_body={"labels": label_ids},
            )

    def remove_issue_label(self, owner: str, repo: str, index: int, identifier: str) -> None:
        self.api.delete(f"repos/{_q(owner)}/{_q(repo)}/issues/{index}/labels/{_q(identifier)}")

    def list_issue_comments(self, owner: str, repo: str, index: int) -> list[dict[str, Any]]:
        # This endpoint has no page/limit parameters: it always returns the
        # full list, so paginating it would duplicate every comment.
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}/issues/{index}/comments").json() or []

    def create_issue_comment(self, owner: str, repo: str, index: int, body: str) -> dict[str, Any]:
        return self.api.post(
            f"repos/{_q(owner)}/{_q(repo)}/issues/{index}/comments", json_body={"body": body}
        ).json()

    def edit_issue_comment(self, owner: str, repo: str, comment_id: int, body: str) -> dict[str, Any]:
        return self.api.patch(
            f"repos/{_q(owner)}/{_q(repo)}/issues/comments/{comment_id}", json_body={"body": body}
        ).json()

    # ----------------------------------------------------------------- pulls
    def iter_pulls(self, owner: str, repo: str, *, state: str = "all") -> Iterator[dict[str, Any]]:
        for page in iter_forgejo_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/pulls", params={"state": state}
        ):
            yield from page

    def get_pull(self, owner: str, repo: str, index: int) -> dict[str, Any]:
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}/pulls/{index}").json()

    def create_pull(
        self, owner: str, repo: str, *, title: str, body: str, head: str, base: str
    ) -> dict[str, Any]:
        return self.api.post(
            f"repos/{_q(owner)}/{_q(repo)}/pulls",
            json_body={"title": title, "body": body, "head": head, "base": base},
        ).json()

    def edit_pull(self, owner: str, repo: str, index: int, options: dict[str, Any]) -> dict[str, Any]:
        return self.api.patch(
            f"repos/{_q(owner)}/{_q(repo)}/pulls/{index}", json_body=options
        ).json()

    def list_pull_reviews(self, owner: str, repo: str, index: int) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for page in iter_forgejo_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/pulls/{index}/reviews"
        ):
            result.extend(page)
        return result

    def create_pull_review(
        self,
        owner: str,
        repo: str,
        index: int,
        *,
        body: str,
        event: str = "COMMENT",
        commit_id: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"body": body, "event": event}
        if commit_id:
            payload["commit_id"] = commit_id
        return self.api.post(
            f"repos/{_q(owner)}/{_q(repo)}/pulls/{index}/reviews", json_body=payload
        ).json()

    # ------------------------------------------------------- branch protect
    def list_branch_protections(self, owner: str, repo: str) -> list[dict[str, Any]]:
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}/branch_protections").json()

    def create_branch_protection(self, owner: str, repo: str, options: dict[str, Any]) -> dict[str, Any]:
        return self.api.post(
            f"repos/{_q(owner)}/{_q(repo)}/branch_protections", json_body=options
        ).json()

    def delete_branch_protection(self, owner: str, repo: str, rule: str) -> None:
        self.api.delete(f"repos/{_q(owner)}/{_q(repo)}/branch_protections/{_q(rule)}")

    def list_tag_protections(self, owner: str, repo: str) -> list[dict[str, Any]]:
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}/tag_protections").json() or []

    def create_tag_protection(self, owner: str, repo: str, options: dict[str, Any]) -> dict[str, Any]:
        return self.api.post(
            f"repos/{_q(owner)}/{_q(repo)}/tag_protections", json_body=options
        ).json()

    # -------------------------------------------------------------- releases
    def create_release(self, owner: str, repo: str, options: dict[str, Any]) -> dict[str, Any]:
        return self.api.post(
            f"repos/{_q(owner)}/{_q(repo)}/releases", json_body=options
        ).json()

    def list_releases(self, owner: str, repo: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for page in iter_forgejo_pages(self.api, f"repos/{_q(owner)}/{_q(repo)}/releases"):
            result.extend(page)
        return result

    # ---------------------------------------------------------------- lookup
    def find_issue_by_marker(self, owner: str, repo: str, marker: str, *, max_pages: int = 100) -> list[dict[str, Any]]:
        matches: list[dict[str, Any]] = []
        for i, issue in enumerate(self.iter_issues(owner, repo, state="all")):
            if i >= max_pages * 50:
                raise ApiError("marker search exceeded page budget", code="marker_search_budget")
            if has_marker(issue.get("body"), marker):
                matches.append(issue)
        return matches

    def find_pull_by_marker(self, owner: str, repo: str, marker: str, *, max_pages: int = 100) -> list[dict[str, Any]]:
        matches: list[dict[str, Any]] = []
        for i, pull in enumerate(self.iter_pulls(owner, repo, state="all")):
            if i >= max_pages * 50:
                raise ApiError("marker search exceeded page budget", code="marker_search_budget")
            if has_marker(pull.get("body"), marker):
                matches.append(pull)
        return matches
