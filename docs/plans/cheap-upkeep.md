# Make upkeep cheap

The dataset is small and the machinery around it is large. Cost follows the machinery. The database is 38 GB for about 1 GB of published tables. A backup takes more than 8 hours, a check after a code change takes 5, and a test run takes one. The [December 8 review](../../journal/investigations/2026/upkeep-cost-review-2026-12-08.md) measured it.

This plan has one idea. Make a clean [rebuild](postgres-migration/glossary.md) from the saved pages fast and repeatable. A rebuild is like working a maths problem again from the question, where today's records are like filing every scrap of working. Once working it again is quick, the filing can go.

## The numbers this plan has to move

| Measure                                      | Today                                     | Target                            | Step |
| -------------------------------------------- | ----------------------------------------- | --------------------------------- | ---- |
| Database size                                | 38 GB                                     | under 10 GB, then under 5 GB      | 3, 4 |
| Proof after a code change                    | 5 h 25 m, on a private copy               | under 1 hour, with no hand review | 4    |
| Recovery drill                               | 22 to 29 hours (estimate), by hand        | the same job as the proof, weekly | 4    |
| One backup, before its restore check         | 8 h 36 m                                  | under 15 minutes                  | 1, 5 |
| Backups a week                               | up to 9 planned                           | 2 or 3                            | 1    |
| Acquire and derive, scheduled time on a week | up to 268 hours; the mean is not recorded | measured, then under 20 hours     | 0, 1 |
| Source lines                                 | 121,846                                   | under 80,000                      | 2, 4 |
| Tables                                       | 141                                       | about 100, then fewer             | 2, 4 |
| Full test suite                              | 62 to 71 minutes                          | under 15 minutes                  | 2    |
| Core tests                                   | 229 seconds                               | under 180 seconds                 | 2    |

The targets for steps 3 to 5 are estimates. Step 0 and each step's own first measurement confirm or correct them.

## When this may start

Not before [gate 3](postgres-migration/8-stage-3.md) passes and the server has run clean for a week. Until then every source change risks a new 5-hour check and the January 1 deadline. Only two things may happen earlier: this page, and fixes to the scheduler budgets in step 1 if stage 3 needs them to run at all.

After the switch this plan takes the weekly maintenance session, one step at a time and in order. The owner may give it more.

## Rules for every step

1. **Measure first.** A step starts from a receipt and ends with one that shows its number moved ([AGENTS.md](../../AGENTS.md)).
2. **Each step ends smaller.** It must leave fewer lines, fewer tables or fewer hours than it found. A step that adds a mechanism names the one it deletes in the same change.
3. **Each step fits one session.** If it does not, split it. Do not stretch it.
4. **Checking** follows the table in AGENTS.md. Steps 3 and 5 delete data or change recovery, so each needs an independent check and both receipts.
5. **Stop rule.** If a step's first measurement shows that the gain is under a third of its target, stop and write that down. Do not build around it.

## Steps

### 0. Measure one week on the server

