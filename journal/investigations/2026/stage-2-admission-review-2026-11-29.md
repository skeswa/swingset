# Decisions on the 103 Shared admission holds

On November 29, 2026, we reviewed every parse waiting for an admission decision on the Shared Postgres rehearsal database. **Retain all 103 holds.** Each snapshot is still selected, and its archived input, extract and failed check agree. Zero qualify for admission or removal as obsolete. The other 14 queue entries are nine waits for input and five previously reviewed source gaps. [Earlier queue reconciliation](stage-2-server-rehearsal-2026-11-05.md#november-29-manual-registry-and-failed-parse-reconciliation).

## Decisions by source

|                 Entries | Finding                                                                                                                                                                                                                                                     | What would reopen the case                                                                                                                                                                                                                                                               |
| ----------------------: | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 74 scoring.dance events | All 74 archived pages say the results are unpublished. Each extract has an empty round list and no event date. The source scan found no full date in the visible text or the checked date metadata.                                                         | A dated source page for the same event that documents which results are available. [Event admission review](h6-contract4-review-2026-09-13.md).                                                                                                                                          |
| 23 scoring.dance rounds | On 25 rows, the sheet shows a placement or callback alongside a conflicting remark. The current contract holds the entire round.                                                                                                                            | An organizer correction for the disputed result, or the planned support for holding individual results. [Owner decision](../../decisions/0240-round-contract-5-blocks-remarks-that-contradict-the-shown-outcome.md) and [row-level plan](../../../docs/plans/row-level-result-holds.md). |
|  2 scoring.dance rounds | Both have two tables. Event 190, round 2959 has an unresolved blank heading in table 0, column 2. Event 272, round 4909 has it in table 1, column 2.                                                                                                        | Establish what the column names in that particular table and qualify the interpretation. The reviewed single-table partner rule covers a different layout. [Column review](admission-adjudication-2026-10-06.md).                                                                        |
|          2 EEPro rounds | Midnight Madness 2025 has both `mm2025/Strictlies.html` and `mm2025/strictlies.html`. The two archive bodies and extracts match byte for byte. Both report 143 source rows. One table has 12- and 13-cell rows, and both reports fail the extra-cell check. | Resolve the canonical event and the extra trailing cell, then verify a single set of results. [Duplicate cleanup](../../../docs/plans/README.md) and [sheet review](admission-adjudication-2026-10-06.md).                                                                               |
| 2 WSDC registry lookups | Both responses, for IDs 24207 and 26616, lack a first and last name. Each fails the identity check.                                                                                                                                                         | An identity-bearing registry response for that ID. [Identity review](h6-contract4-review-2026-09-13.md).                                                                                                                                                                                 |

## Case index

The 74 undated scoring.dance event IDs are 2, 3, 4, 6, 8, 11, 12, 13, 15, 17, 20, 21, 24, 28, 30, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 47, 49, 64, 72, 77, 87, 109, 111, 120, 123, 210, 212, 217, 226, 266, 284, 293, 303, 350, 388, 400, 402, 406, 417, 421, 426, 429, 430, 431, 432, 433, 434, 435, 439, 442, 448, 451, 453, 454, 455, 456, 457, 458, 459, 460, 461, 462, 463.

The following locators identify every disputed result on the 23 held rounds. Tables are numbered from zero and data rows from one, as in the admission reports.

| Event ID | Round ID | Disputed data rows             |
| -------: | -------: | ------------------------------ |
|       85 |     1086 | table[0] row 1                 |
|      130 |     1953 | table[0] row 11                |
|      130 |     1955 | table[0] row 13                |
|      164 |     2733 | table[0] row 12                |
|      224 |     3157 | table[0] row 1                 |
|      244 |     3573 | table[1] row 13                |
|      250 |     3623 | table[0] row 12                |
|      270 |     4039 | table[0] row 11                |
|      297 |     5302 | table[0] row 10                |
|      304 |     4273 | table[0] row 4                 |
|      304 |     4303 | table[0] row 4                 |
|      306 |     4355 | table[0] row 6                 |
|      324 |     4746 | table[0] row 16                |
|      332 |     5846 | table[0] row 2                 |
|      349 |     5039 | table[0] row 3                 |
|      354 |     5011 | table[0] row 21                |
|      384 |     6127 | table[0] row 6, table[0] row 7 |
|      398 |     5763 | table[0] row 1, table[0] row 3 |
|      409 |     5928 | table[0] row 2                 |
|      428 |     6585 | table[0] row 4                 |
|      438 |     6454 | table[0] row 8                 |
|      444 |     6702 | table[0] row 1                 |
|      444 |     6703 | table[0] row 3                 |

## Effect on release B

Thirteen of the 103 snapshots appear among the inputs recorded by current project or link jobs. They are scoring.dance events 2, 3, 4, 6, 8, 15, 17, 87, 400, both EEPro sheets and both registry profiles. The other 90 have no reference in those records. None of the 103 exact source units has an accepted generation in its history. Seventy retain a legacy snapshot pointer. Those pointers remain intact. The partitioned build can proceed with holds present. Its manifest and row-level support will show which partitions are current, retained from a prior build or withheld. [Publication policy](../../../src/swingset/publish/safety.py).

## Verification

Read-only checks on rhuidean matched all 103 enqueue tokens to their latest attempts and verified the archived body and extract digests. Eighty tokens matched the held generation directly. For the other 23, the database records that the new attempt produced the same held result. An independent reviewer checked all 103 against accepted history and the dependency records of 36,650 current project or link scopes. The final read returned the same roster and 117 queue entries, with zero active admissions. The review made no database changes or source requests.

The before and after roster files have SHA-256 `b21ed44b544cccb544ad408f42e90dee7e82d5acadc0a3aa8922e1d6117a46b1`. The independent review digest is `b6638ed67acb27f7a435221594095dc26f274e0d17b2860f9195fa2721d95785`. The per-snapshot decision CSV digest is `273cb600b727d736a1ffaa921e6fd8023f03ff7434e4a543c7a22fbca5c596dc`.
