"""Operator commands sharing the same lock, input capture and durable stages."""

import argparse
import getpass
import json
import math
import os
import signal
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from swingset import __version__
from swingset.clock import SystemClock
from swingset.config import RetentionConfig, duration, load_config
from swingset.log import log
from swingset.publish.service import Hub
from swingset.state import engine
from swingset.state.db import Database, DatabaseLockedError, open_database

if TYPE_CHECKING:
    from swingset.backup.pruning import PrunePolicy
    from swingset.backup.transport import Transport
    from swingset.state.postgres_copy import CopyAdmission
    from swingset.state.rehearsal_write import Workload


class RestoreScope(TypedDict, total=False):
    workload: "Workload"
    hub_factory: Callable[[engine.Connection], Hub]


class SetRestoreScope(RestoreScope, total=False):
    source_factory: "Callable[[engine.Connection], Transport]"


#: Loop commands built so far and their default budgets in seconds.
LOOP_BUDGETS = {
    "acquire": 240.0,
    "plan": 600.0,
    "derive": 240.0,
    "release": 1800.0,
    "maintain": 3600.0,
}


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="swingset")
    root.add_argument("--version", action="version", version=f"swingset {__version__}")
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--state", type=Path, default=Path("/var/lib/swingset"))
    shared.add_argument(
        "--config", type=Path, default=Path(os.environ.get("SWINGSET_CONFIG_DIR", "config"))
    )
    shared.add_argument(
        "--overrides",
        type=Path,
        default=Path(os.environ.get("SWINGSET_OVERRIDES_DIR", "overrides")),
    )
    shared.add_argument("--lock-timeout", type=float, default=60)
    shared.add_argument(
        "--prod",
        action="store_true",
        help="Explicitly authorize an operator command on a stored remote database",
    )
    commands = root.add_subparsers(dest="command", required=True)
    from swingset.deploy.operation import arguments as deployment_arguments

    deployment_arguments(
        commands.add_parser(
            "deploy-proof", help="Run one reviewed isolated server network-proof phase"
        )
    )
    unpack_job = commands.add_parser(
        "unpack-job", help="Supervise an isolated server checkpoint unpack from a pinned policy"
    )
    unpack_job.add_argument("--policy", type=Path, required=True)
    forensics = commands.add_parser(
        "graph-forensics", help="Capture one reviewed packet of retained graph metadata"
    )
    forensics.add_argument("--directory", type=Path, required=True)
    forensics.add_argument("--review", type=Path, required=True)
    numerics = commands.add_parser(
        "link-numerics", help="Compare pure similarity backends for captured rehearsal inputs"
    )
    numerics.add_argument("--input", type=Path, required=True)
    numerics.add_argument("--input-sha256", required=True)
    numerics_probe = commands.add_parser(
        "link-numerics-probe", help="Run one reviewed isolated similarity-backend probe"
    )
    numerics_probe.add_argument("--directory", type=Path, required=True)
    numerics_probe.add_argument("--review", type=Path, required=True)
    hold_review = commands.add_parser(
        "review-rehearsal-hold",
        help="Review the existing held rehearsal through its pinned protocol",
    )
    from swingset.deploy.hold_review import arguments as hold_review_arguments

    hold_review_arguments(hold_review)
    from swingset.deploy.unit_diagnostic import arguments as unit_diagnostic_arguments
    from swingset.deploy.unit_diagnostic_job import arguments as unit_diagnostic_job_arguments

    unit_diagnostic_arguments(
        commands.add_parser(
            "unit-diagnostic", help="Observe one rollback-only inventory diagnostic"
        )
    )
    unit_diagnostic_job_arguments(
        commands.add_parser(
            "unit-diagnostic-job", help="Supervise one reviewed isolated unit diagnostic"
        )
    )
    from swingset.deploy.import_job import arguments as import_job_arguments

    import_job_arguments(
        commands.add_parser("import-job", help="Supervise one reviewed held server import")
    )
    from swingset.deploy.verification_job import arguments as verification_job_arguments

    verification_job_arguments(
        commands.add_parser(
            "verification-job", help="Supervise one reviewed private graph or input profile"
        )
    )
    reference = commands.add_parser(
        "reference-build", help="Build the frozen offline reference in a bounded private workspace"
    )
    reference.add_argument("--policy", type=Path, required=True)
    reference.add_argument("--review", type=Path, required=True)
    bootstrap = commands.add_parser(
        "platform-bootstrap", help="Prepare roles or empty tables in a dedicated platform job"
    )
    bootstrap.add_argument("--mode", choices=("roles", "tables"), required=True)
    bootstrap.add_argument("--admin-dsn-file", type=Path, required=True)
    bootstrap.add_argument("--database", required=True)
    from swingset.deploy.mirror import arguments as mirror_arguments

    mirror_arguments(
        commands.add_parser(
            "mirror-bootstrap", help="Create one fresh private rehearsal history mirror"
        )
    )
    for name in (
        "doctor",
        "summary",
        "discover",
        "parse",
        "project",
        "link",
        "build",
        "publish",
    ):
        command = commands.add_parser(name, parents=[shared])
        if name in {"build", "publish"}:
            command.add_argument(
                "--correction-only",
                action="store_true",
                help="Withdraw unsafe identities from the published baseline without waiting for unrelated parsing",
            )
            command.add_argument(
                "--revert-to",
                metavar="CANDIDATE_ID",
                help="Roll back: rebuild that former published candidate's tables as a "
                "correction on top of the current baseline (implies --correction-only)",
            )
        if name in {"doctor", "summary"}:
            command.add_argument("--json", action="store_true")
            command.add_argument("--watch", action="store_true")
            command.add_argument("--interval", type=float, default=5.0)
            command.add_argument("--source")
            command.add_argument(
                "--source-event",
                help="Verify one source event's local page evidence; requires --source",
            )
            command.add_argument("--kind")
            command.add_argument("--requirement")
            command.add_argument(
                "--retention",
                action="store_true",
                help="Also walk the retention plan (gc --plan's walk; at production "
                "size it needs more memory than the 8 GB worker has)",
            )
    collect = commands.add_parser("gc", parents=[shared])
    # Bare `gc` summarises the plan and removes nothing. Nothing removes
    # anything without a plan digest and both locks.
    step = collect.add_mutually_exclusive_group()
    step.add_argument(
        "--plan",
        action="store_true",
        help="Write the retention plan under state/gc/plans and remove nothing",
    )
    step.add_argument(
        "--apply",
        metavar="PLAN_DIGEST",
        help="Remove what that written plan named, under the writer and control locks",
    )
    step.add_argument(
        "--reclaim",
        action="store_true",
        help="Rewrite Postgres tables so freed pages leave their files",
    )
    step.add_argument(
        "--closures",
        action="store_true",
        help="Say which release-closure proofs nothing names; remove nothing (D-0200)",
    )
    step.add_argument(
        "--collect-closures",
        metavar="PLAN_DIGEST",
        help="Remove the unnamed release-closure proofs that plan listed (D-0200)",
    )
    collect.add_argument(
        "--collect",
        action="store_true",
        help=(
            "/* plan or --apply: the mark-sweep collector over every stored class (objects, release "
            "manifests, partition artifacts, dependency sets, orphans; D-0231) */ WITH  AS () /* plan or "
            "--apply: the mark-sweep collector over every stored class (objects, release manifests, "
            "partition artifacts, dependency sets, orphans; D-0231) */"
        ),
    )
    collect.add_argument(
        "--candidates-only",
        action="store_true",
        help=(
            "/* plan or --apply: candidate directories only, walking no graph, so it runs on the worker "
            "*/ WITH  AS () /* plan or --apply: candidate directories only, walking no graph, so it runs "
            "on the worker */"
        ),
    )
    accept_year = commands.add_parser("accept-year", parents=[shared])
    accept_year.add_argument("--year", type=int, required=True)
    accept_year.add_argument("--by", required=True, help="who accepts: the reviewer and session")
    relabel = commands.add_parser(
        "relabel",
        parents=[shared],
        help="List, or with --apply rewrite, observations whose labels lag their "
        "accepted generation (D-0241)",
    )
    relabel.add_argument("--kind", action="append", default=[], help="page kind; repeatable")
    relabel.add_argument(
        "--apply",
        action="store_true",
        help="rewrite the `labels` units through the admission writer; without it, list only",
    )
    relabel.add_argument("--by", help="apply: who asks, the operator and session")
    relabel.add_argument("--json", action="store_true", help="list: every unit, as JSON")
    contract = commands.add_parser(
        "contract",
        parents=[shared],
        help="Show a page kind's admission policy, or activate or pause its reviewed contract",
    )
    contract.add_argument("action", choices=("status", "activate", "pause"))
    contract.add_argument("--kind", required=True, help="page kind, e.g. wsdc_calendar.events")
    contract.add_argument(
        "--generation",
        action="append",
        default=[],
        metavar="ID",
        help="activate: a reviewed cohort generation; repeatable",
    )
    contract.add_argument(
        "--cohort",
        type=Path,
        help="activate: JSON list of generation ids or of objects with `generation_id`",
    )
    contract.add_argument("--by", help="activate, pause: the reviewer or operator and session")
    contract.add_argument("--evidence", help="activate: where the written review is")
    hold = commands.add_parser("hold", parents=[shared])
    hold.add_argument("action", choices=("add", "list", "remove"))
    hold.add_argument("--generation", action="append", default=[], metavar="ID", help="repeatable")
    hold.add_argument("--artifact", action="append", default=[], metavar="SHA256")
    hold.add_argument("--who")
    hold.add_argument("--why")
    hold.add_argument("--hold-id")
    # One tick of a loop (D-0215); budgets are the timer units' defaults.
    for name, budget in LOOP_BUDGETS.items():
        loop = commands.add_parser(name, parents=[shared], help=f"Run one {name} loop tick")
        loop.add_argument("--budget", type=duration, default=budget)
        loop.add_argument("--timer", action="store_true")
        if name == "release":
            publishing = loop.add_mutually_exclusive_group()
            publishing.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
            publishing.add_argument("--publish", dest="dry_run", action="store_false")
    fetch = commands.add_parser("fetch-one", parents=[shared])
    fetch.add_argument("url")
    fetch.add_argument("--kind", required=True)
    fetch.add_argument("--form", action="append", default=[], metavar="KEY=VALUE")
    fetch.add_argument("--source-ref")
    for name in ("pause", "resume"):
        command = commands.add_parser(name, parents=[shared])
        selection = command.add_mutually_exclusive_group(required=True)
        selection.add_argument("--all", action="store_true")
        selection.add_argument("--host")
        selection.add_argument("--source")
        selection.add_argument("--kind")
        command.add_argument("--reason", default="operator request")
        command.add_argument("--actor", default=None)
        command.add_argument(
            "--wait",
            type=float,
            nargs="?",
            const=60.0,
            default=None,
            metavar="SECONDS",
            help="wait for matching admitted actions and leased units to finish (default 60 seconds)",
        )
        if name == "pause":
            command.add_argument("--until")
    sweep = commands.add_parser("sweep", parents=[shared])
    sweep.add_argument("--start", type=int, default=1)
    reparse = commands.add_parser("reparse", parents=[shared])
    reparse.add_argument("--kind")
    reparse.add_argument("--since")
    crosscheck = commands.add_parser("registry-crosscheck", parents=[shared])
    dump_input = crosscheck.add_mutually_exclusive_group(required=True)
    dump_input.add_argument("dump", type=Path, nargs="?")
    dump_input.add_argument("--blob", help="Replay a dump by its archived SHA-256")
    crosscheck.add_argument("--archive-only", action="store_true")
    work_queue = commands.add_parser(
        "queue", parents=[shared], help="Show the work queue, or requeue waiting units"
    )
    work_queue.add_argument("action", nargs="?", choices=("requeue",))
    work_queue.add_argument(
        "--queue-state",
        choices=("ready", "leased", "waiting_input", "quarantined"),
        help="list the units in this state (default: quarantined)",
    )
    work_queue.add_argument("--json", action="store_true")
    requeued = work_queue.add_mutually_exclusive_group()
    requeued.add_argument(
        "--error-class", help="requeue: every unit whose last failure is this class"
    )
    requeued.add_argument("--unit", metavar="STAGE/KIND/ID", help="requeue: one unit")
    work_queue.add_argument("--stage", choices=("parse", "project", "link"))
    work_queue.add_argument("--kind")
    work_queue.add_argument("--by", help="requeue: who asks, the operator and session")
    partitions = commands.add_parser(
        "partitions",
        parents=[shared],
        help="Build, list or show partition artifacts, stage 1 of a partitioned release",
    )
    partitions.add_argument("action", nargs="?", choices=("build", "list", "show"))
    partitions.add_argument("partition", nargs="?", help="show: the partition name")
    partitions.add_argument(
        "--only", metavar="PARTITION", help="build: one partition, or event/<id> by member"
    )
    partitions.add_argument("--partition-state", choices=("built", "withheld"))
    partitions.add_argument(
        "--withheld",
        action="store_true",
        help="WITH no AS (action AS %(the)s)",
    )
    storage = commands.add_parser(
        "storage",
        parents=[shared],
        help=(
            "Plan or apply the one-time move of derivation output and old bodies into packs, "
            "restore one packed body, or put back lost objects from local backup sets (phase 4)"
        ),
    )
    storage.add_argument("action", choices=("plan", "apply", "restore-body", "recover-objects"))
    storage.add_argument(
        "target",
        nargs="?",
        help="apply: the plan digest `storage plan` printed; restore-body: a generation id",
    )
    checker = commands.add_parser(
        "backup-check-serve", help="Run the separate owner job that restores and audits each backup"
    )
    checker.add_argument("--socket", type=Path, required=True)
    checker.add_argument("--root", type=Path, required=True)
    sample = commands.add_parser(
        "sample-sqlite37",
        help="Create a bounded frozen import sample without changing its SQLite source",
    )
    sample.add_argument("source", type=Path)
    sample.add_argument("target", type=Path)
    sample.add_argument("--unit-limit", type=int, default=2500)
    sample.add_argument(
        "--event-id",
        action="append",
        default=[],
        help="Include this real event and its complete source closure; repeat for several events",
    )
    sample.add_argument(
        "--without-derivation-history",
        action="store_true",
        help="Select source and canonical evidence only, excluding old transform anchors with unbounded legacy dependency groups",
    )
    sample.add_argument("--max-database-bytes", type=int, default=1 << 30)
    sample.add_argument("--max-file-bytes", type=int, default=2 << 30)
    sample.add_argument("--timeout-seconds", type=float, default=540)
    importer = commands.add_parser(
        "import-sqlite37",
        parents=[shared],
        help="Audit and import a frozen SQLite 37 checkpoint into a fresh owner-provisioned database",
    )
    importer.add_argument("source", type=Path)
    importer.add_argument("--sha256")
    importer.add_argument("--receipt", type=Path)
    importer.add_argument("--environment", choices=("dev", "dryrun", "production"), default="dev")
    inspection = commands.add_parser(
        "inspect-import", help="Read a fully loaded import target without resuming it"
    )
    inspection.add_argument("receipt", type=Path)
    inspection.add_argument("--receipt-sha256", required=True)
    inspection.add_argument("--source-sha256", required=True)
    inspection.add_argument("--database", required=True)
    inspection.add_argument("--database-oid", type=int, required=True)
    inspection.add_argument("--database-id")
    inspection.add_argument("--environment", choices=("dev", "dryrun", "production"), required=True)
    unpacker = commands.add_parser(
        "unpack-sqlite37", help="Verify and unpack a frozen legacy backup without a database"
    )
    unpacker.add_argument("--from", dest="source", type=Path, required=True)
    unpacker.add_argument("--set-id", required=True)
    unpacker.add_argument("--manifest-sha256", required=True)
    unpacker.add_argument(
        "--supplemental-inputs",
        type=Path,
        help="Verify separate immutable legacy code bundles before checking file closure",
    )
    unpacker.add_argument(
        "--keep-failed",
        action="store_true",
        help="Preserve a fenced validation workspace on failure",
    )
    unpacker.add_argument("target", type=Path)
    migration = commands.add_parser(
        "migrate",
        parents=[shared],
        help="Apply pending Postgres migrations with the explicit owner credential",
    )
    migration.add_argument("--environment", choices=("dev", "dryrun", "production"))
    verify = commands.add_parser(
        "verify-derivations",
        parents=[shared],
        help="Re-derive this week's sample of current units, roll it back and compare output",
    )
    verify.add_argument(
        "--sample", type=float, default=0.01, help="share of each kind's units (at least one)"
    )
    verify.add_argument("--kinds", default="link,year", help="comma-separated: link, year")
    verify.add_argument(
        "--checkpoint", type=Path, help="Frozen checkpoint to verify on scratch copies"
    )
    verify.add_argument("--processes", type=int, default=1)
    verify.add_argument(
        "--scopes", help="Comma-separated audit scopes; omitted verifies the whole graph"
    )
    verify.add_argument("--receipt", type=Path, help="Write a graph verification receipt")
    profile = commands.add_parser(
        "profile-input-acceptance",
        parents=[shared],
        help="Measure normal input acceptance on one private copy and roll it back",
    )
    profile.add_argument("--checkpoint", type=Path, required=True)
    profile.add_argument("--receipt", type=Path, required=True)
    rekey = commands.add_parser(
        "rekey", parents=[shared], help="Re-key clean verified units without transforming"
    )
    rekey.add_argument("--receipt", type=Path, required=True)
    rekey.add_argument("--output", type=Path)
    rekey.add_argument("--batch-size", type=int, default=100)
    verify.add_argument(
        "--bumped-transforms", default="", help="Comma-separated transforms excluded from re-keying"
    )
    from swingset.dev.cli import register_arguments as register_dev_arguments

    register_dev_arguments(commands, shared)
    enums = commands.add_parser("enums")
    enums.add_argument("--write", action="store_true")
    backup = commands.add_parser("backup", parents=[shared])
    backup.add_argument("--local", action="store_true")
    backup.add_argument("--destination", type=Path)
    backup.add_argument(
        "--no-prune",
        action="store_true",
        help="Keep every local checkpoint instead of pruning timer checkpoints by policy",
    )
    backup.add_argument(
        "--remove-checkpoint",
        metavar="NAME",
        help="Remove one operator-named checkpoint by name and make no backup",
    )
    backup.add_argument(
        "--segmented",
        action="store_true",
        help="Write a segmented set (phase 4): --local keeps it in checkpoints/, "
        "--destination copies it to a directory, otherwise it goes to the archive",
    )
    restore = commands.add_parser("restore", parents=[shared])
    restore_input = restore.add_mutually_exclusive_group(required=True)
    restore_input.add_argument("--checkpoint", type=Path)
    restore_input.add_argument("--archive-commit")
    restore_input.add_argument(
        "--backup-set",
        metavar="SET_ID",
        help="A segmented set id, or 'latest'; read from --from, else the archive",
    )
    restore.add_argument(
        "--from",
        dest="set_source",
        type=Path,
        help="A directory with the set layout (sets/, segments/) for --backup-set",
    )
    restore.add_argument("--writer-stopped", action="store_true", required=True)
    restore.add_argument("--environment", choices=("dev", "dryrun", "production"), default="dev")
    restore.add_argument("--defer-activation", action="store_true")
    resume = commands.add_parser(
        "restore-resume", parents=[shared], help="Resume a checked restore in one bounded turn"
    )
    resume.add_argument("--seconds", type=float, default=540)
    resume.add_argument("--max-units", type=int, default=100_000)
    return root


