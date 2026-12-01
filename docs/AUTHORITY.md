# Standing authority and account-isolated service

The library records staged actions, receipts, grants and durable attempts.
The macOS service exposes these through an action-only Unix socket under the
`agentauthority` account. Installation and daemon loading are explicit owner
steps. Production workers and provider executors are not installed by this step;
execution requests refuse until trusted adapters are supplied.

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
The optional service below wraps this boundary. Existing hooks and execution
configuration remain opt-in.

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


## AUTH-S4A service installation

All repository fixtures are synthetic. Keep operator policy, deny terms,
credentials and prepared requests outside this public repository. Account IDs
are resolved from `agentauthority` at installation and startup; no numeric UID
or GID is prescribed. Python 3.11+ and the standard library are sufficient.

Copy `config/authority-policy.example/` to a private directory outside the
checkout. Populate `deny-terms.txt` with private names, client identifiers,
private paths and machine identifiers, one literal case-insensitive term per
line. Comments begin with `#`. The shipped comments-only list deliberately
cannot produce a clean scan. Review reserved paths, grant scope and token
prices. The example prices are illustrative, not a provider price assertion;
the policy must match the provider/model used by a future trusted adapter.

The owner runs the installer once from a reviewed checkout, for example:

```sh
sudo -k -- scripts/install-authority-service.sh /absolute/root-owned/python3 /absolute/private/authority-policy
```

Use the actual interpreter binary, with root-owned ancestors and no symlinks
or group/world write permissions. The script validates this before executing
Python. It prints each step, looks up the account and group, refuses unsafe
existing objects, preserves existing policy and `current`, and never loads a
daemon or stores credentials. Rerunning with the same inputs is idempotent.
A subsequent invocation can stage another immutable release; activating it is
a separate prepared administrative change. A changed existing plist is refused.
The installer intentionally refuses an unsafe system ancestor rather than
changing permissions on unrelated system directories.

Installed layout:

| Location | Owner and permissions | Purpose |
| --- | --- | --- |
| `/usr/local/libexec/agent-bridge-authority/<release-digest>/` | root; directories 555, files 444 | Content-addressed Python source and entrypoints |
| `/usr/local/libexec/agent-bridge-authority/interpreter` | root, 444 | Installer-pinned interpreter path used by apply |
| `/usr/local/libexec/agent-bridge-authority/current` | root-owned pointer | Next daemon launch uses this release |
| `/Library/Application Support/agent-bridge-authority/` | `agentauthority`; directories 700, files private | Policy, credentials, artifacts, SQLite ledger, associations, nonces and audit |
| `/var/run/agent-bridge-authority/` | `agentauthority`, 755 | Public traversal and socket connection only |
| `/Library/LaunchDaemons/com.agent-bridge.authority.plist` | root, 644 | System LaunchDaemon, service account/group |

Files have no group/other access; SQLite and temporary files are created with
umask 077. Startup checks every storage descendant and refuses other owners,
symlinks, hard links, special files, group/other permissions, missing protected
subdirectories or directories other than mode 700. Socket paths are outside
the private storage tree. Socket files are service-owned, mode 666: Unix socket
write permission enables connection. It does not permit changing the socket
inode or replacing its directory entry. The containing 755 directory prevents
other accounts from unlinking, renaming or replacing sockets. Its resolved
ancestors must be root-owned without group/world write access.

The example plist contains a placeholder interpreter; installation resolves
it to the approved system binary, with `-I -S -B`. No user site packages,
`PYTHONPATH`, bytecode writes or owner assistant configuration are used. The
owner may later load the installed plist using the system LaunchDaemon domain.
That step and live multi-account verification are deliberately not run by tests.

## Socket protocol and trust boundaries

`authority.sock` accepts one newline-delimited JSON request per connection,
limited to 8 MB with a read timeout. A request contains exactly `operation` and
`arguments`; responses contain `result` or the fixed error `request_refused`.
The immutable dispatch table exposes only these operations:

- `submit_proposal(envelope)`
- `status(digest)`, `envelope(digest)`, `staged_list()`
- `submit_approval_receipt(receipt)`
- `gate_authorize(digest, mode, current_generation, attempt_key, contents,
  reservation_microusd, wall_seconds, receipt_id?, evaluation?)`
- `gate_run(attempt_key)`, `gate_resume(attempt_key)`

