# D-0298: A graph proof outlives an image that changes no audited file

Recorded: 2026-12-07  
Decided by: owner, 2026-12-07; source: "im ok with this", in reply to the proposal below  
Topic: Derivation identity  
Supersedes: —  
Superseded by: —

## Decision

The release gate no longer compares the repository version in a graph verification receipt with the accepted one. It still compares every audit digest and every declared transform version.

## Why

The repository version is a hash of every source file, so each image has a new one. During Stage 2, each fix to backup code made a new image, and the gate then asked for a new five-hour graph check. Those fixes touched no file that a transform can reach.

[D-0264](0264-declared-transform-versions-and-differential-proofs-decide-re-derivation.md) asks for a verify run after an audit digest changes. The audit digests cover the files in each transform's [code scope](../../src/swingset/state/recipe_scope.py), plus the interpreter and its packages. The receipt must match all of them. The gate's own trusted record, written after a release passes, already leaves the repository version out.

A scope is not a full import closure. The parse writers are listed alone, without the files they import, and two import edges are skipped on purpose. So a parse can run a few files that no audit digest covers, such as `state/event_progress.py` and four `history/` modules. An independent review traced each one on December 7 and found none that shapes an output. Until now the repository version was the only gate input that covered those files. The gate now relies on the scope list and its excluded list being right.

## Alternatives and consequences

Keeping the comparison is stricter. It guards against a file outside every scope that changes an output, and it costs a graph check for each image.

A change to any audited file still needs a new check. The re-key still needs a receipt that matches every accepted input, the repository version included. The owner's reply was short; reading it as approval of this proposal is the agent's interpretation.

## Links

[What still blocks Stage 2](../investigations/2026/stage-2-remaining-blockers-2026-12-07.md)