def hub(connection: engine.Connection | None = None) -> Hub:
    from swingset.publish.huggingface import HuggingFaceHub

    token = os.environ.get("HF_TOKEN")
    if not token:
        raise ValueError("HF_TOKEN is required for publication or remote verification")
    mode: str | None
    if connection is not None:
        from swingset.state.environment import identity

        mode = identity(connection).environment
        if mode == "production" and os.environ.get("SWINGSET_REHEARSAL_POLICY"):
            raise ValueError("a production database cannot use a rehearsal policy")
    else:
        mode = os.environ.get("SWINGSET_ENV")
    if os.environ.get("SWINGSET_REHEARSAL_POLICY") or mode == "dryrun":
        from swingset.deploy.rehearsal import RehearsalHub

        if connection is not None:
            from swingset.state.rehearsal_write import Workload, active_workload

            scope = active_workload(connection)
            if isinstance(scope, Workload):
                return RehearsalHub(
                    token=token,
                    untimed_downloads=True,
                    download_network=scope.network,
                    download_authorization=scope.authorization,
                )
        return RehearsalHub(token=token)
    return HuggingFaceHub("skeswa/swingset", token=token)


def _set_transport(
    directory: Path | None, *, authorization_connection: engine.Connection | None = None
) -> Any:
    """Where `restore --backup-set` reads: a directory, else the private archive."""
    from swingset.backup.transport import LocalDirectoryTransport

    if directory is not None:
        return LocalDirectoryTransport(directory)
    from swingset.backup.r2 import configured

    if authorization_connection is not None:
        return configured(None, read_only=True, authorization_connection=authorization_connection)
    return configured(None, read_only=True)


def _segmented_backup(args: argparse.Namespace, *, workload: "Workload | None" = None) -> int:
    """`backup --segmented`: a set under the shared state lock while loops run.

    It opens as the loop `backup`, so it never runs beside another backup and
    waits, up to --lock-timeout, only for an exclusive writer to finish.
    """
    from swingset.backup.segments import LOCAL_TRANSPORT, create_set
    from swingset.backup.transport import (
        REMOTE_KEPT,
        LocalDirectoryTransport,
    )
    from swingset.state.db import open_for_loop
    from swingset.versions import versions

    if args.local and args.destination is not None:
        raise ValueError("--local keeps the set in checkpoints/; --destination copies it elsewhere")
    transport: Any
    if args.destination is not None:
        transport = LocalDirectoryTransport(args.destination, keep=REMOTE_KEPT)
    elif args.local:
        transport = LocalDirectoryTransport(args.state / "checkpoints", name=LOCAL_TRANSPORT)
    else:
        transport = None
    clock = SystemClock()
    started = time.monotonic()
    while True:
        try:
            if workload is None:
                database = open_for_loop(args.state, "backup", clock=clock)
            else:
                database = open_for_loop(args.state, "backup", clock=clock, workload=workload)
            break
        except DatabaseLockedError:
            if workload is not None or time.monotonic() - started >= args.lock_timeout:
                raise
            time.sleep(min(5.0, max(args.lock_timeout, 0.1)))
    with database:
        if transport is None:
            from swingset.backup.r2 import configured

            transport = configured(database.connection)
        result = create_set(
            database,
            transport,
            now=clock.now(),
            versions=versions(),
            prune=not args.no_prune,
        )
    log("backup-set", **{key: result[key] for key in ("set_id", "items", "new_items", "transport")})
    print(json.dumps(result, indent=2, default=str))
    return 0


def _checkpoint_policy(retention: RetentionConfig) -> "PrunePolicy":
    """The checkpoint knobs of the `[retention]` table, as the pruner wants them."""
    from swingset.backup.pruning import PrunePolicy

    return PrunePolicy(
        keep_recent=retention.checkpoint_keep_recent,
        max_age_seconds=retention.checkpoint_max_age,
        incomplete_max_age_seconds=retention.checkpoint_incomplete_max_age,
    )


def _prune_checkpoints(state: Path, created: Path, retention: RetentionConfig) -> None:
    """Remove the local checkpoints policy no longer needs, never the new one.

    `state/checkpoints` is outside the checkpoint file closure and outside the
    retention walk, so a pruned directory is never a root and never a file a
    plan must keep. One plan is worked out, read once to refuse the one case
    that could remove this run's own checkpoint -- a `--destination` reusing a
    timer name older than the ones already there -- and then applied. Working
    it out twice would size every removable full state copy twice.

    Nothing here checks `RESTORE_PENDING`: `open_database` refuses to open a
    state directory with that marker, so a backup, and with it this prune,
    cannot run while a restore into this directory is pending. A restore into
    a *different* state directory that reads a checkpoint from this one leaves
    no mark here; rename that checkpoint before starting such a restore, since
    policy never removes an operator-named one.

    This is cleanup after a backup that already succeeded, so nothing here can
    fail the backup. A failure is logged and the command still reports what it
    did; the alternative is a unit that restarts on failure and writes a fresh
    full copy every minute while one old directory stays unremovable.
    """
    from swingset.backup.pruning import PruneError, plan_prune, remove_planned

    checkpoints = state / "checkpoints"
    try:
        policy = _checkpoint_policy(retention)
        fresh = created.resolve()
        plan = plan_prune(checkpoints, now=time.time(), policy=policy)
        if any(entry.path.resolve() == fresh for entry in plan.remove):
            log(
                "checkpoint-prune-skipped",
                checkpoint=str(created),
                reason="policy named this run's own checkpoint",
            )
            return
        plan = remove_planned(checkpoints, plan)
    except PruneError as exc:
        log(
            "checkpoint-prune-failed",
            message=str(exc),
            removed=[entry.path.name for entry in exc.removed],
        )
        return
    except (OSError, ValueError, RuntimeError) as exc:
        log("checkpoint-prune-failed", message=f"{type(exc).__name__}: {exc}", removed=[])
        return
    log(
        "checkpoints-pruned",
        removed=[
            {"name": entry.path.name, "reason": entry.reason, "bytes": entry.bytes}
            for entry in plan.remove
        ],
        kept=[{"name": entry.path.name, "reason": entry.reason} for entry in plan.keep],
        reclaimed_bytes=plan.reclaimable_bytes,
    )


