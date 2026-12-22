"""SQLite state store: mappings, checkpoints, conflicts, pending operations.

WAL journal, foreign keys and explicit migrations.  Tokens are never stored.
Payloads are kept as zlib-compressed JSON so private content stays local.
"""

from __future__ import annotations

import json
import os
import sqlite3
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from .errors import StateError
from .http import EtagCache

SCHEMA_VERSION = 2

# Conflicts whose remote value the next sync can write by itself.
REMOTE_ACCEPTABLE = frozenset({
    ("issue", "title"), ("issue", "body"), ("issue", "milestone"),
    ("pr", "title"), ("pr", "body"), ("pr", "base"), ("pr", "milestone"),
    ("comment", "body"),
})

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS repos (
    gh_repo_id        INTEGER PRIMARY KEY,
    gh_full_name      TEXT NOT NULL,
    gh_name           TEXT NOT NULL,
    gh_owner          TEXT NOT NULL,
    gh_private        INTEGER NOT NULL DEFAULT 1,
    gh_default_branch TEXT,
    gh_archived       INTEGER NOT NULL DEFAULT 0,
    local_owner       TEXT,
    local_name        TEXT,
    local_repo_id     INTEGER,
    mapping_state     TEXT NOT NULL DEFAULT 'discovered',
    last_error        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS repos_local_idx
    ON repos(local_owner, local_name) WHERE local_repo_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS repos_name_idx ON repos(gh_owner, gh_name);

CREATE TABLE IF NOT EXISTS refs (
    gh_repo_id      INTEGER NOT NULL REFERENCES repos(gh_repo_id) ON DELETE CASCADE,
    dest_ref        TEXT NOT NULL,
    source_kind     TEXT NOT NULL,
    source_name     TEXT NOT NULL,
    source_sha      TEXT,
    last_pushed_sha TEXT,
    last_pushed_at  TEXT,
    status          TEXT NOT NULL DEFAULT 'new',
    detail          TEXT,
    PRIMARY KEY (gh_repo_id, dest_ref)
);

CREATE TABLE IF NOT EXISTS objects (
    gh_repo_id        INTEGER NOT NULL REFERENCES repos(gh_repo_id) ON DELETE CASCADE,
    kind              TEXT NOT NULL,
    source_id         INTEGER NOT NULL,
    source_number     INTEGER,
    parent_source_id  INTEGER,
    dest_id           INTEGER,
    dest_number       INTEGER,
    marker            TEXT,
    remote_hash       TEXT,
    last_applied_json TEXT,
    remote_state      TEXT,
    remote_updated_at TEXT,
    status            TEXT NOT NULL DEFAULT 'active',
    detail            TEXT,
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (gh_repo_id, kind, source_id)
);
CREATE INDEX IF NOT EXISTS objects_dest_idx ON objects(gh_repo_id, kind, dest_id);
CREATE INDEX IF NOT EXISTS objects_parent_idx ON objects(gh_repo_id, parent_source_id);

CREATE TABLE IF NOT EXISTS checkpoints (
    gh_repo_id INTEGER NOT NULL REFERENCES repos(gh_repo_id) ON DELETE CASCADE,
    stream     TEXT NOT NULL,
    watermark  TEXT,
    etag       TEXT,
    extra      TEXT,
    updated_at TEXT,
    PRIMARY KEY (gh_repo_id, stream)
);

CREATE TABLE IF NOT EXISTS etags (
    url      TEXT NOT NULL,
    identity TEXT NOT NULL,
    etag     TEXT NOT NULL,
    body     BLOB NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (url, identity)
);

CREATE TABLE IF NOT EXISTS pending_ops (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    gh_repo_id      INTEGER NOT NULL,
    kind            TEXT NOT NULL,
    marker          TEXT,
    intended_json   TEXT,
    state           TEXT NOT NULL DEFAULT 'intent',
    dest_id         INTEGER,
    retry_count     INTEGER NOT NULL DEFAULT 0,
    detail          TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pending_state_idx ON pending_ops(state);

CREATE TABLE IF NOT EXISTS conflicts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    gh_repo_id   INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    source_id    INTEGER,
    field        TEXT NOT NULL,
    local_value  TEXT,
    remote_value TEXT,
    last_applied TEXT,
    detail       TEXT,
    state        TEXT NOT NULL DEFAULT 'open',
    resolution   TEXT,
    created_at   TEXT NOT NULL,
    resolved_at  TEXT
);
CREATE INDEX IF NOT EXISTS conflicts_open_idx ON conflicts(state, gh_repo_id);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    command     TEXT NOT NULL,
    gh_repo_id  INTEGER,
    status      TEXT NOT NULL,
    stats_json  TEXT,
    error       TEXT
);