No receipt records what an average tick costs, how many bytes arrive a week, or how often a registry refresh changes anything. For one week record, for each service: CPU seconds (from the container's `cpu.stat`), ticks, ticks that found work, requests, changed pages and units derived. Record one backup's phases and one build. No code changes.

Done when one receipt holds these numbers and the table above is corrected from them.

### 1. Cuts that need no new design

- **Fit the scheduler's budgets to the jobs.** The scheduler stops a backup after 2 hours and a release tick after 30 minutes (`deploy/scheduler.py`). A backup measured 8 h 36 m, and the release takes its own backup first. Stage 3 needs this fixed or waived before its first backup.
- **Check a backup's bytes once after upload and once inside the restore.** Today four passes take 4 h 28 m. Dropping the local pass and one checker pass saves about 2 h 10 m ([queue item 49](README.md#maintenance-queue)).
- **Publish weekly until backups are short.** The goal is a better dataset each week, and builds run daily ([D-0245](../../journal/decisions/0245-cap-the-database-at-50-gb-and-build-daily-after-the-reclaim.md)). Each publication takes a backup first. Weekly publication means about 3 backups a week where daily means 9. This is the owner's call.
- **Make an idle tick cost seconds.** Derive spent 57% of tick time between units, mostly choosing the next one. [After-switch item 12](postgres-migration/9-after-switch.md#hardening-and-speed) computes each unit's dependency fingerprints once, not four times. Let the hourly release tick exit at once when no build is due.

Done when a second week's receipt shows backup hours and loop CPU both down by half or more.

### 2. Delete what the switch makes dead

- Code only the migration needed: about 16,000 source lines and 15,900 test lines. Most is the rehearsal layer in `src/swingset/deploy/` and the importers in `src/swingset/state/`.
- Nix (3,246 lines) and the second copy of the watchdog, as [after-switch item 14](postgres-migration/9-after-switch.md#housekeeping) already says.
- The three September storage benchmark tools in `journal/tools/runtime/` (about 3,000 lines) and their tests.
- The `event_*` observation tables, which feed nothing published. The check ran on October 3, and the removal waits for the owner. It would bring 141 tables down to about 101 ([architecture plan](architecture.md), owner decision 2).
- Archive the stage 2 plan page and the rehearsal journal. End the Stage 2 waivers in AGENTS.md.

Then fix the tests. Find why the full suite doubled between December 3 and 7 with 25 more cases. Keep a per-file timing report from every full run. Apply the [September test review](../../journal/investigations/2026/pytest-suite-review-2026-09-18.md)'s reductions, which were never made.

Done when source is under 100,000 lines and the full suite is under 15 minutes, both on a receipt.

### 3. Keep in Postgres only what something reads

The owner asked for this on December 8. It does not depend on step 2, so it goes first if both are ready.

A row earns its place in one of three ways:

1. It cannot be made again from the saved pages and the hand-kept inputs: what was fetched and when, decisions, publications.
2. It is the current answer that something reads: the published tables and the newest parse of each page.
3. It is a log entry under 30 days old.

Old answers, the records of how old answers were made, and older logs do not. Measured against that rule ([current rows](../../journal/evidence/runtime/upkeep-review-2026-12-08/current-rows.json)):

| What                                                          | Size now | What the rule keeps                                                                                                                     | Pass |
| ------------------------------------------------------------- | -------- | --------------------------------------------------------------------------------------------------------------------------------------- | ---- |
| Dependency lists                                              | 21.6 GB  | about 0.2 GB: the 71,445 lists that current results reach. 149 lists hold 15 GB, and each is a full copy of the registry placement rows | 1    |
| Row references and payloads, a second copy of each result     | 5.5 GB   | the 70% of references that current results own; none once step 4 is done                                                                | 1, 2 |
| Generation rows, the eviction list and equivalences           | 1.4 GB   | 36,652 of 664,746 generations                                                                                                           | 1    |
| Work attempt log, 1.5 million rows, 97% of them successes     | 0.7 GB   | 30 days, and the failures                                                                                                               | 1    |
| Identity link history, 2.66 million rows for 291,497 subjects | 2.4 GB   | the 1,839 revoked rows and each real change of answer; 1.27 million rows are superseded and 737,121 unresolved                          | 1    |
| Parse results, 304,406 accepted for 35,871 pages              | 1.4 GB   | one for each page; the recipe text repeated on every row is the largest column                                                          | 1    |
| Index from each scope to its rows                             | 1.2 GB   | none once step 4 is done                                                                                                                | 2    |
| Operations logs: admissions, their dependencies, backup files | 0.6 GB   | 30 days                                                                                                                                 | 1    |
| Published tables and the rows that support them               | 1.9 GB   | all of it                                                                                                                               | —    |
| Fetch records, plans, findings, decisions and releases        | 1.5 GB   | all but the `event_*` tables of step 2                                                                                                  | —    |

**Pass 1** deletes what is dead today. It should bring 38 GB to about 10 GB.

Start with a count on a scratch copy, not a deletion. Today's backup rules keep 17.4 million keys across all 141 tables as history, so many of these rows are pinned by a rule. For each row of the table above, count the rows a rule pins and name the rule. Then each rule either goes, with a decision record, or its rows wait for pass 2. Apply the stop rule to that count.

Three choices in pass 1 are the owner's:

- Dropping the lists reverses the permanent labels of [D-0119](../../journal/decisions/0119-bound-state-by-interning-and-one-closure.md). The [architecture plan](architecture.md) (owner decision 4) sized it at 16.1 GB in October.
- Link history exists so that a correction keeps its past and a rejected match never returns. It holds about 9 rows for each subject, which suggests that most rows record a re-run and not a correction. Count first how many rows differ from the row before them.
- A 30-day limit on logs.

**The lists of current results may not be needed either.** The staleness check in `state/derivations.py` builds a unit's list again from the live rows, hashes it and compares that hash with one stored on the generation row. It does not read the stored list. A search of the code found these readers of a current result's stored list:

- calendar pacing, which reads one version number;
- a fallback for links made before schema 35;
- a check that a stored proof is byte for byte the same;
- the verify run;
- the collector.

A hash, or the read keys in `derivation_reads`, could serve each. This comes from reading the code on December 8, and no test has shown it. Check each reader before pass 2 removes the table.

**Pass 2** follows step 4. Once a rebuild is the proof, nothing reads the second copy of each result or the index of rows, and they go. The target is under 5 GB: the published tables, the fetch records, the decisions and one parse for each page.

Pass 1 cannot run before the switch. A deletion in the rehearsal database would undo its audit and the backup now running. Stage 3 imports production again, and trimming production first would mean the rehearsal no longer matches the switch.

Done when the live database is under 10 GB after pass 1 and under 5 GB after pass 2, and a backup, a restore check and a release pass after each.

### 4. Make a clean rebuild the proof

This is the step the rest depend on. It has four parts, in order.

1. **Find the slow part of a unit.** A writing unit took 0.82 seconds on Postgres. The [October estimate](../../journal/investigations/2026/stage-0-measurements-2026-10-19.md) put the whole graph at 35 minutes on two processes; it took 5 h 25 m. Profile a thousand units on a scratch copy and fix what the profile names.
2. **Make output repeat.** Two rebuilds from the same pages must give the same bytes. Today output reads the clock's year, processing times and run ids. Take the year and the seen dates from the pages' own fetch times. That changes what two published date columns mean, so it needs a decision record. The test: rebuild twice on scratch and compare.
3. **Use the cores.** In October production's derive ran as one process, bound by one CPU. Two processes ran a sample 1.75 times faster. Check first which kinds of unit can safely run side by side.
4. **Swap the proofs.** A weekly job rebuilds everything on the scratch server and compares the published tables with the live ones. That one job replaces the whole-graph check, the hand review of its differences and the rebuild drill. New code is then proved by that job before it goes live.

Part 4 lets these go: declared transform versions and the re-key ([D-0264](../../journal/decisions/0264-declared-transform-versions-and-differential-proofs-decide-re-derivation.md)), captured input bundles (952 MB in October), the private-copy supervisor and its free-space rule, and the full re-queue each January 1. It reverses requirements R5 and R6 of the [migration](postgres-migration/1-requirements.md#requirements), which exist because a re-derivation costs hours. That is the owner's call.

Done when the weekly job finishes in under an hour, two runs in a row match, and one code change has shipped on its proof alone.

### 5. Back up only what a rebuild needs

Once a rebuild repeats, a backup needs no derivation records. Keep the history tables whole in their own schemas, so a plain [`pg_dump`](https://www.postgresql.org/docs/17/app-pgdump.html) of those schemas works. The [hosting plan](postgres-migration/4-hosting.md#backups-and-recovery) rejected `pg_dump` only because history was picked row by row. Page files are written once, so upload only new ones. Hand-kept inputs already live in the repository.

Any image can then restore any backup. That ends the rule that a backup restores only with the image that wrote it, which turned each stage 2 fix into a repeat of hours-long steps.

Done when a backup takes under 15 minutes, the weekly job in step 4 starts from a restored backup, and the custom export code is deleted.

### 6. Fetch less

The registry takes 1,500 requests a day and cannot say what changed, and dancers are four fifths of the units that write. Step 0 shows how often a refresh changes a dancer. If few do, refresh dancers seen at an event in the last two years at today's pace, and the rest every quarter. Fewer requests is also the project's own [fetching rule](../reference/fetching.md). This changes a source policy, so it needs a decision record.

### 7. Fewer guards between a person and a job

About 21 of stage 2's 33 days went to our own limits and guards, and one operation passes about 20 layers.

- Every job longer than ten minutes checks all its inputs in its first minute, and has a mode that does only that.
- Limits live in one file, with one way to waive them.
- Remove the rehearsal policy files and operator profiles that only the dry run used.
- Price a small host of Swingset's own. Eight of the fifteen hosting parts exist because the server is shared, and two more in part. The guardian, the proxy, the resolver, the relay and the scratch server are among them. This spends money, so it is the owner's call.

## Owner decisions

1. Publish weekly until a backup is short (step 1).
2. Remove the `event_*` observation tables (step 2; open since October 3).
3. Drop dependency records nothing current reaches (step 3; open since October). Also in step 3: trim link history to real changes, and keep logs for 30 days.
4. Let a fast rebuild replace declared versions and the re-key (step 4).
5. Defer the `gov` approval tables until a measured need. Two of the eight override tables have no rows, and each table adds approval chains to test and run ([after-switch items 5 to 7](postgres-migration/9-after-switch.md#decisions-into-gov)).
6. Price a dedicated host (step 7).

## Not in scope

New sources, data quality, the catalog and the API. This plan also changes nothing about how politely pages are fetched, except to fetch fewer.

## Receipts

- [Database sizes, 2026-12-08](../../journal/evidence/runtime/upkeep-review-2026-12-08/receipt.json)
- [Which rows are current, 2026-12-08](../../journal/evidence/runtime/upkeep-review-2026-12-08/current-rows.json)
- [Dependency lists by size and reach, 2026-12-08](../../journal/evidence/runtime/upkeep-review-2026-12-08/dependency-lists.json)
