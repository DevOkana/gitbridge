import os
import sqlite3

import pytest

from gitbridge.state import SCHEMA_VERSION, State


@pytest.fixture
def state(tmp_path):
    with State(str(tmp_path / "state.sqlite3")) as st:
        yield st


def test_schema_and_wal(state):
    import stat as stat_mod

    mode = state.conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    assert state.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert state.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert stat_mod.S_IMODE(os.stat(state.path).st_mode) == 0o600


def test_foreign_keys_enforced(state):
    with pytest.raises(sqlite3.IntegrityError):
        with state.transaction() as conn:
            conn.execute(
                "INSERT INTO refs (gh_repo_id, dest_ref, source_kind, source_name) VALUES (999, 'refs/heads/x', 'branch', 'x')"
            )


def test_repo_roundtrip(state):
    row = state.upsert_repo(
        gh_repo_id=1, gh_full_name="Acme/demo-repo", gh_name="demo-repo",
        gh_owner="Acme", gh_private=True, gh_default_branch="main",
    )
    assert row["mapping_state"] == "discovered"
    state.set_repo_mapping(1, local_owner="Acme", local_name="demo-repo", local_repo_id=10, mapping_state="bootstrapped")
    assert state.get_repo_by_local("Acme", "demo-repo")["gh_repo_id"] == 1
    assert state.get_repo_by_gh_name("Acme", "demo-repo")["local_repo_id"] == 10


def test_payload_compressed(state):
    payload = {"body": "x" * 10000, "n": 1}
    digest = state.store_payload(1, "issue", 2, payload)
    assert state.get_payload(1, "issue", 2, digest) == payload
    row = state.conn.execute("SELECT payload FROM payload_versions").fetchone()
    assert len(bytes(row[0])) < 10000


def test_pending_ops(state):
    pending = state.create_pending("k1", 1, "issue", "m", {"a": 1})
    assert pending["state"] == "intent"
    same = state.create_pending("k1", 1, "issue", "m", {"a": 2})
    assert same["intended_json"] == '{"a": 1}'
    state.finish_pending("k1", dest_id=5)
    assert state.get_pending("k1")["state"] == "done"
    assert state.get_pending("k1")["dest_id"] == 5


def test_conflicts_deduplicated(state):
    first = state.add_conflict(1, "issue", 2, "title", local_value="l", remote_value="r")
    second = state.add_conflict(1, "issue", 2, "title", local_value="l", remote_value="r")
    assert first == second
    assert len(state.list_conflicts()) == 1
    state.resolve_conflict(first, "kept local")
    assert state.list_conflicts() == []
    assert len(state.list_conflicts(open_only=False)) == 1


def test_checkpoint_and_meta(state):
    state.upsert_repo(
        gh_repo_id=1, gh_full_name="Acme/x", gh_name="x", gh_owner="Acme",
        gh_private=True, gh_default_branch="main",
    )
    state.set_checkpoint(1, "issues", watermark="2024-01-01T00:00:00Z", extra={"a": 1})
    cp = state.get_checkpoint(1, "issues")
    assert cp["watermark"] == "2024-01-01T00:00:00Z"
    state.set_meta("last_discovery_epoch", "123")
    assert state.get_meta("last_discovery_epoch") == "123"


def test_backup_and_restore(tmp_path, state):
    state.upsert_repo(
        gh_repo_id=1, gh_full_name="Acme/x", gh_name="x", gh_owner="Acme",
        gh_private=True, gh_default_branch="main",
    )
    state.set_checkpoint(1, "issues", watermark="2024-01-01T00:00:00Z")
    backup = tmp_path / "backup.sqlite3"
    state.backup(str(backup))
    with State(str(backup)) as restored:
        assert restored.get_repo(1)["gh_full_name"] == "Acme/x"
        assert restored.get_checkpoint(1, "issues")["watermark"] == "2024-01-01T00:00:00Z"
        assert restored.counts()["repos"] == 1


def test_etag_cache(state):
    state.put("https://api.github.com/x", "id1", 'W/"abc"', b'{"a":1}')
    assert state.get("https://api.github.com/x", "id1") == ('W/"abc"', b'{"a":1}')
    assert state.get("https://api.github.com/x", "id2") is None


def test_runs(state):
    run_id = state.start_run("sync", 1)
    state.finish_run(run_id, status="ok", stats={"n": 1})
    assert state.last_runs()[0]["status"] == "ok"


def test_objects_upsert(state):
    state.upsert_repo(gh_repo_id=1, gh_full_name="o/r", gh_name="r", gh_owner="o", gh_private=True, gh_default_branch="main")
    state.upsert_object(1, "issue", 10, source_number=3, dest_id=100, dest_number=3, marker="m")
    state.upsert_object(1, "issue", 10, remote_state="closed")
    obj = state.get_object(1, "issue", 10)
    assert obj["source_number"] == 3
    assert obj["remote_state"] == "closed"
    assert state.get_object_by_number(1, "issue", 3)["source_id"] == 10