CREATE TABLE IF NOT EXISTS payload_versions (
    gh_repo_id INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    source_id  INTEGER NOT NULL,
    sha256     TEXT NOT NULL,
    payload    BLOB NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (gh_repo_id, kind, source_id, sha256)
);

CREATE TABLE IF NOT EXISTS meta (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class State(EtagCache):
    def __init__(self, path: str):
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        try:
            os.chmod(path, 0o600)
            for suffix in ("-wal", "-shm"):
                if os.path.exists(path + suffix):
                    os.chmod(path + suffix, 0o600)
        except OSError:
            pass
        self.migrate()

    # ------------------------------------------------------------ lifecycle
    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "State":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise StateError(f"state DB schema {version} is newer than supported {SCHEMA_VERSION}")
        if version < 1:
            with self.transaction():
                for statement in _SCHEMA_V1.split(";\n"):
                    stmt = statement.strip()
                    if stmt:
                        self.conn.execute(stmt)
                self.conn.execute("PRAGMA user_version=1")
        if version < 2:
            with self.transaction():
                # 'local' or 'remote': how a human settled the conflict.
                self.conn.execute("ALTER TABLE conflicts ADD COLUMN decision TEXT")
                self.conn.execute("PRAGMA user_version=2")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def backup(self, destination: str) -> None:
        parent = os.path.dirname(os.path.abspath(destination))
        if parent:
            os.makedirs(parent, exist_ok=True)
        # Private content: never leave the copy readable by other users.
        os.close(os.open(destination, os.O_WRONLY | os.O_CREAT, 0o600))
        os.chmod(destination, 0o600)
        target = sqlite3.connect(destination)
        try:
            self.conn.backup(target)
            target.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            target.close()

    # ----------------------------------------------------------------- repos
    def upsert_repo(
        self,
        *,
        gh_repo_id: int,
        gh_full_name: str,
        gh_name: str,
        gh_owner: str,
        gh_private: bool,
        gh_default_branch: str | None,
        gh_archived: bool = False,
    ) -> dict[str, Any]:
        now = utcnow()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO repos (gh_repo_id, gh_full_name, gh_name, gh_owner, gh_private,
                                   gh_default_branch, gh_archived, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(gh_repo_id) DO UPDATE SET
                    gh_full_name=excluded.gh_full_name,
                    gh_name=excluded.gh_name,
                    gh_owner=excluded.gh_owner,
                    gh_private=excluded.gh_private,
                    gh_default_branch=excluded.gh_default_branch,
                    gh_archived=excluded.gh_archived,
                    updated_at=excluded.updated_at
                """,
                (gh_repo_id, gh_full_name, gh_name, gh_owner, int(gh_private),
                 gh_default_branch, int(gh_archived), now, now),
            )
        return self.get_repo(gh_repo_id) or {}

    def get_repo(self, gh_repo_id: int) -> dict[str, Any] | None:
        return _row_to_dict(
            self.conn.execute("SELECT * FROM repos WHERE gh_repo_id=?", (gh_repo_id,)).fetchone()
        )

    def get_repo_by_gh_name(self, owner: str, name: str) -> dict[str, Any] | None:
        return _row_to_dict(
            self.conn.execute(
                """SELECT * FROM repos WHERE gh_owner=? COLLATE NOCASE AND gh_name=? COLLATE NOCASE
                   ORDER BY local_repo_id IS NULL, updated_at DESC""",
                (owner, name),
            ).fetchone()
        )

    def get_repo_by_local(self, local_owner: str, local_name: str) -> dict[str, Any] | None:
        return _row_to_dict(
            self.conn.execute(
                "SELECT * FROM repos WHERE local_owner=? AND local_name=?",
                (local_owner, local_name),
            ).fetchone()
        )

    def list_repos(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM repos ORDER BY gh_full_name")]

    def set_repo_mapping(
        self,
        gh_repo_id: int,
        *,
        local_owner: str | None,
        local_name: str | None,
        local_repo_id: int | None,
        mapping_state: str,
        last_error: str | None = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """UPDATE repos SET local_owner=?, local_name=?, local_repo_id=?,
                   mapping_state=?, last_error=?, updated_at=? WHERE gh_repo_id=?""",
                (local_owner, local_name, local_repo_id, mapping_state, last_error, utcnow(), gh_repo_id),
            )

    def set_repo_error(self, gh_repo_id: int, error: str | None) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE repos SET last_error=?, updated_at=? WHERE gh_repo_id=?",
                (error, utcnow(), gh_repo_id),
            )

    # ------------------------------------------------------------------ refs
    def get_ref(self, gh_repo_id: int, dest_ref: str) -> dict[str, Any] | None:
        return _row_to_dict(
            self.conn.execute(
                "SELECT * FROM refs WHERE gh_repo_id=? AND dest_ref=?", (gh_repo_id, dest_ref)
            ).fetchone()
        )

    def list_refs(self, gh_repo_id: int) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM refs WHERE gh_repo_id=? ORDER BY dest_ref", (gh_repo_id,)
            )
        ]

    def upsert_ref(
        self,
        gh_repo_id: int,
        dest_ref: str,
        *,
        source_kind: str,
        source_name: str,
        source_sha: str | None,
        status: str = "synced",
        detail: str | None = None,
        last_pushed_sha: str | None = None,
        pushed: bool = False,
    ) -> None:
        now = utcnow()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO refs (gh_repo_id, dest_ref, source_kind, source_name, source_sha,
                                  last_pushed_sha, last_pushed_at, status, detail)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(gh_repo_id, dest_ref) DO UPDATE SET
                    source_kind=excluded.source_kind,
                    source_name=excluded.source_name,
                    source_sha=excluded.source_sha,
                    last_pushed_sha=CASE WHEN ? THEN excluded.last_pushed_sha ELSE refs.last_pushed_sha END,
                    last_pushed_at=CASE WHEN ? THEN excluded.last_pushed_at ELSE refs.last_pushed_at END,
                    status=excluded.status,
                    detail=excluded.detail
                """,
                (
                    gh_repo_id, dest_ref, source_kind, source_name, source_sha,
                    last_pushed_sha, now if pushed else None,
                    status, detail, int(last_pushed_sha is not None), int(pushed),
                ),
            )

    # --------------------------------------------------------------- objects
    def get_object(self, gh_repo_id: int, kind: str, source_id: int) -> dict[str, Any] | None:
        return _row_to_dict(
            self.conn.execute(
                "SELECT * FROM objects WHERE gh_repo_id=? AND kind=? AND source_id=?",
                (gh_repo_id, kind, source_id),
            ).fetchone()
        )

    def get_object_by_number(self, gh_repo_id: int, kind: str, number: int) -> dict[str, Any] | None:
        return _row_to_dict(
            self.conn.execute(
                "SELECT * FROM objects WHERE gh_repo_id=? AND kind=? AND source_number=?",
                (gh_repo_id, kind, number),
            ).fetchone()
        )

    def upsert_object(self, gh_repo_id: int, kind: str, source_id: int, **fields: Any) -> None:
        allowed = {
            "source_number", "parent_source_id", "dest_id", "dest_number", "marker",
            "remote_hash", "last_applied_json", "remote_state", "remote_updated_at",
            "status", "detail",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise StateError(f"unknown object fields: {sorted(unknown)}")
        existing = self.get_object(gh_repo_id, kind, source_id)
        now = utcnow()
        with self.transaction() as conn:
            if existing is None:
                cols = ["gh_repo_id", "kind", "source_id", "updated_at"] + list(fields)
                vals = [gh_repo_id, kind, source_id, now] + list(fields.values())
                placeholders = ",".join("?" for _ in cols)
                conn.execute(
                    f"INSERT INTO objects ({','.join(cols)}) VALUES ({placeholders})", vals
                )
            else:
                sets = ", ".join(f"{k}=?" for k in fields)
                conn.execute(
                    f"UPDATE objects SET {sets}, updated_at=? WHERE gh_repo_id=? AND kind=? AND source_id=?",
                    list(fields.values()) + [now, gh_repo_id, kind, source_id],
                )

    def list_objects(self, gh_repo_id: int, kind: str | None = None) -> list[dict[str, Any]]:
        if kind:
            rows = self.conn.execute(
                "SELECT * FROM objects WHERE gh_repo_id=? AND kind=? ORDER BY source_id",
                (gh_repo_id, kind),
            )
        else:
            rows = self.conn.execute(
                "SELECT * FROM objects WHERE gh_repo_id=? ORDER BY kind, source_id", (gh_repo_id,)
            )
        return [dict(r) for r in rows]

    # ----------------------------------------------------------- checkpoints
    def get_checkpoint(self, gh_repo_id: int, stream: str) -> dict[str, Any] | None:
        return _row_to_dict(
            self.conn.execute(
                "SELECT * FROM checkpoints WHERE gh_repo_id=? AND stream=?",
                (gh_repo_id, stream),
            ).fetchone()
        )

    def set_checkpoint(
        self,
        gh_repo_id: int,
        stream: str,
        *,
        watermark: str | None,
        etag: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO checkpoints (gh_repo_id, stream, watermark, etag, extra, updated_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(gh_repo_id, stream) DO UPDATE SET
                    watermark=excluded.watermark, etag=excluded.etag,
                    extra=excluded.extra, updated_at=excluded.updated_at
                """,
                (gh_repo_id, stream, watermark, etag,
                 json.dumps(extra) if extra else None, utcnow()),
            )

    # ------------------------------------------------------------ ETag cache
    def get(self, url: str, identity: str) -> tuple[str, bytes] | None:
        row = self.conn.execute(
            "SELECT etag, body FROM etags WHERE url=? AND identity=?", (url, identity)
        ).fetchone()
        if row is None:
            return None
        return row["etag"], bytes(row["body"])

    def put(self, url: str, identity: str, etag: str, body: bytes) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO etags (url, identity, etag, body, updated_at) VALUES (?,?,?,?,?)
                   ON CONFLICT(url, identity) DO UPDATE SET
                     etag=excluded.etag, body=excluded.body, updated_at=excluded.updated_at""",
                (url, identity, etag, sqlite3.Binary(body), utcnow()),
            )

    # ---------------------------------------------------------- pending ops
    def create_pending(
        self,
        idempotency_key: str,
        gh_repo_id: int,
        kind: str,
        marker: str,
        intended: dict[str, Any],
    ) -> dict[str, Any]:
        now = utcnow()
        with self.transaction() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO pending_ops
                   (idempotency_key, gh_repo_id, kind, marker, intended_json, state, created_at, updated_at)
                   VALUES (?,?,?,?,?,'intent',?,?)""",
                (idempotency_key, gh_repo_id, kind, marker, json.dumps(intended), now, now),
            )
        return self.get_pending(idempotency_key) or {}

    def get_pending(self, idempotency_key: str) -> dict[str, Any] | None:
        return _row_to_dict(
            self.conn.execute(
                "SELECT * FROM pending_ops WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
        )

    def list_pending(self, state: str | None = None) -> list[dict[str, Any]]:
        if state:
            rows = self.conn.execute(
                "SELECT * FROM pending_ops WHERE state=? ORDER BY id", (state,)
            )
        else:
            rows = self.conn.execute("SELECT * FROM pending_ops ORDER BY id")
        return [dict(r) for r in rows]

    def finish_pending(self, idempotency_key: str, *, dest_id: int, detail: str | None = None) -> None:
        with self.transaction() as conn:
            conn.execute(
                """UPDATE pending_ops SET state='done', dest_id=?, detail=?, updated_at=?
                   WHERE idempotency_key=?""",
                (dest_id, detail, utcnow(), idempotency_key),
            )

    def mark_pending(self, idempotency_key: str, *, state: str, detail: str | None = None, increment_retry: bool = False) -> None:
        with self.transaction() as conn:
            conn.execute(
                """UPDATE pending_ops SET state=?, detail=?,
                   retry_count=retry_count+?, updated_at=? WHERE idempotency_key=?""",
                (state, detail, int(increment_retry), utcnow(), idempotency_key),
            )

    # ------------------------------------------------------------- conflicts
    def add_conflict(
        self,
        gh_repo_id: int,
        kind: str,
        source_id: int | None,
        field: str,
        *,
        local_value: str | None = None,
        remote_value: str | None = None,
        last_applied: str | None = None,
        detail: str | None = None,
    ) -> int:
        existing = self.conn.execute(
            """SELECT id FROM conflicts WHERE state='open' AND gh_repo_id=? AND kind=?
               AND source_id IS ? AND field=? AND remote_value IS ?""",
            (gh_repo_id, kind, source_id, field, remote_value),
        ).fetchone()
        if existing:
            with self.transaction() as conn:
                conn.execute(
                    "UPDATE conflicts SET local_value=?, detail=? WHERE id=?",
                    (local_value, detail, int(existing["id"])),
                )
            return int(existing["id"])
        if field != "sync" and kind not in ("stream", "ref_sync"):
            # Already settled by a human for exactly this situation.
            settled = self.conn.execute(
                """SELECT id FROM conflicts WHERE state='resolved' AND decision='local'
                   AND gh_repo_id=? AND kind=? AND source_id IS ? AND field=?
                   AND remote_value IS ? AND local_value IS ? ORDER BY id DESC LIMIT 1""",
                (gh_repo_id, kind, source_id, field, remote_value, local_value),
            ).fetchone()
            if settled:
                return int(settled["id"])
        with self.transaction() as conn:
            cur = conn.execute(
                """INSERT INTO conflicts (gh_repo_id, kind, source_id, field, local_value,
                   remote_value, last_applied, detail, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (gh_repo_id, kind, source_id, field, local_value, remote_value,
                 last_applied, detail, utcnow()),
            )
            return int(cur.lastrowid)

    def list_conflicts(self, *, open_only: bool = True) -> list[dict[str, Any]]:
        query = "SELECT * FROM conflicts"
        params: tuple[Any, ...] = ()
        if open_only:
            query += " WHERE state='open'"
        query += " ORDER BY id"
        return [dict(r) for r in self.conn.execute(query, params)]

    def resolve_conflict(self, conflict_id: int, resolution: str, decision: str = "local") -> None:
        """Settle one conflict: keep the local value or accept the remote one."""
        if decision not in ("local", "remote"):
            raise StateError(f"invalid decision: {decision!r}")
        row = self.conn.execute("SELECT * FROM conflicts WHERE id=?", (conflict_id,)).fetchone()
        if row is None:
            raise StateError(f"conflict {conflict_id} does not exist")
        if row["state"] != "open":
            raise StateError(f"conflict {conflict_id} is already resolved")
        if decision == "remote" and (row["kind"], row["field"]) not in REMOTE_ACCEPTABLE:
            raise StateError(
                f"conflict {conflict_id} ({row['kind']}/{row['field']}) cannot accept the remote value automatically"
            )
        with self.transaction() as conn:
            conn.execute(
                """UPDATE conflicts SET state='resolved', resolution=?, decision=?, resolved_at=?
                   WHERE id=?""",
                (resolution, decision, utcnow(), conflict_id),
            )

    def conflict_decision(
        self, gh_repo_id: int, kind: str, source_id: int, field: str,
        *, local_value: str | None, remote_value: str | None,
    ) -> str | None:
        """Latest human decision for exactly these two values, if any."""
        row = self.conn.execute(
            """SELECT decision FROM conflicts WHERE state='resolved' AND decision IS NOT NULL
               AND gh_repo_id=? AND kind=? AND source_id IS ? AND field=?
               AND local_value IS ? AND remote_value IS ? ORDER BY resolved_at DESC, id DESC LIMIT 1""",
            (gh_repo_id, kind, source_id, field, local_value, remote_value),
        ).fetchone()
        return row["decision"] if row else None

    def clear_conflicts(self, gh_repo_id: int, kind: str, source_id: int | None, field: str) -> None:
        """Close open conflicts whose cause has disappeared."""
        with self.transaction() as conn:
            conn.execute(
                """UPDATE conflicts SET state='resolved', resolution='auto: recovered', resolved_at=?
                   WHERE state='open' AND gh_repo_id=? AND kind=? AND source_id IS ? AND field=?""",
                (utcnow(), gh_repo_id, kind, source_id, field),
            )

    # ------------------------------------------------------------------ runs
    def start_run(self, command: str, gh_repo_id: int | None = None) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO runs (started_at, command, gh_repo_id, status) VALUES (?,?,?,'running')",
                (utcnow(), command, gh_repo_id),
            )
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, *, status: str, stats: dict[str, Any] | None = None, error: str | None = None) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE runs SET finished_at=?, status=?, stats_json=?, error=? WHERE id=?",
                (utcnow(), status, json.dumps(stats) if stats else None, error, run_id),
            )

    def last_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)
            )
        ]

    # -------------------------------------------------------------- payloads
    def store_payload(self, gh_repo_id: int, kind: str, source_id: int, payload: dict[str, Any]) -> str:
        import hashlib

        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        compressed = zlib.compress(raw, 9)
        with self.transaction() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO payload_versions
                   (gh_repo_id, kind, source_id, sha256, payload, fetched_at)
                   VALUES (?,?,?,?,?,?)""",
                (gh_repo_id, kind, source_id, digest, sqlite3.Binary(compressed), utcnow()),
            )
        return digest

    def get_payload(self, gh_repo_id: int, kind: str, source_id: int, sha256: str) -> dict[str, Any]:
        row = self.conn.execute(
            """SELECT payload FROM payload_versions
               WHERE gh_repo_id=? AND kind=? AND source_id=? AND sha256=?""",
            (gh_repo_id, kind, source_id, sha256),
        ).fetchone()
        if row is None:
            raise StateError("payload not found")
        return json.loads(zlib.decompress(bytes(row["payload"])).decode("utf-8"))

    # ------------------------------------------------------------------ meta
    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def delete_meta(self, key: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM meta WHERE key=?", (key,))

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO meta (key, value, updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (key, value, utcnow()),
            )

    # ----------------------------------------------------------------- stats
    def counts(self) -> dict[str, int]:
        tables = ("repos", "refs", "objects", "conflicts", "pending_ops", "runs", "payload_versions")
        result = {}
        for table in tables:
            result[table] = int(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        return result
