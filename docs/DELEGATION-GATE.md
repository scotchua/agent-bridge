# The gate

A hook that runs before an assistant uses a tool. It has two modes, set by
`gate_mode` in the orchestration configuration:

| `gate_mode` | What it refuses |
|---|---|
| `protected_files` (the default) | An edit to one of the protected files below, and an assistant running the operator's own `approve-` commands. |
| `routing` | Edits and commands that change a protected file, and also work routed to another client, commands it cannot work out, and whole-file reads owed a local digest. The rest of this document describes this mode. |

To go back to the older behavior, set `"gate_mode": "routing"`. The next tool
call uses it, with no restart and no reinstall.

## Protected files

The default mode stops the editing tools of Claude Code, the Codex CLI and
Gemini from changing these. Reading them is always allowed.

* the whole state folder (`state_root`)
* the orchestration configuration file
* the capacity database (`capacity_db`), with its `-wal`, `-shm` and `-journal` files
* in the local queue folder: `localq.sqlite3` and `routing.sqlite3`, with the
  same three companions each, and `runtime-state.json`
* `~/.claude/settings.json`
* Codex's `hooks.json` and `config.toml`
* `~/.gemini/config/hooks.json`
* under `~/.agent-bridge`: `onboarding/gate-installation.json` and the recorded Python

Everything else goes ahead. That includes work another client owns, so two
sessions can now change the same file. To see whether that happened:

```
./bin/agent-bridge-gate-hook overlaps --config <orchestration.json>
```

It lists files that two sessions both edited within an hour of each other, over
the last week. Each is a place to look, not proof that work was lost. It covers
the editing tools, not files written by a shell command.

**When the check itself breaks** (no Python, an unreadable configuration, or it
runs out of time), the call goes ahead unless it is an edit that names a
protected file. On Windows, if Python cannot start, the launcher cannot look
for a protected file, so the call goes ahead.

**Other commands are not checked.** A shell command can change a protected file, and
nothing else in the bridge stops that. An editing tool says exactly which file
it will change. A command does not, and there is always another way to write
one, so a check that read commands missed changes and refused harmless work. To
protect a file from commands too, lock it in the operating system (on a Mac,
`sudo chflags schg <file>`). That suits a file that rarely changes, such as the
orchestration configuration. The databases and the state folder change all day
and cannot be locked. The check prevents mistakes, not an agent that means to
get around it.

Google's hook contract runs the tool if a hook crashes or
times out, so for Gemini a failed check protects nothing. Gemini's hook is
installed only when asked for:

```
./bin/agent-bridge-gate-hook install --root . --config <orchestration.json> --clients gemini --apply
```

The usage-limit override, the release installer and the publishing step are no
longer refused here. Each still checks for its own approval when it runs.

# Routing mode: the delegation-first gate

The gate makes the routing decision come first. Neither Claude Code nor the
Codex CLI can edit a repository through its editing tools until a durable
routing receipt names the route that owns the work, except for the attended quota override and completed-job landing exemption described below. A client whose route
does not own it is told to dispatch instead of editing. This is enforced by
the host's own hook mechanism: the tool call is refused by Claude Code or
Codex when the hook says deny, not by a sentence in an instruction file.

**The decision is made automatically.** By default the hook computes the
route itself when a repository has no valid receipt: it reads the operator's
routing policy, asks the stage router what capacity is fresh, reads this
host's load, claims the stage the route implies, and writes the receipt. No
user sentence and no assistant tool call is involved. Work the policy
retains is then allowed with no friction; work it routes elsewhere is
refused here and owed to the route the receipt names.

That is the difference from the first version of this gate, which refused an
un-decided call and printed instructions telling the assistant to make three
MCP calls. The refusal was enforcement, but the decision was optional and
the assistant named its own `allowed_routes` when it made one. An assistant
that wanted to keep the work asked for its own route and got it.

## What it covers, and what it cannot

Covered, with the hook installed and trusted:

* Claude Code editing tools (`Edit`, `Write`, `MultiEdit`, `NotebookEdit`)
  and `Bash` commands that look like they write.
* Codex CLI `apply_patch` and its shell tool, which Codex names `Bash` in
  hook input (the internal names `local_shell`, `shell`, `shell_command`,
  `exec_command` are matched too), when the command looks like it writes.
  A writing shell command that names a path in another repository
  (`git -C /other commit`, `cd /other && ...`, `cp x /other/y`) needs that
  repository's receipt as well as the working directory's.
  For opaque commands after a literal directory change, the gate also charges
  the effective directory’s enclosing repositories and any linked worktree’s
  shared owner. Unresolved directory changes, including variable expansions,
  cannot be located; the gate retains its existing working-directory charge.
  Relative directory changes resolve against the tracked directory and ignore CDPATH.
  When *charging* repositories that share a Git directory, the gate uses an
  add-only forward lookup from `.git` (directory, symlink, or `gitdir:` file),
  `commondir`, enclosing repositories, `core.worktree`, and explicit
  `--git-dir` targets without requiring Git's back-link, falling back to
  repositories known from receipts and the routing policy when the common
  directory is not named `.git` (failing closed with `gate_state_unavailable`
  if that state is unreadable). This covers moved or case-variant worktrees,
  submodule worktrees, symlinked `.git`, separate Git directories, and
  space-separated Git global options (`--git-dir`, `--work-tree`,
  `--namespace`, `--config-env`, `--attr-source`). Strict two-way Git
  worktree verification remains required everywhere an *exemption* is granted
  (outer-repository exclusion, execution-job landing, and worktree prune).
  The known-repository lookup also runs when an enclosing repository does not
  itself own that Git directory. A separate Git directory named `.git` is not
  looked up, so its owner is charged only if it encloses the directory or
  `core.worktree` names it. A separate-git-dir owner with neither a receipt
  nor a policy entry cannot be identified, and only the worktree is charged.
  A file inside a repository can also be a hard link to a file in another
  repository. Because the gate cannot determine which other repository holds
  that inode, it charges only the repositories that hold the path it was
  given and their shared owners. This is an accepted limit, not a covered case.
  A command or edit that writes directly to files inside a separate Git
  directory is not charged to that directory's owner. For a separate Git
  directory whose owner cannot be identified, a direct `--git-dir` command
  charges only any enclosing or targeted repository (so none from an unrelated
  directory when routing state is readable).
