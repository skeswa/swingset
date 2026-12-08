# D-0299: Let the proxy reach the Hub's large-file upload host

Recorded: 2026-12-08  
Decided by: agent, 2026-12-08, to unblock release B's push in Stage 2  
Topic: Egress policy  
Supersedes: —  
Superseded by: —

## Decision

The Postgres deployment's [forward proxy](https://en.wikipedia.org/wiki/Proxy_server) may also reach `hf-hub-lfs-us-east-1.s3-accelerate.amazonaws.com` on port 443. The rule names that one host exactly. It applies to the Stage 2 rehearsal now and to the Stage 3 gateway list later.

## Why

A release uploads each data file to the Hugging Face Hub's large-file store before it commits. The Hub answers the upload request on `huggingface.co` with a signed address on that Amazon host, and the file goes there. The proxy allowed `huggingface.co` and two download hosts, so a release would have failed at its push, after its backup.

A probe on December 8 showed it. A guarded worker uploaded one 1 MiB file with no commit. Three calls to `huggingface.co` passed and the proxy refused the Amazon host ([receipt](../evidence/runtime/postgres-stage2-2026-11-25/backup1-dec08-start.json)). The stage 2 plan already lets workers reach Hugging Face. This host is where Hugging Face keeps uploads, so the rule completes that policy.

## Alternatives and consequences

The Hub's newer Xet store would avoid the Amazon host, but it needs other hosts, and the deployment turns Xet off (`HF_HUB_DISABLE_XET=1`).

The proxy passes an encrypted tunnel and cannot see the bucket inside it. A worker that was taken over could ask the same Amazon address for another bucket. The download hosts already allowed carry a similar risk. Writing to the Hub's bucket still needs an address the Hub signs.

The Hub chooses the host, and it may change. The probe finds a refused host in a minute; run it again before a release if a push fails.

## Links

[December 8 findings](../investigations/2026/stage-2-server-rehearsal-2026-11-05.md#december-8-the-restore-check-ran-out-of-memory)