`contents` maps bound artifact/input names to base64 bytes, copied into an
immutable request snapshot. The service reads grant payloads, reserved paths,
ceilings and scan terms from protected policy; clients cannot provide grants,
attempt counts, scan results, executors, reconcilers or provider usage. The
existing gate still checks every digest and refreshes live associations and
exact attempt counts inside its authorization transaction. Retries reconcile
the original durable attempt. Run/resume refuse without trusted adapters.
Future adapters must implement `execute_with_limits(envelope, attempt_key,
microusd, wall_seconds)` and enforce both budgets before incurring charges.
Provider usage comes exclusively from `reconciler.provider_usage(attempt_key)`;
unknown usage retains its pessimistic reservation. Resume can retry usage
read-back on a confirmed attempt without running its executor again. Status
includes the original attempt key/state/mode alongside the staged action state
or job WAITING state.

Kernel `LOCAL_PEERCRED` xucred UID/GID values are audited for every accepted request,
including malformed/denied requests and nonce registrations. Valid action
requests additionally record the operation name. Unsupported credential APIs
refuse rather than trusting a claimed UID. Query results can be read by any
connecting account, so envelopes must follow the configured data-class rules.

`StoredReceiptVerifier` implements the existing verifier interface by matching
all receipt fields against the protected `credentials/receipts.json` mapping,
keyed by receipt ID. An empty/missing file refuses everything. Populate it with
an authenticated `receipt_record` administrative change, described below. The
service socket has no operation that writes receipt records. Claimed origin
stamps, copied IDs, and modified receipts supply no trust. Valid receipts remain single-use through
the existing binder. Grant issuance also rejects receipts used by approvals;
the service rejects approval linking of a grant-associated receipt.

## Per-change administration

The separate installed `admin-entry.py` provides `prepare` and `apply`. It is
never a handler on `authority.sock`. Unprivileged prepare creates a mode-600
request file with canonical JSON containing a random 256-bit nonce, change
kind and complete payload. It registers the same request and its digest over
`prepare.sock`, then prints the digest. This dedicated endpoint only inserts
a nonce/request record and kernel peer identity. It cannot change policy,
associations, caps, releases or exceptions, and has no apply operation.
This restricted registration channel is necessary because an unprivileged
process cannot write directly into a mode-700 service root.

```sh
/absolute/root-owned/python3 -I -S -B /usr/local/libexec/agent-bridge-authority/current/admin-entry.py prepare exceptions --payload /absolute/private/payload.json --request /absolute/private/change.json
/absolute/root-owned/python3 -I -S -B /usr/local/libexec/agent-bridge-authority/current/admin-entry.py apply <printed-digest> --request /absolute/private/change.json
```

Payloads have closed schemas:

| Kind | Canonical payload fields |
| --- | --- |
| `release` | `release_digest` of an already installed immutable release |
| `policy` | `directory_digest` using `effective_policy_digest`, and `files` mapping relative paths to base64 content |
| `grant_issue` | `grant` payload, its `grant_digest`, and complete verified `receipt` (including receipt ID) |
| `grant_revoke` | `grant_digest` |
| `receipt_record` | Complete `receipt`: `receipt_id`, `typed_text`, `origin_stamp`, `named_digest`, `created_at` |
| `exceptions`, `ceilings` | base64 `content` and its SHA-256 `digest` |

Apply reads only the installer's root-owned `interpreter` record to choose the
privileged Python; it never uses the invoking interpreter. Before sudo, it checks
the record, interpreter and every ancestor through `/`: root ownership, no
symlinks, and no group/world write permissions. A failed check names the path.

Apply invalidates sudo credentials before and after invocation, and also uses
`sudo -k` on that exact command to require fresh authentication despite races. The root backend independently requires a controlling terminal and
fresh PAM administrator authentication, even if reached through cached sudo.
The backend refuses a PAM result without a fresh password challenge. Depending
on local sudo policy this can result in two authentication prompts. No password
is written to disk or passed as an argument. EUID, environment claims and sudo
timestamps are never treated as proof of fresh authentication. This assumes
the system PAM policy and root administrator are trusted.

The privileged supervisor re-reads a regular request file owned by the invoking
account and verifies its digest before authentication. It displays the kind and
change contents: grant id, effects, caps and receipt id for issue/revoke; ceiling
values; exception list; policy file list and digest; or release digest. Revocation
details come from the protected grant and association matching the requested
digest. It requires the owner to type the first eight digest characters on a
controlling terminal before PAM. Any other answer refuses. The unprivileged
apply command also reviews the verified file and requires confirmation before
sudo's password prompt; protected revocation details are shown by the backend.
The backend re-reads the file after authentication and refuses a changed payload,
then keeps that exact snapshot through apply. After authentication it forks and permanently drops
supplementary groups/GID/UID to `agentauthority` for service-storage changes.
The nonce and stored canonical request must match; the nonce is consumed before
side effects, and a digest-bearing STARTED/APPLIED/FAILED audit record is kept.
One in-process authentication capability can consume only one exact digest.
Reused nonces, edited files, digest mismatches and a second change using the
same capability refuse. Failure or a crash can burn a nonce; prepare a new
request and authenticate again. There is no automatic retry with reused auth.

