"""Live backup milestones and counters for the operator's stderr stream."""

from __future__ import annotations

import json
import re
import socket
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from psycopg import Connection

_INTERVAL = 60
_current: ContextVar[_Progress | None] = ContextVar("backup_progress", default=None)


def _failure(error: BaseException) -> dict[str, object]:
    fields: dict[str, object] = {"error_type": type(error).__name__}
    code = getattr(error, "sqlstate", None)
    if isinstance(code, str) and re.fullmatch("[A-Z0-9]{5}", code):
        fields["sqlstate"] = code
    chain: list[str] = []
    seen = {id(error)}
    while len(chain) < 4:
        cause = error.__cause__ or error.__context__
        if cause is None or id(cause) in seen:
            break
        seen.add(id(cause))
        chain.append(type(cause).__name__)
        error = cause
    if chain:
        fields["underlying_error_types"] = chain
    return fields


class _Progress:
    def __init__(self, name: str) -> None:
        self.name = name
        self.run_id = uuid.uuid4().hex
        self.set_id: str | None = None
        self.manifest: str | None = None
        self.phase = "starting"
        self.fields: dict[str, str | int] = {}
        self.start = self.phase_start = self.updated = time.monotonic()
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def emit(self, status: str, **details: object) -> None:
        now = time.monotonic()
        record = {
            "event": "backup_progress",
            "utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "operation": self.name,
            "run_id": self.run_id,
            "status": status,
            "phase": self.phase,
            "elapsed_s": round(now - self.start, 3),
            "phase_elapsed_s": round(now - self.phase_start, 3),
            "unchanged_s": round(now - self.updated, 3),
            **({"set_id": self.set_id} if self.set_id is not None else {}),
            **({"manifest_sha256": self.manifest} if self.manifest is not None else {}),
            **self.fields,
            **details,
        }
        try:
            sys.stderr.write(json.dumps(record, separators=(",", ":")) + "\n")
            sys.stderr.flush()
        except (OSError, ValueError):
            pass

    def heartbeat(self) -> None:
        while not self.stop.wait(_INTERVAL):
            with self.lock:
                if not self.stop.is_set():
                    self.emit("heartbeat")


@contextmanager
def operation(name: str) -> Iterator[None]:
    progress = _Progress(name)
    worker = threading.Thread(target=progress.heartbeat, name="backup-progress", daemon=True)
    progress.emit("started")
    worker.start()
    token = _current.set(progress)
    try:
        yield
    except BaseException as error:
        with progress.lock:
            progress.stop.set()
            progress.emit("failed", **_failure(error))
        raise
    else:
        with progress.lock:
            progress.stop.set()
            progress.emit("completed")
    finally:
        _current.reset(token)
        worker.join()


def report(phase: str, **fields: str | int) -> None:
    """Replace the current snapshot using counters and known operation or schema names."""
    progress = _current.get()
    if progress is None:
        return
    with progress.lock:
        changed_phase = phase != progress.phase
        if changed_phase or fields != progress.fields:
            if changed_phase and progress.phase != "starting":
                progress.emit("phase_end")
            progress.updated = time.monotonic()
            progress.fields = fields
            if changed_phase:
                progress.phase = phase
                progress.phase_start = progress.updated
                progress.emit("phase")


def identify_set(set_id: str) -> None:
    from .transport import SET_ID

    progress = _current.get()
    if progress is not None and len(set_id) <= 64 and SET_ID.fullmatch(set_id):
        with progress.lock:
            progress.set_id = set_id


def identify_manifest(digest: str) -> None:
    progress = _current.get()
    if progress is not None and isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
        with progress.lock:
            progress.manifest = digest
            progress.emit("check_manifest")


def database_session(role: str, conn: Connection[Any]) -> None:
    progress = _current.get()
    if progress is None:
        return
    details = {"backend_pid": conn.info.backend_pid}
    try:
        with socket.fromfd(conn.fileno(), socket.AF_INET, socket.SOCK_STREAM) as duplicate:
            address = duplicate.getsockname()
            if isinstance(address, tuple):
                details["client_port"] = address[1]
    except (ValueError, OSError):
        pass
    with progress.lock:
        progress.emit("database_session", connection_role=role, **details)


def cleanup_failed(step: str, error: BaseException) -> None:
    if (progress := _current.get()) is not None:
        with progress.lock:
            progress.emit("cleanup_failed", cleanup_step=step, **_failure(error))
