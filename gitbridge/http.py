"""Minimal HTTP client with strict method allowlists, redirect control, retries.

Built on the standard library only.  The GitHub client is constructed with
``allowed_methods={GET, HEAD}`` so a mutating request can never reach the
network, even by mistake in a higher layer.
"""

from __future__ import annotations

import json
import random
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .errors import ApiError, SecurityError
from .security import Secret, UrlPolicy

USER_AGENT = "GitBridge/0.1"

READ_ONLY_METHODS = frozenset({"GET", "HEAD"})


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    def pages_total(self) -> int | None:
        value = self.header("x-total-count")
        return int(value) if value.isdigit() else None


class EtagCache:
    """Interface implemented by the SQLite-backed cache."""

    def get(self, url: str, identity: str) -> tuple[str, bytes] | None:  # pragma: no cover
        raise NotImplementedError

    def put(self, url: str, identity: str, etag: str, body: bytes) -> None:  # pragma: no cover
        raise NotImplementedError


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def __init__(self, policy: UrlPolicy):
        self._policy = policy

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        try:
            parsed = self._policy.validate_http(newurl)
        except SecurityError as exc:
            raise ApiError(
                f"redirect blocked: {exc}",
                url=req.full_url,
                code="redirect_blocked",
            )
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        old_host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
        if (parsed.hostname or "").lower() != old_host:
            # Never forward credentials across hosts.
            new.remove_header("Authorization")
            new.remove_header("authorization")
        return new


