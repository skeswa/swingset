"""Run reviewed operator commands separately from the private graph verifier."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from swingset.state.postgres_copy import CopyAdmission

from psycopg.conninfo import conninfo_to_dict

from . import runtime, security
from .configuration import runtime_artifact

COMMANDS = {
    "operator": frozenset(
        {
            "import-sqlite37",
            "inspect-import",
            "migrate",
            "rekey",
            "restore",
            "restore-resume",
            "backup",
            "release",
            "pause",
            "resume",
            "hold",
            "doctor",
            "summary",
        }
    ),
    "verifier": frozenset({"verify-derivations", "profile-input-acceptance", "doctor", "summary"}),
}


def configure(
    role: str,
    directory: Path,
    member: dict[str, object],
    *,
    verification_actor: str | None = None,
) -> CopyAdmission | None:
    """Every database credential must name this utility's one allowed endpoint."""
    runtime.secrets(directory, role)
    names = ["SWINGSET_DATABASE_URL", "SWINGSET_CONTROL_DATABASE_URL"]
    names += (
        ["SWINGSET_SCRATCH_ADMIN_DSN"] if role == "verifier" else ["SWINGSET_OWNER_DATABASE_URL"]
    )
    for name in names:
        if name not in os.environ:
            raise RuntimeError("utility database credential is missing")
        endpoint = conninfo_to_dict(os.environ[name])
        if (
            endpoint.get("host") != member["database"]
            or endpoint.get("port", "5432") != str(member.get("database_port", 5432))
            or endpoint.get("hostaddr") not in {None, member["database"]}
            or endpoint.get("service")
        ):
            raise RuntimeError(
                "utility database endpoint differs from its authorized private address"
            )
    if role == "verifier":
        # Private verification copies are deliberately dev. No third-party
        # credentials or shared database credentials are available here.
        os.environ["SWINGSET_ENV"] = "dev"
        from swingset.state import engine
        from swingset.state.environment import identity

        with engine.connect(os.environ["SWINGSET_DATABASE_URL"], read_only=True) as connection:
            stored = identity(connection)
            if stored.environment != "dev":
                raise RuntimeError("private verification requires a dev copy")
            print(
                json.dumps(
                    {
                        "environment": "dev",
                        "database_id": stored.database_id,
                        "database": connection.info.dbname,
                    }
                ),
                file=sys.stderr,
            )
            if verification_actor is not None:
                from swingset.state.postgres_copy import CopyAdmission

                row = connection.execute(
                    "SELECT oid::bigint FROM pg_catalog.pg_database WHERE datname=current_database()"
                ).fetchone()
                if row is None or type(row[0]) is not int or row[0] <= 0:
                    raise RuntimeError("private verification base OID is unavailable")
                return CopyAdmission(
                    verification_actor,
                    "verifier",
                    connection.info.dbname,
                    stored.database_id,
                    row[0],
                )
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=tuple(COMMANDS), required=True)
    parser.add_argument(
        "--network-policy", type=Path, default=Path("/run/swingset-config/network.json")
    )
    parser.add_argument("--authorization", type=Path, default=Path("/run/swingset-authorization"))
    parser.add_argument("--secrets", type=Path, default=Path("/run/secrets"))
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    arguments = args.arguments
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    if not arguments or arguments[0] not in COMMANDS[args.role]:
        raise RuntimeError("command is outside this utility's permitted operations")
    os.umask(0o077)
    proof = runtime.authorized(args.network_policy, args.authorization, wait=True)
    if proof["role"] != args.role or os.environ.get("SWINGSET_ENV") != "dryrun":
        raise RuntimeError("utility role or explicit rehearsal environment differs")
    runtime_artifact(os.environ.get("SWINGSET_RUNTIME_IMAGE", ""))
    policy = security.load(args.network_policy)
    from swingset.cli import main as command

    stage2 = re.fullmatch(r"swingset-stage2-app-[0-9a-f]{12}", policy.get("deployment", ""))
    actor = proof.get("container_id")
    if stage2 and not isinstance(actor, str):
        raise RuntimeError("Stage 2 authorization is missing its actor identity")
    if (
        stage2
        and isinstance(actor, str)
        and args.role == "verifier"
        and arguments[0] == "verify-derivations"
    ):
        admission = configure(
            args.role,
            args.secrets,
            policy["workers"][args.role],
            verification_actor=actor,
        )
        if admission is None:
            raise RuntimeError("private verification base admission is unavailable")
        return command(
            arguments,
            copy_admission=replace(
                admission, network=args.network_policy, authorization=args.authorization
            ),
        )
    configure(args.role, args.secrets, policy["workers"][args.role])
    if (
        stage2
        and isinstance(actor, str)
        and args.role == "operator"
        and arguments[0] in {"backup", "rekey", "release", "restore", "restore-resume"}
    ):
        from ..state.rehearsal_write import Workload

        return command(
            arguments,
            workload=Workload(
                actor,
                args.role,
                network=args.network_policy,
                authorization=args.authorization,
            ),
        )
    return command(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
