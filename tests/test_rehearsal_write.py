import signal
from types import SimpleNamespace

import pytest

from swingset.deploy import rehearsal, security
from swingset.state import rehearsal_write, write_deadline
from swingset.state.db import Database
from swingset.state.environment import EnvironmentRefused, Identity

ACTOR = "a" * 64
DATABASE = "8676f8f8-af9d-45fb-b2cb-5f80175294a6"
SETTINGS = ("75s", "70s", "30s", "2h", "2h")


class Session:
    autocommit = True
    restore_pending = False
    _write_deadline = None

    def __init__(self, environment="dryrun"):
        self.environment = environment
        self.in_transaction = False
        self.closed = False
        self.settings = SETTINGS
        self.commits = []
        self.rollbacks = 0

    @property
    def info(self):
        return SimpleNamespace(
            transaction_status=SimpleNamespace(name="INTRANS" if self.in_transaction else "IDLE")
        )

    def execute(self, statement, parameters=None):
        if statement.startswith("SELECT pg_catalog.current_setting"):
            assert parameters == rehearsal_write._TIMEOUTS
            row = self.settings
        elif statement.startswith("SELECT pg_catalog.set_config"):
            assert parameters[::2] == rehearsal_write._TIMEOUTS
            self.settings = parameters[1::2]
            row = self.settings
        elif statement.startswith("BEGIN"):
            self.in_transaction = True
            row = None
        else:
            assert "pg_advisory_xact_lock(" in statement
            row = (None,)
        return SimpleNamespace(fetchone=lambda: row)

    def commit(self):
        self.commits.append(self.settings)
        self.in_transaction = False

    def rollback(self):
        self.rollbacks += 1
        self.in_transaction = False

    def close(self):
        self.closed = True


@pytest.fixture
def scoped_workload(monkeypatch):
    monkeypatch.setattr(
        security, "require_authorization", lambda *_: {"container_id": ACTOR, "role": "operator"}
    )
    monkeypatch.setattr(
        rehearsal_write, "identity", lambda conn: Identity(conn.environment, DATABASE)
    )
    monkeypatch.setattr(
        rehearsal.Policy,
        "load",
        lambda: SimpleNamespace(require_database=lambda expected: expected == DATABASE),
    )
    return rehearsal_write.Workload(ACTOR, "operator", DATABASE, lambda: None)


def test_approved_session_waives_sql_and_python_through_commit_and_restores(
    scoped_workload, monkeypatch, tmp_path
):
    conn = Session()
    db = Database(tmp_path, conn, None)
    unrelated = Session()
    before = write_deadline.fired()
    monkeypatch.setattr(
        signal,
        "setitimer",
        lambda *_: pytest.fail("rehearsal must leave signal timers alone"),
    )
    with scoped_workload.session(conn):
        assert not rehearsal_write.elapsed_waived(unrelated)
        assert unrelated.settings == SETTINGS
        with write_deadline.bounded_write(conn):
            assert conn._write_deadline is None
        with db.transaction() as writer:
            assert writer.settings == ("0",) * len(SETTINGS)
            assert writer._write_deadline is None
        assert conn.commits == [("0",) * len(SETTINGS)]
    assert conn.settings == SETTINGS
    assert not rehearsal_write.elapsed_waived(conn)
    assert write_deadline.fired() == before


def test_wrong_actor_or_production_database_refuses_without_changing_settings(scoped_workload):
    production = Session("production")
    with pytest.raises(EnvironmentRefused, match="another database"):
        with scoped_workload.session(production):
            pytest.fail("scope entered")
    wrong_actor = rehearsal_write.Workload("b" * 64, "operator", DATABASE, lambda: None)
    dryrun = Session()
    with pytest.raises(EnvironmentRefused, match="another guarded actor"):
        with wrong_actor.session(dryrun):
            pytest.fail("scope entered")
    assert production.settings == dryrun.settings == SETTINGS


def test_waived_write_keeps_explicit_cancellation_and_rollback(scoped_workload, tmp_path):
    conn = Session()
    db = Database(tmp_path, conn, None)
    stop = KeyboardInterrupt("operator stop")
    with pytest.raises(KeyboardInterrupt) as caught:
        with scoped_workload.session(conn), db.transaction():
            raise stop
    assert caught.value is stop
    assert conn.rollbacks == 1
    assert not conn.commits
    assert not conn.closed
    assert conn.settings == SETTINGS


def test_native_sql_and_nested_reader_receive_waiver(scoped_workload, monkeypatch, tmp_path):
    from swingset.state.db import open_database

    monkeypatch.setattr(rehearsal_write, "identity", lambda conn: Identity("dryrun", DATABASE))
    with open_database(tmp_path, workload=scoped_workload) as db:
        with db.transaction() as conn:
            assert tuple(
                conn.execute("SELECT pg_catalog.current_setting(%s)", (name,)).fetchone()[0]
                for name in rehearsal_write._TIMEOUTS
            ) == ("0",) * len(SETTINGS)
            conn.execute("SELECT pg_sleep(0.01)").fetchone()
        with db.reader() as reader:
            assert rehearsal_write.elapsed_waived(reader)
            assert reader.execute("SHOW transaction_timeout").fetchone()[0] == "0"
    assert not rehearsal_write.elapsed_waived(db.connection)


def test_workload_binds_actual_registered_identity_with_multiple_policy_members(monkeypatch):
    actor = {"container_id": ACTOR, "role": "operator"}
    recovery = "f2bb81c1-85e1-46a5-b53a-81202e64caa2"
    lookups = []

    def guard(network, authorization):
        lookups.append((network, authorization))
        return actor

    def authorize_id(stored):
        if stored not in {DATABASE, recovery}:
            raise EnvironmentRefused("not registered")

    monkeypatch.setattr(security, "require_authorization", guard)
    monkeypatch.setattr(
        rehearsal.Policy, "load", lambda: SimpleNamespace(require_database=authorize_id)
    )
    monkeypatch.setattr(
        rehearsal_write, "identity", lambda conn: Identity("dryrun", conn.database_id)
    )
    from pathlib import Path

    network, authorization = Path("/exact/network.json"), Path("/exact/authorization")
    scope = rehearsal_write.Workload(
        ACTOR, "operator", network=network, authorization=authorization
    )
    for identifier in (DATABASE, recovery):
        conn = Session()
        conn.database_id = identifier
        with scope.session(conn):
            bound = rehearsal_write.active_workload(conn)
            assert isinstance(bound, rehearsal_write.Workload)
            assert bound.database_id == identifier
            wrong = Session()
            wrong.database_id = recovery if identifier == DATABASE else DATABASE
            with pytest.raises(EnvironmentRefused, match="another database"):
                with bound.session(wrong):
                    pytest.fail("nested scope moved to another database")
    assert lookups == [(network, authorization)] * 4
