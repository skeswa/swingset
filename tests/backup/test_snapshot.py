"""The outer backup job uses one publication-aligned Postgres history set."""

import hashlib
import json
from datetime import UTC, datetime

import pytest

from swingset.backup.checkpoint import create_checkpoint, restore_checkpoint, verify_checkpoint
from swingset.backup.segments import LOCAL_TRANSPORT, create_set
from swingset.backup.snapshot import BackupBusy, backup_lock, capture
from swingset.backup.transport import LocalDirectoryTransport
from swingset.state.db import SCHEMA_VERSION, open_database


def test_native_runtime_identity_matches_the_full_captured_payload(monkeypatch):
    from swingset.backup.snapshot import current_runtime_identity
    from swingset.fetch.archive import canonical
    from swingset.state.recipes import capture_runtime

    monkeypatch.delenv("SWINGSET_RUNTIME_IMAGE", raising=False)
    expected = hashlib.sha256(
        canonical(
            {name: hashlib.sha256(body).hexdigest() for name, body in capture_runtime().items()}
        )
    ).hexdigest()
    assert current_runtime_identity() == "native:" + expected


def test_checkpoint_exports_history_and_restores_a_fresh_destination(tmp_path):
    state = tmp_path / "state"
    with open_database(state) as database:
        checkpoint = create_checkpoint(
            state,
            database.connection,
            tmp_path / "checkpoint",
            schema_version=SCHEMA_VERSION,
            versions={},
            input_bundle_hash=None,
        )
        raw = tmp_path / "raw-history"
        captured = capture(state, database.connection, raw)
        durable_manifest = raw / "history.json"
        assert captured == {
            **json.loads(durable_manifest.read_text()),
            "manifest_sha256": hashlib.sha256(durable_manifest.read_bytes()).hexdigest(),
            "bytes": sum(path.stat().st_size for path in raw.rglob("*") if path.is_file()),
        }
        manifest = verify_checkpoint(checkpoint.path, maximum_schema_version=SCHEMA_VERSION)
        assert manifest["format"] == "swingset-postgres-checkpoint-v1"
        assert not any("database.json" in path for path in manifest["files"])
        restore_checkpoint(
            checkpoint.path, tmp_path / "restored", maximum_schema_version=SCHEMA_VERSION
        )
    with open_database(
        tmp_path / "restored", read_only=True, allow_restore_pending=True
    ) as restored:
        assert restored.environment == "dev"
        assert restored.schema_version == SCHEMA_VERSION
    assert (tmp_path / "restored/RESTORE_PENDING").is_file()


def test_segmented_set_uses_the_same_history_bundle(tmp_path, capsys):
    state = tmp_path / "state"
    with open_database(state) as database:
        transport = LocalDirectoryTransport(state / "checkpoints", name=LOCAL_TRANSPORT)
        result = create_set(database, transport, now=datetime.now(UTC), versions={}, headroom=0)
        events = [
            json.loads(line)
            for line in capsys.readouterr().err.splitlines()
            if line.startswith('{"event":"backup_progress"')
        ]
        writer = [event for event in events if event["operation"] == "backup"]
        checker = [event for event in events if event["operation"] == "backup_check"]
        assert [writer[0]["status"], writer[-1]["status"]] == ["started", "completed"]
        assert {event["phase"] for event in writer} >= {
            "writer_lock",
            "capture_files",
            "pack_database",
            "pack_segments",
            "upload",
            "remote_check",
            "wait_for_checker",
            "write_receipt",
        }
        assert {
            event["connection_role"] for event in writer if event["status"] == "database_session"
        } == {"writer", "reader"}
        assert writer[-1]["set_id"] == result["set_id"]
        assert writer[-1]["manifest_sha256"] == checker[-1]["manifest_sha256"]
        manifest = json.loads(
            (state / "checkpoints/sets" / result["set_id"] / "backup.json").read_text()
        )
        assert manifest["database"]["format"] == "postgres-history"
        assert result["missing"] == 0
        from swingset.backup.restore_set import install

        summary = install(transport, tmp_path / "restored", set_id=result["set_id"])
        assert summary["set_id"] == result["set_id"]
    with open_database(tmp_path / "restored", read_only=True) as restored:
        assert restored.schema_version == SCHEMA_VERSION


def test_checkpoint_and_publication_backup_share_one_nonblocking_job_lock(tmp_path):
    with open_database(tmp_path / "state") as database:
        with database.reader() as other:
            with backup_lock(database.connection):
                with pytest.raises(BackupBusy):
                    with backup_lock(other):
                        pass


def test_export_failure_survives_snapshot_rollback_and_backup_unlock_errors(tmp_path, monkeypatch):
    from swingset.backup import snapshot
    from swingset.state import engine, postgres_backup

    primary = RuntimeError("export failed")
    rollback_error = RuntimeError("reader rollback failed")
    unlock_error = RuntimeError("writer unlock failed")
    rollback = engine.Connection.rollback
    failed_reader = None
    cleanup = []

    def export(reader, *_args, **_kwargs):
        nonlocal failed_reader
        failed_reader = reader
        raise primary

    def rollback_reader(connection):
        if connection is failed_reader:
            raise rollback_error
        return rollback(connection)

    def unlock(_connection, _name):
        raise unlock_error

    with open_database(tmp_path / "state") as database:
        monkeypatch.setattr(postgres_backup, "export", export)
        monkeypatch.setattr(engine.Connection, "rollback", rollback_reader)
        monkeypatch.setattr(snapshot, "release", unlock)
        monkeypatch.setattr(
            snapshot, "cleanup_failed", lambda step, error: cleanup.append((step, error))
        )
        with pytest.raises(RuntimeError) as caught:
            with backup_lock(database.connection):
                capture(database.state_dir, database.connection, tmp_path / "history")
        assert caught.value is primary
    assert cleanup == [("snapshot_rollback", rollback_error), ("backup_lock_release", unlock_error)]
