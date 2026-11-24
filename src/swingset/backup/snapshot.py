"""Pin database history and publication files together under the control turn."""

from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from swingset.state import engine, postgres_backup
from swingset.state.control_lock import control_lock, holds_control_lock
from swingset.state.engine.locks import release, try_lock
from swingset.state.recipes import runtime_fingerprint
from swingset.state.rwlock import is_lock_file

from .progress import cleanup_failed, database_session, report


class BackupBusy(RuntimeError):
    """Another backup owns the shared job lock; publication must wait."""


@contextlib.contextmanager
def backup_lock(conn: engine.Connection) -> Iterator[None]:
    if not try_lock(conn, "backup/export"):
        raise BackupBusy("a backup is already running")
    try:
        yield
    except BaseException:
        try:
            release(conn, "backup/export")
        except BaseException as error:
            cleanup_failed("backup_lock_release", error)
        raise
    else:
        report("backup_lock_release", connection_role="writer")
        release(conn, "backup/export")


@contextlib.contextmanager
def _preserve_failure[T](context: contextlib.AbstractContextManager[T], step: str) -> Iterator[T]:
    resource = context.__enter__()
    try:
        yield resource
    except BaseException as primary:
        try:
            context.__exit__(type(primary), primary, primary.__traceback__)
        except BaseException as secondary:
            if secondary is not primary:
                cleanup_failed(step, secondary)
        raise
    else:
        context.__exit__(None, None, None)


def current_runtime_identity() -> str:
    image = os.environ.get("SWINGSET_RUNTIME_IMAGE")
    if image:
        if "@sha256:" not in image or len(image.rsplit("@sha256:", 1)[1]) != 64:
            raise ValueError("backup runtime image must name an immutable OCI digest")
        return image
    return "native:" + runtime_fingerprint()


def runtime_identity(conn: engine.Connection) -> str:
    if not os.environ.get("SWINGSET_RUNTIME_IMAGE") and conn.execute(
        "SELECT environment FROM ops.environment_identity"
    ).fetchone()[0] in {"dryrun", "production"}:
        raise ValueError("server backups require SWINGSET_RUNTIME_IMAGE")
    return current_runtime_identity()


def capture(
    state: Path, writer: engine.Connection, target: Path, *, timeout: float = 60
) -> dict[str, Any]:
    from swingset.state.rehearsal_write import active_workload

    if writer.in_transaction:
        raise ValueError("backup capture requires an idle writer connection")
    identity = runtime_identity(writer)
    captured = target.with_name("." + target.name + ".captured")
    captured.mkdir(parents=True)
    workload = active_workload(writer)
    try:
        report("reader_connect", connection_role="reader")
        with (
            _preserve_failure(
                engine.connect(writer.info.dsn, password=writer.info.password), "reader_close"
            ) as reader,
            _preserve_failure(
                workload.session(reader) if workload is not None else contextlib.nullcontext(),
                "reader_session_reset",
            ),
            contextlib.ExitStack() as snapshot,
        ):
            database_session("reader", reader)
            report("reader_prepare")
            postgres_backup.prepare(reader)
            fence = (
                contextlib.nullcontext()
                if holds_control_lock(state, connection=writer)
                else control_lock(state, connection=writer, timeout=timeout)
            )
            report("control_lock", connection_role="writer")
            with _preserve_failure(fence, "control_lock_release"):
                report("snapshot_pin", connection_role="reader")
                snapshot.enter_context(
                    _preserve_failure(reader.read_snapshot(), "snapshot_rollback")
                )
                report("capture_files", connection_role="reader", files=0)
                files: dict[str, Path] = {}
                for source in sorted(state.rglob("*")):
                    relative = source.relative_to(state)
                    if (
                        not source.is_file()
                        or source.is_symlink()
                        or relative.parts[0]
                        in {
                            "checkpoints",
                            "gc",
                            "tmp",
                            ".cache",
                            "venv",
                            "uv-cache",
                            "config",
                            "overrides",
                        }
                    ):
                        continue
                    if (
                        source.name
                        in {
                            "database.json",
                            ".env",
                            "state.sqlite",
                            "state.sqlite-wal",
                            "state.sqlite-shm",
                            "RESTORE_PENDING",
                        }
                        or is_lock_file(source.name)
                        or any(".tmp-" in part for part in relative.parts)
                    ):
                        continue
                    if relative.parts[0] in {
                        "blobs",
                        "extracts",
                        "inputs",
                        "objects",
                        "partitions",
                    }:
                        files[relative.as_posix()] = source
                    else:
                        destination = captured / relative
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source, destination)
                        files[relative.as_posix()] = destination
                    if len(files) % 256 == 0:
                        report("capture_files", connection_role="reader", files=len(files))
                report("capture_files", connection_role="reader", files=len(files))
                baseline = state / "baseline"
                bundle = reader.execute(
                    "SELECT value FROM ops.meta WHERE key='input_bundle_hash'"
                ).fetchone()
                metadata = {
                    "input_bundle_hash": str(bundle[0]) if bundle else None,
                    "baseline_candidate": baseline.resolve().name
                    if baseline.is_symlink()
                    else None,
                    "pending_candidates": sorted(
                        p.parent.name
                        for p in state.glob("candidates/*/PUBLISHING")
                        if not (p.parent / "PUBLISHED").exists()
                    ),
                    "source_revision": os.environ.get("SWINGSET_REVISION", "native"),
                    "tool_identity": "swingset-postgres-history-v1",
                }
                report("capture_writer_check", connection_role="writer")
                writer.check_alive()
                report("control_lock_release", connection_role="writer")
            report("history_export", connection_role="reader")
            result = postgres_backup.export(
                reader, target, files=files, runtime_identity=identity, metadata=metadata
            )
            report("writer_check", connection_role="writer")
            writer.check_alive()
            report("snapshot_rollback", connection_role="reader")
        # Export now owns the copied files. Release the source path index
        # before independently decoding the complete retained manifest.
        del files
        receipt = {"manifest_sha256": result["manifest_sha256"], "bytes": result["bytes"]}
        del result
        report("local_verify")
        verified = postgres_backup.verify(
            target, runtime_identity=identity, expected_manifest_sha256=receipt["manifest_sha256"]
        )
        return {**verified, **receipt}
    finally:
        shutil.rmtree(captured, ignore_errors=True)
