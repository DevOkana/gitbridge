"""Typed GitHub REST client (read-only by construction)."""

from __future__ import annotations

import time
import urllib.parse
from typing import Any, Callable, Iterator

from .http import ApiClient, EtagCache, READ_ONLY_METHODS, iter_github_pages
from .security import Secret, UrlPolicy


def _q(value: str) -> str:
    return urllib.parse.quote(value, safe="")


class GitHubClient:
    """GitHub API facade.  Mutating methods do not exist and the transport
    additionally refuses anything but GET/HEAD."""

    def __init__(
        self,
        api_url: str = "https://api.github.com",
        token: Secret | None = None,
        *,
        policy: UrlPolicy,
        timeout: float = 30.0,
        etag_cache: EtagCache | None = None,
        identity: str = "github-token",
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 4,
        max_requests: int | None = None,
    ):
        self.api = ApiClient(
            api_url,
            name="github",
            policy=policy,
            token=token,
            auth_scheme="Bearer",
            allowed_methods=READ_ONLY_METHODS,
            timeout=timeout,
            etag_cache=etag_cache,
            identity=identity,
            sleep=sleep,
            max_retries=max_retries,
            max_requests=max_requests,
            extra_headers={"Accept": "application/vnd.github+json"},
        )

    # ---------------------------------------------------------------- account
    def get_authenticated_user_response(self):
        return self.api.get("user")

    def get_authenticated_user(self) -> dict[str, Any]:
        return self.get_authenticated_user_response().json()

    def get_rate_limit(self) -> dict[str, Any]:
        return self.api.get("rate_limit").json()

    def get_org(self, org: str) -> dict[str, Any]:
        return self.api.get(f"orgs/{_q(org)}").json()

    # ------------------------------------------------------------------ repos
    def iter_org_repos(self, org: str, *, include_private: bool = True) -> Iterator[dict[str, Any]]:
        params = {"type": "all" if include_private else "public", "sort": "full_name"}
        for page in iter_github_pages(self.api, f"orgs/{_q(org)}/repos", params=params):
            yield from page

    def get_account(self, owner: str) -> dict[str, Any]:
        return self.api.get(f"users/{_q(owner)}").json()

    def list_user_orgs(self) -> list[str]:
        """Organizations of the token's user; needs ``read:org`` to be complete."""
        names: list[str] = []
        for page in iter_github_pages(self.api, "user/orgs"):
            names.extend(org["login"] for org in page)
        return sorted(names, key=str.lower)

    def account_type(self, owner: str) -> str:
        """``Organization`` or ``User``: GitHub lists their repos differently."""
        return self.get_account(owner).get("type") or "Organization"

    def iter_owner_repos(self, owner: str, *, include_private: bool = True) -> Iterator[dict[str, Any]]:
        """Repositories owned by an organization or by a personal account."""
        if self.account_type(owner) == "Organization":
            yield from self.iter_org_repos(owner, include_private=include_private)
            return
        params = {"sort": "full_name"}
        path = f"users/{_q(owner)}/repos"
        if include_private and (self.get_authenticated_user().get("login") or "").lower() == owner.lower():
            # Only this endpoint returns the private repos of a user account.
            path = "user/repos"
            params["affiliation"] = "owner"
        for page in iter_github_pages(self.api, path, params=params):
            for repo in page:
                if include_private or not repo.get("private"):
                    yield repo

    def get_repo(self, owner: str, repo: str) -> dict[str, Any]:
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}").json()

    # ----------------------------------------------------------------- issues
    def iter_issues(
        self,
        owner: str,
        repo: str,
        *,
        since: str | None = None,
        state: str = "all",
    ) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {"state": state, "sort": "updated", "direction": "asc"}
        if since:
            params["since"] = since
        for page in iter_github_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/issues", params=params
        ):
            yield from page

    def get_issue(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}/issues/{number}").json()

    def iter_issue_comments_repo(
        self, owner: str, repo: str, *, since: str | None = None
    ) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {"sort": "updated", "direction": "asc"}
        if since:
            params["since"] = since
        for page in iter_github_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/issues/comments", params=params
        ):
            yield from page

    def iter_issue_comments(
        self, owner: str, repo: str, number: int
    ) -> Iterator[dict[str, Any]]:
        for page in iter_github_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/issues/{number}/comments"
        ):
            yield from page

    # ------------------------------------------------------------------ pulls
    def iter_pulls(self, owner: str, repo: str, *, state: str = "all") -> Iterator[dict[str, Any]]:
        params = {"state": state, "sort": "updated", "direction": "desc"}
        for page in iter_github_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/pulls", params=params
        ):
            yield from page

    def get_pull(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        return self.api.get(f"repos/{_q(owner)}/{_q(repo)}/pulls/{number}").json()

    def iter_pull_reviews(
        self, owner: str, repo: str, number: int
    ) -> Iterator[dict[str, Any]]:
        for page in iter_github_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/pulls/{number}/reviews"
        ):
            yield from page

    def iter_pull_review_comments(
        self, owner: str, repo: str, number: int
    ) -> Iterator[dict[str, Any]]:
        for page in iter_github_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/pulls/{number}/comments"
        ):
            yield from page

    # --------------------------------------------------------------- releases
    def iter_releases(self, owner: str, repo: str) -> Iterator[dict[str, Any]]:
        for page in iter_github_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/releases"
        ):
            yield from page

    # ------------------------------------------------------------ labels/miles
    def iter_labels(self, owner: str, repo: str) -> Iterator[dict[str, Any]]:
        for page in iter_github_pages(self.api, f"repos/{_q(owner)}/{_q(repo)}/labels"):
            yield from page

    def iter_milestones(self, owner: str, repo: str, *, state: str = "all") -> Iterator[dict[str, Any]]:
        for page in iter_github_pages(
            self.api, f"repos/{_q(owner)}/{_q(repo)}/milestones", params={"state": state}
        ):
            yield from page