#: A local checkpoint that fails verification is renamed with this prefix. The
#: name is outside the timer's namespace, so pruning, `[backup-stale]` and an
#: operator never count it as the newest good copy, and retention policy never
#: removes it; nix/watchdog.py reports it as `[backup-failed]` until it is
#: removed. Only the newest failed copy is kept (D-0203).
FAILED_CHECKPOINT_PREFIX = "failed-"


def _verify_local_checkpoint(created: Path) -> str | None:
    """Why the new checkpoint is not safe to keep alone, or None.

    A local backup has no upload to prove its copy, and pruning after it can
    leave that copy as the only one (D-0203). So the whole copy is read back
    as a restore would read it: closure, every file hash, the schema, foreign
    keys and the referenced history closure. The owner job separately proves
    restoration into a fresh database before the checkpoint is complete. Any exception is a
    verdict, not a crash: a malformed manifest can raise TypeError, and the
    copy must still leave the timer namespace.
    """
    from swingset.backup.checkpoint import verify_checkpoint
    from swingset.state.db import SCHEMA_VERSION

    started = time.monotonic()
    problem: str | None = None
    try:
        verify_checkpoint(created, maximum_schema_version=SCHEMA_VERSION, quick=True)
    except Exception as exc:
        problem = f"{type(exc).__name__}: {exc}"
    log(
        "checkpoint-verify",
        checkpoint=str(created),
        ok=problem is None,
        seconds=round(time.monotonic() - started, 3),
    )
    return problem


@dataclass(frozen=True)
class ReadBack:
    """A local checkpoint `_mutate` wrote, to verify once the writer lock is released."""

    checkpoint: Path
    retention: RetentionConfig
    run_id: str


def _verify_then_prune(state: Path, read_back: ReadBack) -> None:
    """Verify a local checkpoint, then prune older ones under the writer lock.

    The read-back runs after the backup released `state.lock`: the copy is an
    independent file, so loop ticks need not wait the minutes it takes. The prune
    takes the lock again, since a tick may be reading an older checkpoint to
    recover a file. A copy that fails is renamed out of the timer namespace
    first, so nothing after it can leave it under a timer name. Then, only in
    `state/checkpoints`, any older failed copy is removed so a repeated
    failure cannot fill the disk a full copy a day; a removal that fails is
    logged, not raised. The run's record is rewritten as failed and the
    backup fails; no good checkpoint is removed. The path is printed only
    once the copy has passed.
    """
    import shutil

    from swingset.backup.pruning import TIMER_NAME
    from swingset.build.files import fsync_dir

    created = read_back.checkpoint
    problem = _verify_local_checkpoint(created)
    if problem is None:
        print(created)
        with open_database(state, lock_timeout=None):
            _prune_checkpoints(state, created, read_back.retention)
        return
    failed = created.with_name(FAILED_CHECKPOINT_PREFIX + created.name)
    os.replace(created, failed)
    fsync_dir(failed.parent)
    removed: list[str] = []
    # Only the timer's directory: a --destination elsewhere is the operator's.
    if failed.parent.resolve() == (state / "checkpoints").resolve():
        # Only a name this code gives: an operator's directory never matches.
        older = sorted(
            path
            for path in failed.parent.iterdir()
            if path.name != failed.name
            and path.name.startswith(FAILED_CHECKPOINT_PREFIX)
            and TIMER_NAME.match(path.name.removeprefix(FAILED_CHECKPOINT_PREFIX))
            and path.is_dir()
            and not path.is_symlink()
        )
        for path in older:
            try:
                shutil.rmtree(path)
            except OSError as exc:
                log(
                    "failed-checkpoint-removal-failed",
                    checkpoint=str(path),
                    message=f"{type(exc).__name__}: {exc}",
                )
            else:
                removed.append(path.name)
    log(
        "checkpoint-prune-skipped",
        checkpoint=str(failed),
        reason="verification failed",
        detail=problem,
        removed_failed=removed,
    )
    error = (
        f"checkpoint {created.name} failed verification and was renamed {failed.name}: {problem}"
    )
    # The run record was written as a success before the read-back; make it
    # agree with the exit code.
    with open_database(state, lock_timeout=None) as database:
        _write_failed_run(database, read_back.run_id, "backup", error)
    raise RuntimeError(error)


HOLD_OVERDUE_SECONDS = 48 * 3600


def describe_hold(path: Path, *, now: float) -> dict[str, Any]:
    """The maintenance hold: whether it exists, how old it is, and what it says.

    The marker holds ``who``, ``why`` and ``review-by`` lines. A hold is a
    runtime interlock for one named review, so one older than 48 hours is
    reported as overdue (D-0176).
    """
    if not path.is_file():
        return {"present": False}
    text = path.read_text(errors="replace").strip()
    age = max(0.0, now - path.stat().st_mtime)
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() in {"who", "why", "review-by"}:
            fields[key.strip()] = value.strip()
    return {
        "present": True,
        "age_hours": round(age / 3600, 1),
        "overdue": age > HOLD_OVERDUE_SECONDS,
        "text": text,
        **fields,
    }


def doctor(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "source_event", None) and not getattr(args, "source", None):
        raise ValueError("--source-event requires --source")
    config = load_config(args.config)
    result: dict[str, Any] = {
        "version": __version__,
        "hosts": {name: asdict(value) for name, value in config.hosts.items()},
        "sources": {name: asdict(value) for name, value in config.sources.items()},
        "restore_pending": (args.state / "RESTORE_PENDING").exists(),
    }
    from swingset.backup.pruning import describe as describe_checkpoints

    # The pruner in report mode: every local checkpoint, its size, and whether
    # the next backup would prune it. Nothing is removed here, so a stale
    # operator-named checkpoint is visible before anyone has to go looking.
    result["checkpoints"] = [
        asdict(entry)
        for entry in describe_checkpoints(
            args.state / "checkpoints",
            now=time.time(),
            policy=_checkpoint_policy(config.retention),
        )
    ]
    result["operator_hold"] = describe_hold(args.state / "operator-hold", now=time.time())
    if not (args.state / "database.json").exists() and not (
        os.environ.get("SWINGSET_DATABASE_URL") or os.environ.get("DATABASE_URL")
    ):
        result["schema_version"] = 0
        return result
    with open_database(
        args.state, lock=False, read_only=True, allow_restore_pending=True
    ) as database:
        with database.transaction(immediate=False) as conn:
            result["schema_version"] = database.schema_version
            from swingset.state.requirement_report import inventory
            from swingset.state.verification import verification_summary

            now = SystemClock().now()
            from swingset.schedule.fairness import report as scheduling_report
            from swingset.state.controls import status as control_status

            result["scheduler"] = scheduling_report(conn, config, now=now)
            from swingset.fetch.archive import Archive
            from swingset.schedule.event_report import report as event_report

            result["event_inventory"] = event_report(
                conn,
                Archive(args.state),
                now=now,
                source=getattr(args, "source", None),
                source_ref=getattr(args, "source_event", None),
                operator_hold=(args.state / "operator-hold").is_file(),
                config=config,
            )
            from swingset.state.publication_report import publication_report

            result["publication"] = publication_report(conn, args.state, now)

            result["requirements"] = inventory(
                conn,
                now,
                source=getattr(args, "source", None),
                kind=getattr(args, "kind", None),
                requirement_id=getattr(args, "requirement", None),
            )
            result["pending_work_basis"] = (
                "queue hints; authoritative unfinished counts are requirements.derivation.pending"
                if database.schema_version >= 14
                else "legacy offline work queue"
            )
            from swingset.state.control_scopes import for_unit as unit_scope

            result["controls"] = result["requirements"].get("controls") or control_status(
                conn, now=now, unit_scope=unit_scope
            )
            if conn.execute(
                "SELECT 1 AS _value_0 FROM pg_catalog.pg_class WHERE relname = 'registry_verifications' AND (PG_TABLE_IS_VISIBLE(oid) AND NOT relnamespace IN (CAST('pg_catalog' AS REGNAMESPACE), CAST('information_schema' AS REGNAMESPACE)))"
            ).fetchone():
                result["registry_verification"] = verification_summary(conn, now)
            if conn.execute(
                "SELECT 1 AS _value_0 FROM pg_catalog.pg_class WHERE relname = 'admission_policies' AND (PG_TABLE_IS_VISIBLE(oid) AND NOT relnamespace IN (CAST('pg_catalog' AS REGNAMESPACE), CAST('information_schema' AS REGNAMESPACE)))"
            ).fetchone():
                from swingset.admission.support import admission_summary

                result["admission"] = admission_summary(conn)
            if conn.execute(
                "SELECT 1 AS _value_0 FROM pg_catalog.pg_class WHERE relname = 'identity_decisions' AND (PG_TABLE_IS_VISIBLE(oid) AND NOT relnamespace IN (CAST('pg_catalog' AS REGNAMESPACE), CAST('information_schema' AS REGNAMESPACE)))"
            ).fetchone():
                from swingset.state.identity_journal import token

                result["identity_journal"] = {
                    **asdict(token(conn)),
                    "decisions": conn.execute(
                        "SELECT COUNT(*) AS _value_0 FROM identity_decisions"
                    ).fetchone()[0],
                    "pending_reference_migrations": conn.execute(
                        "SELECT COUNT(*) AS _value_0 FROM identity_reference_migrations WHERE status <> 'approved' AND NOT migration_id IN (SELECT supersedes FROM identity_reference_migrations WHERE NOT supersedes IS NULL)"
                    ).fetchone()[0],
                    "resolution_states": {
                        str(row[0]): int(row[1])
                        for row in conn.execute(
                            "SELECT state, COUNT(*) AS _value_1 FROM identity_link_resolutions GROUP BY state"
                        )
                    },
                }
            for label, query in {
                "registry_cursors": "SELECT name, value FROM cursors WHERE name ILIKE 'registry_%' ORDER BY name NULLS FIRST",
                "operator_pauses": (
                    "SELECT operator_pauses.scope_kind, operator_pauses.scope_id, operator_pauses.until_at, "
                    "operator_pauses.reason, operator_pauses.pause_id, operator_pauses.actor, "
                    "operator_pauses.control_revision, operator_pauses.created_at FROM operator_pauses"
                ),
                "host_pauses": "SELECT host, paused_until, pause_reason, pause_streak FROM hosts WHERE NOT paused_until IS NULL",
                "budgets": (
                    "SELECT host_budget.host, host_budget.day, host_budget.requests, host_budget.bytes FROM "
                    "host_budget ORDER BY day DESC NULLS LAST, host NULLS FIRST"
                ),
                "watches": "SELECT source, state, COUNT(*) AS count FROM watches GROUP BY source, state",
                "pending_work": "SELECT stage, COUNT(*) AS count FROM pending_work GROUP BY stage",
                "link_statuses": "SELECT status, COUNT(*) AS count FROM identity_links GROUP BY status",
                "last_run": (
                    "SELECT runs.run_id, runs.started_at, runs.finished_at, runs.dry_run, runs.summary_json, "
                    "runs.loop FROM runs ORDER BY started_at DESC NULLS LAST LIMIT 1"
                ),
                "last_success_by_source": (
                    "SELECT w.source, MAX(s.parsed_at) AS last_success FROM snapshots AS s JOIN watches AS w "
                    "USING (watch_id) WHERE s.parse_status = 'ok' GROUP BY w.source"
                ),
                "last_backup": "SELECT key, value FROM meta WHERE key ILIKE 'last_backup%'",
            }.items():
                result[label] = [dict(row) for row in conn.execute(query)]
            if conn.execute(
                "SELECT 1 AS _value_0 FROM pg_catalog.pg_class WHERE relname = 'derivation_payload_removal_authority' AND (PG_TABLE_IS_VISIBLE(oid) AND NOT relnamespace IN (CAST('pg_catalog' AS REGNAMESPACE), CAST('information_schema' AS REGNAMESPACE)))"
            ).fetchone():
                # Anything here means a writer left the derivation payload delete
                # gate open. A grant cannot commit with foreign keys on, so the
                # list is empty unless something wrote one with them off.
                result["derivation_payload_removal_grants"] = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT reason, granted_at FROM derivation_payload_removal_authority"
                    )
                ]
            if not getattr(args, "retention", False):
                from swingset.state.retention import usage

                # The plan walk holds the whole graph: 13 GB and 13 minutes on
                # the 35 GB copy, past the 8 GB worker. Doctor and the daily
                # summary report the file's bytes; `--retention` walks.
                result["retention"] = {
                    "usage": usage(conn, args.state),
                    "over_size_cap": int(
                        conn.execute("SELECT pg_database_size(current_database())").fetchone()[0]
                    )
                    > config.retention.max_database_bytes,
                    "walk": "skipped; pass --retention (gc --plan's walk)",
                }
            elif conn.execute(
                "SELECT 1 AS _value_0 FROM pg_catalog.pg_class WHERE relname = 'derivation_generations' AND (PG_TABLE_IS_VISIBLE(oid) AND NOT relnamespace IN (CAST('pg_catalog' AS REGNAMESPACE), CAST('information_schema' AS REGNAMESPACE)))"
            ).fetchone():
                from swingset.state.retention import report as retention_report

                # The planner in report mode: the same walk, nothing written.
                # The walk needs derivation history and nothing newer: it runs
                # before interning too, and says so with `payloads_interned`.
                result["retention"] = retention_report(
                    conn,
                    args.state,
                    max_database_bytes=config.retention.max_database_bytes,
                    recent_window=config.retention.recent_window,
                    collect_older_than=config.retention.collect_older_than,
                    detail_limit=200 if getattr(args, "json", False) else 20,
                )
            from swingset.state import guards

            # Why fetches are held, by reason, and the rows still seen after
            # their expiry (D-0219).
            result["guards"] = guards.report(conn, now=now)
            result["open_findings"] = conn.execute(
                "SELECT COUNT(*) AS _value_0 FROM findings WHERE closed_at IS NULL"
            ).fetchone()[0]
            result["review_queue_size"] = (
                result["open_findings"]
                + conn.execute(
                    "SELECT (SELECT COUNT(*) AS _value_0 FROM identity_links WHERE status = 'ambiguous') + (SELECT COUNT(*) AS _value_0 FROM contests WHERE parse_status = 'unsupported') + (SELECT COUNT(*) AS _value_0 FROM source_events AS e LEFT JOIN source_event_map AS m ON m.source = e.source AND m.source_ref = e.source_ref WHERE m.event_id IS NULL) AS _value_0"
                ).fetchone()[0]
            )
    from swingset.publish.service import pending_candidates

    result["pending_candidates"] = [path.name for path in pending_candidates(args.state)]
    if (args.state / "baseline").is_symlink():
        result["last_publication"] = json.loads((args.state / "baseline/PUBLISHED").read_bytes())
    from swingset.schedule.release_steps import baseline_commit

    result["last_publish"] = baseline_commit(args.state)
    return result


