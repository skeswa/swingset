"""Resolve an explicitly provisioned empty database for an operator restore."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from swingset.state.rehearsal_write import Workload

from swingset.state import engine


@contextlib.contextmanager
def owner(
    state: Path, dsn: str | None = None, *, workload: Workload | None = None
) -> Iterator[engine.Connection]:
    configured = dsn or os.environ.get("SWINGSET_OWNER_DATABASE_URL")
    if not configured and os.environ.get("SWINGSET_TEST_RUN"):
        from swingset.dev.testing import provision_empty

        configured = provision_empty(state)
    if not configured:
        raise ValueError("restore requires a fresh database and SWINGSET_OWNER_DATABASE_URL")
    with engine.connect(configured, application_name="swingset-restore") as conn:
        conn.state_dir = state
        if workload is not None or (state / "database.json").exists():
            from psycopg.conninfo import conninfo_to_dict

            worker = conninfo_to_dict(engine.resolve_dsn(state))
            if any(
                str(worker.get(key, "")) != str(getattr(conn.info, key))
                for key in ("host", "port", "dbname")
            ):
                raise ValueError("restore owner and worker database destinations differ")
        if workload is None:
            yield conn
            return

        from swingset.state.rehearsal_write import _admitted_session

        if workload.role != "operator":
            raise ValueError("only the guarded operator owns the restore destination")
        workload.require_actor()
        # The exact fresh target has no stored UUID until the stock restore
        # initializes it. Refuse any pre-existing identity row before waiving
        # clocks; the existing bootstrap validates prepared catalog and owner.
        has_identity = conn.execute(
            "SELECT to_regclass('ops.environment_identity') IS NOT NULL"
        ).fetchone()
        if has_identity is None or (
            has_identity[0]
            and conn.execute("SELECT 1 FROM ops.environment_identity LIMIT 1").fetchone()
        ):
            raise ValueError("Stage 2 restore requires a fresh or prepared destination")
        with _admitted_session(conn, workload):
            yield conn
