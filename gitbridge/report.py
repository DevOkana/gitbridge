"""Status and coverage reports."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from .runtime import Runtime
from .state import utcnow

LIMITATIONS = [
    "Las PR fusionadas en GitHub se archivan como JSON porque la rama base ya contiene el head; no se crea una fusión ficticia.",
    "El estado remoto de issues/PR se registra con etiqueta y comentario gestionados; por defecto no se cambia el estado local.",
    "Revisiones inline de GitHub: se archivan JSON y, con sync_reviews, solo un resumen informativo; nunca se emiten APPROVE/REQUEST_CHANGES.",
    "Releases: metadatos y assets en JSON; los binarios de assets no se descargan por defecto.",
    "Git LFS, wiki y adjuntos: requieren habilitación posterior; se reportan como no replicados en lugar de simularse.",
    "Checks/statuses de GitHub no se convierten en checks locales exitosos.",
    "La adopción de repositorios existentes requiere safety.allow_adoption=true y confirmación explícita.",
]


def _lag_seconds(watermark: str | None) -> int | None:
    if not watermark:
        return None
    try:
        moment = datetime.strptime(watermark, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return max(0, int((datetime.now(timezone.utc) - moment).total_seconds()))


def status_report(rt: Runtime) -> dict[str, Any]:
    repos = []
    for row in rt.state.list_repos():
        checkpoints = [
            dict(c) for c in rt.state.conn.execute(
                "SELECT * FROM checkpoints WHERE gh_repo_id=?", (row["gh_repo_id"],)
            )
        ]
        repo_conflicts = [
            c for c in rt.state.list_conflicts(open_only=True)
            if int(c["gh_repo_id"]) == int(row["gh_repo_id"])
        ]
        repos.append(
            {
                "github": row["gh_full_name"],
                "github_id": row["gh_repo_id"],
                "local": f"{row['local_owner']}/{row['local_name']}" if row.get("local_repo_id") else None,
                "mapping_state": row["mapping_state"],
                "last_error": row.get("last_error"),
                "open_conflicts": len(repo_conflicts),
                "streams": [
                    {
                        "stream": cp["stream"],
                        "watermark": cp["watermark"],
                        "lag_seconds": _lag_seconds(cp["watermark"]),
                    }
                    for cp in checkpoints
                ],
            }
        )
    return {
        "generated_at": utcnow(),
        "counts": rt.state.counts(),
        "open_conflicts": len(rt.state.list_conflicts(open_only=True)),
        "repos": repos,
        "last_runs": rt.state.last_runs(5),
    }


def export_report(rt: Runtime) -> dict[str, Any]:
    report: dict[str, Any] = {
        "generated_at": utcnow(),
        "config_path": rt.config.path,
        "github_org": rt.config.github.organization,
        "forgejo": rt.config.forgejo.url,
        "counts": rt.state.counts(),
        "repos": [],
        "conflicts": rt.state.list_conflicts(open_only=True),
        "limitations": LIMITATIONS,
    }
    for row in rt.state.list_repos():
        repo_id = int(row["gh_repo_id"])
        objects = rt.state.list_objects(repo_id)
        by_kind: dict[str, dict[str, int]] = {}
        for obj in objects:
            kind = by_kind.setdefault(obj["kind"], {})
            kind[obj["status"]] = kind.get(obj["status"], 0) + 1
        refs = rt.state.list_refs(repo_id)
        refs_by_status: dict[str, int] = {}
        for record in refs:
            refs_by_status[record["status"]] = refs_by_status.get(record["status"], 0) + 1
        report["repos"].append(
            {
                "github": row["gh_full_name"],
                "github_id": repo_id,
                "github_private": bool(row["gh_private"]),
                "local": f"{row['local_owner']}/{row['local_name']}" if row.get("local_repo_id") else None,
                "mapping_state": row["mapping_state"],
                "last_error": row.get("last_error"),
                "objects_by_kind_status": by_kind,
                "refs_by_status": refs_by_status,
                "snapshots": sum(1 for r in refs if r["source_kind"] == "snapshot"),
                "checkpoints": {
                    cp["stream"]: cp["watermark"]
                    for cp in rt.state.conn.execute(
                        "SELECT stream, watermark FROM checkpoints WHERE gh_repo_id=?", (repo_id,)
                    )
                },
            }
        )
    return report


def write_report(report: dict[str, Any], output: str | None) -> str:
    text = json.dumps(report, indent=2, ensure_ascii=False, default=str)
    if output:
        # Conflicts may quote private issues: keep the file owner-only.
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(text + "\n")
        return output
    return text
