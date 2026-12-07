"""The private graph base equals its shared source and outlives the job that made it."""

import json
import re
import stat
from uuid import uuid4

import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from swingset.deploy import private_base
from swingset.dev.services import ensure_service
from swingset.state import engine, postgres_schema
from swingset.state.db import open_database
from swingset.state.environment import EnvironmentRefused
from swingset.state.postgres_copy import Copies

LARGE_VALUE = "x" * (300 * 1024)


@pytest.fixture
def shared(tmp_path, monkeypatch):
    """A dryrun source on the test server, its policy, and a cleanup for retained bases."""
    service = ensure_service()
    with open_database(tmp_path / "source", lock=False) as source:
        conn = source.connection
        conn.execute(
            "INSERT INTO ops.meta(key,value) VALUES('base-left','old'),('base-large',%s)",
            (LARGE_VALUE,),
        )
        conn.execute(
            "INSERT INTO runs(run_id,started_at,dry_run) "
            "VALUES('base-run','2026-01-01T00:00:00+00:00',1)"
        )
        conn.execute("SELECT nextval(pg_get_serial_sequence('fetch.watches','rowid'))")
        name = conn.info.dbname
        source_dsn = engine.resolve_dsn(source.state_dir)
    source_id = str(uuid4())
    with service.connect(name) as admin:
        admin.execute(
            "UPDATE ops.environment_identity SET environment='dryrun',database_id=%s",
            (source_id,),
        )
    policy = tmp_path / "rehearsal.json"
    policy.write_text(
        json.dumps(
            {
                "database_ids": [source_id],
                "dataset": "fixture/rehearsal",
                "branch": "rehearsal",
                "backup_bucket": "fixture",
                "backup_endpoint": "https://objects.example.invalid",
                "proxy_url": "http://10.0.0.2:3128",
                "mock_origins": [],
            }
        )
    )
    monkeypatch.setenv("SWINGSET_REHEARSAL_POLICY", str(policy))
    monkeypatch.setenv("SWINGSET_SCRATCH_ADMIN_DSN", service.dsn())
    registries = []

    def attempt(label="first", **overrides):
        registry, state = tmp_path / (label + "-registry"), tmp_path / (label + "-state")
        for path in (registry, state):
            path.mkdir(mode=0o700, exist_ok=True)
        registries.append(registry)
        monkeypatch.setenv("SWINGSET_COPY_ROOT", str(registry))
        events = []
        arguments = {
            "source_dsn": source_dsn,
            "admin_dsn": service.dsn(),
            "worker_dsn": service.dsn("postgres", role="worker"),
            "control_dsn": service.dsn("postgres", role="control"),
            "source_database_id": source_id,
            "state": state,
            "registry": registry,
            "receipt": tmp_path / (label + "-job") / "ready.json",
            "blobs_target": tmp_path / "blobs",
            "progress": lambda **values: events.append(values),
            **overrides,
        }
        return arguments, events

    yield {"service": service, "name": name, "id": source_id, "policy": policy, "attempt": attempt}
    with service.connect() as admin:
        for registry in registries:
            for record_path in registry.glob("*.json"):
                record = json.loads(record_path.read_text())
                for database in record["databases"]:
                    found = admin.execute(
                        "SELECT shobj_description(oid,'pg_database') FROM pg_database "
                        "WHERE datname=%s",
                        (database,),
                    ).fetchone()
                    if found is not None:
                        assert found[0] == "swingset-scratch:" + record["token"]
                        admin.execute(
                            sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                                sql.Identifier(database)
                            )
                        )


def owned_databases(service, registry):
    names = [
        name
        for path in registry.glob("*.json")
        for name in json.loads(path.read_text())["databases"]
    ]
    with service.connect() as admin:
        return [
            name
            for name in names
            if admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone()
        ]


def test_base_matches_one_source_snapshot_and_is_retained(shared, monkeypatch):
    arguments, events = shared["attempt"]()
    service, original = shared["service"], Copies.freeze
    observed = {}

    def freeze_during_a_write(self, source, state):
        observed["timeout"] = source.execute("SHOW transaction_timeout").fetchone()[0]
        # The snapshot already exists; this write must reach neither the copy
        # nor the source checksums, or the comparison would fail.
        with service.connect(shared["name"]) as writer:
            writer.execute("UPDATE ops.meta SET value='new' WHERE key='base-left'")
        return original(self, source, state)

    monkeypatch.setattr(Copies, "freeze", freeze_during_a_write)
    result = private_base.run(**arguments)

    assert observed["timeout"] == "0"
    assert result["complete"] and result["environment"] == "dev"
    assert re.fullmatch(r"sst_copy_[0-9a-f]{24}_0", result["database"])
    assert result["database"] == "sst_copy_" + result["owner_token"] + "_0"
    assert result["database_id"] != shared["id"] == result["source_database_id"]
    assert result["tables_equal"] == len(postgres_schema.reference_manifest()["tables"])
    assert result["sequences_checked"] >= 1 and result["shared_database_bytes"] > 0
    # Singleton tables hold row 1 before their sequences are ever called.
    assert result["sequences_adjusted"]
    assert all(name.endswith("singleton_seq") for name in result["sequences_adjusted"])
    assert json.loads(arguments["receipt"].read_text()) == result
    assert any(event.get("table") == "meta" for event in events)

    state, registry = arguments["state"], arguments["registry"]
    secrets = state / "private-secrets"
    for name in ("worker-dsn", "control-dsn", "scratch-admin-dsn"):
        assert stat.S_IMODE((secrets / name).stat().st_mode) == 0o400
    worker = (secrets / "worker-dsn").read_text().strip()
    assert engine.read_settings(state)["dsn"] == worker
    assert f"dbname={result['database']}" in worker
    assert (state / "blobs").readlink() == arguments["blobs_target"]
    assert owned_databases(service, registry) == [result["database"]]
    with (
        engine.connect(worker, read_only=True) as copy,
        service.connect(shared["name"]) as live,
    ):
        stored = copy.execute("SELECT environment,database_id FROM ops.environment_identity")
        assert tuple(stored.fetchone()) == ("dev", result["database_id"])
        assert copy.execute("SELECT value FROM ops.meta WHERE key='base-left'").fetchone()[0] == (
            "old"
        )
        assert live.execute("SELECT value FROM ops.meta WHERE key='base-left'").fetchone()[0] == (
            "new"
        )
        comment = copy.execute(
            "SELECT shobj_description(oid,'pg_database') FROM pg_database "
            "WHERE datname=current_database()"
        ).fetchone()[0]
        assert comment == "swingset-scratch:" + result["owner_token"]


