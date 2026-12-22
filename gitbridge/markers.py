"""Deterministic provenance markers and visible attribution headers.

Markers are HTML comments of the form::

    <!-- gitbridge:v1 pr github_repo_id=42 github_pr_id=7 -->

They are always placed on the first line of managed bodies.  A marker alone is
never treated as proof of ownership: the caller must also verify the author is
the bot account, the repository, and uniqueness (see comments.py).
"""

from __future__ import annotations

import re
from typing import Any

MARKER_VERSION = "v1"
_MARKER_RE = re.compile(
    r"<!--\s*gitbridge:(?P<version>v1)\s+(?P<kind>[a-z_]+)\s+(?P<fields>[^>]*?)\s*-->"
)
_FIELD_RE = re.compile(r"([a-z_]+)=([^\s>]+)")


def make_marker(kind: str, **fields: Any) -> str:
    if not kind or not re.fullmatch(r"[a-z_]+", kind):
        raise ValueError(f"invalid marker kind: {kind!r}")
    parts = [f"{key}={fields[key]}" for key in sorted(fields)]
    body = " ".join(parts)
    return f"<!-- gitbridge:{MARKER_VERSION} {kind}{(' ' + body) if body else ''} -->"


def parse_marker(text: str) -> dict[str, Any] | None:
    match = _MARKER_RE.search(text or "")
    if not match:
        return None
    fields = {k: v for k, v in _FIELD_RE.findall(match.group("fields"))}
    return {"version": match.group("version"), "kind": match.group("kind"), **fields}


def find_markers(text: str) -> list[dict[str, Any]]:
    result = []
    for match in _MARKER_RE.finditer(text or ""):
        fields = {k: v for k, v in _FIELD_RE.findall(match.group("fields"))}
        result.append({"version": match.group("version"), "kind": match.group("kind"), **fields})
    return result


def has_marker(text: str | None, marker: str) -> bool:
    """True when ``marker`` is the object's own provenance marker.

    GitBridge always writes its marker before any imported text, so only the
    first one counts: later ones may have been pasted by a GitHub user.
    """
    match = _MARKER_RE.search(text or "")
    return match is not None and match.group(0) == marker


def remove_marker(text: str) -> str:
    return _MARKER_RE.sub("", text or "", count=1).lstrip("\n")


def attribution_header(
    *,
    html_url: str,
    label: str,
    author: str | None,
    created_at: str | None,
) -> str:
    bits = [f"**Importado de GitHub**: [{label}]({html_url})"]
    if author:
        bits.append(f"autor original `@{author}`")
    if created_at:
        bits.append(f"fecha original `{created_at}`")
    return "> " + " · ".join(bits)


def issue_body(
    *,
    marker: str,
    html_url: str,
    label: str,
    author: str | None,
    created_at: str | None,
    original: str | None,
) -> str:
    header = attribution_header(
        html_url=html_url, label=label, author=author, created_at=created_at
    )
    return f"{marker}\n{header}\n\n{original or ''}".rstrip() + "\n"


def comment_body(
    *,
    marker: str,
    html_url: str,
    label: str,
    author: str | None,
    created_at: str | None,
    original: str | None,
) -> str:
    header = attribution_header(
        html_url=html_url, label=label, author=author, created_at=created_at
    )
    return f"{marker}\n{header}\n\n{original or ''}".rstrip() + "\n"


def state_comment(
    *,
    marker: str,
    remote_state: str,
    detail_lines: list[str],
    updated_at: str,
    html_url: str = "",
) -> str:
    lines = [
        marker,
        "### Estado remoto en GitHub (solo informativo)",
        "",
        f"- Estado remoto: `{remote_state}`",
    ]
    if html_url:
        lines.append(f"- Origen: {html_url}")
    lines.extend(f"- {line}" for line in detail_lines)
    lines.extend(
        [
            f"- Última observación: `{updated_at}`",
            "",
            "_Comentario gestionado por GitBridge. No editar: los cambios locales se conservan"
            " como conflicto y nunca se sobrescriben._",
        ]
    )
    return "\n".join(lines) + "\n"
