"""Captured-map file closure cannot silently omit historical raw evidence."""

from __future__ import annotations

import gzip
import hashlib
import json

import pytest
from test_postgres_schema import fresh_database  # noqa: F401

from swingset.fetch.archive import Archive, canonical
from swingset.state import history_catalog as history
from swingset.state import postgres_backup as backup
from swingset.state import postgres_files
from swingset.state import postgres_schema as schema


def test_source_pack_manifest_reader_streams_escaped_unicode(tmp_path):
    captures = [{"body_sha256": "a" * 64, "note": '雪/😀\\"\n'}] * 1000
    encoded = json.dumps(
        {
            "manifest": json.dumps(captures, ensure_ascii=True),
            "report": "large report" * 100_000,
            "result": "{}",
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    path = tmp_path / "pack.gz"
    path.write_bytes(gzip.compress(encoded))
    assert list(postgres_files._manifest_entries(postgres_files._packed_manifest(path))) == captures
    for malformed in ("[{},]", "[{}{}]", "{}", "[1]", "[{}", "[] garbage"):
        with pytest.raises(ValueError):
            list(postgres_files._manifest_entries(iter(malformed)))


def test_selected_raw_file_must_be_present_in_captured_mapping(fresh_database, tmp_path):  # noqa: F811
    _, _, conn = fresh_database
    schema.migrate(conn)
    archive = Archive(tmp_path / "state")
    digest = archive.store_body(b"fixture robots")
    conn.execute(
        'INSERT INTO "fetch".hosts(host,robots_sha256) VALUES(%s,%s)', ("example.test", digest)
    )
    backup.prepare(conn)
    name = archive.blob_path(digest).relative_to(archive.state_dir).as_posix()
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        with pytest.raises(ValueError, match="missing captured file"):
            backup.export(conn, tmp_path / "missing", files={}, runtime_identity="fixture")
        result = backup.export(
            conn,
            tmp_path / "complete",
            files={name: archive.blob_path(digest)},
            runtime_identity="fixture",
        )
    assert result["file_closure"]["required_files"] == 1


def test_input_bundle_member_missing_or_corrupt_rejects_export(fresh_database, tmp_path):  # noqa: F811
    _, _, conn = fresh_database
    schema.migrate(conn)
    member = tmp_path / "config.toml"
    member.write_bytes(b"fixture captured input")
    manifest = {"config.toml": hashlib.sha256(member.read_bytes()).hexdigest()}
    digest = hashlib.sha256(canonical(manifest)).hexdigest()
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_bytes(canonical(manifest))
    conn.execute("INSERT INTO ops.meta(key,value) VALUES('input_bundle_hash',%s)", (digest,))
    history.prepare(conn)
    files = {f"inputs/{digest}/manifest.json": manifest_path}
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        history.select_history(conn)
        with pytest.raises(ValueError, match="missing captured file"):
            postgres_files.verify(conn, files, {})
        files[f"inputs/{digest}/config.toml"] = member
        assert postgres_files.verify(conn, files, {})["input_bundles"] == 1
        member.write_bytes(b"corrupt")
        with pytest.raises(ValueError, match="member digest"):
            postgres_files.verify(conn, files, {})


def test_legacy_equivalence_code_witness_is_required_by_live_and_offline_closure(
    fresh_database,  # noqa: F811
    tmp_path,
):
    from test_history_catalog import seed_history
    from test_legacy_recipes import SCOPE, bundle

    from swingset.state.legacy_recipes import MissingLegacyRecipes

    _, _, conn = fresh_database
    seed_history(conn)
    identity, group, files = bundle(tmp_path / "captured")
    recipe = canonical(
        {
            "accepted_inputs": [
                ["pipeline", "recipe/env", "b" * 64],
                ["pipeline", SCOPE, hashlib.sha256(canonical(group)).hexdigest()],
            ]
        }
    ).decode()
    conn.execute(
        "INSERT INTO evidence.source_equivalences(unit_key,input_fingerprint,generation_id,recipe_json,work_token,created_at,run_id) VALUES('history-unit','legacy-scope-input','source-previous',%s,'original-token','2026-11-04T00:00:00Z','history-run')",
        (recipe,),
    )
    backup.prepare(conn)
    target = tmp_path / "history"
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        with pytest.raises(MissingLegacyRecipes):
            backup.export(conn, tmp_path / "missing-code", files={}, runtime_identity="fixture")
        result = backup.export(conn, target, files=files, runtime_identity="fixture")
    assert result["file_closure"]["legacy_code_scopes"] == 1
    assert result["file_closure"]["input_bundle_hashes"] == [identity]
    assert backup.verify(target)["complete"]

    # Removing the witness and rewriting every declared file entry still leaves
    # the independent COPY recipe reader with an unresolved code reference.
    import shutil

    shutil.rmtree(target / "files" / "inputs")
    manifest = json.loads((target / "history.json").read_bytes())
    manifest["files"] = {
        name: value for name, value in manifest["files"].items() if not name.startswith("inputs/")
    }
    manifest["file_closure"]["input_bundle_hashes"] = []
    (target / "history.json").write_bytes(canonical(manifest))
    with pytest.raises(MissingLegacyRecipes):
        backup.verify(target)


def test_older_manifest_may_lack_partitions_but_a_pointer_manifest_may_not(
    fresh_database,  # noqa: F811
    tmp_path,
):
    """The December 3 server backup stopped on a partition only an older manifest named."""
    _, _, conn = fresh_database
    schema.migrate(conn)

    def sidecar(label: str) -> tuple[str, bytes]:
        body = canonical({"generations": [], "partition": label})
        return hashlib.sha256(body).hexdigest(), body

    kept, kept_body = sidecar("kept")
    gone, _ = sidecar("left out of the source checkpoint")
    kept_path = tmp_path / "kept-sidecar.json"
    kept_path.write_bytes(kept_body)
    manifest_body = canonical({"built": [["events/1", kept], ["events/2", gone]]})
    manifest = hashlib.sha256(manifest_body).hexdigest()
    manifest_path = tmp_path / "release-manifest"
    manifest_path.write_bytes(manifest_body)
    conn.execute(
        "INSERT INTO ops.objects(class,digest,raw_bytes,stored_bytes,stored_at) VALUES('release_manifest',%s,%s,%s,'2026-10-28T02:20:01Z')",
        (manifest, len(manifest_body), len(manifest_body)),
    )
    kept_name = f"partitions/{kept[:2]}/{kept}/sidecar.json"
    files = {
        f"objects/release_manifest/{manifest[:2]}/{manifest}": manifest_path,
        kept_name: kept_path,
    }
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "manifest.json").write_bytes(
        canonical({"release_policy": {"mode": "partitioned", "manifest_digest": manifest}})
    )
    (candidate / "BUILT").write_bytes(
        canonical(
            {
                "manifest_hash": hashlib.sha256(
                    (candidate / "manifest.json").read_bytes()
                ).hexdigest()
            }
        )
    )
    (candidate / "PUBLISHED").write_bytes(b"{}")
    pointer = {
        **files,
        "candidates/cand_fixture/BUILT": candidate / "BUILT",
        "candidates/cand_fixture/_meta/manifest.json": candidate / "manifest.json",
        "candidates/cand_fixture/PUBLISHED": candidate / "PUBLISHED",
    }
    backup.prepare(conn)
    target = tmp_path / "history"
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        exported = backup.export(conn, target, files=files, runtime_identity="fixture")
        assert exported["file_closure"]["partial_release_manifests"] == [manifest]
        assert set(exported["files"]) == set(files)
        closure = postgres_files.verify(conn, files, {})
        assert closure["release_manifests"] == 1
        assert closure["partial_release_manifests"] == [manifest]
        assert closure["unretained_partition_artifacts"] == 1
        assert closure["required_files"] == 2
        # The baseline's manifest is what recovery reads, so it stays strict.
        with pytest.raises(
            ValueError, match=f"missing captured file: partitions/{gone[:2]}/{gone}"
        ):
            postgres_files.verify(conn, pointer, {"baseline_candidate": "cand_fixture"})
        # A partition that is present is checked whichever manifest names it.
        kept_path.write_bytes(b"{}")
        with pytest.raises(ValueError, match="sidecar identity differs"):
            postgres_files.verify(conn, files, {})
        kept_path.write_bytes(kept_body)
        # A listed file that vanished is still a failure, not an older partition.
        kept_path.unlink()
        with pytest.raises(ValueError, match="missing captured file: " + kept_name):
            postgres_files.verify(conn, files, {})
    # The separate restore-side check accepts the same backup.
    assert backup.verify(target)["complete"]
