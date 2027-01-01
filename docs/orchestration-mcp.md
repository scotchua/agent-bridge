# Orchestration and local-worker MCP

This is an additive server. It does not replace or widen `agent-bridge-mcp`.
The existing bridge remains consultation-only and exposes only the opposite
peer's consultation tools.

**Guided path.** On macOS, `setup_bridge.py onboard` can do everything below for
you as an explicit opt-in ("automatic delegation"): generate the private
config, register the caller-bound server in both app configurations, stage or
install the macOS LaunchAgent, and gate all of it on the synthetic verification
described here. On Windows and Linux it refuses the opt-in. See
[INSTALL.md](../INSTALL.md#automatic-delegation-optional-opt-in).

## Direct Ollama worker

The `local-peer` server handles short inline text through `local_worker_process`.
Start it with `python3 setup_bridge.py serve-local --model <installed model name>`.
Client work requires `--allow-client-data`. Internal text uses its own flag,
`--allow-internal`, and accepts `internal` or `internal_nonclient`.

Turn Cloud off in Ollama’s settings and restart Ollama, or start a server
without the app with `OLLAMA_NO_CLOUD=1`. Once client work is on, the direct
worker checks the local model and Ollama’s Cloud setting before sending any text,
including before a retry. It returns a draft only if the reply names the
configured model and shows no sign of a cloud model.
For all labels, the worker refuses risk flags for confidential material, exact
sensitive identifiers, external side effects, licensed review, and professional
judgment.

The worker writes no files or logs. It saves work in the cloud. It does not hide
the text or the draft from the AI chat that sent them.

## Orchestration server

The standalone `agent-bridge-orchestration` server gives either caller the
same durable work controls:

- route eligible mechanical text to the local worker (client-derived text
  only under the conditions in
  [Client-derived text and the local lane](#client-derived-text-and-the-local-lane));
- read local status and completed drafts, then record usefulness feedback;
- register, claim, renew, complete and inspect capacity-routed stages
  (optional: jobs can be sent without one); and
- dispatch bounded implementation to the opposite provider and read its
  unapplied result; and
- read a content-free aggregate status report.

The server never silently falls back from local processing to a cloud model.
Confidential and secret material stays outside this inline route. The queue's
only worker is the on-device model, so it accepts `client_derived` text, but
only when the operator has set up a client-data health check (see
[Client-derived text and the local lane](#client-derived-text-and-the-local-lane)).
Caller identity comes from `--caller`; it is not accepted from tool input.
An expired lease requires reconciliation. A queued or running execution job
less than 24 hours old protects its current assignment from expiration-based
takeover.

## Operator stage reconciliation

The automatic gate denies writes touching a repository whose live automatic
stage is in `reconcile_required` with `stage_reconciliation_required`. Its
reason names the repository, item and stage and directs the operator here.
An expired or reconciling stage can be reclaimed with `stage_claim` when the
queue identifies at least one job for that assignment, every job bound to the
stage is terminal, and all provider processes are accounted for. The ledger
records the job IDs as release evidence. Other cases still require operator
reconciliation.

Run `agent-bridge-admin stage-reconcile` to list live stages requiring
reconciliation, without task text. Before releasing one, confirm that its
previous owner is no longer running and state how you checked:

```text
agent-bridge-admin stage-reconcile --item ITEM --stage STAGE --expected-revision N --owner-inactive --evidence "Confirmed the previous worker exited using the supervisor's process status"
```

This plans one release and is a dry run by default. Add `--apply` to release
that stage to `pending` with no owner; it does not claim the stage. Use the
revision from the listing. There is no bulk release.

## Configuration preview

Copy `config/orchestration.example.json` to a private location and replace all
placeholder paths with absolute paths. This repository does not install that
file or edit Claude Desktop or Codex configuration automatically.

The three app entries use the same private configuration and differ only in
caller identity:

```text
bin/agent-bridge-orchestration --caller claude --config /absolute/private/orchestration.json
bin/agent-bridge-orchestration --caller codex --config /absolute/private/orchestration.json
bin/agent-bridge-orchestration --caller gemini --config /absolute/private/orchestration.json
```

**There is no tool for declaring capacity.** There was one, `capacity_observe`,
and it was the wrong shape: the assistant chose the route, the availability,
the source string and the freshness window, so "a fresh observation from an
authorized source" meant whatever the model typed, for as long as it liked.

Capacity has exactly three writers now, none of them on the wire:

 • the gate hook records that the client calling it is running. First-hand,
   its own route only, fifteen minutes.
 • `declared_available` in `routing-policy.json` lists the routes installed
   on this machine. That is a standing operator declaration, not a health
   check, and it is recorded as one: the ledger shows the source, and
   removing a route from the list withdraws it on the next decision.
 • `agent-bridge-capacity-feed`, run by the operator, records a route as
   unavailable while a fresh usage window is at or over the operator's
   ceiling. Refusals only, until that window resets, at most four hours a
   pass. The gate refuses it to a covered client. See DELEGATION-GATE.md.

Missing, stale, untrusted or unavailable capacity never grants a stage claim,
and no observation may claim a window longer than the routing lease. Capacity
remains advisory: it does not expand task authority, permitted data routes, or
review rules.

The local Ollama executor runs in the server's background thread while either
app is connected. A local result is an untrusted draft until its supervising
assistant checks it and records `work_feedback`.

### Client-derived text and the local lane

The local queue accepts four classifications: `synthetic`, `public`,
`internal_nonclient` and `client_derived`. It accepts `client_derived` because
its only worker is the on-device model. Text labeled `client_derived` is
admitted only while all of these hold, and each failure refuses the job before
it is queued, or fails an already queued job, with a fixed reason:

- the backend is `gemma_certified` (any other backend refuses with
  `client_data_backend_unsupported`);
- the operator has configured the client-data health check, so the check
  exists (without it the reason is `client_data_health_unverified`); and
- the check passes at submit time and again before the job runs
  (`client_data_health_unverified`, `client_data_health_failed` or
  `client_data_health_binding_mismatch` otherwise).

This is separate from the `client_derived_routes` setting. That setting
controls the cloud `peer` and `execution` routes. It does not open or close the
local lane. It lives in `<state home>/operator-settings.json`
(`agent-bridge-admin operator-settings migrate` folds in the legacy keys).
Everything is off by default.

The check is configured by four keys in the orchestration config. They are
protected operator configuration, never request input, and they are all or
nothing: supplying some but not all fails to load with
`client_data_health_configuration_incomplete`.

- `client_data_health_command`: a list whose first item is an absolute path and
  whose last two items are exactly `status` and `--json`.
- `client_data_health_path`: the `PATH` string given to that command. The
  command otherwise runs with a minimal environment.
- `client_data_health_timeout_seconds`: a positive number. When the whole group
  is absent the default is 30.
- `client_data_health_record`: an absolute path to the verification record the
  command reports on.

The command must print one small JSON object with exactly `schema` (1),
`result` (`verified`, `not verified` or `failed`) and `record_sha256`. Exit code
0 with `verified` is the only pass. The record's hash must match what the
command reports. The record must say `state: verified` and `full_passed: true`,
and its wrapper hashes for `delegate.py`, `local_endpoint.py` and `config.json`
must match the files beside the configured delegate, with `delegate.py` equal to
`gemma_delegate_sha256`. Anything else is a refusal. Local inference does not
make the surrounding conversation private: text sent to the local worker through
a cloud assistant is already in that assistant's conversation.

### Checkpoints and production provenance

Every `purpose=work` intake requires an append-only checkpoint bound to caller,
task type, classification, UTF-8 byte count, nonblank-line count and risk
flags. `work_route_local` consumes a supplied `work_checkpoint` id or creates
one automatically for the exact unit it already received. Its assistant-facing
schema does not expose `purpose` or caller identity, so a caller cannot relabel
production as a calibration test or impersonate the other assistant.

`work_checkpoint_no_eligible_unit` records the honest case where a task has no
plausible mechanical unit. `work_checkpoint_audit` returns only aggregate
counts: total, eligible, dispatched, no-unit and refusals by a closed reason
set. It exposes no document text, task id or content hash. This is auditable
instruction/tool enforcement for desktop chats; only supported CLI hook
surfaces can be hard-gated before a read or edit.

Chats use the local lane when the user asks for local work, or when the gate asks
for a local digest. Two kinds of short text are accepted below the general size floor:
use `log_triage` for test/CI output (preserve pass/fail and failing test names),
and `summarize` for execution receipts, Codex last messages, or a short PR body,
commit message or checkpoint draft from a diff stat and bullet facts. The latter
is a factual summary, within the existing summary contract, not test generation.
Empty inputs and other task kinds retain the size floor. Intake policy v3 applies
this change after classification, risk, backend capability and quality checks.
Every work call still creates or consumes an exact checkpoint. Local results
remain drafts to review and rate with `work_feedback`.

If local work was asked for and the coordinator does it in cloud instead, it calls
`work_chore_waiver` with the same checkpoint and one fixed reason:
`local_unavailable`, `local_refused`, `local_failed`, `local_timeout`,
`quality_rejected`, `operator_requested_cloud`, or `requires_judgment`.
Waivers are append-only, caller-bound and idempotent. They record cloud work;
they grant no cloud permission and trigger no inference or fallback. Do not use
`work_checkpoint_no_eligible_unit` when chore input exists. Without changing hook
block rules, arbitrary cloud prose cannot be detected: this is a coordinator
instruction with accounting of declared work, not enforcement against undeclared
prose. Checkpoints with no queued job or waiver are reported as **unaccounted
(pending or skipped)**, not assumed to be completed cloud work.

The existing inline wrapper also routes short recognized test commands, `.log`
readers, `receipt.json`, and last-message readers. Other small command output
keeps the existing behavior. Certified Gemma still requires the `log_triage`
pilot opt-in; only the inline wrapper prefixes its captured lines with record
IDs, while direct `work_route_local` calls retain the existing ID contract.
Certified summary drafts remain one sentence; the adapter's instructions and
validation are unchanged. Unsupported work is visibly refused, never sent to a
different model.

`python3 setup_bridge.py local-status --days 7 --work-split` prints deterministic,
read-only, offline counts for the selected local-calendar window: local work jobs
by type, current outcome and feedback; Codex implementation jobs by submission
time and current state (reviews excluded); cloud-done chores by waiver recording
time, caller, type and reason; and unaccounted checkpoints. Inline output waivers
are separate because returning original output does not prove cloud completion.
`--json` includes the same data under `work_split`. Old databases without the
waiver table report accounting unavailable until the updated server migrates
them; reporting never creates databases or migrates them. No routine is scheduled.

### Certified Gemma local backend

The default remains `private_worker` for compatibility. An operator may select
`local_backend: "gemma_certified"` using the shape in
`config/orchestration.gemma.example.json` on a POSIX host. Native Windows
selection currently refuses because verified nested process-tree termination
is not yet available for this adapter. This route is intentionally narrow:

- `summarize` is admitted by default, and `extract`, `classify` and
  `log_triage` only through `gemma_pilot_tasks` (see the pilot section below);
- the delegate source and receipt-validator source are pinned;
- the validated receipt supplies a 64-character lowercase hexadecimal model
  digest, and every call in a job must report the same digest;
- the installed delegate's `local-delegate/v2` receipt is validated against
  the exact invocation, input, output, options and parent queue job;
- timeout and cancellation terminate the adapter process group on POSIX; and
- refusal or failure has no Qwen, Apple or cloud fallback.

Any Ollama model the installed delegate supports can sit behind this backend; the
`gemma` in the setting names is historical. If the model reasons in levels, set
`local_model_thinking` to `low`, `medium` or `high`. Leave it out to ask the model
not to reason, as before. It needs a delegate that accepts `--think-level`, and
the receipt must name the same level or the result is refused. Changing it needs
a worker restart and a new calibration. Jobs that are waiting stay in the queue
until the restart, then run at the level they were asked for.

The pinned delegate requires a passing certificate for the exact task, model
and digest. Omit `gemma_model_digest` to accept a digest attested by that
delegate. To require one exact model digest, set `gemma_model_digest` to its
64-character lowercase hexadecimal value. The queue records Ollama updates
and installed-model changes without holding work when the digest is omitted.

Configuration is server-owned. No request can select a backend or model. The
receipt directory must already exist as a private ordinary directory, and all
configured files must be absolute, existing, regular and non-symlink paths.
Repository tests use contract fakes and do not prove compatibility with the
installed delegate and validator. Before selecting this backend in a live
configuration, run a synthetic smoke test against the exact hash-pinned
installed files. The installed delegate documents that raw
`--parent-task-id` values are stored only as SHA-256 bindings, matching the
adapter's receipt validation. File hashes are compatibility assertions against
accidental drift rather than an integrity boundary against another same-user
process, and the model digest is attested by the validated delegate receipt
rather than independently measured by the adapter.

Run the synthetic calibration after changing the backend and before relying
on it for production. The calibration record and the executor heartbeat both
name the selected backend. Readiness refuses a missing or mismatched backend
identity, which prevents a still-running pre-change private-worker process
from satisfying a new Gemma configuration. Restart every connected assistant
after a backend change; until a matching heartbeat appears, local-first reads
are waived and logged rather than dispatched through the old backend.

Cross-provider implementation is different. The MCP processes only submit jobs
and read durable status. They never start Claude or Codex. This matters on macOS
because a desktop app's MCP sandbox may be unable to use the logged-in user's
Keychain even when the provider CLI is correctly signed in.

Run the execution consumer as the logged-in user, outside both desktop apps:

```text
bin/agent-bridge-execution-worker --config /absolute/private/orchestration.json
```

For an explicit foreground check, `--once` processes at most one queued job and
exits. It is safe to run on an empty queue. A queue-wide advisory lock prevents
a foreground check and a background worker from running together. On macOS
and Linux, Claude, Codex, Gemini and Aider can run independently. Reviews use
the reviewer's lane. Within a provider the worker claims the oldest eligible
job first, breaking ties by job ID. A job held at launch by an active Gemini
session gets a durable 60-second retry time so other jobs can proceed. After
an unreadable stage ledger the job is retried every 5 seconds and keeps its
place in the lane. After three such retries it also waits 60 seconds and lets
other jobs proceed.

Up to three jobs run at once for each of Claude, Codex and Gemini, and one for
Aider. They all use the sign-in you already have, so there is nothing to set
up. To allow fewer, set `execution_jobs_per_provider` in the orchestration
configuration, for example `{"codex": 1}`, and restart the worker. Each value
is an integer from 1 through 3. Aider always runs one. On Windows, no jobs run
in the background; asking another model works there.

Gemini follow-ups to one conversation run one at a time, in the order they were
sent. If a job was cut off and nobody can tell whether its program stopped, the
next follow-up waits for up to a day; a new conversation can start right away.
Earlier versions asked for a separate sign-in for each extra Gemini job, under
`~/.agent-bridge/execution-slots/gemini`. New work no longer uses those
folders. They are read only to follow up on a conversation that started there.

Aider uses a fresh home and history per job. Its existing spend lock
serializes paid generation and metering for the shared key.

Every job has private worktrees and a short private temporary folder, removed
when the job's processes are gone. A process whose exit cannot be confirmed
keeps counting toward its provider's three until it is gone.

Dispatch and `execution_status` report a queued job's one-based
`lane_position`, `running_ahead`, `queued_ahead`, `wait_seconds` and
`wait_reason`. The position counts queued jobs in the same lane. The reason
is one of `lane_busy`, `dependency_hold`, `active_session_conflict`,
`draining` or `worker_not_running`. A claim deferred at launch also shows
`retry_at`. These counts and timings omit other jobs' task details.
`orchestration_status` reports active jobs by lane, the longest wait per
provider, and an attention line for each provider with a wait over 60 minutes.

Neither `execution_dispatch` nor `review_dispatch` needs a stage. Leave out
`item_id`, `stage`, `owner_id` and `stage_revision` and the job is queued as is.
Project access, usage limits and the rule that nobody reviews
their own work still apply. The same request sent again while the first is
waiting or running returns that job, and a request that has waited 24 hours
does not start (`queued_job_expired`).

A caller that already holds a stage can name it by giving all four fields. The
dispatch then requires a live stage lease. At launch, the worker can extend the
lease of a numbered assignment to cover the total job and cleanup time.
The stage must still be owned by the same owner and route, with the same
assignment, no archive marker, and a job age under 24 hours. Requests without
an assignment number retain the exact revision and live-lease checks.
The extension leaves the stage revision unchanged. New jobs use a private,
hashed snapshot of the brief.

A restart request, SIGTERM, or SIGINT stops new claims and lets active jobs
finish. `restart-worker --wait SECONDS` writes the drain request immediately.
The worker stays in `draining` until every active job has finished, and a
replacement honors a request left by an interrupted worker. Without
`--wait`, a restart request is refused while jobs are running. Recovery holds
any job whose provider send may have started. If process cleanup is uncertain,
the affected job reports `orphaned_harness_unresolved`.

A compatible CLI update is advisory and queued jobs can continue. A missing
executable, failed version check, or missing or unverifiable isolation flags
holds jobs for that provider. Login readiness and admission checks still apply.
The worker keeps its full drift and shared attention checks on their regular
interval even when idle. Provider-scoped results only update queue holds. The
worker also schedules requalification when enabled.

To refresh a drift hold after repairing a dependency, run the worker with
`--refresh`. It repeats the free version and help checks and updates holds, but
does not record a baseline or dispatch a queued job. A held job's
`execution_status` reports the fixed hold reason, check time and cache age.

For continuous macOS operation, copy
`config/com.agent-bridge.execution-worker.plist.example`, replace every
placeholder with an absolute path, keep the resulting file private, and load it
as a per-user LaunchAgent. The template stores no credentials. Provider sign-in
continues to use the CLIs' existing Keychain-backed subscription sessions.
Set the template's Python path, account short name, Claude and Codex binary
directories (the same directory twice if both CLIs live together), private
configuration path and private log paths for the target Mac. The worker uses a
usable configured executable first, then searches its `PATH` if that path is
missing or unusable. It passes the resolved path to the harness. If neither
works, dispatch fails with `provider_executable_unavailable`.
Keep the filled-in plist out of the repository. Load it in the logged-in
user's GUI launchd domain, not as root or a system daemon.

Keyed execution submissions are serialized across processes. If an earlier
submission wrote its request but not its receipt, a retry returns
`idempotency_incomplete_requires_reconciliation`. Preserve the request for
operator reconciliation instead of submitting another job under a new key.

## After updating the checkout

After a merge, fast-forward the checkout first. Then run
`python setup_bridge.py doctor`: it reports the revision loaded by the
execution worker and lists any stale client-owned MCP servers. Run
`python setup_bridge.py restart-worker` when idle, or add `--wait SECONDS`
to drain active jobs before restarting. Finally restart the sessions
doctor lists, or use `/reload-plugins` where the client supports it. Stdio MCP
servers belong to those clients and are only reported here, never restarted by
the bridge.

Before relying on the lane, submit a synthetic job from each configured caller.
Confirm the terminal receipt identifies the opposite provider, source integrity
matches, disposable worktrees were removed, and all permission-to-land fields
remain false. A passing offline test alone does not prove subscription login or
Keychain visibility.

The macOS LaunchAgent is the only persistent execution-worker service currently
live-tested. The orchestration MCP has a Windows launcher, but continuous
Windows and Linux execution-worker service installation remains unverified, and
`onboard` refuses automatic delegation on both.
The bundled resource sampler is also macOS-specific; without a separately
reviewed platform sampler, local jobs on Windows or Linux defer rather than
assuming the machine has safe spare capacity.

Both bounded implementation harnesses ship in `src/agent_bridge/execution/`:
`claude_task.py` and `codex_task.py`. `SubprocessHarnessExecutor` validates
both harness paths before either direction can be constructed, so a fresh,
supported macOS checkout with both provider CLIs signed in can exercise
Codex-to-Claude and Claude-to-Codex bounded execution without installing
anything outside this repository. `agent_bridge.orchestration.delegation.harness_availability()`
reports the bundled files present; it still cannot and does not report a live
pass, since that needs this machine's own signed-in CLIs.

Codex and Gemini generation can continue the same thread or session when its final message reports
`BRIDGE-STATUS: incomplete` or omits the status line. Each continuation passes
through the same release check. Generation stops on complete, blocked, a failed
turn, the deadline, the continuation limit, or two rounds with no diff change.
The harness defaults to six continuations and caps the setting at 20. Its receipt
records `rounds`, `round_status`, `stop_reason`, `token_usage_per_round`, and
the thread or session ID in `response_metadata`. Claude runs once and reports
`rounds`, `round_status`, and `stop_reason` in the same receipt. The final patch still requires verification
and review; a generation stop reason alone does not authorize landing.

Verification commands are checked once, at admission, against the policy
both harnesses enforce (`src/agent_bridge/execution/verify_policy.py`): a
fixed set of programs named without a path (`git`, `pytest`, `python`,
`python3`, `npm`, `pnpm`, `yarn`, `cargo`, `go`, `claude`), Python limited to
`-m pytest` or `-m unittest`, git limited to `diff` and `status`, Claude
limited to `plugin test`, and no
NUL, carriage return or line feed in any argument (other characters are
passed through as the harness receives them). A command outside that policy is refused by
`execution_dispatch` as `verify_argv_rejected: <reason>` before a job exists;
the same command reaching a harness is refused with the same words. The
Claude lane requires at least one command (`claude_verification_required`);
Codex implementation dispatches with omitted or empty `verify_argv` resolve
`.agent-bridge-verification.json` at admission. The file is read as committed at
the job's resolved `base`, never from the operator's working tree, index or a
newer HEAD, so a job's checks always match its own code. A base that does not
contain the file records `none`, even when the checkout has one. If `base` is a
name that moves between that read and pinning the source, the dispatch is refused
as `base_moved_during_admission` and can be retried. Its required key is
`verify_argv`, a nonempty array of argv arrays subject to that same policy. The optional
`verify_timeout_seconds` is an integer from 1 through 3600; an explicit dispatch
timeout wins, and without either setting the existing 300-second limit applies.
This repository selects 600 seconds per command for its bounded offline checks.
The total job deadline still reserves generation, each verifier, cleanup and
overhead within the existing cap. Invalid or
unreadable defaults refuse the dispatch. Explicit nonempty commands win.
Requests snapshot the commands, reserve time for every check, and pass their
source to the harness; generated code cannot silently replace the selection.
Queue and harness receipts record `verification_default` as `repo`, `explicit`,
or `none`. A missing default is visibly `none`, never an implied test pass.
Review jobs do not acquire implementation defaults. The Claude lane's existing
explicit verification requirement remains unchanged.

This repo selects `python3 -m unittest discover -s tests -p bridge_verify.py` (a
small unittest adapter that executes `python3 tests/test_suite.py`) followed by an explicit unittest
module list for the touched and core components, pinned in
`.agent-bridge-verification.json` and `tests/test_verify_policy.py`. The dispatch
defaults omit `test_local_first`, whose pre-existing bare-verify launcher test
fails on main; the full review checks still run that module. Using the adapter
preserves the existing Python module-only
policy instead of adding a script-execution exception. Verification uses
`PYTHONPATH=src:tests` with the host's path separator and a separate scratch HOME
and USERPROFILE for each check. Existing confinement remains mandatory. The
harness receipt keeps per-command return codes, output hashes and log files;
the execution receipt's outcome includes argv and return codes. A successful
defaulted dispatch without matching verification evidence is refused.

These checks run under the same network/read/write confinement as any other
verification. Workflow and local-model HTTP fixtures use the existing measured
capability helpers when nested confinement or loopback is denied inside a job;
these remain named, counted skips in the harness receipt, not claimed coverage.
Outside a job those tests retain their normal behavior. The Codex test account
fixture also follows the verifier's temporary HOME; production account-home
admission is unchanged.

Receipts carry the reason for a failure, not only its class. A harness that
refuses a job prints `{"ok": false, "error": "<class>", "error_detail":
"<fixed text>"}`, and the queue copies both fields into `receipt.harness`
(printable characters only, at most 512) with `harness_status: failed` and
`harness_verdict: read_failure`. A failure before the harness runs (a brief
that changed after admission, an unavailable executable, a missing Claude
configuration directory) records `error` and `error_detail` at the top of the
receipt. A receipt that says only `"error": "TaskError"` is a defect, not a
diagnosis.

`routing_decide` turns a proven stage binding into a durable routing receipt
for one repository (`<state_root>/routing/<hash>.json`, mirrored to
`routing/audit.jsonl`). It requires the same binding proof as
an `execution_dispatch` that names a stage: the stage is owned, by the named `owner_id`, at the
named `stage_revision`. The receipt is what the delegation-first gate reads:
a PreToolUse hook in Claude Code and the Codex CLI that refuses editing tools
and writing shell commands in a repository with no fresh receipt, or one whose
`owner_route` is the other provider. Install, coverage, and the plainly stated
surfaces it cannot intercept are in [DELEGATION-GATE.md](DELEGATION-GATE.md).

**`routing_decide` is the manual path.** By default the hook does not wait to
be called: with no valid receipt it computes the route itself from the
operator's `routing-policy.json`, the routes with fresh capacity in this
database, and the host's load average per core, then registers, claims and
records the decision before the edit is judged. So a decision always exists
before implementation, it was computed rather than requested, and a receipt
written that way carries `automatic: true`, its decision `code`, and the
`considered` inputs so it can be re-derived. `routing_decide` remains
available for an assistant that wants to record a decision of its own, and
the audit counts the two separately.

When the automatic decision routes work away from the asking client, the hook
also writes a dispatch intent
(`<state_root>/routing/intents/<hash>.json`) carrying the route and the full
stage binding, and the deny message names the single call that is now owed.
`execution_dispatch` retires the intent when it accepts the job, which is
what keeps the audit's "routed but never dispatched" column meaningful.

The Codex harness's confinement is different from the Claude harness's, and
this is stated plainly rather than glossed over: Claude's lane trusts a tool
allowlist (`--tools Read,Grep,Glob,Edit,Write`, no shell) because Claude Code
has no native OS-level sandbox; the Codex lane instead runs `codex exec` under
Codex's own `-s workspace-write` sandbox, pinned with
`sandbox_workspace_write.network_access="false"`, and Codex keeps its own
shell tool inside that boundary. Neither lane claims filesystem-read
confinement; `-s workspace-write` restricts writes, not reads, exactly like
the consultation peer's documented limitation. The Codex harness additionally
walks every ancestor of its own disposable task-root directory (never the
worktree/repository itself) for `AGENTS.md`/`AGENTS.override.md`/`.rules`/`.codexrules`
before every run, because `--ignore-user-config`/`--ignore-rules` do not stop
Codex from discovering `AGENTS.md` by walking upward from its working
directory. It also checks the `project_doc_fallback_filenames` in the job's
isolated `CODEX_HOME/config.toml`, using a selected profile's list in place
of the top-level list. This includes `CLAUDE.md` only when configured as a
fallback or when the config is unreadable or invalid; missing config uses
defaults. Consultation uses the same check and always includes `CLAUDE.md`
for Claude peers. The separate isolated-home config guard still applies.
The Codex review runner uses the same ancestor check with its own isolated home.
The isolated `CODEX_HOME` defaults to the same path
`config/broker.json` documents for consultation
(`~/.agent-bridge/codex-home`), so one `codex login` covers both lanes; the
harness never copies credentials into it and never falls back to the shared
desktop `~/.codex` home.

## Dispatch model and effort

For subscription jobs, omit `model` and `effort` on `execution_dispatch` or
`review_dispatch` to let the bridge choose both. Omission and `"auto"` mean
the same thing for each field. Keep the provider and stage binding as usual.
To describe a harder review, include this fragment in the dispatch arguments.

```json
{"work_profile": {"kind": "review", "difficulty": "hard"}}
```

If supplied, the profile must contain exactly `kind` and `difficulty`.
Execution defaults to `production.routine` and review to `review.routine`.
The profile affects only model and effort selection. The dispatch tool
determines whether the job can implement changes or only review them.

| Kind | routine | hard | named_risk |
| --- | --- | --- | --- |
| lookup | light / low | light / low | top / high |
| production | standard / medium | standard / high | top / high |
| visual | standard / medium | standard / medium | top / high |
| design | top / high | top / high | top / high |
| review | standard / medium | standard / high | top / high |

An explicit model pins the choice and keeps all existing admission checks.
An explicit effort constrains automatic model selection. With automatic
effort, a pinned Gemini slug that encodes effort supplies that value.
A pinned model without effort control uses `default`. Paid Aider execution
still requires an explicit allowlisted model.

For an automatic model, the bridge tries the provider's
[ordered candidates](../INSTALL.md#automatic-dispatch-settings) for the
selected tier. Codex and Gemini require a readable CLI catalog. Claude
uses CLI aliases. Excluded, recently rejected and incompatible
models are skipped. A Gemini effort suffix satisfies the matching effort,
and orchestrator models are never chosen automatically. If the
usual tier has no model available, a stronger tier is used, then a weaker one,
keeping the effort. `step_down_reason` says so. If the provider says an
automatically chosen model has no room, the same job goes back in line on
another model, at most twice. A model the caller named is never replaced.

`reserved_models` in the routing policy names models to save for when they are
needed. Automatic choice uses one for a `named_risk` profile, or when the usual
model is not available, and otherwise leaves it alone. A request that names the
model runs on it. To never have a model chosen automatically, list it in
`no_auto_models`.

Exhaustion returns `auto_model_unavailable` before a job is created.
There is no switch to another provider, paid lane or API key.

The shipped Gemini preferences use exact family name tokens, with catalog
order used within each family.

| Work profile | Family order | Default effort |
| --- | --- | --- |
| Lookup, routine or hard | Helium, Hydrogen | low |
| Production, review or visual, routine | Helium, Hydrogen | medium |
| Production or review, hard | Neon, Helium, Hydrogen | high |
| Visual, hard | Neon, Helium, Hydrogen | medium |
| All design work and any named-risk work | Carbon, Neon | high |

For hard production, review and visual work, Helium and Hydrogen are light-tier
fallbacks. For design and named-risk work, Carbon is top tier and Neon is
standard tier. These profiles return `auto_model_unavailable` if both families
are ineligible.

`execution_cancel` takes a job or review out of the queue before it starts. Give
it the `job_id` and the `owner_id` the job was sent with. It refuses a job that
has started or finished, or that another chat sent, and it deletes nothing. The
job then shows `failed` with the error `cancelled_by_sender`.

The request, receipt, `execution_status` and `execution_result` include
`model_selection` (`auto` or `caller_pinned`), `work_profile`, `tier`,
`model_requested`, `model_resolved`, `model`, `effort` and `step_down_reason`
(null unless a tier or a refined candidate was skipped). For pins, the tier is null.
For automatic choices it identifies the tier that supplied the model.
Design work and named-risk work never step below standard; if neither top nor
standard has an eligible candidate, admission fails with `auto_model_unavailable`.

A client-derived build whose brief looks like it holds an identifier is refused
as `brief_has_identifiers` before it is queued, with the kind and the line but
never the value.

When a build finishes but a check fails, `execution_result` returns the error
`verification_failed` and `failed_checks`: each failed command, its exit code
and its log files. A check that also fails without the patch is a problem with
the check or this computer, not with the build.

## Read-only Codex & Gemini review

`review_dispatch` queues an independent review (`provider="codex"` or
`provider="gemini"`) of an explicit base and head.
The worker creates a detached worktree at the head, runs plain `codex exec`
or subscription `agy --sandbox --json-schema` with a read-only sandbox/hook
gate and network/shell tools disabled, then records the range, blob ids, diff
and prompt hashes in its receipt. Repository content, including instructions in
a changed file, is untrusted data. The reviewer must differ from the stage's
author provider. If no stage author is available, the reviewed commits say who
wrote them: Claude, Codex or Gemini counts when it is the name after "authored
by" or "co-authored by", in any layout. When the commits do not say, or name
more than one, give `author_provider`. A reviewer that any of the
commits names is refused either way.

Codex takes at most 1,048,576 characters in one request. A review whose brief
and diff are longer is refused as `review_too_large` before it is queued. Split
the commits into consecutive ranges, review each one, and tell each reviewer
what the other parts hold.

## Gemini implementation dispatch and Antigravity session discovery

`execution_dispatch` also accepts `provider="gemini"` with `model` aliases
(`default`, `pro`, `flash`, `flash_lite`, or `gemini-*` subscription models).
The execution lane (`src/agent_bridge/execution/gemini_task.py`) uses the
user's `agy login` subscription only: paid API/Vertex/ADC environment variables
(`GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GEMINI_BASE_URL`, `AGY_ADC_AUTH`)
are stripped, non-Gemini third-party models are refused, `--dangerously-skip-permissions`
is never passed, and a worktree-scoped `PreToolUse` hook (`gemini_exec_tool_gate.py`)
plus `--settings` permission allowlist confine file operations strictly to the
disposable generation worktree before fresh-worktree verification runs.

Claude's live smoke with agy 1.6.1 confirms canonical agent startup and the
resolved file tool set `read_file`, `write_file`, `edit_file`. Listing and
content search are not exposed to the model, even when requested in the agent
tools line. Both require `run_command`, which is refused until command
confinement is verified. Receipts therefore record `list` and `search` as
`refused`, each with a technical gap. `list_dir`, `grep_search`, and
`find_by_name` remain in the hook and permission allowlists: **allowed if agy
exposes them; not exposed in 1.6.1, observed live**. Their worktree boundary
checks remain in force for future versions that expose them.

Unsupported aliases `delete_file`, `delete_directory`, `list_directory`, and
`search_files` are excluded: unknown tool names prevent agy executor
construction. **Deletion is a technical gap** and is recorded as refused in
implementation receipts.
See [tool-name evidence and manual startup check](GEMINI-TOOL-REGISTRY.md).
The scoped permission list and hook use the same capability sets. Every target
must resolve inside the current worktree. Recursive inspection checks descendants
for symlink escapes. Scans exceeding two seconds or 20,000 entries are refused
to leave headroom inside the hook timeout. Git internals and the installed
agent/hook stay protected. Review agents receive only inspection tools.
These are trusted CLI tool/hook checks, not an OS sandbox or protection against
concurrent hostile filesystem changes.

**Remaining technical gap: model-directed commands are refused.** The native
`agy` command tools have no verified connection to the bridge's OS
confinement wrapper. Its `--sandbox` flag alone does not
prove the required write boundary, credential isolation and network denial.
`run_command`, `run_shell_command`, `exec_command` and `local_shell` therefore
remain denied, even for an in-worktree working directory. Each implementation
receipt records `generation_capabilities` and a `technical_gaps` entry for
`command_execution`. No unconfined fallback is offered. Harness-directed
`verify_argv` commands still run in the fresh verification worktree using the
existing OS confinement backend and scrubbed environment shared by the Codex
lane. Tool parity for model-directed test commands remains incomplete.

Every implementation turn starts with the absolute **current execution
worktree** path, including resumed conversations. The same resolved path is
passed explicitly to the pre-tool hook. An old conversation's earlier
worktree path grants no access to that old tree.

Before dispatching work, callers can call `gemini_sessions` to discover:

1. Running or idle Antigravity App GUI sessions via Antigravity's documented
   `product.v1.ConversationService` (`ListConversations` / `GetConversation`)
   plus local brain transcript repo matching;
2. Resumable `agy` CLI sessions (`agy conversations list`); and
3. Registered bridge sessions (`gemini-sessions.json`) and linked git worktrees.

`execution_dispatch` automatically checks `gemini_sessions.check_active_conflict`
when `provider="gemini"` and refuses duplicate execution or competing writers
with `active_session_conflict` if an active Antigravity GUI session or an active
unregistered/dirty linked Gemini worktree already owns that repo/branch/base,
unless the caller explicitly passes `check_active_sessions=false`. Follow-up
assignments and review fixes resume the prior CLI conversation automatically via
`parent_job_id` or `resume_session_id` (`agy --conversation <id>`), and
`execution_status` / `execution_result` return structured `acknowledgment`,
step `progress`, and `gemini_session_id`.

**Documented Antigravity limitation:** Antigravity's documented
`ConversationService` exposes session creation, listing, state inspection,
metadata updates, and deletion, but provides no documented API to inject a
follow-up prompt into an already-running Antigravity GUI session. Accordingly,
the bridge treats active Antigravity GUI sessions as protected owners (discovery
+ `active_session_conflict` guard) and runs programmatic implementation and
resumable multi-turn follow-ups through subscription `agy` CLI in isolated
disposable worktrees backed by shared durable receipts and `--conversation` IDs.

Client-derived repositories are refused unless the operator settings file
lists `execution` under `client_derived_routes`, the same setting used by the
implementation lane. On an older install that still carries the key in the
orchestration config and routing policy, both must opt in. A receipt retains the
`client_derived` classification. Before Codex or Gemini starts, the bridge
checks the outbound review brief and diff for identifiers and records its
decision in the job's `send-decisions.jsonl`. The review scan skips full-length
hex digests and canonical UUIDs containing hex letters, Git index object IDs,
and patch line markers. A refusal reports a fixed reason and identifier
classes in `review_result`. The review receipt includes up to 20 locations
without matched values or line text. Removed lines are numbered on the
merge-base side. Added and context lines are numbered on the head side.
Patch metadata and brief locations use line numbers within those sections.
Ambiguous UTF-8 decoding fails the check because it can interrupt an identifier.
The review check also ignores an account-pattern match that begins at an
unlabelled ISO calendar date and ends within its valid time. The date and
time must be separated by one space.

When a match is harmless, the operator can run `agent-bridge-admin
approve-review JOB_ID` in a terminal and send the same review again. The
approval names a hash of the whole outbound review except its random
delimiter, so a changed brief, commit range or reviewer needs a new one. It is
spent when the review is sent. A run that stops earlier leaves it usable, and a
send that fails afterward needs a new approval. A review with 20 or more
listed matches cannot be approved, nor can one with text that does not decode
cleanly or a match in a file whose own name is redacted. The approval is recorded in the job's
`send-decisions.jsonl` by its id and a hash of its reference.

Run `agent-bridge-admin review-check-replay` against the configured execution
queue, or specify a queue folder with `--queue-dir`. The command reads local
briefs and Git objects without starting a provider or writing queue state. It
uses the recorded review commits when a harness receipt is available. Older
requests without a harness receipt are rebuilt from their recorded refs as
they resolve today. Missing inputs, changed briefs and unavailable rulebook
snapshots are counted by reason. The JSON report groups findings by class,
masked shape and common file suffix, with match counts and distinct review
counts. For a match within a longer alphanumeric token, it reports the
token's length and whether all its characters are hexadecimal.

For client-derived reviews, the prompt omits binary contents and the receipt
lists the affected paths. A PDF always counts as binary. The check covers what
the bridge sends. A reviewer
can still open other files in its read-only worktree, as execution jobs can.
The full range, including binary changes, remains bound to the receipt.
`review_verify` requires the exact reviewed head plus a disposition for
every finding: `fixed`, `rejected` with a reason, or `waived` with an approval
reference. A delta chain is accepted only when each reviewed range is
contiguous and reaches the final head.

`bin/agent-bridge-orchestration-verify` runs the three synthetic checks this
document describes (Codex-to-Claude bounded execution, Claude-to-Codex bounded
execution, eligible work to the local model) against disposable, synthetic
content only, and writes a durable result the guided `onboard apply
--delegation-results` step validates before it will register anything. On a
first install, point its `--config` at the `<candidate>.orchestration.json`
that `onboard stage` writes; apply rebuilds that config and requires its
hash to match. It
never applies, commits, pushes, merges, downloads a model, or enables paid
fallback, and it refuses to run against a result path inside a temporary
directory.

## Certified extract, classify, and log_triage pilot

The certified Gemma lane carries `summarize` by default. An operator enables
the `extract`, `classify`, and/or `log_triage` pilot explicitly with the orchestration
configuration's `gemma_pilot_tasks` list. Its only allowed values are
`extract`, `classify`, and `log_triage`; the default is an empty list.
`extract` takes `params.documents`, an ordered list of unique non-empty ids
and UTF-8 text. The adapter invokes the delegate once per document, never
batches documents, and returns every candidate record with `ok`, `no_record`,
or `multiple_records`. Each non-null extracted value includes all
document-relative character spans and an ambiguity flag. A span proves only
that text occurred, not that a value was assigned to the right semantic field
such as total rather than subtotal. Full-source review remains required.

`classify` calls the delegate once and returns one validated label per source
line, including blank lines. `UNSURE` remains `UNSURE`. A malformed candidate,
receipt mismatch, deadline, or count mismatch fails the entire durable job;
there is no partial result or cloud fallback. During this pilot extract and
classify accept only synthetic, public, and internal_nonclient material.
Summarize retains its existing classification behavior.

`log_triage` takes empty params and calls the pinned delegate with `--task
triage`. Input must contain one record per nonblank line, starting at column
one with a unique `[ID]`, a space or tab, and nonblank record text. IDs match
`[A-Za-z]{1,6}\d{1,4}`: 1–6 ASCII letters followed by 1–4 digits, for example
`[L1]`; matching is case-sensitive. Each line must contain exactly one match
of that bracketed-ID pattern, so record text cannot contain a second `[B2]`.
Blank lines are ignored for validation but the adapter sends the original
UTF-8 input unchanged. Missing, duplicate, or malformed IDs are refused with
the fixed reason `log_triage_input_invalid`; the adapter never adds IDs.
The output must contain ACT, WATCH, and NOISE sections (plain or Markdown
headings, with an optional colon), containing `- [ID] text` records using the
same ID grammar. An empty section may contain exactly `- none` as its sole
nonblank line; it cannot be repeated or mixed with records in that section.
After receipt validation, the adapter independently checks that every input
ID appears exactly once and no unknown ID appears. Malformed sections,
missing, duplicate, or unknown output IDs fail the whole job with
`log_triage_output_invalid`. This pilot admits only `synthetic`, `public`,
and `internal_nonclient`; `client_derived` and unclassified input are refused
even with a passing client-data health check. It stays off until the operator
adds `log_triage` to `gemma_pilot_tasks`. The routing offer includes it only
after that opt-in; callers must provide the ID contract themselves.

`test_draft` and `checklist` are outside this certification: the installed
delegate has no corresponding tasks. Certifying them requires a reviewed
change to the separate firm-tools plugin first.

An operator may opt individual repository files in with `extract_globs` and
`classify_globs`; both default empty. `extract_document_separator`, when set,
is an exact full separator line used by `work_extract_file`; otherwise a file
is one document. `work_extract_file` and `work_classify_file` take only a
path and derive task and classification from policy. Claude Code and Codex
CLI hooks can compel those tools before a whole-file read. The Codex desktop
app has no hook surface, so this is not enforced there.
