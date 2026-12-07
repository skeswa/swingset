"""Make the private dev base that a whole-graph check reads.

The guarded verifier may reach only the scratch Postgres server, so it never
reads the shared rehearsal database itself. This job runs once, before the
check, in a container that can reach both servers. It streams every table of
the shared database into a new owned database on scratch. Then it proves the
two are equal, table by table, before it writes anything the verifier uses.

The copy is checked like a photocopy read line by line against the original.
The copy and both sets of checksums come from one frozen moment of the shared
database (a "snapshot"). So a write that lands meanwhile cannot make them
disagree.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

FORMAT = "swingset-private-base-v1"
_DSN_KEYS = frozenset(
    {
        "host",
        "hostaddr",
        "port",
        "dbname",
        "user",
        "password",
        "sslmode",
        "connect_timeout",
        "application_name",
        "gssencmode",
        "channel_binding",
    }
)
_SEQUENCES = (
    "SELECT n.nspname,c.relname,a.attname,"
    "pg_get_serial_sequence(format('%%I.%%I',n.nspname,c.relname),a.attname) AS sequence "
    "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
    "JOIN pg_attribute a ON a.attrelid=c.oid "
    "WHERE c.relkind='r' AND a.attnum>0 AND a.attidentity<>'' AND n.nspname=ANY(%s)"
)


class PrivateBaseRefused(ValueError):
    """An input or the finished copy failed a check; the message names no secret."""


def refuse(condition: object, reason: str) -> None:
    if not condition:
        raise PrivateBaseRefused(reason)


def read_dsn(path: Path) -> str:
    """Read one private, single-line connection string written for this job."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        refuse(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.getuid()
            and not info.st_mode & 0o077
            and info.st_size <= 65536,
            "a credential file must be one private regular file",
        )
        body = stream.read(65537)
    value = body.decode().rstrip("\n")
    refuse(value and not any(c in value for c in "\n\r\0"), "a credential file is malformed")
    parsed = conninfo_to_dict(value)
    refuse(
        set(parsed) <= _DSN_KEYS
        and parsed.get("password")
        and parsed.get("host")
        and parsed.get("dbname")
        and parsed.get("hostaddr") in {None, parsed.get("host")},
        "a credential names an unsupported connection option",
    )
    return value


def _endpoint(dsn: str) -> tuple[str, str, str]:
    parsed = conninfo_to_dict(dsn)
    return str(parsed["host"]), str(parsed.get("port") or "5432"), str(parsed["dbname"])


def _empty_private_directory(path: Path, what: str) -> None:
    info = path.lstat()
    refuse(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077
        and not any(path.iterdir()),
        f"the {what} must be an empty private directory",
    )


def _sequences(conn: Any) -> dict[str, list[Any]]:
    """Each identity sequence's state and its column's largest value."""
    from swingset.state import postgres_schema as schema

    columns = conn.execute(_SEQUENCES, (sorted(set(schema.TABLE_NAMESPACES.values())),))
    values = {}
    for namespace, table, column, name in list(columns):
        if name is None:
            continue
        last, called = conn.execute(
            sql.SQL("SELECT last_value,is_called FROM {}").format(sql.SQL(name))
        ).fetchone()
        maximum = conn.execute(
            sql.SQL("SELECT max({}) FROM {}.{}").format(
                sql.Identifier(column), sql.Identifier(namespace), sql.Identifier(table)
            )
        ).fetchone()[0]
        values[str(name)] = [int(last), bool(called), int(maximum or 0)]
    return dict(sorted(values.items()))


def copied_sequence(source: list[Any]) -> list[Any]:
    """The exact state `Copies.freeze` gives a sequence, from the source's state.

    Freeze never lets a sequence hand out a value its column already holds. A
    singleton table can hold row 1 while its sequence was never called, so
    the copy's sequence is lifted to the column's largest value. Every other
    sequence must come out unchanged.
    """
    last, called, maximum = source
    floor = max(maximum, last if called else 0)
    return [max(1, floor), floor > 0, maximum]


def adjusted_sequences(sequences: dict[str, list[Any]]) -> list[str]:
    """Source sequences whose copy differs by that rule; the receipt lists them."""
    return [name for name, value in sequences.items() if copied_sequence(value) != value]


def summarize(conn: Any, progress: Callable[..., None], side: str) -> dict[str, Any]:
    """Every value the comparison needs, read in the caller's snapshot."""
    from swingset.fetch.archive import canonical, digest
    from swingset.state import postgres_import, postgres_schema, verify_graph

    tables = {}
    for table in sorted(postgres_schema.reference_manifest()["tables"]):
        progress(phase=side + "_typed_audit", table=table)
        rows, checksum = postgres_import._row_digest(
            postgres_import._postgres_rows(conn, table, physical=True)
        )
        tables[table] = {"rows": rows, "sha256": checksum}
    progress(phase=side + "_graph_identity")
    units = verify_graph.enumerate_units(conn)
    return {
        "tables": tables,
        "sequences": _sequences(conn),
        "checkpoint": verify_graph.checkpoint_identity(conn),
        "context": verify_graph.context(conn),
        "unit_count": len(units),
        "unit_set_digest": digest(canonical(units)),
    }


