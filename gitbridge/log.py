"""Structured JSON logs (one line per event), always redacted."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from typing import Any, Callable

from .security import redact


# The interactive console replaces the JSON lines with readable progress.
sink: Callable[[dict[str, Any]], None] | None = None


def log_event(event: str, *, level: str = "info", **fields: Any) -> None:
    record = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "level": level,
        "event": event,
        **fields,
    }
    if sink is not None:
        sink(record)
        return
    line = json.dumps(record, ensure_ascii=False, default=str, sort_keys=True)
    print(redact(line), file=sys.stderr, flush=True)
