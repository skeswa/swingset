# What still blocks Stage 2 after backup 1

Date: 2026-12-07. Two independent read-only reviews went through every step left in [stage 2](../../../docs/plans/postgres-migration/7-stage-2.md#steps) and the [stage 3 switch](../../../docs/plans/postgres-migration/8-stage-3.md#steps). They read the code, the plan, the [rehearsal journal](stage-2-server-rehearsal-2026-11-05.md) and the server's container list. They changed nothing. Items marked "inferred" come from reading code and are not yet shown by a run.

## Why stage 2 keeps stalling

Each long step checks its inputs only near its end, and stops at the first problem. Backup 1 lost weeks this way ([December 7 findings](stage-2-server-rehearsal-2026-11-05.md#december-7-three-file-checks-that-backup-1-could-not-pass)). The steps after it have the same shape: a five-hour graph check, a second backup, and a rebuild of about 20 hours. A fix found late also undoes earlier steps, because a backup restores only with the image that wrote it.

## Blockers

| Step             | Problem                                                                                                                                                                                                   | State                       |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------- |
| 6, release B     | The release needs a whole-graph check that matches the current code. The December fixes changed 31 of 51 audited code scopes, so the November 25 check no longer counts. A new one takes about 5.4 hours. | To run after backup 1       |
| 6, release B     | A check that is not fully clean also needs an empty queue of parse, project and link work. The 117 parked parses stay queued by decision.                                                                 | Owner decision              |
| 6, release B     | The new image's input bundle must be accepted by one guarded derive step. The operator command list has no `derive`.                                                                                      | To script and review        |
| 6, push          | No upload has gone through the proxy. Its allow list names `huggingface.co` and two download hosts. A refused upload host fails the push after backup 2.                                                  | Needs one small test upload |
| 6, release gate  | The gate may refuse B for a decrease against A. An approved decrease lives in the image's input bundle.                                                                                                   | Measure first               |
| 7, rebuild drill | Every year projection may get a new label after a restore, because the rebuild stamps coverage rows with the current time. The drill would then fail at its end (inferred).                               | Being tested locally        |
| 7, rebuild drill | A backup restores only with the image that wrote it. A fix after backup 2 makes backup 2 unusable.                                                                                                        | Plan order                  |
| 7 and 8          | No code loads the rebuilt database into `swingset_drill`, compares tables by class, or compares releases byte for byte with a named list of exceptions.                                                   | To build or to cut          |
| 8, release R     | B cannot equal R0 byte for byte. R0 came from the checkpoint before the queue drained, and the port uses linker version 10 where production uses 9.                                                       | Owner decision              |
| 7 to 11          | The guardian's status file has room for about 12 more containers. The remaining steps need 40 to 70. About 690 exited helpers could be retired in one reviewed removal.                                   | To review and run           |
| 10 and 11        | The full Compose pipeline has never run on the server. Neither step has a runbook or a driver.                                                                                                            | To build or to cut          |
| Stage 3          | No production deploy files exist. `deploy/compose.yaml` names the dry-run environment.                                                                                                                    | To build                    |

One finding shortens the path. Backup, publish, restore and import code sit outside every audited code scope. So one whole-graph check on the current scope files stays valid through later fixes to that code. A change to a file inside a scope starts the check again.

## Time

With no failure, the reviews estimate 40 to 60 hours of machine time for stage 2 after backup 1: the graph check, release B with backup 2, the drill and the comparisons. Stage 3 needs 31 to 36 hours before its first request, with production fenced. These are estimates from earlier measured runs, and the rebuild itself has never run on real data.

The full reports stayed in session scratch. This page keeps their conclusions.
