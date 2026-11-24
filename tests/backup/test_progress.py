import io
import json
import threading

import pytest

from swingset.backup import progress


def test_blocked_phase_emits_latest_counters_until_terminal(monkeypatch, capsys):
    heartbeat = threading.Event()

    class Stream(io.StringIO):
        def write(self, line):
            length = super().write(line)
            record = json.loads(line)
            if record["status"] == "heartbeat" and record.get("tables_done") == 3:
                heartbeat.set()
            return length

    sink = Stream()
    monkeypatch.setattr(progress.sys, "stderr", sink)
    monkeypatch.setattr(progress, "_INTERVAL", 0.02)
    with progress.operation("backup"):
        progress.identify_set("set_20261203T123456Z")
        progress.report("export_tables", tables_done=0, tables_total=141, table="runs")
        progress.report("export_tables", tables_done=3, tables_total=141, table="meta")
        assert heartbeat.wait(3)
        progress.report("verify_manifest")
    rows = [json.loads(line) for line in sink.getvalue().splitlines()]
    sample = next(
        row for row in rows if row["status"] == "heartbeat" and row.get("tables_done") == 3
    )
    assert (sample["tables_done"], sample["tables_total"], sample["table"]) == (3, 141, "meta")
    assert sample["set_id"] == "set_20261203T123456Z"
    assert sample["elapsed_s"] >= sample["phase_elapsed_s"] >= sample["unchanged_s"] >= 0
    assert len({row["run_id"] for row in rows}) == 1
    assert rows[-1]["status"] == "completed" and "tables_done" not in rows[-1]
    progress.report("outside_operation")
    assert "outside_operation" not in sink.getvalue()
    assert not capsys.readouterr().out


def test_nested_operations_keep_separate_errors_and_scope(capsys):
    with pytest.raises(ValueError):
        with progress.operation("backup"):
            progress.report("upload", files_done=1)
            progress.identify_set("private-path-or-dsn")
            with progress.operation("backup_check"):
                progress.report("verify_manifest")
            try:
                raise OSError("private-path-or-dsn")
            except OSError as cause:
                progress.cleanup_failed("rollback", cause)
                raise ValueError("secret-row-value") from cause
    output = capsys.readouterr().err
    assert "private-path-or-dsn" not in output and "secret-row-value" not in output
    rows = [json.loads(line) for line in output.splitlines()]
    assert len({row["run_id"] for row in rows}) == 2
    assert any(row["status"] == "completed" and row["operation"] == "backup_check" for row in rows)
    assert rows[-2]["cleanup_step"] == "rollback" and rows[-2]["error_type"] == "OSError"
    last = rows[-1]
    assert (last["phase"], last["status"], last["files_done"]) == ("upload", "failed", 1)
    assert last["error_type"] == "ValueError" and last["underlying_error_types"] == ["OSError"]
