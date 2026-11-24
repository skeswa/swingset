# D-0296: Leave operator scratch out of history backups

Recorded: 2026-12-07  
Decided by: agent, 2026-12-07, to unblock Stage 2 backup 1  
Topic: Backup contents  
Supersedes: —  
Superseded by: —

## Decision

A Postgres history backup leaves out operator scratch found in the state directory. That is everything under `operations/` and four loose files: `dcn-origin-event-days.json`, `dcn-origin-robots-cache.json`, `overnight-registry-result.json` and `overnight-registry-worker.py`. The backup neither copies nor deletes them. They stay on the state volume, in production and in the frozen source checkpoint. Any other unknown file still stops a backup.

## Why

The [backup file rules](../../src/swingset/state/postgres_backup.py) refuse a state file that no rule names. Production's SQLite checkpoint copies every loose file, so the import brought 5,547 such files to the rehearsal volume. The December 3 backup would have stopped on them after exporting every table.

`operations/` holds 3.3 GB of helper scripts, reports, source-tree copies and rehearsal output from September and October operations. No pipeline code reads it. The project already keeps logs, helper scripts and rehearsal output out of retained evidence, and the journal holds each operation's compact receipt ([evidence rules](../evidence/README.md)). The backup treats `runs/` and `verification/` the same way. Two loose files came from the [DCN fixture runner](../investigations/2026/dcn-origin-runner-2026-09-17.md). The other two are a registry worker script and its result.

## Alternatives and consequences

Keeping them would match production's checkpoint and lose nothing, at 3.3 GB in the backup bucket and in every restore. To reverse this before the switch, change the rule and take a new backup. After production's old state directory is retired, a restore cannot bring these files back.

## Links

[Backup 1 findings](../investigations/2026/stage-2-server-rehearsal-2026-11-05.md#december-7-three-file-checks-that-backup-1-could-not-pass)
