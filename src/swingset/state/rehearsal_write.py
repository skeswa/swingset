"""Remove elapsed-work limits for explicitly admitted rehearsal sessions."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from .environment import EnvironmentRefused, identity

if TYPE_CHECKING:
    from psycopg import Connection as PgConnection

    from .engine import Connection

_NETWORK = Path("/run/swingset-config/network.json")
_AUTHORIZATION = Path("/run/swingset-authorization")
_TIMEOUTS = (
    "statement_timeout",
    "lock_timeout",
    "idle_session_timeout",
    "idle_in_transaction_session_timeout",
    "transaction_timeout",
)


class SessionScope(Protocol):
    def session(self, conn: Connection) -> contextlib.AbstractContextManager[None]: ...


_sessions: dict[int, tuple[Connection, SessionScope]] = {}


@dataclass(frozen=True)
class Workload:
    """One reviewed workload and its existing admission check.

    The caller binds its exact action, checks the owner's authority and handles
    explicit stop or revocation at its ordinary operation boundaries. Opening a
    session also requires the live guardian authorization and registered stored
    rehearsal database identity.
    """

    container_id: str
    role: str
    database_id: str | None = None
    authorize: Callable[[], None] | None = None
    network: Path = _NETWORK
    authorization: Path = _AUTHORIZATION

    def require_actor(self) -> None:
        from ..deploy.security import require_authorization

        if self.authorize is not None:
            self.authorize()
        proof = require_authorization(self.network, self.authorization)
        if (proof["container_id"], proof["role"]) != (self.container_id, self.role):
            raise EnvironmentRefused("rehearsal workload belongs to another guarded actor")

    @contextlib.contextmanager
    def session(self, conn: Connection) -> Iterator[None]:
        from ..deploy.rehearsal import Policy

        self.require_actor()

        stored = identity(conn)
        if stored.environment != "dryrun" or self.database_id not in {None, stored.database_id}:
            raise EnvironmentRefused("rehearsal workload belongs to another database")
        Policy.load().require_database(stored.database_id)

        with _admitted_session(conn, replace(self, database_id=stored.database_id)):
            yield


@contextlib.contextmanager
def _admitted_session(conn: Connection, scope: SessionScope) -> Iterator[None]:
    if (
        conn.closed
        or conn.in_transaction
        or not conn.autocommit
        or conn._write_deadline is not None
    ):
        raise RuntimeError("rehearsal workload requires an idle autocommit session")
    if elapsed_waived(conn):
        raise RuntimeError("rehearsal workload is already bound to this session")
    _sessions[id(conn)] = (conn, scope)
    try:
        with _session_timeouts(conn):
            yield
    finally:
        del _sessions[id(conn)]


@contextlib.contextmanager
def _session_timeouts(conn: PgConnection[tuple[Any, ...]] | Connection) -> Iterator[None]:
    previous = _read_timeouts(conn)
    primary: BaseException | None = None
    try:
        _set_timeouts(conn, ("0",) * len(_TIMEOUTS))
        yield
    except BaseException as error:
        primary = error
        raise
    finally:
        if not conn.closed:
            try:
                # PostgreSQL runs the reset only on an idle connection.
                if _transaction_open(conn):
                    conn.close()
                    if primary is None:
                        raise RuntimeError("rehearsal workload left a transaction open")
                else:
                    _set_timeouts(conn, previous)
            except BaseException as cleanup:
                conn.close()
                if primary is None:
                    raise
                primary.add_note(
                    f"Rehearsal session closed after {type(cleanup).__name__} restoring limits"
                )


def _transaction_open(conn: PgConnection[tuple[Any, ...]] | Connection) -> bool:
    from .engine import Connection

    if isinstance(conn, Connection):
        return conn.in_transaction
    return conn.info.transaction_status.name != "IDLE"


def active_workload(conn: Connection) -> SessionScope | None:
    bound = _sessions.get(id(conn))
    return None if bound is None else bound[1]


def elapsed_waived(conn: Connection) -> bool:
    return active_workload(conn) is not None


def _read_timeouts(conn: PgConnection[tuple[Any, ...]] | Connection) -> tuple[str, ...]:
    query = "SELECT " + ", ".join(f"pg_catalog.current_setting(%s) AS {name}" for name in _TIMEOUTS)
    row = conn.execute(query, _TIMEOUTS).fetchone()
    if row is None:
        raise RuntimeError("rehearsal session timeout readback is absent")
    return tuple(row)


def _set_timeouts(
    conn: PgConnection[tuple[Any, ...]] | Connection, values: tuple[str, ...]
) -> None:
    query = "SELECT " + ", ".join(
        f"pg_catalog.set_config(%s, %s, false) AS {name}" for name in _TIMEOUTS
    )
    args = tuple(item for pair in zip(_TIMEOUTS, values, strict=True) for item in pair)
    row = conn.execute(query, args).fetchone()
    if row is None or tuple(row) != values:
        raise RuntimeError("rehearsal session timeout readback differs")
