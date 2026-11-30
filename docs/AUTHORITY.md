# Standing-authority data layer

This package is not yet wired into anything. It records action descriptions
and attempts, binds receipts, and records approval consumption; it does not
evaluate grants, authorize actions, or execute them.

`ActionEnvelope` is a frozen record of the action type, target, source and
destination commits, named input and artifact SHA-256 digests, effective policy
digest, acceptance version, lease generation, UTC expiry, and job ID. The closed
action types are `merge_and_release_internal` and `test_external_write`. Commit
IDs must be full 40-digit SHA-1 or 64-digit SHA-256 hex strings. Mappings are
copied and made read-only. Canonical JSON uses sorted keys, no whitespace, and
UTF-8; its SHA-256 is the envelope identity. A `BatchEnvelope` copies and sorts
its member digests into a tuple and hashes the canonical JSON object containing
that tuple as `members`. Duplicate members are retained.

`effective_policy_digest(directory)` hashes every regular file, sorted by its
relative POSIX path. Each UTF-8 path and file content is prefixed with its byte
length as an unsigned eight-byte big-endian integer, preventing ambiguous
boundaries. Root `.git` metadata is excluded for Git work trees. Symlinks,
special files, and unreadable trees raise `PolicyDirtyError`. Inside a Git work
tree, any modified, staged, untracked, or ignored file anywhere in that work
tree also raises; cleanliness is checked before and after hashing. Policy
files must remain unchanged while being hashed; this is not a filesystem
snapshot or a lock against concurrent editors.

`StagedActionStore(path)` uses a caller-supplied SQLite database, WAL, and
`BEGIN IMMEDIATE` write transactions. Actions have states `STAGED`, `VOID`,
and `CONSUMED`. `stage(envelope, on_staged)` inserts a `STAGED` row and invokes
`on_staged(job_id)` before committing. A callback exception rolls back the row;
a duplicate stage is refused without calling the callback. The callback must
not commit external side effects that need rollback: SQLite cannot roll back
another database or service. Lifecycle integration must account for that
boundary. `void(digest, note)` changes a `STAGED` row to `VOID`. `CONSUMED` is
reserved for later execution integration; no operation here sets it.

`begin_attempt(digest, attempt_key, mode, current_generation)` requires an
unexpired `STAGED` action with exactly the supplied lease generation. A stale
generation raises `StaleGenerationError`. The generation is supplied by the
caller; the store does not inspect live lifecycle state. The write lock and a
unique envelope constraint allow exactly one attempt to win, including across
processes. Attempt keys are also globally unique. Attempts begin as `INTENT`;
`mark_attempt` changes one to `CONFIRMED` or `UNKNOWN` and records JSON results.
Both are terminal and continue to prevent retries. Mode is an opaque caller
label, not an authorization decision. Refusal classes live in `errors.py` and
each exposes a fixed `code` string.

## Approval binding and consumption

`Receipt` is a frozen value containing its ID, owner text, opaque origin stamp,
the digest shown to the owner, and creation time. `ApprovalBinder(path)` shares
the staged-action database. `bind(receipt, verifier)` requires the injected
`ReceiptVerifier.verify_origin` to return exactly `True`; exceptions refuse the
binding. Owner text must match the closed affirmative list after trimming,
case folding, and removing trailing punctuation. Questions, negations, and
qualifications are refused. A receipt ID can be bound only once, to a `STAGED`
envelope or a recorded batch whose members are all still `STAGED`.

`record_batch(batch_envelope)` persists the fixed canonical member list, checks
that every member is `STAGED`, and refuses a different list for a stored digest.
`consume(receipt_id, envelope_digest, attempt_id)` records one use of an envelope
approval, or one use per distinct member digest of a batch approval. Duplicate
batch members do not grant extra uses. Envelope approvals record the attempt in
`approvals.consumed_attempt_id`; batch approvals use `approval_uses` and leave
that column null. Checks and writes share a `BEGIN IMMEDIATE` transaction, so
concurrent consumers have exactly one winner for each receipt/envelope pair.
Refusals leave rows unchanged. There is no unconsume operation. Attempt IDs are
opaque caller labels here; consumption neither creates an execution attempt nor
changes action state. Origin verification and execution integration remain the
caller's responsibility.
