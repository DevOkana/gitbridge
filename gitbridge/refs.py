"""Stable, reversible mapping of upstream names into reserved Git namespaces.

Git refs live in a directory-like namespace, so ``foo`` and ``foo/bar`` cannot
coexist.  Upstream branch and tag names are therefore percent-encoded with
``/`` encoded too, which makes the mapping injective and collision-free.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import RefsConfig
from .errors import SecurityError

_KEEP = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")


def encode_ref_component(name: str) -> str:
    """Percent-encode a UTF-8 name into one Git ref path component."""
    if not name:
        raise SecurityError("empty ref name")
    if name.startswith("-") or "\x00" in name or "\n" in name or "\r" in name:
        raise SecurityError(f"unsafe ref name: {name!r}")
    out: list[str] = []
    for byte in name.encode("utf-8"):
        char = chr(byte)
        if byte < 128 and char in _KEEP:
            out.append(char)
        else:
            out.append(f"%{byte:02X}")
    encoded = "".join(out)
    # Reject names that would still be invalid as a single Git path component.
    if encoded in (".", "..") or encoded.endswith(".lock") or ".." in encoded:
        raise SecurityError(f"ref name cannot be represented safely: {name!r}")
    return encoded


def decode_ref_component(encoded: str) -> str:
    raw = bytearray()
    i = 0
    while i < len(encoded):
        char = encoded[i]
        if char == "%":
            if i + 2 >= len(encoded):
                raise SecurityError(f"truncated escape in {encoded!r}")
            raw.append(int(encoded[i + 1 : i + 3], 16))
            i += 3
        else:
            raw.extend(char.encode("utf-8"))
            i += 1
    return raw.decode("utf-8")


@dataclass(frozen=True)
class RefMapper:
    config: RefsConfig = RefsConfig()

    def branch_ref(self, branch: str) -> str:
        return f"refs/heads/{self.config.branch_prefix}{encode_ref_component(branch)}"

    def pr_ref(self, number: int) -> str:
        if number <= 0:
            raise SecurityError(f"invalid PR number: {number}")
        return f"refs/heads/{self.config.pr_prefix}{number}"

    def tag_ref(self, tag: str) -> str:
        return f"refs/tags/{self.config.tag_prefix}{encode_ref_component(tag)}"

    def archive_branch_ref(self, branch: str, sha: str) -> str:
        return (
            f"refs/heads/{self.config.archive_prefix}branches/"
            f"{encode_ref_component(branch)}/{sha[:12]}"
        )

    def archive_pr_ref(self, number: int, sha: str) -> str:
        if number <= 0:
            raise SecurityError(f"invalid PR number: {number}")
        return f"refs/heads/{self.config.archive_prefix}pr/{number}/{sha[:12]}"

    def branch_name_for_pr_base(self, branch: str) -> str:
        """The branch name (without refs/heads/) used as PR base."""
        return f"{self.config.branch_prefix}{encode_ref_component(branch)}"

    def pr_branch_name(self, number: int) -> str:
        return f"{self.config.pr_prefix}{number}"
