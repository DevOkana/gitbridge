"""Three-way merge for managed fields.

``last_applied`` is the value GitBridge wrote previously, ``local`` the current
value in Forgejo and ``remote`` the new upstream value.  Local edits are never
overwritten: divergent changes produce a conflict instead.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Decision:
    action: str  # noop | apply | conflict
    value: str | None = None
    reason: str = ""


def three_way(last_applied: str | None, local: str | None, remote: str | None) -> Decision:
    if remote == last_applied:
        return Decision("noop", local, "remote unchanged")
    if local == remote:
        return Decision("noop", local, "already equal")
    if last_applied is None:
        # No prior managed value: only safe when local is empty or equals remote.
        if local in (None, ""):
            return Decision("apply", remote, "no prior local value")
        return Decision("conflict", local, "no baseline for local value")
    if local == last_applied:
        return Decision("apply", remote, "local untouched")
    return Decision("conflict", local, "local and remote both changed")