def daily_summary(result: dict[str, Any]) -> None:
    now = SystemClock().now()
    paused = [
        row
        for row in result.get("host_pauses", [])
        if datetime.fromisoformat(row["paused_until"]) > now
    ]
    for row in paused:
        log("host-paused", **row)
    log(
        "summary",
        paused_hosts=paused,
        operator_pauses=result.get("operator_pauses", []),
        controls=result.get("controls"),
        scheduler=result.get("scheduler"),
        event_inventory=result.get("event_inventory"),
        watches=result.get("watches", []),
        links=result.get("link_statuses", []),
        review_queue_size=result.get("review_queue_size", 0),
        budgets=[row for row in result.get("budgets", []) if row["day"] == now.date().isoformat()],
        last_publish=result.get("last_publish"),
        publication=result.get("publication"),
        last_backup=result.get("last_backup", []),
        checkpoints=result.get("checkpoints", []),
        pending_work=result.get("pending_work", []),
        pending_work_basis=result.get("pending_work_basis"),
        retention=result.get("retention"),
        restore_pending=result["restore_pending"],
        requirements=result.get("requirements"),
        registry_verification=result.get("registry_verification"),
        registry_cursors=result.get("registry_cursors"),
        derivation_payload_removal_grants=result.get("derivation_payload_removal_grants", []),
        guards=result.get("guards"),
    )


def _finish_failed_manual_run(
    database: Database, command: str, error: Exception, previous_unfinished: set[str]
) -> None:
    """Close the current command's run after an exception without masking it."""
    row = database.connection.execute(
        "SELECT run_id FROM runs WHERE finished_at IS NULL ORDER BY started_at DESC NULLS LAST"
    ).fetchone()
    if row is None or str(row[0]) in previous_unfinished:
        return
    _write_failed_run(database, str(row[0]), command, f"{type(error).__name__}: {error}")


def _write_failed_run(database: Database, run_id: str, command: str, error: str) -> None:
    """Record a run as failed with `error`, keeping any summary it already has."""
    row = database.connection.execute(
        "SELECT summary_json FROM runs WHERE run_id = %s", (run_id,)
    ).fetchone()
    completed: dict[str, Any] = (
        json.loads(row[0])
        if row is not None and row[0]
        else {"run_id": run_id, "command": command, "stopped": False}
    )
    finished_at = SystemClock().now().isoformat()
    completed.update(finished_at=finished_at, failed=True, error=error)
    from swingset.fetch.archive import canonical, durable_write

    durable_write(database.state_dir / "runs" / f"{run_id}.json", canonical(completed))
    with database.transaction() as conn:
        conn.execute(
            "UPDATE runs SET finished_at = %s, summary_json = %s WHERE run_id = %s",
            (finished_at, json.dumps(completed, sort_keys=True), run_id),
        )


def _loop(args: argparse.Namespace, stopped: list[bool]) -> int:
    """One loop tick; exit 1 when it failed. A busy lock escapes as a skip."""
    from swingset.loops import acquire, derive, maintain, plan, release
    from swingset.loops.runtime import Tick, note_stop, tick

    body = {
        "acquire": acquire.run,
        "plan": plan.run,
        "derive": derive.run,
        "release": release.run,
        "maintain": maintain.run,
    }[args.command]
    # Only release publishes, and only with --publish.
    dry_run = getattr(args, "dry_run", True)
    workload = getattr(args, "rehearsal_workload", None)
    current: Tick
    transport = None
    if os.environ.get("SWINGSET_ENV") == "dryrun":
        from swingset.deploy.rehearsal import RehearsalTransport

        transport = RehearsalTransport()
    with tick(
        args.command,
        state=args.state,
        config_dir=args.config,
        overrides_dir=args.overrides,
        clock=SystemClock(),
        budget=args.budget,
        should_stop=lambda: stopped[0],
        timer=args.timer,
        transport=transport,
        hub=None if dry_run or workload is not None else hub(),
        dry_run=dry_run,
        **({"workload": workload} if workload is not None else {}),
    ) as current:
        if not dry_run and workload is not None:
            current.hub = hub(current.database.connection)

        def requested(_signum: int, _frame: object) -> None:
            # A stop someone asked for is noted on disk, so a kill after the
            # stop timeout is not counted as the running unit's death; a
            # start timeout's is (`note_stop`).
            stopped[0] = True
            note_stop(current)
            if current.elapsed_waived:
                raise InterruptedError("operator stopped the rehearsal loop")

        previous = signal.signal(signal.SIGTERM, requested)
        try:
            if stopped[0]:
                requested(signal.SIGTERM, None)
            body(current)
        finally:
            signal.signal(signal.SIGTERM, previous)
    return int(bool(current.record and current.record["failed"]))


