# Standing-authority data layer

This package is not yet wired into anything. It records action descriptions
and attempts, binds receipts, and records approval consumption. Its pure grant
evaluator decides whether a standing grant could authorize an envelope. The
opt-in `ActionGate` authorizes and records execution through injected executors
and reconcilers; no production execution integration is installed.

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
boundary. `void(digest, note)` changes a `STAGED` row to `VOID`. `ActionGate`
sets `CONSUMED` after confirmed execution; the low-level store does not set it.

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

## Standing grants and separate associations

`parse_grant(raw_bytes)` accepts only UTF-8 JSON with exactly these required
fields: `id`, `issuer`, `action`, `resource`, `allowed_effects`,
`forbidden_effects`, `requires`, `caps`, `expires`, and `on_missing_evidence`.
IDs, issuer labels, resources, effects, and requirement names are strings;
`action` uses the envelope's closed action types. The three lists must already
be sorted. `caps` contains only `max_attempts`, a nonnegative integer (booleans
are refused). Expiry is UTC ISO 8601, using the envelope's timestamp rules.
`on_missing_evidence` is `stage` or `refuse`. Unknown fields, including receipt
references, missing or mistyped fields, duplicate keys at any depth, invalid
encoding, and unknown actions raise `GrantSchemaError`. The frozen grant copies
its lists and caps. Its payload digest uses the same canonical JSON function as
envelopes; whitespace and object key order do not change it. The issuer is an
informational label and supplies no authority.

`GrantAssociations(path)` shares the staged-action SQLite database. Its
`grant_associations` table stores `grant_digest` (primary key), `receipt_id`
(unique and non-null), `issued_at`, and nullable `revoked_at`.
`issue(grant, receipt, verifier)` is the only association-creation API. It
requires origin verification returning exactly `True`, unambiguous affirmative
text, and a receipt naming the grant's canonical payload digest. Exceptions or
other verifier results refuse. Within one write transaction, issuance checks
that the digest has never been associated and that the receipt ID has never
been used by either a grant association or the step 2 approvals table.
Issuance refusal leaves rows unchanged and raises `GrantAssociationError`.
The step 2 approval binder remains unchanged; this cross-table receipt check
is performed by grant issuance.

`revoke(digest, note)` sets the revocation time once. Unknown or revoked digests
raise `GrantRevocationError`. The note is accepted as caller context but is not
stored in the fixed association schema. Revoked digests and receipt IDs remain
occupied; no API revives a grant. `is_live(grant, now)` requires a matching,
unrevoked association and `now < expires`, where `now` is an aware datetime.

`snapshot(grants)` returns immutable `GrantAssociation` read records for the
persisted associations of the supplied grants. Supply these records to the
pure evaluator; raw grant payloads are insufficient. A snapshot is trusted
caller-supplied evaluation data, not an independently verifiable credential.
It cannot observe later revocations. Execution integration must refresh it at
the decision boundary and handle concurrent revocation; this step provides no
execution authorization lock or attempt accounting.

## Reserved paths and pure Mode B evaluation

`load_reserved(policy_dir)` reads `reserved-paths.txt`, with one POSIX glob per
line and `#` comments. The exact relative path `reserved-paths.txt` must appear
as an entry, even if a wildcard also matches it. Paths are relative to the
policy directory for this self-entry check; callers must use a consistent
relative root for changed paths and patterns. Missing, unreadable, malformed,
or non-UTF-8 lists raise `ReservedListError`. `is_reserved` uses case-sensitive
`fnmatch` semantics (including `*` matching `/`). It rejects absolute paths,
paths containing `..`, backslashes, NULs, and empty paths. Redundant POSIX
separators and `.` components are normalized before matching.

`EvaluationRequest` copies effects, paths, evidence, and attempt counts.
`evaluate_mode_b(envelope, request, snapshots, now, reserved_patterns)` performs
no I/O or mutation. It validates every changed path, then applies these rules:

1. Reserved changes stage with `reserved_path`; dependency changes stage with
   `dependency_change`, regardless of grants.
2. Select live associations whose grant action and resource exactly match the
   envelope. No match stages with `no_live_grant`.
3. Any selected grant forbidding a classified effect stages with
   `forbidden_effect`, even when another grant would pass or the denying grant
   has exhausted its cap.
4. In payload-digest order, evaluate each grant independently. Every classified
   effect must be allowed (`effect_not_allowed`). Each required evidence name
   must be present (`missing_evidence`), contain a SHA-256 hex digest
   (`invalid_evidence`), and have that exact digest among the envelope's input
   or artifact values (`evidence_not_in_envelope`). Grants never combine their
   effects or evidence requirements. Attempt counts default to zero, must be
   nonnegative integers (`invalid_attempts_used`), and must be below the cap
   (`attempt_cap_reached`).