`receipt_record` is a separate change so both grant receipts and action approval
receipts can enter the protected store without adding an action API writer.
Each change gets one fresh per-change authentication capability; the existing
sudo/PAM prompt behavior is unchanged. Record a grant receipt, issue that grant,
then record a distinct action receipt and submit it for approval linking. These
are separate changes; a grant-associated receipt cannot approve an action.

For receipt recording the terminal shows every receipt field, explicitly asking
the owner to attest its origin and approval. After confirmation and fresh PAM,
the supervisor supplies the exact attested receipt to the existing
`StoredReceiptVerifier`. Its `verify_origin` method matches all receipt fields
against that attestation before the admin writer stores anything. False results
or verification errors refuse. Without this authenticated attestation the writer
defaults to protected-file verification and cannot import an unknown receipt. This bootstraps the
first receipt from an owner attestation, rather than treating an agent-supplied
origin stamp as evidence. The verifier accepts only the attested fields, and
receipt IDs cannot be overwritten. Grant issuance and approval linking continue
to use `StoredReceiptVerifier` and the existing single-use checks.

Release activation additionally needs the root supervisor to replace the
root-owned `current` pointer after service-user nonce consumption. It validates
the complete installed release digest, owners and read-only modes first. It
never copies or executes a caller-provided release path. The audit remains
AWAITING_ACTIVATION until the pointer switch succeeds; a separate service-user
child then records APPLIED (or FAILED on refusal). Activation affects the
next launch; restarting/loading the daemon remains an owner operation. Policy
and action requests share a process-external lock, so a policy swap cannot race
an authorization. A crash in the directory-swap gap leaves missing policy and
startup refuses. Exception sets are stored administrative configuration; they
do not bypass the existing gate's deny rules.

## Leak-scan evidence and spending

`leak_scan_clean` is a named requirement in the example
`internal-code-change-v1` grant. The gate generates this evidence itself,
scanning every bound artifact (diff artifacts must be UTF-8), including removed
lines. Generic patterns flag home paths, email addresses, local hostnames,
IPv4/IPv6 addresses and long decimal runs. Public host detection uses a short
explicit DNS suffix list, so dotted Python identifiers such as `os.path.exists`
can scan clean; internal/local host suffixes remain detected. Source-file
extensions never exempt literals or comments from scanning. Literal policy terms cover names,
client identifiers and other private machine details. Any hit, missing/empty
term list, decoding/read/scanner error or absent diff stages for the owner.
No finding text or deny term is returned or logged. Clean evidence records the
exact envelope digest and complete artifact-name/digest map; its durable
evidence digest hashes that map. A scan of another envelope, a subset, renamed
artifacts or changed artifact bytes cannot authorize this envelope.

`ceilings.json` is the only source of monetary/time defaults: USD 180 per UTC
calendar month, USD 15 per UTC day, USD 5 and 2700 seconds per job. Policy also
contains the provider token rates used for reconciliation. Each reservation
stores those rates so subsequent policy changes cannot reprice prior usage.
Amounts use integer micro-USD; fractional usage cost rounds up. Reservations
are attributed to their UTC start day/month, and include all outstanding
reservations plus reconciled charges. Job totals include prior attempts.

Reservation and authorization occur in one `BEGIN IMMEDIATE` transaction.
Any ceiling crossing returns WAITING, records the job's waiting reason, and
creates no attempt. A denied authorization rolls its reservation back. Threads
and processes cannot oversubscribe a boundary. Retries cannot replace an
existing reservation or create a new attempt for the same envelope. Confirmed
provider token usage reconciles a reservation once; differing repeated usage
is refused. Unknown runs retain their reservation and original durable attempt.
Changing any ceiling, price, grant cap or exception set requires a separately
prepared and authenticated administrative change.

Run offline validation with `python3 -m unittest discover -s tests -p
'test_authority_*.py'` and the full suite under an isolated temporary home.
`tests/test_authority_isolation.py` provides I1–I3 and skips unless
`AGENT_BRIDGE_AUTHORITY_INSTALLED=1` on macOS. Its opt-in checks use the current
non-root, non-service account, attempt protected writes and system launchctl
operations, exercise receipt injection, and verify detached unauthenticated or
cached-sudo backend invocation refuses. Offline tests do not establish live
account, launchd or PAM isolation; run those checks on the installed target.
