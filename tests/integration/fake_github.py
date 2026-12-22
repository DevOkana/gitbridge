"""A small GitHub REST facade for integration tests.

Implements only the read endpoints GitBridge uses, records every request and
answers 405 to anything that is not GET (so tests can prove no write reached
the "GitHub" side).
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit


class FakeGitHub:
    account_type = "Organization"

    def __init__(self) -> None:
        self.repos: dict[str, dict[str, Any]] = {}
        self.issues: dict[str, dict[int, dict[str, Any]]] = {}
        self.pulls: dict[str, dict[int, dict[str, Any]]] = {}
        self.comments: dict[str, dict[int, dict[str, Any]]] = {}
        self.reviews: dict[tuple[str, int], dict[int, dict[str, Any]]] = {}
        self.review_comments: dict[tuple[str, int], dict[int, dict[str, Any]]] = {}
        self.releases: dict[str, list[dict[str, Any]]] = {}
        self.labels: dict[str, dict[int, dict[str, Any]]] = {}
        self.milestones: dict[str, dict[int, dict[str, Any]]] = {}
        self.requests: list[dict[str, Any]] = []
        self._clock = 0

    # ------------------------------------------------------------- fixtures
    def now(self) -> str:
        self._clock += 1
        return f"2024-01-01T00:{self._clock // 60:02d}:{self._clock % 60:02d}Z"

    def add_repo(self, name: str, *, private: bool = True, default_branch: str = "main") -> dict[str, Any]:
        repo = {
            "id": len(self.repos) + 1,
            "name": name,
            "full_name": f"Acme/{name}",
            "owner": {"login": "Acme"},
            "private": private,
            "default_branch": default_branch,
            "archived": False,
            "html_url": f"https://github.com/Acme/{name}",
        }
        self.repos[name] = repo
        self.issues[name] = {}
        self.pulls[name] = {}
        self.comments[name] = {}
        return repo

    def add_issue(
        self, repo: str, number: int, *, title: str, body: str = "", state: str = "open",
        user: str = "alice", labels: list[dict] | None = None, milestone: dict | None = None,
    ) -> dict[str, Any]:
        stamp = self.now()
        issue = {
            "id": 1000 + number,
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "state_reason": None,
            "user": {"login": user},
            "labels": labels or [],
            "milestone": milestone,
            "comments": 0,
            "created_at": stamp,
            "updated_at": stamp,
            "html_url": f"https://github.com/Acme/{repo}/issues/{number}",
            "issue_url": f"https://api.github.com/repos/Acme/{repo}/issues/{number}",
        }
        self.issues[repo][number] = issue
        return issue

    def add_pull(
        self, repo: str, number: int, *, title: str, head_sha: str, base_ref: str,
        base_sha: str, body: str = "", state: str = "open", user: str = "alice",
        head_ref: str = "feature", merged_at: str | None = None,
    ) -> dict[str, Any]:
        stamp = self.now()
        pull = {
            "id": 5000 + number,
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "merged": bool(merged_at),
            "merged_at": merged_at,
            "user": {"login": user},
            "labels": [],
            "milestone": None,
            "comments": 0,
            "created_at": stamp,
            "updated_at": stamp,
            "html_url": f"https://github.com/Acme/{repo}/pull/{number}",
            "head": {
                "ref": head_ref,
                "sha": head_sha,
                "label": f"Acme:{head_ref}",
                "repo": {"id": 1, "name": repo, "full_name": f"Acme/{repo}"},
            },
            "base": {
                "ref": base_ref,
                "sha": base_sha,
                "label": f"Acme:{base_ref}",
                "repo": {"id": 1, "name": repo, "full_name": f"Acme/{repo}"},
            },
            "draft": False,
        }
        self.pulls[repo][number] = pull
        self.issues[repo][number] = {
            "id": 1000 + number,
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "state_reason": None,
            "user": {"login": user},
            "labels": [],
            "milestone": None,
            "comments": 0,
            "created_at": stamp,
            "updated_at": stamp,
            "html_url": pull["html_url"],
            "issue_url": f"https://api.github.com/repos/Acme/{repo}/issues/{number}",
            "pull_request": {"url": f"https://api.github.com/repos/Acme/{repo}/pulls/{number}"},
        }
        return pull

    def add_comment(
        self, repo: str, number: int, comment_id: int, *, body: str, user: str = "alice"
    ) -> dict[str, Any]:
        stamp = self.now()
        comment = {
            "id": comment_id,
            "body": body,
            "user": {"login": user},
            "created_at": stamp,
            "updated_at": stamp,
            "html_url": f"https://github.com/Acme/{repo}/issues/{number}#issuecomment-{comment_id}",
            "issue_url": f"https://api.github.com/repos/Acme/{repo}/issues/{number}",
        }
        self.comments[repo][comment_id] = comment
        parent = self.issues[repo].get(number)
        if parent is not None:
            parent["comments"] += 1
            parent["updated_at"] = stamp
        return comment

    def set_pull(self, repo: str, number: int, **changes: Any) -> None:
        pull = self.pulls[repo][number]
        pull.update(changes)
        pull["updated_at"] = self.now()
        issue = self.issues[repo][number]
        for key in ("title", "body", "state"):
            if key in changes:
                issue[key] = changes[key]
        issue["updated_at"] = pull["updated_at"]

    def touch_issue(self, repo: str, number: int, **changes: Any) -> None:
        issue = self.issues[repo][number]
        issue.update(changes)
        issue["updated_at"] = self.now()

    def touch_pull(self, repo: str, number: int, **changes: Any) -> None:
        pull = self.pulls[repo][number]
        pull.update(changes)
        pull["updated_at"] = self.now()
        self.issues[repo][number].update(
            {k: v for k, v in changes.items() if k in ("title", "body", "state")}
        )
        self.issues[repo][number]["updated_at"] = pull["updated_at"]

    def touch_comment(self, repo: str, comment_id: int, body: str) -> None:
        comment = self.comments[repo][comment_id]
        comment["body"] = body
        comment["updated_at"] = self.now()

    # ----------------------------------------------------------- read model
    def org_repos(self) -> list[dict[str, Any]]:
        return list(self.repos.values())

    def issue_list(self, repo: str, query: dict[str, list[str]]) -> list[dict[str, Any]]:
        since = (query.get("since") or [None])[0]
        state = (query.get("state") or ["open"])[0]
        items = list(self.issues[repo].values())
        if state != "all":
            items = [i for i in items if i["state"] == state]
        if since:
            items = [i for i in items if i["updated_at"] >= since]
        return sorted(items, key=lambda i: i["updated_at"])

    def comment_list(self, repo: str, query: dict[str, list[str]]) -> list[dict[str, Any]]:
        since = (query.get("since") or [None])[0]
        items = list(self.comments[repo].values())
        if since:
            items = [c for c in items if c["updated_at"] >= since]
        return sorted(items, key=lambda c: c["updated_at"])

    def pull_list(self, repo: str, query: dict[str, list[str]]) -> list[dict[str, Any]]:
        state = (query.get("state") or ["open"])[0]
        items = list(self.pulls[repo].values())
        if state != "all":
            items = [p for p in items if p["state"] == state]
        return sorted(items, key=lambda p: p["updated_at"], reverse=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _handle(self) -> None:
        fake: FakeGitHub = self.server.fake  # type: ignore[attr-defined]
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        fake.requests.append(
            {"method": self.command, "path": parsed.path, "query": query,
             "headers": dict(self.headers)}
        )
        if self.command != "GET":
            self._send(405, {"message": "fake GitHub is read-only"})
            return
        path = re.sub(r"(?i)^/(repos|users|orgs)/acme(?=/|$)", r"/\1/Acme", parsed.path)
        m = re.match(r"^/repos/Acme/([^/]+)$", path)
        if m and m.group(1) in fake.repos:
            self._send(200, fake.repos[m.group(1)])
            return
        m = re.match(r"^/repos/Acme/([^/]+)/issues$", path)
        if m:
            self._send_paginated(fake.issue_list(m.group(1), query), query)
            return
        m = re.match(r"^/repos/Acme/([^/]+)/issues/comments$", path)
        if m:
            self._send_paginated(fake.comment_list(m.group(1), query), query)
            return
        m = re.match(r"^/repos/Acme/([^/]+)/issues/(\d+)/comments$", path)
        if m:
            repo, number = m.group(1), int(m.group(2))
            items = [c for c in fake.comments[repo].values() if c["issue_url"].endswith(f"/issues/{number}")]
            self._send_paginated(items, query)
            return
        m = re.match(r"^/repos/Acme/([^/]+)/issues/(\d+)$", path)
        if m and int(m.group(2)) in fake.issues[m.group(1)]:
            self._send(200, fake.issues[m.group(1)][int(m.group(2))])
            return
        m = re.match(r"^/repos/Acme/([^/]+)/pulls$", path)
        if m:
            self._send_paginated(fake.pull_list(m.group(1), query), query)
            return
        m = re.match(r"^/repos/Acme/([^/]+)/pulls/(\d+)/reviews$", path)
        if m:
            items = list(fake.reviews.get((m.group(1), int(m.group(2))), {}).values())
            self._send_paginated(items, query)
            return
        m = re.match(r"^/repos/Acme/([^/]+)/pulls/(\d+)/comments$", path)
        if m:
            items = list(fake.review_comments.get((m.group(1), int(m.group(2))), {}).values())
            self._send_paginated(items, query)
            return
        m = re.match(r"^/repos/Acme/([^/]+)/pulls/(\d+)$", path)
        if m and int(m.group(2)) in fake.pulls[m.group(1)]:
            self._send(200, fake.pulls[m.group(1)][int(m.group(2))])
            return
        m = re.match(r"^/repos/Acme/([^/]+)/releases$", path)
        if m:
            self._send_paginated(fake.releases.get(m.group(1), []), query)
            return
        m = re.match(r"^/repos/Acme/([^/]+)/labels$", path)
        if m:
            self._send_paginated(list(fake.labels.get(m.group(1), {}).values()), query)
            return
        m = re.match(r"^/repos/Acme/([^/]+)/milestones$", path)
        if m:
            self._send_paginated(list(fake.milestones.get(m.group(1), {}).values()), query)
            return
        if path == "/orgs/Acme/repos":
            self._send_paginated(fake.org_repos(), query)
            return
        if path == "/users/Acme":
            self._send(200, {"login": "Acme", "type": fake.account_type})
            return
        if path == "/user/repos" and fake.account_type == "User":
            self._send_paginated(fake.org_repos(), query)
            return
        if path.startswith("/orgs/") and fake.account_type == "User":
            self._send(404, {"message": "Not Found"})
            return
        if path == "/orgs/Acme":
            self._send(200, {"login": "Acme"})
            return
        if path == "/user":
            self._send(200, {"login": "Acme" if fake.account_type == "User" else "gitbridge-reader"})
            return
        if path == "/rate_limit":
            self._send(200, {"resources": {"core": {"limit": 5000, "remaining": 4999, "reset": 0}}})
            return
        self._send(404, {"message": f"not found: {path}"})

    do_GET = _handle
    do_POST = _handle
    do_PATCH = _handle
    do_PUT = _handle
    do_DELETE = _handle

    def _send_paginated(self, items: list[dict[str, Any]], query: dict[str, list[str]]) -> None:
        per_page = int((query.get("per_page") or ["30"])[0])
        page = int((query.get("page") or ["1"])[0])
        start = (page - 1) * per_page
        chunk = items[start : start + per_page]
        headers = {}
        if start + per_page < len(items):
            base = self.path.split("?")[0]
            rest = self.path.split("?")[1] if "?" in self.path else ""
            params = parse_qs(rest)
            params["page"] = [str(page + 1)]
            params["per_page"] = [str(per_page)]
            from urllib.parse import urlencode

            headers["Link"] = f'<http://127.0.0.1:{self.server.server_port}{base}?{urlencode(params, doseq=True)}>; rel="next"'
        self._send(200, chunk, headers)

    def _send(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


class FakeGitHubServer:
    def __init__(self) -> None:
        self.fake = FakeGitHub()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.fake = self.fake  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