def _differences(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    names = [
        "table " + table
        for table in sorted(set(expected["tables"]) | set(actual["tables"]))
        if expected["tables"].get(table) != actual["tables"].get(table)
    ]
    names += [
        "sequence " + name
        for name in sorted(set(expected["sequences"]) | set(actual["sequences"]))
        if name not in expected["sequences"]
        or copied_sequence(expected["sequences"][name]) != actual["sequences"].get(name)
    ]
    names += [
        key
        for key in ("checkpoint", "context", "unit_count", "unit_set_digest")
        if expected[key] != actual[key]
    ]
    return names


def _catalog(conn: Any) -> tuple[int, int]:
    oid, size = conn.execute(
        "SELECT oid::bigint,pg_database_size(oid) FROM pg_catalog.pg_database "
        "WHERE datname=current_database()"
    ).fetchone()
    return int(oid), int(size)


def _write_secret(path: Path, value: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(value + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def emit(**values: Any) -> None:
    """One JSON line per phase or table, so a watcher can see progress in the log."""
    print(json.dumps({"at": datetime.now(UTC).isoformat(), **values}, sort_keys=True), flush=True)


def run(
    *,
    source_dsn: str,
    admin_dsn: str,
    worker_dsn: str,
    control_dsn: str,
    source_database_id: str,
    state: Path,
    registry: Path,
    receipt: Path,
    blobs_target: Path = Path("/var/lib/swingset-source"),
    progress: Callable[..., None] = emit,
) -> dict[str, Any]:
    """Copy, prove and publish one private base; retain it whatever happens.

    A failed run keeps its partial database and ownership record for a
    reviewed cleanup. A new attempt needs a fresh state and registry directory,
    so it can never adopt or drop the earlier attempt's database.
    """
    from swingset.deploy.rehearsal import Policy
    from swingset.fetch.archive import canonical, digest, durable_write
    from swingset.state import engine, postgres_schema
    from swingset.state.environment import identity
    from swingset.state.postgres_copy import Copies
    from swingset.state.rehearsal_write import _session_timeouts

    started = time.monotonic()
    result: dict[str, Any] = {
        "format": FORMAT,
        "complete": False,
        "started_at": datetime.now(UTC).isoformat(),
        "source_writes": 0,
    }
    phase = "guards"
    copies: Copies | None = None
    try:
        # identity() compares SWINGSET_ENV with every database it reads. This
        # job reads one dryrun and one dev database, so it checks each stored
        # environment explicitly instead of setting the variable.
        refuse("SWINGSET_ENV" not in os.environ, "SWINGSET_ENV must be unset for this job")
        refuse(str(UUID(source_database_id)) == source_database_id, "invalid source identity")
        # Copies reads its registry and administrator from the environment.
        refuse(
            os.environ.get("SWINGSET_COPY_ROOT") == str(registry)
            and os.environ.get("SWINGSET_SCRATCH_ADMIN_DSN") == admin_dsn,
            "the copy registry and administrator must be this job's",
        )
        refuse(not receipt.exists() and not receipt.is_symlink(), "the receipt already exists")
        _empty_private_directory(registry, "copy registry")
        _empty_private_directory(state, "private state directory")
        source_endpoint = _endpoint(source_dsn)
        private = {_endpoint(dsn)[:2] for dsn in (admin_dsn, worker_dsn, control_dsn)}
        refuse(len(private) == 1, "scratch credentials must name one server")
        refuse(_endpoint(admin_dsn)[2] == "postgres", "the administrator must use postgres")
        refuse(
            not source_endpoint[2].startswith("sst_copy_"), "the source must not be a scratch copy"
        )

        with tempfile.TemporaryDirectory(prefix="swingset-private-base-") as seed:
            engine.write_settings(seed, worker_dsn, control_dsn=control_dsn)
            copies = Copies(Path(seed))
        refuse(copies.path.parent == registry.resolve(), "the copy registry differs")
        with copies:
            copies.retain()
            phase = "source_guards"
            progress(phase=phase)
            with engine.connect(
                source_dsn, read_only=True, application_name="swingset-private-base"
            ) as source:
                refuse(
                    source.execute("SHOW default_transaction_read_only").fetchone()[0] == "on",
                    "the source session must be read-only",
                )
                stored = identity(source)
                refuse(
                    (stored.environment, stored.database_id) == ("dryrun", source_database_id)
                    and source.info.dbname == source_endpoint[2],
                    "the source is not the expected rehearsal database",
                )
                Policy.load().require_database(stored.database_id)
                # One snapshot covers the copy and the source checksums. Its
                # length is set by the data, so the engine's usual session
                # limits (two hours for a transaction) are lifted for it.
                with _session_timeouts(source), source.read_snapshot():
                    refuse(
                        source.execute("SHOW transaction_read_only").fetchone()[0] == "on",
                        "the source snapshot must be read-only",
                    )
                    postgres_schema.validate_schema(source)
                    source_oid, source_bytes = _catalog(source)
                    phase = "copy"
                    progress(phase=phase)
                    copies.freeze(source, state)
                    phase = "source_audit"
                    expected = summarize(source, progress, "source")
            phase = "private_audit"
            with (
                engine.connect(
                    engine.resolve_dsn(state),
                    read_only=True,
                    application_name="swingset-private-base",
                ) as copy,
                copy.read_snapshot(),
            ):
                copied = identity(copy)
                refuse(
                    copied.environment == "dev" and copied.database_id != stored.database_id,
                    "the copy must have its own dev identity",
                )
                parity = postgres_schema.validate_schema(copy, full=True)
                base_oid, base_bytes = _catalog(copy)
                database = copy.info.dbname
                actual = summarize(copy, progress, "private")
            refuse(copies.record["databases"] == [database], "the copy is not this owner's base")
            differences = _differences(expected, actual)
            if differences:
                result["differences"] = differences[:50]
                raise PrivateBaseRefused(f"{len(differences)} values differ from the source")

            phase = "publish"
            settings = engine.read_settings(state)
            secrets = state / "private-secrets"
            secrets.mkdir(mode=0o700)
            for name, value in (
                ("worker-dsn", settings["dsn"]),
                ("control-dsn", settings["control_dsn"]),
                ("scratch-admin-dsn", admin_dsn),
            ):
                _write_secret(secrets / name, value)
            (state / "blobs").symlink_to(blobs_target, target_is_directory=True)
            result.update(
                complete=True,
                environment="dev",
                database=database,
                database_id=copied.database_id,
                database_oid=base_oid,
                private_base_database_bytes=base_bytes,
                owner_token=copies.identifier,
                source_database=source_endpoint[2],
                source_database_id=stored.database_id,
                source_database_oid=source_oid,
                shared_database_bytes=source_bytes,
                schema=parity,
                tables_equal=len(actual["tables"]),
                table_matrix_sha256=digest(canonical(actual["tables"])),
                sequences_checked=len(actual["sequences"]),
                sequences_adjusted=adjusted_sequences(expected["sequences"]),
                checkpoint=actual["checkpoint"],
                context_sha256=digest(canonical(actual["context"])),
                expected_unit_count=actual["unit_count"],
                expected_unit_set_sha256=actual["unit_set_digest"],
                tables=actual["tables"],
            )
    except BaseException as error:
        result.update(
            failed_phase=phase,
            error_type=type(error).__name__,
            owned_database_claims=[] if copies is None else list(copies.record["databases"]),
            no_automatic_retry=True,
        )
        if isinstance(error, PrivateBaseRefused):
            result["reason"] = str(error)
        raise
    finally:
        result.update(
            seconds=round(time.monotonic() - started, 3),
            finished_at=datetime.now(UTC).isoformat(),
        )
        if not receipt.exists():
            durable_write(receipt, canonical(result))
        progress(phase="finished", complete=result["complete"])
    return result


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--source-dsn-file", type=Path, required=True)
    parser.add_argument("--admin-dsn-file", type=Path, required=True)
    parser.add_argument("--worker-dsn-file", type=Path, required=True)
    parser.add_argument("--control-dsn-file", type=Path, required=True)
    parser.add_argument("--source-database-id", required=True)
    parser.add_argument("--rehearsal-policy", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--blobs-target", type=Path, default=Path("/var/lib/swingset-source"))


def execute(args: argparse.Namespace) -> int:
    os.umask(0o077)
    forbidden = {
        "DATABASE_URL",
        "SWINGSET_DATABASE_URL",
        "SWINGSET_CONTROL_DATABASE_URL",
        "SWINGSET_OWNER_DATABASE_URL",
        "HF_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
    }
    try:
        refuse(not forbidden.intersection(os.environ), "an unrelated credential is present")
        refuse(re.fullmatch(r"/\S+", str(args.registry)), "the registry must be absolute")
        admin = read_dsn(args.admin_dsn_file)
        os.environ.update(
            SWINGSET_COPY_ROOT=str(args.registry),
            SWINGSET_SCRATCH_ADMIN_DSN=admin,
            SWINGSET_REHEARSAL_POLICY=str(args.rehearsal_policy),
        )
        run(
            source_dsn=read_dsn(args.source_dsn_file),
            admin_dsn=admin,
            worker_dsn=read_dsn(args.worker_dsn_file),
            control_dsn=read_dsn(args.control_dsn_file),
            source_database_id=args.source_database_id,
            state=args.state,
            registry=args.registry,
            receipt=args.receipt,
            blobs_target=args.blobs_target,
        )
    except BaseException as error:
        # The receipt holds the details; never echo a message that could
        # carry a connection string.
        print(json.dumps({"complete": False, "error_type": type(error).__name__}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    arguments(parser)
    raise SystemExit(execute(parser.parse_args()))