5. The first passing grant returns `AUTHORIZE`, `grant_authorized`, its payload
   digest, and a read-only mapping of the required evidence digests used. If
   all fail, return the first grant's failing reason and `STAGE` or `REFUSE`
   according to that grant's `on_missing_evidence`, for any per-grant failure.

Non-authorizing decisions carry no grant digest or evidence. Invalid changed
paths raise `ReservedListError`; they are never treated as harmless nonmatches.
The evaluator consumes supplied attempt counts and never increments them.

## Execution boundary, Mode A and Mode B

`ActionGate(db_path, policy_dir, reserved_patterns)` is the authorization and
execution boundary. It never verifies or binds receipts. It creates only the
additional `attempt_authorizations`, `frozen_targets`, and `incidents` tables;
the earlier store, binder, and pure evaluator APIs retain their behavior.
Those low-level APIs are building blocks, not substitutes for this boundary.
Nothing is wired into hooks, the existing gate, services, or configuration.

`authorize_and_record(digest, mode, current_generation, attempt_key, artifacts,
now, receipt_id=None, mode_b_request=None, grants=())` acquires a SQLite
`BEGIN IMMEDIATE` write lock. It reconstructs the stored envelope and checks
its digest, STAGED state, expiry, generation, target freeze, and uniqueness of
both envelope and attempt key. It hashes the policy and reads every named input
and artifact through `ArtifactSource.read(name)`. The source supplies bytes;
input and artifact names share that namespace. `now` is a caller-supplied aware
datetime, and generation remains caller-supplied lifecycle context.

Mode A requires an already-bound receipt for the envelope or a containing
batch. Consumption and the new INTENT attempt commit together, using the
binder's single-use semantics. Mode B accepts raw `Grant` payloads and refreshes
`GrantAssociations.snapshot` on the authorization transaction's own connection.
Caller-built association objects are ignored. Counts come from persisted
`attempt_authorizations`, replacing request counts, and include every recorded
attempt regardless of its later result. Evaluation uses step 3's decisions:
STAGE and REFUSE leave the envelope STAGED and execute nothing. For example,
no live grant and forbidden effects stage; per-grant failures follow
`on_missing_evidence`. Reserved paths and dependency changes always stage.
A passing grant records its digest, canonical required-evidence JSON, and
`cap_count_after` alongside INTENT in the same transaction. The write lock
serializes approval consumption, revocation, cap accounting, and attempt
insertion across processes. Neither a failed attempt nor UNKNOWN refunds a cap.

A changed or unreadable policy, input, or artifact returns RESTAGE and sets the
action VOID. The note contains only changed field names (`inputs`, `artifacts`,
`effective_policy_digest`). In Mode A, every bound approval use for that member
is permanently burned with a `void:` marker in the existing consumption fields;
other batch members retain their independent uses. New content needs a newly
staged envelope and fresh authorization. Malformed or tampered envelope JSON,
stale generations, expired actions, frozen targets, duplicate attempts, and
unavailable approvals raise `ActionGateError` with a fixed reason code and
roll back all writes. An outcome exposes `outcome` and `reason`; successful
authorization returns an immutable `Authorization` containing the attempt ID,
key, mode, receipt ID, grant digest, evidence JSON, and cap count.

`run(authorization, envelope, executor, reconciler)` checks the durable
credentials and envelope identity, then commits an execution-started marker in
the INTENT attempt's `result_json` before calling `Executor.execute` once.
Repeated `run` calls are refused, including after a crash between the marker
and the external effect. A normal JSON-serializable result confirms the
attempt and consumes the staged action. Executors must enforce their own
operation timeouts and raise on uncertainty; this synchronous interface does
not interrupt an executor that never returns. An exception, including a timeout
exception, triggers `Reconciler.read_back`. CONFIRMED records the read-back
result and consumes the action. UNKNOWN, invalid read-back, or a reconciliation
exception records UNKNOWN, freezes the target, and inserts an incident with
fixed synthetic detail. An unserializable result is conservatively UNKNOWN.

`resume(attempt_key, envelope, reconciler)` only reconciles an existing INTENT
or UNKNOWN attempt. It never calls an executor, and claims unstarted INTENTs
against later execution. A confirmed read-back clears only a freeze belonging
to that exact attempt and target; unrelated freezes and historical incidents
remain. UNKNOWN can be reconciled again. A fresh authorization for the original
envelope or attempt key is always refused. Callers must keep input, artifact,
and policy content stable from verification through use: SQLite cannot lock
external files or atomically commit an external side effect. A crash or process
interruption leaves the durable attempt for reconciliation on recovery.

`git_cas_update_ref(repo, ref, expected_old, new)` invokes Git's atomic
`update-ref` comparison with the expected old value. A moved ref or command
failure raises `git_cas_refused`; there is no unconditional fallback. Concrete
merge executors can use this helper later.
