# Nine round pages still waiting for results

Keep all nine waits. The archived pages contain zero result rows. Eight EEPro pages say “Coming soon.” One scoring.dance prelim has two table headers and no data rows. Each source still needs to show results or clearly say the round ended without them.

## What the pages show

| Source                                                            | Pages | Evidence                                                                                                                                                                  |
| ----------------------------------------------------------------- | ----: | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [EEPro](../../../docs/reference/sources/eepro.md)                 |     8 | All eight captures have the same 568-byte body. It contains the “Coming soon” heading, no result tables, and no result data in its script. The stored extracts are empty. |
| [scoring.dance](../../../docs/reference/sources/scoring-dance.md) |     1 | Event 46, round 634 has two tables, each with a single 12-cell header row. The stored extract has the same two headers. The page has no result rows.                      |

The EEPro parser returns an empty list for the “Coming soon” heading. The scoring.dance parser reads both headers, then skips each table because it has no second row. Tests with the same two page shapes reproduced zero rows. Neither page form proves a finished round, so both fail the same [admission check](../../../docs/reference/recovery/admission.md#2-page-kind-contracts-and-admission). The recorded check is `coverage_no_terminal`. It asks for clear evidence that the source listing is complete.

## What remains on hold

Swingset still selects all nine saved pages for their source. The latest blocked attempts match all nine queue entries. Three entries point straight to a stored interpretation and decision. The other six recorded an exact match to the report of an earlier interpretation, under the same source rules. Each report counts zero source rows and zero parsed rows. Each has the single failed check above.

No source unit has an accepted interpretation. Seven retain a pointer to a page from before the move to Postgres. Each of those pointers names the same body and extract bytes as the current page. They do not add results that the current parser missed. [Earlier checks on admission holds](stage-2-admission-review-2026-11-29.md).

A later capture with results for the same round could reopen the wait. So could source evidence that the round ended without results. The empty tables and “Coming soon” pages leave both questions open.

## Verification

On November 30 we read the Shared rehearsal database while the worker was idle. We checked the stored body and extract for each of the nine pages. The page bytes stayed on the server. The readback contains only shape counts, digests and decision metadata. Its SHA-256 digest is `2840c6dcd60b475ffde44f108f96ab24687898e22c067a969d70bd6ffe94f691`. The check did not fetch new pages or change the queue.
