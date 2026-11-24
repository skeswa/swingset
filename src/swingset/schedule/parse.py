"""One archived snapshot attempt, with handled failures and durable completion."""

from dataclasses import dataclass
from datetime import timedelta

from swingset.admission.contracts import contract_version, declare, evaluate, inspect
from swingset.admission.generations import begin_attempt, current_snapshot, stage, stage_generation
from swingset.admission.report import Coverage, Field, Guard
from swingset.admission.select import admit_generation, complete_token
from swingset.admission.support import generation_failure_codes
from swingset.clock import Clock
from swingset.fetch.archive import Archive
from swingset.history.acquisition import is_phase_one_index
from swingset.sources import get_page_kind
from swingset.sources.base import ExtractError, ParseContext, ParseError, ParseResult
from swingset.state.db import Database
from swingset.state.findings import Finding, replace_findings
from swingset.state.observations import mark_parsed, store_parse_result
from swingset.state.verification import finish_interpretation
from swingset.state.work import WorkUnit, bump_revision


@dataclass(frozen=True)
class ParseAttempt:
    source: str
    failed: bool
    selection: str | None = None


def parse_snapshot(
    database: Database, archive: Archive, unit: WorkUnit, clock: Clock, run_id: str
) -> ParseAttempt:
    conn = database.connection
    row = conn.execute(
        (
            "SELECT s.snapshot_id, s.watch_id, s.method, s.url, s.form, s.fetched_at, s.http_status, "
            "s.etag, s.last_modified, s.content_type, s.body_sha256, s.body_bytes, s.content_changed, "
            "s.run_id, s.via, s.headers_json, s.classification, s.extract_status, s.extract_sha256, "
            "s.parse_status, s.parsed_at, s.extract_version, s.parser_version, s.captured_at, "
            "s.observed_at, s.archive_url, s.requested_archive_url, s.extract_recipe_sha256, w.source, "
            "w.parser, w.source_ref, w.current_observation_snapshot_id, w.kind AS watch_kind FROM "
            "snapshots AS s JOIN watches AS w USING (watch_id) WHERE snapshot_id = %s"
        ),
        (unit.unit_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"pending snapshot is missing: {unit.unit_id}")
    page = get_page_kind(str(row["parser"]))
    ctx = ParseContext(
        str(row["snapshot_id"]),
        str(row["watch_id"]),
        str(row["url"]),
        str(row["source"]),
        str(row["parser"]),
        row["source_ref"],
        str(row["observed_at"] or row["fetched_at"]),
    )
    archive_index = row["via"] == "wayback" and is_phase_one_index(
        ctx.source, ctx.kind, str(row["watch_kind"])
    )
    finding_owner = ctx.snapshot_id if archive_index else ctx.watch_id
    now = clock.now().isoformat()
    inputs = begin_attempt(conn, ctx, page.EXTRACT_VERSION, page.PARSER_VERSION)
    # The kind's extract code scope decides whether a cached extract is still
    # valid (D-0207); a bundle from before scopes has only `recipe/runtime`.
    accepted = {
        name: value for consumer, name, value in inputs.accepted_inputs if consumer == "pipeline"
    }
    extract_recipe = accepted.get(f"recipe/code/extract/{ctx.kind}", accepted.get("recipe/runtime"))
    has_recipe_cache = "extract_recipe_sha256" in row.keys()
    recipe_changed = extract_recipe is not None and (
        not has_recipe_cache or row["extract_recipe_sha256"] != extract_recipe
    )
    sha = row["extract_sha256"]
    # A stored extract is canonical JSON, keys sorted. A kind whose parse
    # output follows the body's key order (registry placements, WDR) would
    # differ from its accepted generation, which a fresh extract made, and
    # never cut off; it always extracts from the body (json.loads, cheap).
    ordered = bool(getattr(page, "ORDERED_EXTRACT", False))
    result = ParseResult()
    try:
        if (
            not sha
            or str(row["extract_version"]) != str(page.EXTRACT_VERSION)
            or recipe_changed
            or ordered
        ):
            extract = page.extract(archive.read_body(str(row["body_sha256"])))
            sha = archive.store_extract(extract)
        else:
            extract = archive.read_extract(str(sha))
        result = declare(page, ctx, extract, page.parse(extract, ctx))
        invalid = any(
            getattr(observation.payload, "outcome", "") == "invalid"
            for observation in result.observations
        )
        if invalid:
            raise ParseError(
                "; ".join(w.message for w in result.warnings) or "invalid registry response"
            )
        report = inspect(ctx, archive.read_body(str(row["body_sha256"])), extract, result)
        # Commit evidence first: a failed or interrupted admission must leave its
        # complete proposed action available without exposing half its output.
        with database.transaction() as tx:
            staged = stage(tx, archive, inputs, str(sha), result, report, now=now, run_id=run_id)
        generation = staged.generation_id
        with database.transaction() as tx:
            before = tx.execute(
                "SELECT parse_status, parser_version FROM snapshots WHERE snapshot_id = %s",
                (unit.unit_id,),
            ).fetchone()
            try:
                # A byte-identical repeat of a held generation is held again
                # without a new generation or decision (D-0212).
                selection = staged.repeated or admit_generation(
                    database, archive, generation, now=now, run_id=run_id
                )
                if selection not in {"shadow", "accepted"}:
                    if selection != "superseded":
                        complete_token(tx, ctx.snapshot_id, inputs.work_token)
                    failures = generation_failure_codes(tx, generation)
                    replace_findings(
                        tx,
                        owner_kind="admission",
                        owner_id=inputs.unit_key,
                        findings=(
                            Finding(
                                "admission_blocked",
                                "watch",
                                ctx.watch_id,
                                "warning",
                                "Source generation retained without promotion: "
                                + selection
                                + (" (" + ", ".join(failures) + ")" if failures else ""),
                                {"generation_id": generation, "failures": failures},
                                watch_id=ctx.watch_id,
                                snapshot_id=ctx.snapshot_id,
                            ),
                        ),
                        opened_at=now,
                        run_id=run_id,
                    )
                    return ParseAttempt(ctx.source, False, selection)
                if selection == "shadow":
                    store_parse_result(
                        tx,
                        ctx,
                        result,
                        extract_version=page.EXTRACT_VERSION,
                        parser_version=page.PARSER_VERSION,
                        parsed_at=now,
                        run_id=run_id,
                        legitimate_empty=any(
                            getattr(o.payload, "outcome", "") == "not_found"
                            for o in result.observations
                        )
                        or result.legitimate_empty,
                    )
                elif (
                    tx.execute(
                        (
                            "SELECT 1 AS _value_0 FROM snapshots WHERE snapshot_id = %s AND parse_status = 'ok' AND extract_version IS NOT DISTINCT FROM %s AND parser_version IS NOT DISTINCT FROM %s"
                        ),
                        (unit.unit_id, str(page.EXTRACT_VERSION), str(page.PARSER_VERSION)),
                    ).fetchone()
                    is None
                ):
                    # Cut off to the accepted generation: admission did not
                    # run, so a failure recorded since it was accepted is
                    # cleared here, before the registry reads the status.
                    mark_parsed(
                        tx,
                        unit.unit_id,
                        extract_version=page.EXTRACT_VERSION,
                        parser_version=page.PARSER_VERSION,
                        parsed_at=now,
                    )
            except ValueError as exc:
                raise ParseError(str(exc)) from exc
            tx.execute(
                "UPDATE snapshots SET extract_status = 'ok', extract_sha256 = %s WHERE snapshot_id = %s",
                (sha, unit.unit_id),
            )
            if has_recipe_cache:
                tx.execute(
                    "UPDATE snapshots SET extract_recipe_sha256 = %s WHERE snapshot_id = %s",
                    (extract_recipe, unit.unit_id),
                )
            after = tx.execute(
                "SELECT parse_status, parser_version FROM snapshots WHERE snapshot_id = %s",
                (unit.unit_id,),
            ).fetchone()
            if tuple(before) != tuple(after):
                bump_revision(tx, "snapshots")
            # Only the newest successful snapshot may own the watch's cache.
            latest = tx.execute(
                "SELECT current_observation_snapshot_id FROM watches WHERE watch_id = %s",
                (ctx.watch_id,),
            ).fetchone()[0]
            if latest == ctx.snapshot_id:
                tx.execute(
                    "UPDATE watches SET fingerprint = %s, extract_version = %s WHERE watch_id = %s",
                    (sha, str(page.EXTRACT_VERSION), ctx.watch_id),
                )
                replace_findings(
                    tx,
                    owner_kind="parse_failure",
                    owner_id=finding_owner,
                    findings=(),
                    opened_at=now,
                    run_id=run_id,
                )
            if archive_index:
                replace_findings(
                    tx,
                    owner_kind="parse_failure",
                    owner_id=finding_owner,
                    findings=(),
                    opened_at=now,
                    run_id=run_id,
                )
            if row["via"] == "wayback":
                replace_findings(
                    tx,
                    owner_kind="archive_gap",
                    owner_id=ctx.watch_id,
                    findings=(),
                    opened_at=now,
                    run_id=run_id,
                )
                tx.execute(
                    "UPDATE watches SET state = 'sealed', next_check_at = NULL WHERE watch_id = %s",
                    (ctx.watch_id,),
                )
            # Parent content changes refresh child round pages as well as slow clocks.
            from swingset.history.origin_dispatch import managed

            if (
                row["via"] != "wayback"
                and not managed(tx, ctx.watch_id)
                and row["parser"]
                in (
                    "scoringdance.event",
                    "eepro.autoindex",
                )
            ):
                tx.execute(
                    "UPDATE watches SET next_check_at = %s WHERE parent_watch_id = %s AND state <> 'gone'",
                    (now, ctx.watch_id),
                )
            if ctx.source == "wsdc_registry":
                finish_interpretation(tx, archive, ctx.snapshot_id)
            complete_token(tx, ctx.snapshot_id, inputs.work_token)
        return ParseAttempt(ctx.source, False)
    except (ExtractError, ParseError) as exc:
        failed_report = evaluate(
            ctx.kind,
            contract_version(ctx.kind),
            (Field("$", "unknown", str(exc)),),
            Coverage((ctx.snapshot_id,), (ctx.snapshot_id,), None, None, len(result.observations)),
            guards=(
                Guard(
                    "extract_failed" if isinstance(exc, ExtractError) else "parse_failed",
                    False,
                    str(exc),
                ),
            ),
        )
        with database.transaction() as tx:
            # Failed extraction never reaches admission. Apply its obsolete
            # snapshot rule before writing a failure or changing the watch.
            if not current_snapshot(tx, inputs):
                complete_token(tx, ctx.snapshot_id, inputs.work_token)
                return ParseAttempt(ctx.source, False, "superseded")
            stage_generation(
                tx,
                archive,
                inputs,
                None if isinstance(exc, ExtractError) else sha,
                result,
                failed_report,
                now=now,
                run_id=run_id,
            )
        with database.transaction() as tx:
            before = tx.execute(
                "SELECT parse_status, parser_version FROM snapshots WHERE snapshot_id = %s",
                (unit.unit_id,),
            ).fetchone()
            tx.execute(
                (
                    "UPDATE snapshots SET parse_status = 'failed', parsed_at = %s, extract_status = CASE WHEN %s "
                    "THEN 'failed' ELSE extract_status END, extract_sha256 = CASE WHEN %s THEN NULL ELSE %s END, "
                    "extract_version = %s, parser_version = %s WHERE snapshot_id = %s"
                ),
                (
                    now,
                    isinstance(exc, ExtractError),
                    isinstance(exc, ExtractError),
                    sha,
                    str(page.EXTRACT_VERSION),
                    str(page.PARSER_VERSION),
                    unit.unit_id,
                ),
            )
            if has_recipe_cache:
                tx.execute(
                    "UPDATE snapshots SET extract_recipe_sha256 = %s WHERE snapshot_id = %s",
                    (None if isinstance(exc, ExtractError) else extract_recipe, unit.unit_id),
                )
            after = tx.execute(
                "SELECT parse_status, parser_version FROM snapshots WHERE snapshot_id = %s",
                (unit.unit_id,),
            ).fetchone()
            if tuple(before) != tuple(after):
                bump_revision(tx, "snapshots")
            replace_findings(
                tx,
                owner_kind="parse_failure",
                owner_id=finding_owner,
                findings=(
                    Finding(
                        "invalid_response" if ctx.source == "wsdc_registry" else "parse_failure",
                        "watch",
                        ctx.watch_id,
                        "error",
                        str(exc),
                        {"snapshot_id": ctx.snapshot_id},
                        watch_id=ctx.watch_id,
                        snapshot_id=ctx.snapshot_id,
                    ),
                ),
                opened_at=now,
                run_id=run_id,
            )
            if row["via"] == "wayback" and not archive_index:
                from swingset.fetch.wayback import retry_capture

                if not retry_capture(tx, ctx.watch_id, now=clock.now()):
                    tx.execute(
                        "UPDATE watches SET next_check_at = NULL WHERE watch_id = %s",
                        (ctx.watch_id,),
                    )
                    replace_findings(
                        tx,
                        owner_kind="archive_gap",
                        owner_id=ctx.watch_id,
                        findings=(
                            Finding(
                                "archive_gap",
                                "source_event",
                                str(row["source_ref"] or ctx.watch_id),
                                "warning",
                                "No further eligible archive capture after bounded parse attempts",
                                {"snapshot_id": ctx.snapshot_id},
                                watch_id=ctx.watch_id,
                                snapshot_id=ctx.snapshot_id,
                            ),
                        ),
                        opened_at=now,
                        run_id=run_id,
                    )
            if ctx.source == "wsdc_registry":
                failures = tx.execute(
                    "SELECT COUNT(*) AS _value_0 FROM snapshots WHERE watch_id = %s AND parse_status = 'failed'",
                    (ctx.watch_id,),
                ).fetchone()[0]
                retry_at = clock.now() + timedelta(
                    seconds=min(86400, 900 * 2 ** min(int(failures) - 1, 7))
                )
                tx.execute(
                    (
                        "UPDATE watches SET body_sha256 = NULL, fingerprint = NULL, etag = NULL, last_modified = "
                        "NULL, next_check_at = %s WHERE watch_id = %s"
                    ),
                    (retry_at.isoformat(), ctx.watch_id),
                )
            if ctx.source == "wsdc_registry":
                finish_interpretation(tx, archive, ctx.snapshot_id)
            complete_token(tx, ctx.snapshot_id, inputs.work_token)
        return ParseAttempt(ctx.source, True)
