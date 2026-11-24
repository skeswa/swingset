# D-0295: Order tied registry occurrences by reporting month

Recorded: 2026-11-25  
Decided by: agent, 2026-11-25, to resolve the Stage 2 inventory difference  
Topic: Registry series names  
Supersedes: —  
Superseded by: —

## Decision

Keep last-seen time and snapshot ID as the first two sort keys for registry placements. Within a tie, process reporting months in ascending order, so the later of the tied occurrences supplies the series name. Order remaining placement ties by their unique placement key. Declare version 2 for the inventory and year transforms that share the history module.

## Why

Two allowed registry orders produced two names for one series on the frozen checkpoint. Both complete inventory hashes could be reproduced. Reporting month is part of an occurrence's identity and gives a stable precedence to different editions. The full placement key makes the input order reproducible even for ties within a month. [Inventory proof](../evidence/runtime/postgres-stage2-2026-11-24/full-graph-disposition.json).