* The gate's own state and the hook files. An editing tool, or a shell
  command the heuristic reads as a write, aimed under the state root, at
  the orchestration config, at the stage router's database (and its
  SQLite `-wal`, `-shm`, `-journal` sidecars), at `~/.claude/settings.json`,
  or at Codex's `hooks.json` or `config.toml` is denied
  (`gate_state_protected`) in any repository or none. A command that acts
  on a whole tree (`rm`, `mv`, `cp`, `rsync`, `tar`, and their kin) is also
  refused when its mutation target is a directory above a protected path.
  Simple shell commands are parsed with argument boundaries: quoted prose
  is not another command, and copy sources and read-only commands do not
  count as mutation targets. A reader told to run a program (`rg --pre`,
  `git grep -O`, `git bisect run`, `less '+!...'`, `bat --pager`) keeps the
  conservative check. Moving or deleting a protected ancestor still
  refuses; resolving symlinks and `..` happens before comparison. Opaque
  syntax retains the conservative operand check, and unresolved dynamic
  writes are denied (`shell_targets_unresolved`). A client
  cannot write itself a receipt, replace the database the live check
  trusts, or unhook itself with a covered tool.
* Live ownership. On receipt-based allows the hook re-reads the stage router's
  database read-only and requires the receipt's stage to be owned, now, by
  the receipt's owner on the receipt's route with an unexpired lease
  (`stage_not_found`, `stage_not_owned`, `stage_reassigned`,
  `stage_lease_expired` deny; an unreadable database is
  `stage_db_unavailable`, a deny). A receipt is a pointer to ownership the
  router holds, not a token: a fabricated one must name a stage the router
  really assigned to this route, which is the delegation-first flow itself.
  An expired owned row is no ownership: it no longer routes a later caller to
  the old owner. For task records, the self-heal denial names `stage_renew`
  for that item's expired same-owner stage (or `stage_claim` with that
  ledger row's `expected_revision`); an absent stage names
  `stage_register`/`stage_claim`, while a different owner is named for
  reconciliation or `claims.py release`.

Not covered, stated plainly:

* A Claude Desktop chat, the Codex desktop app, and Codex on the web expose
  no tool hook. They cannot be intercepted by this or any local mechanism.
  The strongest enforceable entry paths are the two CLIs, so that is where
  the gate lives.
* A person editing files in a terminal or editor.
* Claude Code started with `--safe-mode` or with `disableAllHooks`; Codex
  started with `--dangerously-bypass-hook-trust`.
* A Codex hook that has not been trusted once in Codex's `/hooks` view
  shows "New hook - review required" and does not run. The `report`
  subcommand says whether trust has been recorded.
* A single literal `git merge --ff-only <remote>/<branch>`, `git pull
  --ff-only` (optionally `-q`/`--quiet`) or `git fetch` with a fixed safe flag
  set is not classified as a write. A destination or `+` refspec, `-c`/`--exec`
  or shell syntax keeps the write classification, and protected-path checks
  still apply.
* Shell commands that write in a way the text heuristic does not recognise.
  The heuristic (redirection, `tee`, `sed -i`, `rm`/`mv`/`cp`/`touch`/...,
  writing `git` subcommands including `init`, `clone`, `submodule` and a
  `git tag` that creates or deletes, package installs, inline interpreters,
  here-documents, archive creation and extraction, `find -delete`/`-exec
  rm`, formatters that are not run in their report-only mode, and on
  Windows the `cmd.exe` built-ins `del`/`move`/`ren`/`rd` and their kin plus
  the PowerShell `Remove-Item`/`Set-Content`/`Out-File` family) catches the
  ordinary ways a shell writes and can be evaded by an agent that means to.

  The Windows half of that list was missing until a check of the Windows
  command quoting turned it up, which is worth knowing when judging how much
  weight this part carries: it is one platform's conventions written into a
  cross-platform component, and it is the reason we describe this as a
  heuristic rather than a boundary. Reads, `--check` and
  `--diff` runs, `git tag --list` and `ruff check` pass as reads. The
  editing tools are the deterministic part. The protected-path rule for
  shell commands has the same limit: a write that reaches a protected file
  without naming its path is not seen.
* The `report` subcommand says whether Codex has recorded trust for our
  hook's position in `hooks.json` (`recorded`); it does not recompute the
  hash Codex checks, so `recorded` means trust was given at that position,
  not that it matches the current definition. Codex itself shows "review
  required" again when it does not.
* Windows installation of the hook entries is written (`.cmd` launcher) but
  has not been run live; do not claim it works there until it has.