def _mutate(
    args: argparse.Namespace,
    database: Database,
    stopped: list[bool],
    read_back: list[ReadBack],
) -> int:
    """Run one locked command; a local backup appends its deferred read-back."""
    from swingset.fetch.archive import Archive
    from swingset.schedule.release_steps import build
    from swingset.state.inputs import accept, capture
    from swingset.state.work import WorkUnit, enqueue, next_work
    from swingset.versions import versions

    clock = SystemClock()
    command = args.command
    from swingset.state import queue
    from swingset.state.attempts import recover_interrupted
    from swingset.state.controls import recover_admissions

    # This process holds the exclusive lock, so every lease (D-0216) and every
    # active admission belongs to a dead process: a dead publication turns
    # uncertain before any write meets its fence (D-0239).
    with database.transaction() as conn:
        recover_admissions(conn, now=clock.now())
        recover_interrupted(database, now=clock.now())
        queue.release_all(conn, clock.now())
    bundle = capture(args.config, args.overrides, args.state, versions())
    accept(database, bundle, clock)
    run_id = database.start_run(clock.now(), dry_run=command != "publish")
    from swingset.backup.recovery import local_recovery
    from swingset.state.db import SCHEMA_VERSION

    archive = Archive(
        args.state,
        recovery=local_recovery(args.state, maximum_schema_version=SCHEMA_VERSION),
    )
    command_failed = False
    held_units: dict[WorkUnit, list[dict[str, Any]]] = {}
    held_operations: list[dict[str, Any]] = []
    if command == "sweep":
        from swingset.schedule.registry import seed_sweep

        seed_sweep(database, args.start)
    elif command == "reparse":
        clauses = []
        values = []
        if args.kind:
            clauses.append("w.parser=%s")
            values.append(args.kind)
        if args.since:
            clauses.append("s.fetched_at>=%s")
            values.append(datetime.fromisoformat(args.since).isoformat())
        query = "SELECT s.snapshot_id FROM snapshots AS s JOIN watches AS w USING (watch_id)"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        from swingset.state.attempts import latest_attempt, request_retry

        with database.transaction() as conn:
            for row in conn.execute(query, values):
                reparse_unit = WorkUnit("parse", "snapshot", str(row[0]))
                enqueue(conn, (reparse_unit,), enqueued_at=clock.now().isoformat())
                prior = latest_attempt(conn, reparse_unit)
                if prior is not None and prior["outcome"] not in {"running", "succeeded"}:
                    request_retry(
                        conn, reparse_unit, now=clock.now(), reason_code="operator_reparse"
                    )
    elif command == "fetch-one":
        from swingset.fetch.client import FetchClient
        from swingset.schedule.watches import refresh_policy, upsert_watch
        from swingset.sources import get_page_kind
        from swingset.sources.base import WatchSpec

        page = get_page_kind(args.kind)
        source = args.kind.split(".")[0]
        form = tuple(tuple(part.split("=", 1)) for part in args.form)
        if any(len(pair) != 2 for pair in form):
            raise ValueError("--form requires KEY=VALUE")
        pairs = tuple((pair[0], pair[1]) for pair in form)
        ref = args.source_ref
        if source == "wsdc_registry" and ref is None:
            ref = "wsdc:" + dict(pairs).get("num", "")
        spec = WatchSpec(
            "",
            source,
            {
                "wsdc_calendar.events": "index",
                "wsdc_registry.dancer": "dancer",
                "eepro.index": "index",
                "eepro.autoindex": "autoindex",
                "eepro.round": "round",
                "scoringdance.sitemap": "index",
                "scoringdance.recent": "index",
                "scoringdance.event": "event",
                "scoringdance.round": "round",
                "wdr.rounds": "event",
                "wdr.awards": "json",
            }[args.kind],
            "POST" if pairs else "GET",
            args.url,
            args.kind,
            pairs or None,
            ref,
        )
        with database.transaction() as conn:
            upsert_watch(conn, spec, clock.now())
        client = FetchClient(
            database.connection, bundle.config, clock, archive, should_stop=lambda: stopped[0]
        )
        try:
            result = client.fetch(spec.watch_id, page, run_id)
        finally:
            client.close()
        if result.skipped:
            raise ValueError(f"fetch skipped: {result.skipped}")
        with database.transaction() as conn:
            refresh_policy(
                conn,
                bundle.config,
                spec.watch_id,
                clock.now(),
                outcome=result.classification.outcome,
            )
            if spec.source == "wsdc_registry":
                from swingset.schedule.registry import advance_sweep

                advance_sweep(database, now=clock.now())
        from swingset.fetch.classify import Outcome

        if result.classification.outcome in {
            Outcome.BLOCKED,
            Outcome.INVALID,
            Outcome.THROTTLED,
            Outcome.SERVER_ERROR,
            Outcome.REDIRECT,
        }:
            raise RuntimeError(
                f"fetch failed with classification {result.classification.outcome.value}"
            )
        print(json.dumps(asdict(result), default=str))
    elif command == "registry-crosscheck":
        from swingset.schedule.registry import (
            archive_crosscheck_dump,
            crosscheck,
            replay_crosscheck,
        )

        if args.archive_only:
            if args.blob:
                raise ValueError("--archive-only requires a dump path, not --blob")
            print(archive_crosscheck_dump(database, args.dump, archive, clock.now(), run_id))
        else:
            from uuid import uuid4

            from swingset.state.control_scopes import for_unit
            from swingset.state.controls import ControlPaused, operation

            try:
                with operation(
                    database,
                    action_id="crosscheck_" + uuid4().hex,
                    action_kind="registry_crosscheck",
                    scope=for_unit(database.connection, WorkUnit("project", "inventory", "all")),
                    clock=clock,
                    run_id=run_id,
                ):
                    if args.blob:
                        print(replay_crosscheck(database, args.blob, archive, clock.now(), run_id))
                    else:
                        print(crosscheck(database, args.dump, archive, clock.now(), run_id))
            except ControlPaused as exc:
                held_operations.append({"action": "registry_crosscheck", "pauses": exc.pauses})
                log("operation-held", **held_operations[-1])
    elif command == "discover":
        from swingset.schedule.discover import discover

        print(discover(database, bundle, clock.now()))
    elif command in ("parse", "project", "link"):
        from collections import Counter

        from swingset.schedule.derive import derive_one
        from swingset.state.control_scopes import for_unit
        from swingset.state.controls import matching_pauses
        from swingset.state.derivation_query import read_snapshot

        attempts: Counter[str] = Counter()
        failures: Counter[str] = Counter()
        attempted: set[WorkUnit] = set()

        def allowed(unit: WorkUnit) -> bool:
            pauses = matching_pauses(
                database.connection, for_unit(database.connection, unit), now=clock.now()
            )
            if pauses:
                held_units[unit] = pauses
            else:
                held_units.pop(unit, None)
            return not pauses

        with queue.owning("cli", run_id, exclusive=True):
            while not stopped[0]:
                with read_snapshot(database.connection):
                    unit = next_work(
                        database.connection,
                        command,
                        now=clock.now(),
                        exclude=attempted,
                        allowed=allowed,
                    )
                if unit is None:
                    break
                attempted.add(unit)
                derived = derive_one(database, archive, unit, bundle, clock, run_id)
                if derived.reason == "lease_busy":
                    log("unit-skipped", unit=asdict(unit), reason=derived.reason)
                    continue
                if derived.source is not None and not derived.waiting_repeat:
                    attempts[derived.source] += 1
                    failures[derived.source] += int(derived.failed)
                elif derived.failed:
                    command_failed = True
                if derived.reason == "operator_pause":
                    allowed(unit)
                if derived.source == "wsdc_registry" and not derived.failed:
                    from swingset.schedule.registry import advance_sweep

                    with database.transaction():
                        advance_sweep(database, now=clock.now())
        if held_units:
            log(
                "derivation-held",
                command=command,
                units=[
                    {**asdict(unit), "pauses": pauses}
                    for unit, pauses in sorted(held_units.items())
                ],
            )
        if (
            command == "project"
            and not stopped[0]
            and next_work(database.connection, "parse") is None
            and next_work(database.connection, "project") is None
        ):
            from uuid import uuid4

            from swingset.schedule.registry import run_saved_crosscheck_if_due
            from swingset.state.controls import ControlPaused, operation

            if database.connection.execute(
                "SELECT 1 AS _value_0 FROM meta WHERE key = 'registry_crosscheck_due'"
            ).fetchone():
                try:
                    with operation(
                        database,
                        action_id="crosscheck_" + uuid4().hex,
                        action_kind="registry_crosscheck",
                        scope=for_unit(
                            database.connection, WorkUnit("project", "inventory", "all")
                        ),
                        clock=clock,
                        run_id=run_id,
                    ):
                        run_saved_crosscheck_if_due(database, archive, clock.now(), run_id)
                except ControlPaused as exc:
                    held_operations.append({"action": "registry_crosscheck", "pauses": exc.pauses})
                    log("operation-held", **held_operations[-1])
        command_failed = command_failed or any(
            failures[source] / count > 0.1 for source, count in attempts.items()
        )
    elif command in ("build", "publish"):
        from swingset.publish.service import publish, reconcile

        remote = hub(database.connection) if command == "publish" else None
        if remote:
            reconcile(args.state, remote, dry_run=False)
        from swingset.state.controls import ControlPaused

        # A revert is a correction built from a former published candidate.
        source = args.state / "candidates" / args.revert_to if args.revert_to else None
        correction_only = args.correction_only or source is not None
        try:
            candidate = build(
                database,
                bundle,
                clock,
                run_id,
                remote=remote,
                correction_only=correction_only,
                source=source,
            )
        except ControlPaused as exc:
            receipt = {
                "state": "held",
                "action": "correction_build" if correction_only else "build",
                "reason": "operator_pause",
                "pauses": exc.pauses,
            }
            held_operations.append(receipt)
            print(json.dumps(receipt, indent=2, default=str))
        else:
            if remote:
                print(
                    json.dumps(
                        asdict(publish(args.state, candidate.path, remote)), indent=2, default=str
                    )
                )
            else:
                print(candidate.path)
    elif command == "backup":
        from swingset.backup.checkpoint import create_checkpoint

        destination = args.destination or args.state / "checkpoints" / run_id
        checkpoint = create_checkpoint(
            args.state,
            database.connection,
            destination,
            schema_version=database.schema_version,
            versions=versions(),
            input_bundle_hash=bundle.digest,
        )
        if args.local:
            # A copy that will be read back is printed once it passes
            # (_verify_then_prune); --no-prune skips that read-back.
            if args.no_prune:
                print(checkpoint.path)
        else:
            from swingset.backup.archive import upload_checkpoint
            from swingset.backup.huggingface import HuggingFaceArchive

            token = os.environ.get("HF_TOKEN")
            if not token:
                raise ValueError(
                    "HF_TOKEN required to upload backup; --local creates a local checkpoint only"
                )
            from swingset.backup.checkpoint import verify_checkpoint

            verified = verify_checkpoint(
                checkpoint.path, maximum_schema_version=database.schema_version
            )
            from swingset.backup.check import check

            check(checkpoint.path / "database", manifest_sha256=verified["history_manifest_sha256"])
            sha = upload_checkpoint(
                checkpoint,
                HuggingFaceArchive("skeswa/swingset-archive", token=token),
                connection=database.connection,
            )
            with database.transaction() as conn:
                receipt_values = [("last_backup_at", clock.now().isoformat())]
                if sha is not None:
                    receipt_values.append(("last_backup_commit", sha))
                for key, value in receipt_values:
                    conn.execute(
                        (
                            "INSERT INTO meta (key, value) VALUES (%s, %s) ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                        ),
                        (key, value),
                    )
        # Only a checkpoint that was written, and uploaded when it had to be,
        # lets older ones go. A failure above raises before this line.
        if not args.no_prune:
            if args.local:
                # A local copy is read back before older ones may go, so a bad
                # copy never replaces the last good one. That runs after the
                # writer lock is released; see _verify_then_prune. An upload is
                # its own check.
                read_back.append(ReadBack(checkpoint.path, bundle.config.retention, run_id))
            else:
                _prune_checkpoints(args.state, checkpoint.path, bundle.config.retention)
    elif command == "gc":
        from swingset.state.retention import enforce_size_cap, plan, write_plan
        from swingset.state.retention_apply import apply_plan, reclaim

        policy = bundle.config.retention
        if args.candidates_only and not (args.plan or args.apply):
            raise ValueError("--candidates-only goes with --plan or --apply")
        if args.collect and (args.candidates_only or not (args.plan or args.apply)):
            raise ValueError("--collect goes with --plan or --apply, alone")
        if args.collect:
            from swingset.state import collector

            collected: dict[str, Any]
            if args.apply:
                collected = collector.apply(
                    database, plan_digest=args.apply, now=clock.now(), timeout=args.lock_timeout
                )
            else:
                collected = collector.plan(database, now=clock.now())
                collected = {
                    **collected,
                    "plan": str(collector.write_plan(args.state, collected)),
                    "next": [
                        f"gc --collect --apply {collected['digest']} removes what that plan "
                        "names, under both locks"
                    ],
                }
            print(json.dumps(collected, indent=2))
        elif args.candidates_only and args.plan:
            from swingset.state.retention import candidate_plan, equivalence_totals
            from swingset.state.retention_apply import eligibility

            pruning = candidate_plan(
                database.connection, args.state, collect_older_than=policy.collect_older_than
            )
            print(
                json.dumps(
                    {
                        "digest": pruning.digest,
                        "totals": pruning.content["totals"],
                        # What an apply now would remove; the rest wait out
                        # their age floor.
                        "eligibility": eligibility(pruning, now=clock.now()),
                        # Counted, not walked, so the worker can report
                        # D-0208's trigger; not part of the plan's digest.
                        "equivalences": equivalence_totals(database.connection),
                        "plan": str(write_plan(args.state, pruning)),
                        "next": [
                            f"gc --apply {pruning.digest} --candidates-only removes the "
                            "removable candidates that plan names, under both locks"
                        ],
                    },
                    indent=2,
                )
            )
        elif args.closures or args.collect_closures:
            from swingset.state import closure_collection

            closures: dict[str, Any]
            if args.collect_closures:
                closures = closure_collection.collect(
                    database,
                    plan_digest=args.collect_closures,
                    now=clock.now(),
                    timeout=args.lock_timeout,
                )
            else:
                proof_plan = closure_collection.plan(database.connection, args.state)
                closures = {
                    key: proof_plan[key]
                    for key in ("digest", "proofs", "proof_bytes", "kept_bytes")
                } | {
                    "collectable": len(proof_plan["collectable"]),
                    "collectable_bytes": proof_plan["collectable_bytes"],
                    "kept": proof_plan["kept"],
                    "next": f"gc --collect-closures {proof_plan['digest']}",
                }
            print(json.dumps(closures, indent=2))
        elif args.reclaim:
            print(
                json.dumps(reclaim(database, now=clock.now(), timeout=args.lock_timeout), indent=2)
            )
        elif args.apply:
            applied = apply_plan(
                database,
                plan_digest=args.apply,
                max_database_bytes=policy.max_database_bytes,
                recent_window=policy.recent_window,
                collect_older_than=policy.collect_older_than,
                now=clock.now(),
                timeout=args.lock_timeout,
                candidates_only=args.candidates_only,
            )
            print(json.dumps(applied, indent=2))
            waiting = applied.get("eligibility", {})
            if waiting.get("not_yet_eligible") and not waiting.get("eligible_now"):
                # Exit 0 with empty lists reads as success; say why nothing went.
                print(
                    f"gc --apply: the plan names {waiting['not_yet_eligible']} removable files"
                    " but none has passed its age floor yet; the earliest can go after"
                    f" {waiting['earliest_eligible_after']}. A copied or restored state"
                    " directory resets the floor.",
                    file=sys.stderr,
                )
        else:
            # Planning is also when the cap is noticed: an operator asking what
            # could go should be told the pipeline is already over its limit.
            cap = enforce_size_cap(
                args.state,
                max_database_bytes=policy.max_database_bytes,
                now=clock.now(),
                timeout=args.lock_timeout,
            )
            retention_plan = plan(
                database.connection,
                args.state,
                max_database_bytes=policy.max_database_bytes,
                recent_window=policy.recent_window,
                collect_older_than=policy.collect_older_than,
            )
            summary: dict[str, Any] = {
                "digest": retention_plan.digest,
                "totals": retention_plan.content["totals"],
                "size_cap": cap,
            }
            if args.plan:
                # Only a written plan names an apply. The operator has a file to
                # read before anything goes, and the digest to apply is printed
                # next to where that file landed.
                summary["plan"] = str(write_plan(args.state, retention_plan))
                summary["next"] = [
                    f"gc --apply {retention_plan.digest} removes what that plan names, "
                    "under both locks",
                    "gc --reclaim rewrites the file so freed pages leave it",
                ]
            else:
                # The bare command removes nothing and hands out no digest to
                # apply. It says what a plan would say and points at gc --plan.
                summary["next"] = [
                    "gc --plan writes this plan under state/gc/plans and says how to apply it",
                    "gc --reclaim rewrites the file so freed pages leave it",
                ]
            print(json.dumps(summary, indent=2))
    else:
        raise ValueError(f"unsupported command {command}")
    from swingset.fetch.archive import canonical, durable_write

    completed = {
        "run_id": run_id,
        "command": command,
        "finished_at": clock.now().isoformat(),
        "stopped": stopped[0],
        "failed": command_failed,
        "held_units": [
            {**asdict(unit), "pauses": pauses} for unit, pauses in sorted(held_units.items())
        ],
        "held_operations": held_operations,
    }
    durable_write(args.state / "runs" / f"{run_id}.json", canonical(completed))
    with database.transaction() as conn:
        conn.execute(
            "UPDATE runs SET finished_at = %s, summary_json = %s WHERE run_id = %s",
            (completed["finished_at"], json.dumps(completed), run_id),
        )
    return int(command_failed)


def _control(args: argparse.Namespace) -> int:
    """Commit controls without the long-lived pipeline lock or input acceptance."""
    from swingset.state.controls import Selector, change_control, status

    if not math.isfinite(args.lock_timeout) or args.lock_timeout < 0:
        raise ValueError("--lock-timeout must be a finite nonnegative number")
    if args.wait is not None and (not math.isfinite(args.wait) or args.wait < 0):
        raise ValueError("--wait must be a finite nonnegative number of seconds")
    actor = getpass.getuser() if args.actor is None else args.actor
    if not actor.strip() or not args.reason.strip():
        raise ValueError("--actor and --reason must not be blank")
    selector = (
        Selector("all", "all")
        if args.all
        else Selector("host", args.host)
        if args.host is not None
        else Selector("source", args.source)
        if args.source is not None
        else Selector("kind", args.kind)
    )
    clock = SystemClock()
    until = datetime.fromisoformat(args.until) if getattr(args, "until", None) else None
    if until is not None and (until.tzinfo is None or until <= clock.now()):
        raise ValueError("--until requires a future time with an explicit timezone")
    from swingset.state.control_scopes import for_unit

    config = load_config(args.config)
    result = change_control(
        args.state,
        selector=selector,
        paused=args.command == "pause",
        actor=actor,
        reason=args.reason,
        now=clock.now(),
        until=until,
        timeout=args.lock_timeout,
        sources=tuple(config.sources),
        hosts=tuple(config.hosts),
        unit_scope=for_unit,
    )
    code = 0
    if args.wait is not None:
        deadline = time.monotonic() + args.wait
        try:
            while True:
                with open_database(
                    args.state, lock=False, read_only=True, allow_restore_pending=True
                ) as database:
                    with database.transaction(immediate=False) as conn:
                        current = status(
                            conn, now=clock.now(), selector=selector, unit_scope=for_unit
                        )
                result.update(current)
                result["status"] = current
                if not current["draining_attempts"]:
                    result["wait_completed"] = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    result["wait_completed"] = False
                    result["wait_timed_out"] = True
                    code = 1
                    break
                time.sleep(min(0.1, remaining))
        except KeyboardInterrupt:
            result["wait_completed"] = False
            result["wait_interrupted"] = True
            code = 130
    print(json.dumps(result, indent=2, default=str), flush=True)
    return code


def _relabel(args: argparse.Namespace) -> int:
    """List, or rewrite, observations whose labels lag their accepted generation (D-0241).

    The list opens read-only. `--apply` takes the exclusive lock, like
    `accept-year`, starts a run, and stores each `labels` unit's accepted
    result again through the admission writer, one unit per transaction; the
    project scopes it queues drain through derive. Run it under
    `operator-hold` with the loops stopped.
    """
    from swingset.admission import relabel

    clock = SystemClock()
    if not args.apply:
        if args.by:
            raise ValueError("--by belongs to `relabel --apply`")
        with open_database(
            args.state, lock=False, read_only=True, allow_restore_pending=True
        ) as database:
            found = relabel.report(relabel.drift(database.connection, kinds=args.kind))
        if not args.json:
            found = {**found, "units": len(found["units"])}
        print(json.dumps(found, indent=2))
        return 0
    if not (args.by or "").strip():
        raise ValueError("relabel --apply requires --by")
    with open_database(args.state, lock_timeout=args.lock_timeout) as database:
        run_id = database.start_run(clock.now())
        result = relabel.relabel(
            database, now=clock.now().isoformat(), run_id=run_id, kinds=args.kind
        )
        summary = {**result, "command": "relabel", "by": args.by.strip()}
        with database.transaction() as conn:
            conn.execute(
                "UPDATE runs SET finished_at = %s, summary_json = %s WHERE run_id = %s",
                (clock.now().isoformat(), json.dumps(summary, sort_keys=True), run_id),
            )
    print(json.dumps({**summary, "run_id": run_id}, indent=2))
    return 0


def _contract(args: argparse.Namespace) -> int:
    """A page kind's admission policy: status, or activate or pause it.

    `status` opens read-only. `activate` and `pause` take the exclusive
    lock, change the policy in one transaction and print a receipt-ready
    JSON with the counts before and after. Run them under `operator-hold`
    with the loops stopped ([operation guide](../../docs/guides/operation.md)).
    """
    from swingset.admission import activation

    clock = SystemClock()
    if args.action == "status":
        if args.by or args.evidence or args.generation or args.cohort:
            raise ValueError("`contract status` takes only --kind")
        with open_database(
            args.state, lock=False, read_only=True, allow_restore_pending=True
        ) as database:
            print(json.dumps(activation.status(database.connection, args.kind), indent=2))
        return 0
    cohort = list(args.generation)
    if args.cohort is not None:
        listed = json.loads(args.cohort.read_bytes())
        cohort += [item["generation_id"] if isinstance(item, dict) else item for item in listed]
    with open_database(args.state, lock_timeout=args.lock_timeout) as database:
        now = clock.now().isoformat()
        if args.action == "activate":
            result = activation.activate(
                database, args.kind, cohort, by=args.by or "", evidence=args.evidence or "", now=now
            )
        else:
            if cohort or args.evidence:
                raise ValueError("`contract pause` takes --kind and --by")
            result = activation.pause(database, args.kind, by=args.by or "", now=now)
    print(json.dumps(result, indent=2))
    return 0


def _accept_year(args: argparse.Namespace) -> int:
    """Record a reviewed year's event list as accepted, then store its year in chunks.

    The projector refuses while the year has open history findings or the
    inventory projection is pending, so acceptance cannot outrun the evidence
    (D-0180). An inventory the configured pacing gate holds does not count as
    pending: acceptance then records the committed event list, as the
    phase-two gate reads it (D-0210). The cutoff switch applies (D-0205).

    The acceptance and the year's live rows commit in one bounded write (step
    A); the generation of `project/year/<year>` (that year's association,
    tiers and coverage, plan F17) then stores in chunks and its pointer flips
    in one short write, as `derive_one` stores it (WP4, D-0217). If that
    stops, the acceptance stands and the derive loop resumes the building
    generation. No other year is touched.
    """
    from swingset import cutoff
    from swingset.project.history import accept_year
    from swingset.schedule import pacing
    from swingset.state import derivations
    from swingset.state.work import WorkUnit

    if not (args.by or "").strip():
        raise ValueError("accept-year requires --by")
    config = load_config(args.config)
    clock = SystemClock()
    now = clock.now()
    unit = WorkUnit("project", "year", str(args.year))
    with open_database(args.state, lock_timeout=args.lock_timeout) as database:
        with (
            pacing.configured(config.scheduler, clock.now),
            cutoff.configured(config.derivation.cutoff),
            derivations.chunking(database.connection, unit) as chunk,
        ):
            with database.transaction() as conn:
                accept_year(
                    conn,
                    args.year,
                    accepted_by=args.by,
                    accepted_at=now.isoformat(),
                    history_start=config.history_start,
                )
                row = conn.execute(
                    "SELECT year, accepted_at, accepted_by, inventory_digest FROM history_acceptance WHERE year = %s",
                    (args.year,),
                ).fetchone()
            if chunk.deferred is not None:

                def finished(write: engine.Connection) -> None:
                    write.execute(
                        "DELETE FROM pending_work WHERE stage = %s AND unit_kind = %s AND unit_id = %s",
                        (unit.stage, unit.unit_kind, unit.unit_id),
                    )

                derivations.finish_building(database, chunk.deferred, commit=finished)
                derivations.collect_orphans(database, unit, keep=None)
    print(
        json.dumps(
            dict(zip(("year", "accepted_at", "accepted_by", "inventory_digest"), row, strict=True))
        )
    )
    return 0


def _migrate_only(args: argparse.Namespace) -> int:
    """Migrate explicitly under state-exclusive, control and writer locks."""
    from swingset.state.migration_job import run

    started = time.monotonic()
    result = run(
        args.state,
        os.environ.get("SWINGSET_OWNER_DATABASE_URL", ""),
        environment=args.environment,
        timeout=args.lock_timeout,
    )
    print(json.dumps({**result, "seconds": round(time.monotonic() - started, 3)}))
    return 0


def _storage(args: argparse.Namespace) -> int:
    """`storage plan` writes a plan and moves nothing; `storage apply` moves what it named.

    All take the writer lock. Apply also needs `operator-hold` and takes the
    control lock (`state/storage.py`). `restore-body` writes one packed source
    body or build recipe back, checked against its pack (`state/body_packs.py`).
    `recover-objects` puts back every object file whose row stands and whose
    file is gone, from the newest local backup set that holds it, as the
    maintain loop's evict does each tick; it exits 1 while any stays lost.
    """
    from swingset.state import body_packs, storage

    with open_database(args.state, lock_timeout=args.lock_timeout) as database:
        if args.action == "recover-objects":
            if args.target:
                raise ValueError("storage recover-objects takes no target")
            recovered = storage.restore_lost(database)
            print(json.dumps(recovered, indent=2))
            return 1 if recovered["lost"] else 0
        if args.action == "restore-body":
            if not args.target:
                raise ValueError("storage restore-body needs a generation id")
            with database.transaction() as conn:
                kind = body_packs.restore(conn, args.target, now=SystemClock().now())
            if kind is None:
                raise ValueError(f"generation {args.target} has no packed body")
            print(json.dumps({"generation_id": args.target, "restored": kind}))
            return 0
        if args.action == "plan":
            if args.target:
                raise ValueError("storage plan takes no digest")
            value = storage.plan(database.connection, database.state_dir, now=SystemClock().now())
            path = storage.write_plan(database.state_dir, value)
            result: dict[str, Any] = {
                **value.document(),
                "plan": str(path),
                "next": [
                    f"storage apply {value.digest} packs and moves what that plan names, "
                    "under operator-hold and both locks"
                ],
            }
        else:
            if not args.target:
                raise ValueError("storage apply needs the digest `storage plan` printed")
            result = storage.apply(
                database,
                plan_digest=args.target,
                now=SystemClock().now(),
                timeout=args.lock_timeout,
            )
    print(json.dumps(result, indent=2, default=str))
    return 0


def _partitions(args: argparse.Namespace) -> int:
    """Build stage 1 of a partitioned release, or read its partition rows (phase 3, WP6).

    `build` needs the writer lock and prints counts, bytes, seconds and peak
    memory; each release build also runs it first (D-0224). `list` and
    `show` read only.
    """
    from swingset.build import partitions

    if args.withheld or args.action is None:
        if args.action is not None or not args.withheld:
            raise ValueError("partitions takes an action (build, list, show) or --withheld")
        with open_database(
            args.state, lock=False, read_only=True, allow_restore_pending=True
        ) as database:
            report = withheld_report(database.connection)
        print(json.dumps(report, indent=2, default=str))
        return 0
    if args.action in {"list", "show"}:
        with open_database(
            args.state, lock=False, read_only=True, allow_restore_pending=True
        ) as database:
            if args.action == "list":
                result: object = partitions.listing(database, state=args.partition_state)
            else:
                if not args.partition:
                    raise ValueError("partitions show needs a partition name")
                result = partitions.show(database, args.partition)
        print(json.dumps(result, indent=2, default=str))
        return 0
    config = load_config(args.config)
    clock = SystemClock()
    with open_database(args.state, lock_timeout=args.lock_timeout) as database:
        link = database.state_dir / "baseline"
        report = partitions.build(
            database,
            history_start=config.history_start,
            baseline=link.resolve() if link.is_symlink() else None,
            run_id=f"partitions_{uuid.uuid4().hex[:16]}",
            now=clock.now(),
            only=args.only,
        )
    print(json.dumps(report, indent=2, default=str))
    return 0


def withheld_report(conn: engine.Connection) -> dict[str, object]:
    """`partitions --withheld`: the count, the count by reason, and each partition.

    The watchdog's daily `[partitions-withheld]` line counts the same rows.
    """
    from swingset.state import release_store

    rows = release_store.withheld(conn)
    reasons: dict[str, int] = {}
    for row in rows:
        reasons[str(row.reason)] = reasons.get(str(row.reason), 0) + 1
    return {
        "withheld": len(rows),
        "by_reason": dict(sorted(reasons.items(), key=lambda item: (-item[1], item[0]))),
        "partitions": [
            {
                "partition": row.partition,
                "reason": row.reason,
                "detail": json.loads(row.detail_json) if row.detail_json else None,
                "built_at": row.built_at,
            }
            for row in rows
        ],
    }


def _verify_derivations(
    args: argparse.Namespace, *, copy_admission: "CopyAdmission | None" = None
) -> int:
    """Verify this week's sample of current link and year units (plan section 10).

    Each unit's write runs and rolls back under the writer lock; nothing is
    committed. Prints the summary the maintain loop records under `verify`,
    and appends a `[read-set-miss]` line to ALERTS.log for each mismatch.
    Exits 1 when a unit mismatched.
    """
    from swingset.state import verify
    from swingset.state.inputs import capture
    from swingset.versions import versions

    if args.checkpoint is not None:
        from swingset.state import verify_graph

        bundle = capture(args.config, args.overrides, args.state, versions())
        summary = verify_graph.run(
            args.checkpoint,
            bundle,
            processes=args.processes,
            scopes=None if not args.scopes else tuple(args.scopes.split(",")),
            receipt_path=args.receipt or args.state / "verification" / "receipt.json",
            bumped_transforms=tuple(filter(None, args.bumped_transforms.split(","))),
            copy_admission=copy_admission,
        )
        print(json.dumps(summary, indent=2, default=str))
        return 0 if summary.get("complete") and summary.get("clean") else 1
    if (
        args.receipt is not None
        or args.scopes is not None
        or args.processes != 1
        or args.bumped_transforms
    ):
        raise ValueError("--receipt, --scopes and --processes require --checkpoint")
    kinds = verify.parse_kinds(args.kinds)
    if not 0 < args.sample <= 1:
        raise ValueError("--sample must be greater than 0 and at most 1")
    clock = SystemClock()
    bundle = capture(args.config, args.overrides, args.state, versions())
    with open_database(args.state, lock_timeout=args.lock_timeout) as database:
        summary = verify.run(
            database,
            bundle,
            clock,
            f"verify_{uuid.uuid4().hex[:16]}",
            fraction=args.sample,
            kinds=kinds,
        )
    print(json.dumps(summary, indent=2, default=str))
    return 1 if summary["mismatches"] else 0


def _profile_input_acceptance(args: argparse.Namespace) -> int:
    from swingset.state import input_profile
    from swingset.state.inputs import capture
    from swingset.versions import versions

    input_profile.validate_paths(args.checkpoint, args.receipt, capture_state=args.state)
    capture_state = engine.state_directory(args.state)
    bundle = capture(args.config, args.overrides, capture_state, versions())
    summary = input_profile.run(args.checkpoint, bundle, SystemClock(), receipt_path=args.receipt)
    print(json.dumps(summary, indent=2))
    return 0


def _rekey(args: argparse.Namespace, *, workload: "Workload | None" = None) -> int:
    from swingset.fetch.archive import canonical, digest, durable_write
    from swingset.state import rekey
    from swingset.state.inputs import accept, capture
    from swingset.versions import versions

    receipt = json.loads(args.receipt.read_text())
    clock = SystemClock()
    bundle = capture(args.config, args.overrides, args.state, versions())
    with open_database(args.state, lock_timeout=args.lock_timeout, workload=workload) as database:
        accept(database, bundle, clock)
        output = args.output or args.state / "rekey" / "receipt.json"
        durable_write(
            output,
            canonical(
                {
                    "format": "swingset-rekey-v1",
                    "complete": False,
                    "verify_receipt": digest(canonical(receipt)),
                    "checkpoint": receipt.get("checkpoint"),
                    "at": clock.now().isoformat(),
                    "equivalences": None,
                }
            ),
        )
        summary = rekey.run(database, receipt, now=clock.now(), batch_size=args.batch_size)
        with database.transaction() as conn:
            conn.execute(
                "UPDATE runs SET finished_at = %s, summary_json = %s WHERE run_id = %s",
                (clock.now().isoformat(), json.dumps(summary, sort_keys=True), summary["run_id"]),
            )
        durable_write(output, canonical(summary))
    print(json.dumps(summary, indent=2, default=str))
    return 0 if summary.get("complete") else 1


def _hold(args: argparse.Namespace) -> int:
    """Read and write retention holds under the control lock, not the writer lock.

    A hold is a promise that everything it needs can be restored with no
    network, so adding one walks its closure first and refuses if any of that
    output is not in the live database.
    """
    from swingset.state.retention import add_hold, holds, remove_hold

    clock = SystemClock()
    if args.action == "list":
        print(json.dumps(holds(args.state), indent=2))
        return 0
    if args.action == "remove":
        if not args.hold_id:
            raise ValueError("hold remove requires --hold-id")
        removed = remove_hold(args.state, args.hold_id, timeout=args.lock_timeout)
        print(json.dumps({"hold_id": args.hold_id, "removed": removed}))
        return 0 if removed else 1
    if not (args.who or "").strip() or not (args.why or "").strip():
        raise ValueError("hold add requires --who and --why")
    with open_database(
        args.state, lock=False, read_only=True, allow_restore_pending=True
    ) as database:
        record = add_hold(
            args.state,
            database.connection,
            who=args.who,
            why=args.why,
            now=clock.now(),
            generations=tuple(args.generation),
            artifacts=tuple(args.artifact),
            timeout=args.lock_timeout,
        )
    print(json.dumps(record, indent=2))
    return 0


def _queue(args: argparse.Namespace) -> int:
    """Report the work queue, or requeue quarantined and waiting units (D-0216).

    The report opens read-only. A requeue is one short write that takes no
    process lock, like a pause: it sets the rows ready with no failures
    counted and asks for a retry, so the next derive picks them up.
    """
    from swingset.state import queue
    from swingset.state.work import WorkUnit

    clock = SystemClock()
    if args.action != "requeue":
        if args.error_class or args.unit or args.by:
            raise ValueError("--error-class, --unit and --by belong to `queue requeue`")
        with open_database(
            args.state, lock=False, read_only=True, allow_restore_pending=True
        ) as database:
            result = queue.report(database.connection, clock.now(), state=args.queue_state)
        if args.json:
            print(json.dumps(result, indent=2, default=str))
            return 0
        states = result["states"]
        assert isinstance(states, dict)
        print(" ".join(f"{state}={count}" for state, count in states.items()))
        oldest = result["oldest_ready_seconds"]
        if oldest is not None:
            print(f"oldest due ready row: {int(float(str(oldest)) // 60)} min")
        classes = result["classes"]
        assert isinstance(classes, dict)
        for name, count in classes.items():
            print(f"class {name or '-'}: {count}")
        units = result["units"]
        assert isinstance(units, list)
        for item in units:
            print(
                f"{item['unit']} {item['state']} after {item['attempts']} x {item['error_class']}"
                f" until {item['next_attempt_at']}: {(item['last_error'] or '')[:120]}"
            )
        return 0
    if not (args.by or "").strip():
        raise ValueError("queue requeue requires --by")
    unit = None
    if args.unit:
        parts = args.unit.split("/", 2)
        if len(parts) != 3 or not all(parts):
            raise ValueError("--unit takes STAGE/KIND/ID")
        unit = WorkUnit(*parts)
    elif not args.error_class:
        raise ValueError("queue requeue requires --error-class or --unit")
    with open_database(args.state, lock=False, lock_timeout=args.lock_timeout) as database:
        with database.transaction() as conn:
            units = queue.requeue(
                conn,
                now=clock.now(),
                by=args.by,
                error_class=args.error_class,
                unit=unit,
                stage=args.stage,
                kind=args.kind,
            )
    print(
        json.dumps(
            {
                "requeued": [f"{item.stage}/{item.unit_kind}/{item.unit_id}" for item in units],
                "by": args.by.strip(),
            },
            indent=2,
        )
    )
    return 0


def _operator_intent(args: argparse.Namespace) -> None:
    """Remote operator intent never replaces the stored environment or I/O policy."""
    if not hasattr(args, "state") or args.command in {"doctor", "summary"}:
        return
    if args.command == "queue" and args.action is None:
        return
    if args.command == "hold" and args.action == "list":
        return
    if args.command == "partitions" and args.action in {"list", "show"}:
        return
    requested = getattr(args, "environment", None)
    confirmed = bool(args.prod)
    if requested in {"dryrun", "production"} and not confirmed:
        raise ValueError("a remote destination requires the explicit --prod operator flag")
    if args.command in {"migrate", "import-sqlite37", "restore"}:
        dsn = os.environ.get("SWINGSET_OWNER_DATABASE_URL")
    elif args.command in {"pause", "resume"}:
        dsn = os.environ.get("SWINGSET_CONTROL_DATABASE_URL")
    else:
        dsn = None
    directory = engine.state_directory(args.state)
    settings = engine.read_settings(directory) if (directory / "database.json").is_file() else None
    configured = settings is not None or any(
        os.environ.get(name)
        for name in ("SWINGSET_DATABASE_URL", "DATABASE_URL", "SWINGSET_CONTROL_DATABASE_URL")
    )
    if not dsn and not configured:
        return  # A fresh local dev destination is provisioned by its ordinary handler.
    if not dsn:
        dsn = engine.resolve_dsn(args.state)
    with engine.connect(
        dsn, read_only=True, application_name="swingset-operator-intent"
    ) as connection:
        initialized = connection.execute(
            "SELECT to_regclass('ops.environment_identity')"
        ).fetchone()[0]
        row = (
            connection.execute(
                "SELECT environment,database_id FROM ops.environment_identity WHERE singleton=1"
            ).fetchone()
            if initialized is not None
            else None
        )
        if row is not None:
            from swingset.state.environment import identity

            stored = identity(connection)
            remote = stored.environment in {"dryrun", "production"}
            if remote and not confirmed:
                raise ValueError(
                    "this stored remote database requires the explicit --prod operator flag"
                )
            if requested is not None and requested != stored.environment:
                raise ValueError("requested environment differs from the stored database identity")
            if remote:
                print(
                    json.dumps(
                        {
                            "operator_target": {
                                "environment": stored.environment,
                                "database_id": stored.database_id,
                                "database": connection.info.dbname,
                            }
                        }
                    ),
                    file=sys.stderr,
                )
        elif (
            settings is not None
            and settings["environment"] in {"dryrun", "production"}
            and requested != settings["environment"]
        ):
            raise ValueError("a fresh remote target requires its explicit matching --environment")
        elif requested in {"dryrun", "production"}:
            print(
                json.dumps(
                    {
                        "operator_target": {
                            "environment": requested,
                            "database": connection.info.dbname,
                            "fresh": True,
                        }
                    }
                ),
                file=sys.stderr,
            )
        elif args.command not in {"migrate", "import-sqlite37", "restore"}:
            raise ValueError("operator destination has no stored environment identity")


def main(
    argv: list[str] | None = None,
    *,
    copy_admission: "CopyAdmission | None" = None,
    workload: "Workload | None" = None,
) -> int:
    args = parser().parse_args(argv)
    args.rehearsal_workload = workload
    if copy_admission is not None and (
        args.command != "verify-derivations" or args.checkpoint is None
    ):
        raise ValueError("Owned copy admission requires checkpoint verification")
    if args.command == "inspect-import":
        from swingset.state.postgres_import import inspect_loaded_target

        try:
            dsn = os.environ.get("SWINGSET_OWNER_DATABASE_URL")
            if not dsn:
                raise ValueError("inspection requires an explicit owner credential")
            with engine.connect(
                dsn, read_only=True, application_name="swingset-import-inspection", timeout=10
            ) as connection:
                connection.execute("SET statement_timeout='240s'")
                result = inspect_loaded_target(
                    args.receipt,
                    connection,
                    receipt_sha256=args.receipt_sha256,
                    source_sha256=args.source_sha256,
                    database=args.database,
                    database_oid=args.database_oid,
                    environment=args.environment,
                    database_id=args.database_id,
                )
            print(json.dumps(result, sort_keys=True))
            return 0
        except (OSError, ValueError, RuntimeError, engine.Error) as exc:
            # Connection errors and malformed input must not print credentials
            # or values from the imported source.
            log("error", error_type=type(exc).__name__)
            return 1
    if args.command == "import-job":
        from swingset.deploy.import_job import execute as import_job

        return import_job(args)
    if args.command == "graph-forensics":
        from swingset.deploy.metadata_capture import main as metadata_capture

        return metadata_capture(["--directory", str(args.directory), "--review", str(args.review)])
    if args.command == "review-rehearsal-hold":
        from swingset.deploy.hold_review import main as review_hold

        hold_arguments = ["--current", str(args.current)]
        if args.prepare_reopen:
            hold_arguments.append("--prepare-reopen")
        for name in ("status", "resume", "reopen", "review", "review_sha256"):
            value = getattr(args, name)
            if value is not None:
                hold_arguments.extend(("--" + name.replace("_", "-"), str(value)))
        return review_hold(hold_arguments)
    if args.command == "link-numerics":
        from swingset.deploy.numerics import main as link_numerics

        return link_numerics(["--input", str(args.input), "--input-sha256", args.input_sha256])
    if args.command == "link-numerics-probe":
        from swingset.deploy.numerics_probe import main as numerics_probe

        return numerics_probe(["--directory", str(args.directory), "--review", str(args.review)])
    if args.command == "unit-diagnostic":
        from swingset.deploy.unit_diagnostic import execute as unit_diagnostic

        return unit_diagnostic(args)
    if args.command == "unit-diagnostic-job":
        from swingset.deploy.unit_diagnostic_job import execute as unit_diagnostic_job

        return unit_diagnostic_job(args)
    if args.command == "verification-job":
        from swingset.deploy.verification_job import execute as verification_job

        return verification_job(args)
    if args.command == "mirror-bootstrap":
        from swingset.deploy.mirror import main as mirror_main

        return mirror_main(
            [
                "--policy",
                str(args.policy),
                "--credentials-file",
                str(args.credentials_file),
                "--result",
                str(args.result),
            ]
        )
    if args.command == "deploy-proof":
        from swingset.deploy.operation import main as deployment_main

        return deployment_main(["--root", str(args.root), args.phase])
    if args.command == "unpack-job":
        from swingset.deploy.unpack import main as unpack_main

        return unpack_main(["--policy", str(args.policy)])
    if args.command == "reference-build":
        from swingset.deploy.reference import main as reference_main

        return reference_main(["--policy", str(args.policy), "--review", str(args.review)])
    if args.command == "platform-bootstrap":
        from swingset.deploy.bootstrap import main as bootstrap_main

        return bootstrap_main(
            [
                "--mode",
                args.mode,
                "--admin-dsn-file",
                str(args.admin_dsn_file),
                "--database",
                args.database,
            ]
        )
    try:
        _operator_intent(args)
    except (OSError, ValueError, RuntimeError, engine.Error) as exc:
        log("error", message=str(exc))
        return 1
    stopped = [False]
    if args.command == "queue":
        try:
            return _queue(args)
        except (OSError, ValueError, RuntimeError) as exc:
            log("error", message=str(exc))
            return 1
    if args.command in {"pause", "resume"}:
        try:
            return _control(args)
        except (OSError, ValueError, RuntimeError) as exc:
            log("error", message=str(exc))
            return 1
    if args.command == "hold":
        try:
            return _hold(args)
        except (OSError, ValueError, RuntimeError) as exc:
            log("error", message=str(exc))
            return 1
    if args.command == "partitions":
        try:
            return _partitions(args)
        except (OSError, ValueError, RuntimeError) as exc:
            log("error", message=str(exc))
            return 1
    if args.command == "storage":
        try:
            return _storage(args)
        except (OSError, ValueError, RuntimeError, engine.Error, DatabaseLockedError) as exc:
            log("error", message=f"{type(exc).__name__}: {exc}")
            return 1
    if args.command == "backup-check-serve":
        from swingset.backup.check import serve

        serve(args.socket, args.root, os.environ.get("SWINGSET_SCRATCH_ADMIN_DSN", ""))
        return 0
    if args.command == "sample-sqlite37":
        from swingset.state.postgres_sample import sample

        result = sample(
            args.source,
            args.target,
            unit_limit=args.unit_limit,
            event_ids=tuple(args.event_id),
            include_derivation_history=not args.without_derivation_history,
            max_database_bytes=args.max_database_bytes,
            max_file_bytes=args.max_file_bytes,
            timeout_seconds=args.timeout_seconds,
        )
        print(json.dumps(result, indent=2))
        return 0
    if args.command == "import-sqlite37":
        from swingset.backup.destination import owner
        from swingset.state.postgres_import import load_into

        result = load_into(
            args.source,
            lambda: owner(args.state),
            expected_sha256=args.sha256,
            receipt_path=args.receipt,
            environment=args.environment,
        )
        print(json.dumps(result, indent=2))
        return 0
    if args.command == "unpack-sqlite37":
        from swingset.backup.transport import LocalDirectoryTransport
        from swingset.state.legacy_restore import unpack

        try:
            result = unpack(
                LocalDirectoryTransport(args.source, keep=None),
                args.target,
                set_id=args.set_id,
                expected_manifest_sha256=args.manifest_sha256,
                keep_failed=args.keep_failed,
                supplemental_inputs=args.supplemental_inputs,
            )
        except (OSError, ValueError) as exc:
            log("error", message=str(exc))
            return 1
        print(json.dumps(result, indent=2))
        return 0
    if args.command == "migrate":
        try:
            return _migrate_only(args)
        except (OSError, ValueError, RuntimeError, engine.Error, DatabaseLockedError) as exc:
            log("error", message=f"{type(exc).__name__}: {exc}")
            return 1
    if args.command == "rekey":
        try:
            return _rekey(args, workload=workload)
        except (OSError, ValueError, RuntimeError, engine.Error, DatabaseLockedError) as exc:
            log("error", message=f"{type(exc).__name__}: {exc}")
            return 1
    from swingset.dev.cli import COMMANDS as DEV_COMMANDS
    from swingset.dev.cli import command as dev_command

    if args.command in DEV_COMMANDS:
        try:
            return dev_command(args)
        except (OSError, ValueError, RuntimeError, engine.Error, DatabaseLockedError) as exc:
            log("error", message=f"{type(exc).__name__}: {exc}")
            return 1
    if args.command == "verify-derivations":
        try:
            return _verify_derivations(args, copy_admission=copy_admission)
        except (OSError, ValueError, RuntimeError) as exc:
            log("error", message=f"{type(exc).__name__}: {exc}")
            return 1
    if args.command == "profile-input-acceptance":
        try:
            return _profile_input_acceptance(args)
        except (OSError, ValueError, RuntimeError, engine.Error, DatabaseLockedError) as exc:
            log("input_profile_failed", error_type=type(exc).__name__)
            return 1
    if args.command == "contract":
        try:
            return _contract(args)
        except (OSError, ValueError, RuntimeError, engine.Error, DatabaseLockedError) as exc:
            log("error", message=f"{type(exc).__name__}: {exc}")
            return 1
    if args.command == "relabel":
        try:
            return _relabel(args)
        except (OSError, ValueError, RuntimeError, engine.Error, DatabaseLockedError) as exc:
            log("error", message=f"{type(exc).__name__}: {exc}")
            return 1
    if args.command == "accept-year":
        try:
            return _accept_year(args)
        except (OSError, ValueError, RuntimeError) as exc:
            log("error", message=str(exc))
            return 1
    if args.command == "backup" and args.segmented and args.remove_checkpoint is None:
        try:
            return _segmented_backup(args, workload=workload)
        except (OSError, ValueError, RuntimeError, engine.Error) as exc:
            log("error", message=f"{type(exc).__name__}: {exc}")
            return 1
    if args.command == "backup" and args.remove_checkpoint is not None:
        # Removing one named checkpoint makes no backup, so it takes no writer
        # lock, captures no input bundle and starts no run. An empty name is a
        # caller whose variable was unset, and is an error, not a backup.
        from swingset.backup.pruning import remove_named

        try:
            if args.local or args.destination or args.no_prune:
                raise ValueError(
                    "--remove-checkpoint removes one named checkpoint and makes no backup; "
                    "do not combine it with --local, --destination or --no-prune"
                )
            if (args.state / "RESTORE_PENDING").exists():
                # A restore into this state directory is under way, and it
                # rewrites everything here. A restore into a *different* state
                # directory that reads a checkpoint from this one leaves no
                # mark here; rename that checkpoint before starting it.
                raise ValueError(
                    "a restore into this state directory is pending. "
                    "Remove this checkpoint once the restore has finished."
                )
            removed = remove_named(args.state / "checkpoints", args.remove_checkpoint)
        except (OSError, ValueError, RuntimeError) as exc:
            log("error", message=f"{type(exc).__name__}: {exc}")
            return 1
        log("checkpoint-removed", checkpoint=str(removed))
        print(removed)
        return 0
    if args.command == "enums":
        from swingset.model.enums import enums_markdown

        text = enums_markdown()
        if args.write:
            Path("docs/reference/enums.md").write_text(text)
        else:
            print(text)
        return 0
    if args.command in ("doctor", "summary"):
        try:
            if args.interval <= 0 or args.interval > 60:
                raise ValueError("--interval must be greater than zero and at most 60 seconds")
            while True:
                result = doctor(args)
                if args.command == "summary" and not args.json:
                    daily_summary(result)
                elif args.json:
                    print(json.dumps(result, indent=2, default=str), flush=True)
                else:
                    from swingset.state.requirement_report import human_report

                    print(
                        json.dumps(
                            {key: value for key, value in result.items() if key != "requirements"},
                            indent=2,
                            default=str,
                        )
                    )
                    if "requirements" in result:
                        print(human_report(result["requirements"]), flush=True)
                if not args.watch:
                    break
                time.sleep(args.interval)
            return 0
        except KeyboardInterrupt:
            return 0
        except (OSError, ValueError, RuntimeError) as exc:
            log("error", message=str(exc))
            return 1

    def request_stop(_signum: int, _frame: object) -> None:
        stopped[0] = True
        if workload is not None and args.command in {"restore", "restore-resume"}:
            raise InterruptedError("operator stopped the rehearsal restore")

    previous = signal.signal(signal.SIGTERM, request_stop)
    try:
        if args.command in LOOP_BUDGETS:
            return _loop(args, stopped)
        if args.command == "restore":
            from swingset.backup.checkpoint import restore_from_checkpoint

            if args.set_source is not None and not args.backup_set:
                raise ValueError("--from goes with --backup-set")
            remote = hub() if workload is None else None
            restore_scope: RestoreScope = (
                {} if workload is None else {"workload": workload, "hub_factory": hub}
            )
            if args.backup_set:
                from swingset.backup.restore_set import restore_from_set

                source = _set_transport(args.set_source) if workload is None else None
                set_scope: SetRestoreScope = {}
                if workload is not None:
                    set_scope = {
                        "workload": workload,
                        "hub_factory": hub,
                        "source_factory": lambda conn: _set_transport(
                            args.set_source, authorization_connection=conn
                        ),
                    }
                summary = restore_from_set(
                    source,
                    None if args.backup_set == "latest" else args.backup_set,
                    args.state,
                    remote,
                    SystemClock(),
                    lock_timeout=args.lock_timeout,
                    environment=args.environment,
                    defer_activation=args.defer_activation,
                    **set_scope,
                )
                print(json.dumps(summary, indent=2, default=str))
            elif args.archive_commit:
                from tempfile import TemporaryDirectory

                from swingset.backup.huggingface import HuggingFaceArchive

                with TemporaryDirectory(prefix="swingset-restore-") as download_dir:
                    checkpoint = Path(download_dir)
                    token = os.environ.get("HF_TOKEN")
                    if not token:
                        raise ValueError("HF_TOKEN is required to download an archive checkpoint")
                    HuggingFaceArchive("skeswa/swingset-archive", token=token).download(
                        args.archive_commit, checkpoint
                    )
                    restore_from_checkpoint(
                        checkpoint,
                        args.state,
                        remote,
                        SystemClock(),
                        lock_timeout=args.lock_timeout,
                        environment=args.environment,
                        defer_activation=args.defer_activation,
                        **restore_scope,
                    )
            else:
                restore_from_checkpoint(
                    args.checkpoint,
                    args.state,
                    remote,
                    SystemClock(),
                    lock_timeout=args.lock_timeout,
                    environment=args.environment,
                    defer_activation=args.defer_activation,
                    **restore_scope,
                )
            return 0
        if args.command == "restore-resume":
            from swingset.backup.checkpoint import activate_restored_state, verify_restored_public

            if not 0 < args.seconds <= 540 or not 0 < args.max_units <= 100_000:
                raise ValueError(
                    "restore resume requires 0 < seconds <= 540 and 0 < max-units <= 100000"
                )
            with open_database(
                args.state,
                allow_restore_pending=True,
                lock_timeout=args.lock_timeout,
                workload=workload,
            ) as database:
                remote = hub(database.connection)
                verify_restored_public(args.state, remote, connection=database.connection)
                summary = activate_restored_state(
                    args.state,
                    connection=database.connection,
                    clock=SystemClock(),
                    locks=database._locks,
                    seconds=args.seconds,
                    max_units=args.max_units,
                    allow_partial=True,
                    stop=lambda: stopped[0],
                )
            print(json.dumps(summary, indent=2, default=str))
            return 0 if summary.get("complete") else 2
        timeout = (
            None
            if args.command == "backup"
            else 0
            if getattr(args, "timer", False)
            else args.lock_timeout
        )
        with open_database(args.state, lock_timeout=timeout, workload=workload) as database:
            previous_unfinished = {
                str(row[0])
                for row in database.connection.execute(
                    "SELECT run_id FROM runs WHERE finished_at IS NULL"
                )
            }
            # A local backup's read-back runs below, once the writer lock
            # is released (_verify_then_prune).
            read_back: list[ReadBack] = []
            try:
                code = _mutate(args, database, stopped, read_back)
            except Exception as error:
                _finish_failed_manual_run(database, args.command, error, previous_unfinished)
                raise
        if code == 0 and read_back:
            _verify_then_prune(args.state, read_back[0])
        return code
    except DatabaseLockedError as exc:
        if getattr(args, "timer", False):
            log("skipped-overlap", message=str(exc))
            return 0
        log("error", message=f"{exc}; no change was applied")
        return 1
    except (OSError, ValueError, RuntimeError) as exc:
        log("error", message=f"{type(exc).__name__}: {exc}")
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main())