class ApiClient:
    """HTTP client bound to one service identity."""

    def __init__(
        self,
        base_url: str,
        *,
        name: str,
        policy: UrlPolicy,
        token: Secret | None = None,
        auth_scheme: str = "Bearer",
        allowed_methods: frozenset[str] = READ_ONLY_METHODS,
        ca_file: str = "",
        timeout: float = 30.0,
        max_retries: int = 4,
        max_requests: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        etag_cache: EtagCache | None = None,
        identity: str = "anonymous",
        extra_headers: dict[str, str] | None = None,
        user_agent: str = USER_AGENT,
    ):
        self.base_url = base_url.rstrip("/")
        self.name = name
        self.policy = policy
        self.token = token
        self.auth_scheme = auth_scheme
        self.allowed_methods = frozenset(m.upper() for m in allowed_methods)
        self.timeout = timeout
        self.max_retries = max_retries
        self.max_requests = max_requests
        self.sleep = sleep
        self.etag_cache = etag_cache
        self.identity = identity
        self.extra_headers = dict(extra_headers or {})
        self.user_agent = user_agent
        self.request_count = 0
        self._rate_limit_remaining: int | None = None
        self._rate_limit_reset: int | None = None

        self._context: ssl.SSLContext | None = None
        if self.base_url.startswith("https://"):
            if ca_file:
                self._context = ssl.create_default_context(cafile=ca_file)
            else:
                self._context = ssl.create_default_context()
            self._context.check_hostname = True
            self._context.verify_mode = ssl.CERT_REQUIRED

        handlers: list[urllib.request.BaseHandler] = [
            _RedirectHandler(policy),
            urllib.request.HTTPSHandler(context=self._context)
            if self._context
            else urllib.request.HTTPHandler(),
        ]
        self._opener = urllib.request.build_opener(*handlers)

    # ------------------------------------------------------------------ utils
    def _full_url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    def _headers(self, method: str) -> dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "X-GitHub-Api-Version": "2022-11-28" if self.name == "github" else "",
        }
        if not headers["X-GitHub-Api-Version"]:
            del headers["X-GitHub-Api-Version"]
        if self.token is not None:
            headers["Authorization"] = f"{self.auth_scheme} {self.token.reveal()}"
        headers.update(self.extra_headers)
        return headers

    def _guard(self, method: str) -> None:
        method = method.upper()
        if method not in self.allowed_methods:
            raise SecurityError(
                f"{self.name} client blocks HTTP method {method}: allowed={sorted(self.allowed_methods)}"
            )

    def _sleep_for(self, response_headers: dict[str, str], attempt: int) -> None:
        delay: float | None = None
        retry_after = response_headers.get("retry-after", "")
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                delay = 30.0
        reset = response_headers.get("x-ratelimit-reset", "")
        remaining = response_headers.get("x-ratelimit-remaining", "")
        if delay is None and reset and remaining == "0":
            try:
                delay = max(0.0, float(reset) - time.time()) + 1.0
            except ValueError:
                delay = None
        if delay is None:
            delay = min(60.0, (2 ** attempt) + random.uniform(0, 0.5))
        self.sleep(min(delay, 120.0))

    # --------------------------------------------------------------- request
    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        headers: dict[str, str] | None = None,
        use_etag: bool = False,
    ) -> HttpResponse:
        method = method.upper()
        self._guard(method)
        url = self._full_url(path)
        if params:
            query = urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None}, doseq=True
            )
            url = f"{url}?{query}" if "?" not in url else f"{url}&{query}"
        self.policy.validate_http(url)

        body: bytes | None = None
        if json_body is not None:
            if method in READ_ONLY_METHODS:
                raise SecurityError(f"body not allowed for read-only method {method}")
            body = json.dumps(json_body).encode("utf-8")

        cached = None
        if use_etag and self.etag_cache is not None and method == "GET":
            cached = self.etag_cache.get(url, self.identity)

        req_headers = self._headers(method)
        if headers:
            req_headers.update(headers)
        if cached:
            req_headers["If-None-Match"] = cached[0]
        if body is not None:
            req_headers["Content-Type"] = "application/json"

        last_error: ApiError | None = None
        for attempt in range(self.max_retries + 1):
            request = urllib.request.Request(url, data=body, headers=req_headers, method=method)
            if self.max_requests is not None and self.request_count >= self.max_requests:
                raise ApiError(
                    f"{self.name} API budget exhausted for this cycle ({self.max_requests} calls)",
                    url=url,
                    code="api_budget",
                )
            self.request_count += 1
            try:
                with self._opener.open(request, timeout=self.timeout) as resp:
                    raw = resp.read()
                    response = HttpResponse(
                        status=resp.status,
                        headers={k.lower(): v for k, v in resp.headers.items()},
                        body=raw,
                        url=resp.geturl(),
                    )
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                response = HttpResponse(
                    status=exc.code,
                    headers={k.lower(): v for k, v in (exc.headers or {}).items()},
                    body=raw,
                    url=url,
                )
            except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as exc:
                reason = getattr(exc, "reason", exc)
                last_error = ApiError(
                    f"{self.name} request failed: {type(reason).__name__}",
                    url=url,
                    retryable=True,
                )
                # A POST may have been executed even if the reply was lost:
                # the caller must look for its marker instead of repeating it.
                if attempt < self.max_retries and method != "POST":
                    self._sleep_for({}, attempt)
                    continue
                raise last_error from None

            if response.status == 304 and cached:
                return HttpResponse(
                    status=200, headers=response.headers, body=cached[1], url=url
                )

            if 200 <= response.status < 300:
                self._track_rate_limit(response.headers)
                if (
                    use_etag
                    and self.etag_cache is not None
                    and method == "GET"
                    and response.header("etag")
                ):
                    self.etag_cache.put(
                        url, self.identity, response.header("etag"), response.body
                    )
                return response

            if response.status in (301, 302, 303, 307, 308):
                # The redirect handler normally consumes these; reaching here
                # means the redirect was refused (e.g. no Location).
                raise ApiError(
                    f"{self.name} unexpected redirect status {response.status}",
                    status=response.status,
                    url=url,
                    code="redirect_blocked",
                )

            message = _error_message(response)
            retryable = response.status in (429, 500, 502, 503, 504)
            if response.status == 403:
                remaining = response.header("x-ratelimit-remaining")
                retryable = remaining == "0" or bool(response.header("retry-after"))
            last_error = ApiError(
                f"{self.name} API error {response.status}: {message}",
                status=response.status,
                url=url,
                retryable=retryable,
                headers=response.headers,
            )
            # 429 and rate-limited 403 were rejected before doing anything, so
            # they are safe to repeat; a POST answered with 5xx is not.
            repeatable = method != "POST" or response.status in (403, 429)
            if retryable and repeatable and attempt < self.max_retries:
                self._track_rate_limit(response.headers)
                self._sleep_for(response.headers, attempt)
                continue
            raise last_error
        assert last_error is not None
        raise last_error

    def _track_rate_limit(self, headers: dict[str, str]) -> None:
        remaining = headers.get("x-ratelimit-remaining")
        reset = headers.get("x-ratelimit-reset")
        if remaining is not None and remaining.isdigit():
            self._rate_limit_remaining = int(remaining)
        if reset is not None and reset.isdigit():
            self._rate_limit_reset = int(reset)

    def get(self, path: str, **kwargs: Any) -> HttpResponse:
        return self.request("GET", path, **kwargs)

    def head(self, path: str, **kwargs: Any) -> HttpResponse:
        return self.request("HEAD", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> HttpResponse:
        return self.request("POST", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> HttpResponse:
        return self.request("PATCH", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> HttpResponse:
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> HttpResponse:
        return self.request("DELETE", path, **kwargs)

    @property
    def rate_limit(self) -> tuple[int | None, int | None]:
        return self._rate_limit_remaining, self._rate_limit_reset


def _error_message(response: HttpResponse) -> str:
    text = ""
    try:
        data = response.json()
        if isinstance(data, dict):
            text = str(data.get("message") or data.get("error") or "")
    except (ValueError, UnicodeDecodeError):
        text = ""
    if not text:
        text = response.body[:200].decode("utf-8", "replace")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:300] or f"HTTP {response.status}"


_LINK_RE = re.compile(r'<([^>]+)>\s*;\s*rel="([^"]+)"')


def parse_link_next(header: str) -> str | None:
    for url, rel in _LINK_RE.findall(header or ""):
        if rel == "next":
            return url
    return None


def iter_github_pages(
    client: ApiClient,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    per_page: int = 100,
    max_pages: int = 1000,
    use_etag: bool = False,
) -> Iterator[list[Any]]:
    """Yield pages from a GitHub-style Link-paginated endpoint."""
    url: str | None = path
    first = True
    pages = 0
    while url:
        if pages >= max_pages:
            # A silently truncated list would look like upstream deletions.
            raise ApiError(f"more than {max_pages} pages in {path}", code="page_limit")
        page_params = dict(params or {})
        if first:
            page_params.setdefault("per_page", per_page)
        response = client.get(url, params=page_params or None, use_etag=use_etag)
        data = response.json()
        if not isinstance(data, list):
            raise ApiError(
                f"expected list from GitHub endpoint {path}", status=response.status, url=response.url
            )
        yield data
        pages += 1
        url = parse_link_next(response.header("link"))
        first = False


def iter_forgejo_pages(
    client: ApiClient,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    limit: int = 50,
    max_pages: int = 1000,
) -> Iterator[list[Any]]:
    """Yield pages from a Forgejo-style page/limit endpoint."""
    page = 1
    seen = 0
    while True:
        if page > max_pages:
            raise ApiError(f"more than {max_pages} pages in {path}", code="page_limit")
        page_params = dict(params or {})
        page_params.update({"page": page, "limit": limit})
        response = client.get(path, params=page_params)
        data = response.json()
        if not isinstance(data, list):
            raise ApiError(
                f"expected list from Forgejo endpoint {path}",
                status=response.status,
                url=response.url,
            )
        yield data
        seen += len(data)
        total = response.pages_total()
        if total is not None:
            if seen >= total:
                break
        elif len(data) < limit:
            break
        if not data:
            break
        page += 1