Every decision on a gated call is logged to
`<state_root>/routing/gate-events.jsonl`: each deny, each allow by receipt,
each allow outside a repository, and an internal failure once the state root
is known. Calls the gate classifies as reads or as non-editing tools are not
logged (except a read that survives the read gate's fast path, see Read gate), so a shell write the heuristic misses leaves no trace here; the log
shows what the gate judged, not what it did not see.

`git worktree list` (including its flags) and `git worktree prune -n` or
`--dry-run` are classified as reads. Other `git worktree` subcommands remain
writes. An operator can opt into receipt-free cleanup by adding
`"worktree_prune_roots": ["/absolute/path/to/linked-checkouts"]` to the
private orchestration config (the example leaves it empty). The root must
exist outside every repository working tree. Only a single
`git -C <repo> worktree remove <path>` with no force flag, shell chaining,
substitution, or redirection qualifies. The resolved target must be a linked
checkout root strictly inside a configured root and outside any other
repository working tree. Invalid or unreadable configuration never grants
the exemption. These allows are logged with `worktree_prune_root`, distinct
from reads and from receipt-backed writes. Git itself refuses to remove a
checkout with modified or untracked files without `--force`.

## Landing a completed execution job

Patch operands of `git apply` and `git am`, including `--check`, are reads.
`checkout` and `switch` operands are parsed separately: branch creation does
not turn a later patch source into a mutation target. Explicit checkout paths
still undergo protected-path checks. Output redirects to `/dev/null`, including
`2>/dev/null`, do not count as writes. Real writes into runtime state, routing
records, or hook files remain denied as `gate_state_protected`.

Claude can land a Codex execution result in the routed stage's repository.
The gate reads the private execution queue's durable request, completion
receipt, and captured harness output. The item, stage and repository must
match the routing receipt. Only the newest matching completion qualifies,
even across owners and revisions. The latest finish time (`finished_at`)
wins, even if that job was submitted first. The gate falls back to
`submitted_at` and breaks ties by job ID in descending order. Invalid
evidence for that completion does not restore an older job's permission.
The request must name Claude as caller and Codex as provider. The job must
be complete with `harness_ok: true`,
a zero process return code and all recorded verification return codes zero.
The capture must match its recorded stdout hash, and its `patch_sha256` must
match the current bytes of that job's own `harness/.../changes.patch` under
the runtime execution queue. Missing, unreadable or mismatched evidence grants
no landing permission. Existing receipt expiry and live stage ownership
checks still apply.

This permits literal `git apply [--check] <that-patch>` using the queue patch
or a regular file outside protected state with the same verified SHA-256.
Copies must be at most 64 MiB and cannot be symlinks. A copy can change
between verification and `git apply`. This race affects only the working
tree. Before commit and push, `_matches_patch` compares the staged tree or
committed change with the verified queue patch.

The gate also permits branch creation with
`checkout -b` or `switch -c`/`--create`, `add`, and commit with
`-m`/`--message` or `-F`/`--file` (optionally preceded by `-q`/`--quiet`), and
`push [-u|--set-upstream] REMOTE BRANCH` with one explicit remote name and
one plain branch name. Bare pushes, refspecs containing a colon, leading
`+`, names starting with `refs`, the symbolic `HEAD`, and pushes to `main`,
`master` or the remote's default branch (when its local
`refs/remotes/REMOTE/HEAD` is readable)
do not qualify. Merging remains with Scott. Commands may use `git -C` and `&&`
sequencing with literal `cd`. A landing can start with
`git worktree add [-b BRANCH] PATH [START]` outside protected state.
The new or selected branch cannot be `main`, `master` or a locally recorded
remote default. Worktree and push checks ignore case for these exclusions
and reject names that differ only in case from an existing local branch.
The same command can continue with `&& git -C PATH apply`
and the verified patch. Later apply, add, commit and push calls can use
the checkout as their working directory or select it with `git -C`.
The gate verifies Git's registration and shared directory before using
the repository's landing permission in a checkout without its own receipt.
Config overrides, wrappers, redirects and other
Git operations do not qualify. Commit requires the entire index to equal the
tree produced by applying one validated patch to HEAD. Push requires the
named branch to be checked out, with a single-parent tip whose entire delta
matches one validated patch. These comparisons use a temporary index and
object store. Invoke commit and push separately from earlier landing writes
so the gate can inspect their resulting content before authorizing them.
This is a command-limited landing exemption;
other implementation writes still receive `routed_elsewhere`. Landing allows
are logged as `execution_job_landing`, with the matching job IDs; the routing
receipt continues to name Codex as implementation owner. A refusal for a
stage with a verified completion names that job and its patch landing path.
If the patch fails verification, the refusal reports the failure instead.

## Automatic routing

### What decides

`orchestration/autoroute.py` is a pure function of what the host can observe
and what the operator configured. Four things decide a route, in this order,
and the order is the point:

1. **Privacy and eligibility.** A repository the operator has not classified
   is retained, always. `client_derived` work is retained unless the operator
   opted in: either `execution` is listed in `client_derived_routes` (from
   `operator-settings.json`; legacy copies in the routing policy apply only by
   intersection), or the
   repository allows the `local` route, is marked `mechanical_ok`, and the
   policy's local classifications include `client_derived`. Capacity is
   checked last precisely so it can never override this.
2. **Task type.** Implementation work goes to a provider or stays. It is
   never sent to a local model, for the reason under "What it cannot do".
3. **Hardware load.** One-minute load average per core, against a ceiling
   (`max_local_load_ratio`, default 1.25), with a direct CPU-idle reading able
   to admit work when the lagging load average still looks high. A host that
   exposes neither usable signal defers rather than assuming capacity.
4. **Capacity.** A peer route needs a fresh, available observation in the
   stage router. A stale observation never makes a route eligible, so a
   machine nobody has reported capacity for retains everything.

Anything that survives all four is dispatched. Anything that does not is
retained by the assistant that asked, which is itself a decision with a
reason, recorded like any other. `ROUTES` is
`("claude", "codex", "gemini", "local", "aider")`. One paid API route exists:
`aider`. It can never receive `client_derived` or `unclassified` work, even
when the operator enables either client-data opt-in. It accepts explicit
implementation dispatch only, never review, and automatic routing never
selects it. See [Aider execution](AIDER-EXECUTION.md) for the admission and
result contracts.

### The operator's policy

`<state_root>/routing/routing-policy.json`, owner-only, protected from every
covered tool by the same rule that protects the receipts:

```json
{"version": 1,
 "prefer": ["codex", "claude", "local"],
 "max_local_load_ratio": 1.25,
 "repos": {
   "/abs/path/to/repo": {"classification": "internal_nonclient",
                         "allowed_routes": ["claude", "codex"],
                         "mechanical_ok": false}
 }}
```

Automatic hand-offs and the delegation gate use the `repos` entries.
`onboard apply` writes an inert scaffold with no repositories and leaves an
existing policy file in place.

**`prefer` is empty by default, and empty means the eligible peer wins.** That
is what delegation-first means: when a repository permits both providers and
both have fresh capacity, the work goes to the other one. Name a route in
`prefer` to keep work with it instead. The default was briefly `["claude",
"codex", "local"]`, which reads harmlessly and is not: it ranks Claude above
Codex, so a Claude client kept every repository classified for both while a
Codex client handed every one of them over. An asymmetry nobody chose does not
belong in a default, so there is no longer one.

An unreadable or malformed policy is a deny (`gate_auto_decision_failed`
naming `policy_unreadable`), never a permissive default.

### Explicit project access

For `execution_dispatch` and `review_dispatch`, an exact repository entry
decides which routes the project allows. A linked worktree without its own
entry inherits the full entry of its verified main checkout. If neither has
an entry, the operator can cover new projects with an optional top-level
`repo_roots` list. Each rule requires an absolute `path` (with optional `~`),
a `classification` and an `allowed_routes` list.

