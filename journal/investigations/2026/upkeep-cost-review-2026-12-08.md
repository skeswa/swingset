# Why upkeep costs so much machine time and agent time

Date: 2026-12-08  
Type: Investigation  
Topic: Recurring compute, storage and working time  
Related plan: [Make upkeep cheap](../../../docs/plans/cheap-upkeep.md)

## Summary

The owner asked for a plan to cut the compute and time the dataset needs, while stage 2 of the Postgres move finishes. Three read-only reviews measured the repository and its receipts, and one read-only query measured the rehearsal database. They changed no code and no data.

The main finding: cost follows the bookkeeping, not the data. The saved page bodies were 129 MB compressed in October, and the hand-kept inputs are 165 KB. The database around them is 38 GB, and 29 GB of that records how results were derived. Every job that reads the whole database pays for those records: the backup, the import, the whole-graph check and the rebuild.

## Context

This follows the form of the [September process review](process-review-2026-09-20.md), which asked why no release had shipped. Its rules cut the paperwork. They did not cut the machinery, which has since doubled. The newest recorded publication is commit `790a604`, verified on November 5.

## Findings

**Most of the database is derivation records.** The `derive` tables hold 29 GB of 38 GB. One table of dependency lists, `derivation_dependency_sets`, holds 21 GB. Of its 767,552 lists, a derivation generation names 315,097. The database keeps 664,746 generations for 36,652 units, about 18 for each unit ([measurement](../../evidence/runtime/upkeep-review-2026-12-08/receipt.json)). The [September investigation](derivation-invalidation-2026-09-23.md) and the [October survey](platform-survey-2026-10-19.md) both reported this table. It was imported whole.

**Almost none of those records belong to a current result.** Current results reach 71,445 of the lists, which store about 0.2 GB of the 21 GB. Another 149 lists store 15 GB. Each of those is one full copy of the registry placement rows, written as text ([list sizes](../../evidence/runtime/upkeep-review-2026-12-08/dependency-lists.json)). Of 664,746 generations, 36,652 are current. Link history holds 2.66 million rows for 291,497 subjects, and 1.27 million are superseded. Parse results hold 304,406 accepted rows for 35,871 pages. Yet the December 7 backup kept 17.4 million keys as history under today's rules, so a rule pins many of these rows ([measurement](../../evidence/runtime/upkeep-review-2026-12-08/current-rows.json)).

**The loops are scheduled to run most of the time.** Acquire and derive each start every 5 minutes with a 4-minute budget, which is 2,016 starts a week each. Only the longest ticks are recorded, at 4 to 7 minutes. No receipt records the average tick, so the true load is unknown. In October derive spent 57% of each tick between units and 21% inside them ([stage 0 measurements](stage-0-measurements-2026-10-19.md)).

**A code change re-runs work that gives the same answer.** Six near-full re-derivations ran between September 23 and October 15. The five with a recorded time took 5 to 24 hours each. In September, 99.98% of replaced generations had the same output as before ([plan](../../../docs/plans/derivation-invalidation.md)). On Postgres the whole-graph check takes 5 h 25 m. The October estimate for it was 35 minutes. A unit that writes took 0.82 seconds on average in the November 24 check; on SQLite the median dancer unit took 0.018 seconds.

**Planned backups would cost more than everything else.** The December 7 backup ran 8 h 36 m before its restore check began. It checked the same set's bytes four times, for 4 h 28 m. The [hosting plan](../../../docs/plans/postgres-migration/4-hosting.md#backups-and-recovery) takes a backup twice a week and before every publication, and builds are daily. The rebuild drill is estimated at 22 to 29 hours and has never run.

**The server's scheduler would stop both jobs early.** `deploy/scheduler.py` ends a task when its budget runs out. The backup tasks get 7,200 seconds and the release tick gets 1,800, and the release takes its own backup first. This is read from the code and no run has shown it. It is now a stage 3 row in the [blocker table](stage-2-remaining-blockers-2026-12-07.md#blockers).

**New input is small.** The registry uses its full 1,500 requests every recorded day and has no way to ask what changed. On October 3 about 15% of requests stored a changed page. Bytes fetched a week and events changed a week are not recorded.

**Half the code is not the product path.** Source is 121,846 lines, up from about 51,000 on September 20. The path from fetch to publish is 53% of it. Safety and operations code is 34%, and code only the migration needs is 13% (16,073 lines, with 15,890 lines of tests). The database has 141 tables. About 40 `event_*` tables watch the scheduler from inside, and most feed nothing published ([architecture plan](../../../docs/plans/architecture.md), owner decision 2).

**The full test suite takes six times longer than in September.** It went from 637 seconds to between 62 and 71 minutes, while cases grew from 2,998 to 5,453. Between December 3 and 7 it doubled with 25 more cases, and no cause is recorded. No per-file timing is kept.

**Stage 2 lost most of its days to limits of our own.** Of the 33 days since November 5, about 21 went to our own time limits, expired holds and guards. About 4 went to inputs that a long run checked only near its end, and under 2 to product defects. One operation passes about 20 safety layers. Eight of the fifteen hosting parts exist because the server is shared with other apps, and two more in part.

**Rebuilds do not repeat exactly.** Output depends on the clock's year, on processing times and on run ids. So a backup also keeps chosen derivation records, to let a rebuild match ([D-0272](../../decisions/0272-retain-selected-derivation-provenance.md)). Choosing the history rows took 2 h 5 m of the December 7 backup.

## Conclusion and follow-up

A clean rebuild from the saved pages is the cheapest proof there is, but today it is too slow and does not repeat. Much of the costly machinery exists to avoid that rebuild. The [plan](../../../docs/plans/cheap-upkeep.md) makes the rebuild fast and repeatable first, then removes what it replaces. Nothing in it starts before the switch.

## Evidence and reproduction

- Database sizes: the [receipt](../../evidence/runtime/upkeep-review-2026-12-08/receipt.json) lists each query.
- Current rows: the [second receipt](../../evidence/runtime/upkeep-review-2026-12-08/current-rows.json) gives the counts and their limits.
- Backup phases: the [December 7 receipt](../../evidence/runtime/postgres-stage2-2026-11-25/backup1-dec07-terminal.json), `phase_seconds`.
- Graph check timing: the [November 24 receipt](../../evidence/runtime/postgres-stage2-2026-11-24/full-graph-terminal.json), `timing`.
- Code counts are `wc -l` over `src/swingset` and `tests` at source `fcbf7ccf`. The split by purpose is one reviewer's reading of each module.
- Stage 2 days by cause are one reviewer's reading of the [rehearsal journal](stage-2-server-rehearsal-2026-11-05.md). Treat them as rough.