@pytest.mark.parametrize(
    ("change", "difference"),
    [
        ("UPDATE ops.meta SET value='tampered' WHERE key='base-left'", "table meta"),
        (
            "SELECT setval(pg_get_serial_sequence('fetch.watches','rowid'),1000)",
            'sequence "fetch".watches_rowid_seq',
        ),
    ],
)
def test_a_changed_copy_is_refused_retained_and_needs_a_fresh_attempt(
    shared, monkeypatch, change, difference
):
    arguments, _ = shared["attempt"]()
    service, original = shared["service"], Copies.freeze

    def freeze_then_change(self, source, state):
        original(self, source, state)
        name = conninfo_to_dict(engine.read_settings(state)["dsn"])["dbname"]
        with service.connect(name) as admin:
            admin.execute(change)

    monkeypatch.setattr(Copies, "freeze", freeze_then_change)
    with pytest.raises(private_base.PrivateBaseRefused):
        private_base.run(**arguments)
    failed = json.loads(arguments["receipt"].read_text())
    assert not failed["complete"] and failed["failed_phase"] == "private_audit"
    assert difference in failed["differences"] and failed["no_automatic_retry"]
    retained = owned_databases(service, arguments["registry"])
    assert retained == failed["owned_database_claims"] and len(retained) == 1
    assert not (arguments["state"] / "private-secrets").exists()

    # A second run cannot reuse the attempt's registry or state, so it can
    # neither adopt nor drop the retained database.
    monkeypatch.setattr(Copies, "freeze", original)
    again = dict(arguments, receipt=arguments["receipt"].with_name("again.json"))
    with pytest.raises(private_base.PrivateBaseRefused, match="copy registry"):
        private_base.run(**again)
    assert json.loads(again["receipt"].read_text())["failed_phase"] == "guards"
    assert owned_databases(service, arguments["registry"]) == retained

    fresh, _ = shared["attempt"]("fresh")
    assert private_base.run(**fresh)["complete"]
    assert owned_databases(service, arguments["registry"]) == retained


@pytest.mark.parametrize("fault", ["unregistered", "other_identity", "writable", "environment"])
def test_an_unexpected_source_is_refused_before_any_copy(shared, monkeypatch, fault):
    arguments, _ = shared["attempt"]()
    expected = private_base.PrivateBaseRefused
    if fault == "unregistered":
        policy = shared["policy"]
        value = json.loads(policy.read_text())
        value["database_ids"] = [str(uuid4())]
        policy.write_text(json.dumps(value))
        expected = EnvironmentRefused
    elif fault == "other_identity":
        arguments["source_database_id"] = str(uuid4())
    elif fault == "writable":
        original = engine.connect

        def writable(dsn, **options):
            conn = original(dsn, **options)
            if dsn == arguments["source_dsn"]:
                conn.execute("SET default_transaction_read_only=off")
            return conn

        monkeypatch.setattr(engine, "connect", writable)
    else:
        monkeypatch.setenv("SWINGSET_ENV", "dryrun")
    with pytest.raises(expected):
        private_base.run(**arguments)
    failed = json.loads(arguments["receipt"].read_text())
    assert not failed["complete"] and failed["owned_database_claims"] == []
    assert owned_databases(shared["service"], arguments["registry"]) == []


@pytest.mark.parametrize("fault", ["shared_mode", "service", "two_lines"])
def test_credential_files_must_be_private_single_connection_strings(tmp_path, fault):
    path = tmp_path / "dsn"
    value = "host=172.30.240.6 port=5432 dbname=postgres user=worker password=fixture"
    if fault == "service":
        value += " service=other"
    elif fault == "two_lines":
        value += "\nhost=elsewhere"
    path.write_text(value + "\n")
    path.chmod(0o440 if fault == "shared_mode" else 0o400)
    with pytest.raises(private_base.PrivateBaseRefused):
        private_base.read_dsn(path)
    path.chmod(0o600)
    path.write_text(value.split(" service")[0].split("\n")[0] + "\n")
    path.chmod(0o400)
    assert private_base.read_dsn(path).startswith("host=172.30.240.6")


def test_copied_sequences_follow_the_freeze_rule_exactly():
    assert private_base.copied_sequence([7, True, 5]) == [7, True, 5]
    assert private_base.copied_sequence([1, False, 0]) == [1, False, 0]
    assert private_base.copied_sequence([1, False, 1]) == [1, True, 1]
    assert private_base.copied_sequence([3, True, 9]) == [9, True, 9]