```json
{
  "version": 1,
  "repo_roots": [
    {"path": "~/projects", "classification": "internal_nonclient",
     "allowed_routes": ["claude", "codex", "gemini"]}
  ]
}
```

Rules cover Git checkouts strictly inside the folder at any depth. The
nearest matching ancestor wins. A checkout nested inside another one below
that folder gets only what both the rule and the checkout around it allow.
Give the nested checkout its own entry to change that. A folder matches
however its path is spelled, letter case and links included. Two `repos`
entries for the same folder allow only what both do. A linked worktree uses the
location of its main checkout. An exact entry can
reserve a project for local work or leave its route list empty.

A linked worktree holds the work of the project it was made from. Its own
entry can say that this is not client work only when that project has an entry
that says so too. Otherwise the worktree is treated as `client_derived`. A
folder rule does not count here.

Projects without a matching rule have no explicit access. A submodule or a
worktree of a bare repository needs its own entry. A checkout made with
`--separate-git-dir` is refused, because nothing in it proves which project
the data belongs to.

The policy is read again just before a queued job starts. A job whose project
no longer allows it fails with `project_access_changed`. While the policy
cannot be read, the job waits. The provider's
classification restrictions and the client-derived opt-in still apply.

Run `agent-bridge-admin project-access <path>` to read the classification,
project route list and deciding rule. Runtime checks such as capacity and
stage ownership still run at dispatch. The command can also take
`--config <orchestration-config>` before the subcommand.

A project the policy says nothing about can also be allowed with one yes:
`./bin/agent-bridge-admin approve-project <folder>`, run by the operator in a
terminal from the bridge's folder (`.\bin\agent-bridge-admin.cmd` on Windows). The yes is saved in `<state_root>/approvals/projects.json` and never
in the policy. It counts only while no `repos` or `repo_roots` rule covers the
project, and only for work someone asks for by name. Automatic routing ignores
it. Editing tools cannot change that folder, and the gate refuses an agent's
own `approve-` commands. As with `approve-review`, a program already running as
your user could still write the file, so each yes is also added to
`approvals/log.jsonl`.

Upgrade the bridge before adding `repo_roots`. Older bridge versions reject
policies containing the key.

### What the receipt records

Beyond the fields the manual path writes, an automatic receipt carries
`automatic: true`, the decision `code`, and the `considered` block: the
classification, the allowed routes, the fresh routes, the load figure and the
task type the decision actually saw. So a decision can be re-derived rather
than taken on trust, and the audit can tell an automatic decision from one an
assistant asked for. The `considered` block holds no task content.

### Capacity evidence

Capacity has exactly three writers, and none of them is an assistant. There
used to be another, the MCP tool `capacity_observe`, and an adversarial
review was right about it: the assistant chose the route, the availability,
the source string and the freshness window, so "a fresh observation from an
authorized source" meant whatever the model typed, for any route, lasting
years. The tool is gone.

**The hook's own presence.** On every decision the hook records one
observation for **its own route only**, sourced `gate-hook:client-present`
and fresh for 15 minutes. A client that just made a tool call is demonstrably
running, so that is an observation rather than an assumption. It is never
recorded for the peer or the local model.

**The operator's declaration.** `declared_available` in
`routing-policy.json` lists the routes installed on this machine. The hook
replays it into the ledger on every decision, sourced
`policy:operator-declared` and fresh for the same 15 minutes, and withdraws a
route the operator has deleted. It is a **standing declaration, not a health
check**, and nothing here claims otherwise: the ledger records the source,
the audit prints it, and a route nobody has declared and that has not run the
hook itself is not dispatched to.

The withdrawal matches on that source, so deleting a route from your policy
removes what the declaration put there and cannot remove a peer's own
first-hand presence.

**The usage feeder, refusals only.** `agent-bridge-capacity-feed` reads the
operator's usage snapshots (`codex.json`, `claude.json`) and, when a fresh
usage window is at or over the operator's `--ceiling-percent`, records that
route as unavailable, sourced `quota:over-ceiling`, until the window resets
(at most 4 hours; a later run extends it). It never records a route as
available: every snapshot carries an unverified account binding, which
cannot support routing, but usage inside a window only rises until it
resets, so an over-ceiling window is good evidence of a refusal. It never
withdraws another writer's row. It can expire only its own refusal early when
a newer valid snapshot shows every causing window reset; a lower number alone
does not shorten it, and it retains a hold whenever it replaced an earlier
refusal so it cannot end that refusal early. A missing,
malformed, stale or future-dated snapshot writes nothing. There is no
default ceiling; the operator sets it, and the command refuses to run
without one. A lowered ceiling takes effect on the next run; a raised one
waits for the existing refusal to expire.

The ledger keeps one row per route, so **the presence and declaration
replays cannot overwrite a fresh trusted refusal.** Without that, the next
hook call would erase the feeder's refusal within seconds. Once the refusal
expires they resume as before. Withdrawing a declaration matches on its own
source, so it cannot remove a refusal either.

Two hard limits on what a row can be:

* **only a trusted row routes work.** `trusted` is set by the code path that
  writes the row, never read from the row itself, and it defaults to
  untrusted. So rows an older version accepted through the removed tool stop
  counting the moment this version opens the database.
* **no row outlasts the work it would authorise.** A window longer than the
  routing lease (4 hours) is refused rather than clamped.

### Decisions are re-made when they are overtaken

An automatic receipt is replaced by a fresh decision, rather than refused,
in five ordinary cases:

* **the policy changed.** Every automatic receipt records a fingerprint of
  the policy it was decided under, so editing `routing-policy.json` takes
  effect on the very next gated call, subject to the handoff rule below. Without this, classifying a repository
  changed nothing until the receipt happened to expire, up to four hours
  later, which makes your own document look inert.
* **the set of routes with capacity changed.** Except for a live over-ceiling
  handoff described below, this is recorded the same way, and for
  the same reason: a receipt saying "the peer has no fresh capacity" is
  exactly the one that should stop being true the moment the peer appears.

  The digest is **route names only, and identical for both clients**. Names
  only because the hook rewrites its own presence row on every call, so a
  digest over the rows would re-decide on every call. Identical for both
  clients because a receipt is one shared artifact: a version that subtracted
  the asking client's own presence row made claude and codex compute
  different values from the same ledger, so each found the other's receipt
  overtaken and re-decided it to route the work to the other, and both ended
  up permanently denied.
