# D-0297: Keep coverage rows in history backups

Recorded: 2026-12-07  
Decided by: agent, 2026-12-07, to unblock the Stage 2 rebuild drill  
Topic: Backup contents  
Supersedes: —  
Superseded by: —

## Decision

A Postgres history backup keeps every row of `coverage`. The table stays a rebuilt table: a rebuild still runs each year projection again. The restored rows only give that run its starting point.

## Why

A coverage row has a `last_changed_at` time. The [year projection](../../src/swingset/project/coverage.py) keeps the old time when a row's values are unchanged, and it writes the current time when it finds no earlier row. That time is part of the year unit's output label, and it is published.

A restore left `coverage` empty. So the rebuild stamped every row with the restore time, each year unit's label differed from the one in the backup, and the restore stopped with `rebuilt_materialization_differs`. A [test](../../tests/test_postgres_rebuild.py) that backs up, restores and rebuilds one year showed this. No other rebuilt table puts a clock time into a label.

## Alternatives and consequences

Leaving the time out of the label would run every project and link unit again once, and a release after a restore would still publish the restore time. Taking the time from the evidence would change every published coverage row and need a version bump.

The change alters the backup's row rules. A backup written before it cannot be restored by code that has it, so the rehearsal's backup 1 must be taken again.

## Links

[What still blocks Stage 2](../investigations/2026/stage-2-remaining-blockers-2026-12-07.md)