* it was decided for a different kind of work;
* it has expired;
* the stage it points at is finished, reassigned or its lease has lapsed,
  which is what happens after a normal `stage_complete`. Before that was
  handled, the first completed stage in a repository left every later edit
  denied with `stage_not_owned` and an instruction to claim a stage by hand.

Task records and evidence under `~/Claude/team-state/tasks/<item>` are
checked against that item's existing task claim and live ledger ownership,
without creating or reassigning a stage. These writes outside repositories
do not inherit an implementation route from the shell's working directory.
Only live ownership blocks these writes: an active task claim is checked only
against an `owned` ledger row with a finite, unexpired lease, and such a live
ledger row still routes task-record writes even where no task claim exists.
For a stage routed elsewhere, the writing session may update its own task
record only when every such live stage has the exact owner
`<client>-coordinator:<session_id>`: `claude-coordinator:<session_id>` for the
configured Claude client or `codex-coordinator:<session_id>` for Codex.
Both [Claude Code](https://code.claude.com/docs/en/hooks#common-input-fields)
and [Codex CLI](https://learn.chatgpt.com/docs/hooks#common-input-fields)
provide a top-level hook `session_id`.
The host supplies that field separately from the agent's tool arguments;
another session's tool arguments cannot select the owner's session identity.
The owner must contain the **full host session id**; short prefixes such as
`claude-coordinator:cb333057` do not match a longer session id. No prefix
matching is permitted. Codex's `thread_id` in `codex exec --json` output
(see [verified CLI behaviour](verified-cli-behaviour.md)) is a different wire
format; the gate uses only the hook's top-level `session_id`, never a
`thread_id` or `turn_id` fallback. Codex subagent hooks carry the parent
session id, so the binding is to that host session, not an individual subagent.
Missing or malformed identity grants no exception. Other owner conventions,
including `gate-auto:<client>` (shared across sessions), have no established
session binding and remain denied across routes. These allows are logged as
`task_record_write_stage_owner`; claim consistency, protected paths and
repository receipt checks still apply. This trusts the installed host hook,
as the rest of the gate does, rather than authenticating manual hook calls
or preventing an operator from resuming the same session.
An expired claim or ledger row grants nothing and does not block a fresh
fenced claim; the gate never rewrites it. A malformed
or unreadable record and an unreadable ledger still deny with the item and an
actionable repair, and a live task claim whose stage is absent from the ledger
names the `stage_register`/`stage_claim` calls (or `claims.py release` when
the claim is stale). Task-record writes also deny with `stage_db_unavailable`
when no stage database is configured; they do not fall back to receipt-free
writes outside repositories.
Mixed repository/task writes must also satisfy
the repository receipts, and repositories inside the task tree keep their
ordinary receipt checks. Protected-state checks run first in every case.

One task-folder write has its own recognised form: the manifest-bound
release installer. Only its exact canonical command is allowed, only for a
manifest pinned by digest under the protected state root with independent
root-owned system authorization for that digest and state root,
and only into the named existing task under that task's live claim and
ledger owner. The protected-state, link, repository and ownership checks
cover its whole write set (payloads, their temporaries, folders it may
create, `task.json` and its temporary). Other recognised literal launches
are denied (`release_install_unresolved`), including launches through `nice`,
`time`, `timeout`, `nohup`, `env` and `sudo`. This is a routing aid for
recognised launch spellings, not approval enforcement. Read commands and
commit messages that only mention the installer route normally;
opaque bodies and dynamic spellings keep ordinary heuristic routing. The
gate and installer independently verify system authorization, so forging
state-root cache files cannot approve a release. Hooked clients must lack
root access; clients running as root cannot use the approval exemption. See
[RELEASE-INSTALL.md](RELEASE-INSTALL.md).

Stages therefore carry a generation (`implementation`, `implementation#2`), so
a completed or superseded decision is history rather than a wall, and a stage
the decider itself still held on a route the policy no longer chooses is
completed rather than left holding a lease for hours.

A stage with a job queued on it is the exception. Moving or completing it would
make the worker refuse that job at launch, so the gate leaves it alone until the
job ends, for at most 24 hours after it was queued, and uses the next generation
for its own decision. This applies only while the policy still allows the stage's route for
the repository. Removing the route from the policy still stops the queued job.

**A receipt never names a route its decision did not choose.** That invariant
is checked, not assumed, and it is checked because it was once violated: the
stage router never reassigns an owned stage, so when a policy change moved
work to the peer, the old stage was still owned on the old route, the receipt
was written naming *that* route, and the gate allowed the edit. A decision to
delegate had silently become a decision to retain, which is the one failure
this mechanism exists to prevent. A route the decider cannot establish as the
live owner is now `gate_auto_decision_failed`, a deny.

A live automatic stage in `reconcile_required` denies with
`stage_reconciliation_required`, naming the repository, item and stage. An
operator must confirm the previous owner is no longer running, then release
that stage with `agent-bridge-admin stage-reconcile` (see
[operator stage reconciliation](orchestration-mcp.md#operator-stage-reconciliation)).
Retrying or signing in will not release it; an assistant must not release it
itself. The gate neither changes the held stage nor skips to a new generation.
The event ledger records this verdict and the audit counts it under
`operator_holds`, separately from mechanism failures. Other automatic failures
remain `gate_auto_decision_failed`; their events include a closed sanitized
`failure_code`, without exception text.

**Attended quota override.** When the operator uses an attended session, the
current assistant can continue even when its own usage ceiling is reached.
Unattended work continues to respect the ceiling.

The hook stores no attendance state. On macOS, it reads executable paths and
parent IDs from the kernel, walking at most 32 processes. Between the hook and
its host it accepts only the hook and known shell and env launchers. Above the
host every process must be inside an allowed app bundle, ending at that app's
main executable as a direct child of launchd. Other hosts and intervening shells in the inspected chain fail closed, as do
lookup errors and unsupported systems. The Claude host itself is matched by
name at any path; the Codex host must be inside an allowed bundle; its code-mode host may sit directly below the Codex host.

The `attended_apps` policy maps clients to lists of at most 16 absolute `.app`
paths per client, each at most 1024 characters. Defaults are Claude.app for Claude and ChatGPT.app for Codex. Claude also requires the matching
`CLAUDE_CODE_ENTRYPOINT`: `claude-desktop` for `Claude.app` or `claude-vscode`
for `Visual Studio Code.app`; other bundle names cannot attest for Claude.
Terminal sessions are not enabled by default. The execution queue and bridge
workers set `AGENT_BRIDGE_UNATTENDED` in their children; any value, including
empty, disables the override. Other codex-bridge harnesses are covered only
where they set the marker.

Sessions started by the desktop app itself, including scheduled and spawned
tasks, count as attended as accepted by the operator. The operator also accepts
these residuals: a host reached by `exec` from an app's built-in terminal
(including Claude's Terminal panel or VS Code's integrated terminal), a VS Code
process-type task, any process inside the app bundle (an extension, plugin, MCP
server or app helper such as Claude Helper) starting Claude or Codex directly
without a shell, and an in-bundle host binary
started directly by the outer Codex host without a shell. Adding VS Code to the
allowlist also admits its main executable run as Node with
`ELECTRON_RUN_AS_NODE=1`. PID reuse between lookups and replacement of app files
on disk are accepted by the operator; app signatures are not checked. The
routing policy shares the gate's documented path-match protection limit;
filesystem `chflags schg` is the protection against edits. No prompt content is read or stored.

Only a fresh trusted `quota:over-ceiling` refusal of the deciding client's own
route is disregarded. Policy, classification, other refusals, peer capacity,
and existing live assignments still apply. Each override records an
`own_ceiling_override_attended` gate event, including only the allowlisted
entry-point value and routing identifiers; the delegation audit counts these
separately. A stage identifier is null if no live own stage of this client exists. The check is
repeated for every judged call and cannot authorize a later call by itself.
For a codex-bridge task worktree, attended quota-overridden work stays local;
an unattended call will not create a peer stage that cannot claim that worktree.
Read-only inspection and existing owned work follow normal routing.

When the client has no fresh capacity, an eligible fresh peer can receive new
work even if policy prefers the client. If the chosen route has no fresh
capacity and the client does not already own the stage, the gate denies new
work with `gate_own_route_refused`, without registering a stage. Existing
owned work can continue to renew. A peer stage handed off because the client
was over its ceiling remains on the peer when capacity changes, while its
current lease remains live, at most until that lease ends. Later attended calls
also remain routed to that peer while the lease is live. If the peer retains its own live stage in the repository, the override also fails closed. A durable marker in
the stage ledger identifies the handoff independently of the shared receipt.
It ends when the stage becomes terminal or archived, its lease lapses, or this
repository's policy changes so the peer is no longer allowed, effective at the
original client's next gated call in that repository. When that policy
change occurs while the client is still refused, the gate completes the peer
stage before refusing, without claiming another generation. An ordinary peer
stage is likewise completed when a new decision changes its route, even if
the client is unfresh. A peer losing
capacity does not release it early; the operator has not decided that case.
`client_derived` work is excluded from this over-ceiling handoff. Privacy and
review independence still apply. MCP claims and renewals reserve the
`gate-auto:` owner prefix (`owner_reserved`). Stage tool arguments use an explicit
allowlist: a claim accepts `paid_fallback: false` and rejects `true`. A review
stage may name an automatic author through `author_owner`.
The gate does not pass a review signal; review independence in automatic
decisions applies to direct callers that supply one. If the peer already owns
its own automatic stage in the repository, this handoff can create a second
peer-route stage, as with `routed_peer_implementation`. An over-ceiling
decision that reuses a peer-route stage held by its own gate owner marks that
assignment as a handoff. If policy disallows and then reallows the peer inside
one lease, a peer call in between can delete the dispatch intent while the
client's handoff remains live.

Refusal events contain `refusal_source` (quota_over_ceiling or other),
`fresh_until` (epoch seconds or null), `lift_known` (0 or 1), `refused_route`
(client or peer), and `peer_state`
(not_allowed, not_fresh, or other). A capped freshness time is a recheck time,
not a promised reset. Automatic failure events may contain `failure_detail`,
a fixed state or state and blocked-reason code. The audit counts capacity holds
separately from failures. Capacity is checked again immediately before a new
stage is registered, but capacity can still change between registration and
assignment; assignment is outside this gate's transaction.

The gate retries an automatic decision once for `sqlite3.OperationalError`
or `stage_renew_conflict`, only while its judgment budget remains.
Other failures and reconciliation holds are never retried. Failed decisions
log the sanitized failure code, attempt count, elapsed milliseconds and
repository count. The watchdog records a `gate_timeout` event for audit,
waiting at most 100 ms for the ledger before exiting with its timeout deny
even if the write fails or blocks.

An unreadable stage router is **not** treated as overtaken. That stays a deny
(`stage_db_unavailable`): fail closed, and never decide without the router.

### What it cannot do

* **It cannot write the brief.** A PreToolUse payload names a tool and some
  paths. It does not contain the task. So when the decision routes work to a
  peer, the gate writes a durable dispatch intent carrying the route, the
  repository and the full stage binding, and refuses the edit. The assistant
  then makes exactly one call, `execution_dispatch`, with those identifiers
  and its own brief. No `stage_register`, no `stage_claim`. The user is never
  the messenger and the assistant cannot edit instead, but the brief's words
  are the assistant's.
* **It cannot route a file edit to a local model.** The local worker
  processes bounded inline text and returns a draft; it does not read files,
  run commands or edit anything. An intent telling it to edit a file would be
  unmeetable. So the gate does not send local work: what is automatic at the
  local lane is the *admission*, not the *choice of lane*. An assistant calls
  `work_route_local`, and from that point nobody is asked anything: the
  intake classifies the material, applies the privacy rules, submits the job
  and never falls back to a paid API. It admits client-derived text only when
  the operator's client-data health check passes (see
  [Client-derived text and the local lane](orchestration-mcp.md#client-derived-text-and-the-local-lane))
  and refuses it otherwise.
  The assistant still decides to call it, and we do not describe that as the
  gate having routed the work.
* **It cannot see mechanical work an assistant just does in its own
  context.** That produces no tool call, so no local mechanism intercepts it.
  This is a limit of the hook surface. An instruction file does not fix it
  and we do not describe one as if it did.
* **It cannot digest output from arbitrary commands.** The inline output
  router below covers an allowlist of command classes; other command output
  follows the host's usual path into context.
* **On Codex the read gate is a text heuristic**, exactly the same strength
  limit the write heuristic already has, and for the same reason: shell
  commands are read as text, not executed and observed. `gate report`'s
  `read_gate` field says so per client rather than leaving a reader to
  assume both are equally strong.

### Turning it off

`--no-automatic-routing` on the hook command restores the earlier posture: a
repository with no receipt is refused outright and an assistant must claim a
route explicitly. Stricter, and more friction. The audit reports which
posture each installed client is running under.

## Inline command output

With the operator's `local_first.inline_output_router` enabled, the gate
rewrites eligible `Bash` calls for both Claude and Codex before execution.
The original call must already be allowed, and its repository policy must
permit `local`, set `mechanical_ok`, and name a local-eligible classification.
An unreadable policy never authorizes a rewrite. The wrapper passes the real
caller to both the checkpoint and local intake; classification, admission,
and client-data health checks remain authoritative. There is no API fallback.

Eligible classes include the existing test, lint, build, git history/diff,
and recursive search commands, plus `git status` (including untracked files),
read-only `find`, `ls -R`, and `cat`/`head`/`tail` of one existing regular
file. Recursive `grep` (including `-rn`/`-nr`) and `rg` accept line
numbering (`-n`/`--line-number`); `-m`/`--max-count` searches remain
excluded, including short-option clusters with an attached count.
`sed -n 'Ap' FILE` and `sed -n 'A,Bp' FILE` accept exactly one decimal
numeric print script, directly or with one `-e`, and one existing regular
file. Other scripts and options, including in-place edits, are excluded.
`nl` accepts one existing regular file with options limited to `-b a`,
`-ba`, `-n ln|rn|rz`, `-w N`, `-v N`, `-i N` (decimal numbers), and
`-s SEP` (a literal separator without shell metacharacters or expansion).
Shell composition, pipes, redirection, heredocs, `tee`, watch/follow
modes, and destructive or file-writing `find` actions are excluded. Single
file readers also exclude globs and stdin. Output below 4 KiB remains raw;
larger output can return a local digest or a visible waiver with original
bytes. The original command's exit status is preserved.

Each successful digest names its job and asks the reading assistant to call
`work_feedback` with `used`, `reworked`, or `discarded` after relying on or
rejecting it. Feedback is never inferred or recorded automatically. The
content-free `routing/inline-output-routing.jsonl` ledger includes caller
and timestamp. `local-status --days N` groups routed and waived counts by
caller and waiver reason for the same local-calendar window as queue work.
Missing callers are shown as `unknown`; undated historical records are
reported separately and excluded from window counts.

Codex's [documented PreToolUse contract](https://learn.chatgpt.com/docs/hooks)
uses `permissionDecision: "allow"` and `updatedInput.command`. The installed
`codex-cli 0.160.1` binary was inspected for this change: it contains the
rewrite parser and the diagnostic `hook returned updatedInput without string
field` for `command`. This is static compatibility evidence; offline tests
exercise the emitted wire shape and wrapper, without a live inference turn.

## Read gate

The same hook also judges reads, not just writes: before a cloud model reads
a large mechanical artifact (a log, captured test output) whole, the
operator's own local model gets first look, in a repository the operator has
both opted into (`local_first.enabled`) and marked `mechanical_ok`. This is
separate from automatic routing -- it never decides who *implements*
anything -- and it is off by default, the same posture every local-first
setting in this project takes.

**What is judged.** For Claude Code, the `Read` tool: matched by name, so
every call is judged, deterministically. For Codex, whose reads are shell
commands, a text heuristic recognises whole-file readers (`cat`, `type`,
`Get-Content` without `-TotalCount`/`-Tail`, `more`, `less`, `bat`); `head`,
`tail`, `sed -n`, `grep` and `rg` are exact or bounded reads and stay
ungated on purpose, the same "exact tools first" the instruction file asks
for. The heuristic is Codex-only: Claude's own shell tool is not also
judged by it, since Claude already has a deterministic surface. `gate
report`'s `read_gate` field states each client's strength as
`"deterministic"` or `"heuristic"` rather than leaving a reader to assume.

**The fast path**, taken on almost every read, with nothing logged: outside
any repository; `local_first.enabled` not true; the repository not marked
`mechanical_ok` or classified outside the local-eligible set; the path
matching none of the repository's `mechanical_globs` (or the operator's
project-wide default); smaller than `read_gate_min_bytes`, or not a regular
file; or under the gate's own protected paths (a digest can never be
submitted for those, so compelling one would be a deny nothing could ever
answer). Only a read that survives every one of these is judged further and
logged.

**Judged further**, in order: the local lane's own readiness (calibrated,
the executor's heartbeat fresh, load acceptable, within the latency budget)
-- not ready waives the read rather than blocking it, with the reason
recorded; a digest receipt already covering this exact file (by realpath,
size and mtime) whose job completed lets the read through
(`local_digest_present`); one whose job is still queued or running denies
(`local_digest_pending`) naming the job id and `work_result`; one that ended
failed, unknown, cancelled or expired waives; a receipt for a since-changed
file inside the grace window waives (`recent_digest_changed_file`) so a log
that grows every minute is not re-digested every minute; anything else
writes a digest intent and denies (`local_digest_required`), naming the one
call owed:

```text
delegation-first gate: /abs/repo/logs/test.log is a mechanical artifact
(38,412 bytes, matches **/*.log) in a repository the operator marked
mechanical_ok, and the local lane is ready (calibrated 24,000 bytes in 11.2 s
against a 30 s budget). Call work_digest_file with path='/abs/repo/logs/test.log',
task_type one of log_triage|summarize|extract|checklist, then work_result on
the returned job_id; this read is allowed once the digest completes. Exact
tools (grep, rg, tail -n) are allowed now. [local_digest_required]
```

A digest receipt is shared by both clients: once either has digested a
file, both may read it. An unreadable or malformed routing policy denies a
gated-shape read the same way it already denies an edit
(`gate_auto_decision_failed`); a read outside every repository is allowed
regardless, since the policy has nothing to say about it.

The audit's `local_first` section accounts for every judged read:
`compelled` (all of them) partitions into `digested`, `pending`, `waived`,
`declined` (an intent that expired unmet) and `outstanding` (one still
open), and the two sides are asserted equal. It also reports current
readiness, bytes reaching cloud context (an upper bound) against bytes
digested locally (exact, from the receipts), and the same per-client
`read_gate` strength `gate report` shows.

## The audit

```bash
./bin/agent-bridge-gate-hook audit --config ~/.agent-bridge/orchestration/orchestration.json
```

Accounts for a window (default 24 hours, `--since-hours 0` for everything on
record). `--json` for the full record. It reports:

* **eligible**: decisions whose policy permitted a route other than the
  assistant that asked.
* **routed**: count, by route, by code, and every reason.
* **retained**: the same, including why each one stayed.
* **automatic share**: how many decisions the policy made against how many an
  assistant requested through `routing_decide`.
* **bypasses**, split in two on purpose:
  * *observed*: work routed away and never dispatched (an intent still
    `awaiting_brief`); clients the hook is not installed for, where every
    call is un-gated and leaves no record at all; and writes aimed at the
    gate's own state.
  * *not countable*: the surfaces no local mechanism can see, enumerated.
    A zero in the observed column means none this mechanism can see, not
    none, and the report says so in its own output.
* **failures**: gate failures separately from ordinary denials, plus every
  failed or blocked job in both queues **with its diagnostic detail**, not
  just an exception class name.

## How a stage becomes editable

1. `stage_register` and `stage_claim` through the orchestration MCP (guided
   setup registers it as `agent-bridge-orchestration`), as today. The claim returns `owner_id`, `owner_route`, `revision`, and
   `lease_until`.
2. `routing_decide` with `item_id`, `stage`, `owner_id`, `stage_revision`,
   the repository path, and a short reason. The server re-checks the binding
   exactly as `execution_dispatch` does (stage owned, by this owner, at this
   revision) and writes `<state_root>/routing/<sha256(repo)[:32]>.json`:

   ```json
   {"version": 1, "repo": "/abs/repo", "item_id": "...", "stage": "...",
    "owner_id": "...", "owner_route": "claude", "stage_revision": 3,
    "decision": "self", "reason": "...", "caller": "claude",
    "decided_at": 1757900000.0, "valid_until": 1757914400.0}
   ```

   `valid_until` is the earlier of now plus `ttl_seconds` (default four
   hours, at most eight) and the stage lease. `decision` is `self` when the
   caller's route owns the stage, `peer` when the other provider does, and
   `local` for the local model. Every receipt is also appended to
   `<state_root>/routing/audit.jsonl`.
   The audit line is appended before the receipt is written, so a receipt
   that exists is always accounted for. A receipt or lease with a
   non-finite time is refused on both sides.
3. Edits in that repository from the owning route are allowed
   (`routing_receipt_valid`) after the live ownership check above. A
   renewal does not invalidate the receipt; completing, releasing or
   reassigning the stage does. Edits from the other route are denied
   (`routed_elsewhere`) with the instruction to use `execution_dispatch`.
   An expired receipt denies (`routing_receipt_expired`) and says to
   `stage_renew` then `routing_decide` again. `no_routing_receipt` appears
   when no automatic decision produced a receipt (for example with automatic
   routing off) and names the three calls to make.

Targets outside any git repository are not gated (`outside_repository`). A
tool call touching files in two repositories needs a receipt for each. If
the gate's own state cannot be read, the gate denies
(`gate_state_unavailable`): fail closed, never open.

## Install

From a checkout, with the private orchestration configuration you already
use for the MCP server:

```bash
./bin/agent-bridge-gate-hook install --root . --config ~/.agent-bridge/orchestration/orchestration.json
```

That prints the plan. Add `--apply` to write it. The installer:

* appends one `PreToolUse` entry to `~/.claude/settings.json` and one to
  `$CODEX_HOME/hooks.json` (default `~/.codex/hooks.json`), preserving every
  other entry;
* sets `hooks = true` under `[features]` in Codex's `config.toml` inside a
  managed block, unless it is already true. A file that sets it to `false`
  is refused: turning hooks on is the operator's decision;
* records what it wrote in `~/.agent-bridge/onboarding/gate-installation.json`
  and refuses to overwrite an entry that has been edited since.

Then, once, start Codex and accept the new hook in `/hooks`. Until then
Codex shows "New hook - review required" and the gate does not run there.
`--clients claude` or `--clients codex` installs one side only.
`--include-post` also installs the Claude-only `PostToolUse` (`Bash`) entry
used for inline-output measurement. `--remove`
with `--apply` takes out only our entries and the managed block.

## Report

```bash
./bin/agent-bridge-gate-hook report --config ~/.agent-bridge/orchestration/orchestration.json
```

prints, as JSON: which clients have the hook entry, Codex trust state
(`recorded`, `needs_review`, `not_installed`), every receipt with `valid` or
`expired`, the most recent gate events with their decision codes, the count
of denials in that window, `read_gate` (`{"claude": "deterministic", "codex":
"heuristic"}`, a static fact about the mechanism, not conditioned on whether
it is installed here), and the not-covered list above. The report is a
record of what the gate saw; it does not observe the surfaces it cannot hook.

## Hook wire

The hook reads the host's PreToolUse JSON on stdin (`tool_name`,
`tool_input`, `cwd`, and host-supplied `session_id`) and prints one JSON
object: `{}` for allow, or

```json
{"hookSpecificOutput": {"hookEventName": "PreToolUse",
  "permissionDecision": "deny", "permissionDecisionReason": "..."}}
```

for deny. It always exits 0 so the host reads the decision rather than
treating a crash as a blocking error of unknown cause; an internal failure,
including unusable arguments, is reported as a deny with code `gate_error`
and no traceback. The reason text ends with the decision code in brackets,
`... [no_routing_receipt]`, so a denial can be read back to its rule. Its
state root and the stage router database come from `--config` (the
orchestration configuration's `state_root` and `capacity_db`); with
`--state-root` the database is `<state_root>/capacity.sqlite3`.
