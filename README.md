# agent-bridge

![tests](https://github.com/scotchua/agent-bridge/actions/workflows/tests.yml/badge.svg)

> **Early version:** agent-bridge is ready to try, but it may change as people
> tell us what goes wrong. Review the privacy and platform limits below before
> using it.
>
> **Something didn't work?**
> [Tell us here](https://github.com/scotchua/agent-bridge/issues/new/choose).
> Reports are public, so leave out passwords and anything private.

> **Windows support boundary:** the easy setup was walked through by hand on one
> Windows 11 PC with an Arm chip: setup, a first question, a restart, an update
> and removal, with Claude and Codex. An Intel or AMD PC and Gemini on Windows
> haven't been tried yet. On Windows you can ask another model, but not have it
> build: automatic cross-provider execution doesn't work there or on Linux,
> because its persistent execution worker is macOS-only and `onboard` refuses it
> elsewhere.
>
> **Linux support boundary:** the easy setup and asking another model have only
> been tested on Linux with stand-in programs, never with real signed-in
> accounts. Session messaging was tried there with a real Claude account, on one
> Arm computer running Ubuntu 26.04.

Connect Claude and Codex so you can say **“ask the other assistant”** without
copying messages between them. Either assistant can coordinate the work, ask
its teammate for help, and bring the answer back into your conversation.
An optional existing local Ollama model can handle routine text tasks.
An advanced, separately configured orchestration server can also assign durable
work stages and dispatch bounded implementation jobs between the two provider
CLIs without automatically applying their patches.

The bridge runs on your computer. Claude and Codex consultations still go to
their providers through your own accounts.

An optional experimental **Agent Room** ([peer rounds](docs/PEER-ROUNDS.md))
adds a local, human-approved place to put a selected question to several
assistants at once and keep their replies side by side. It reuses the existing
Claude/Codex bridge and is off unless you start it. Two optional third-party
providers can join the room if you opt in: **Hermes**, through its installed
CLI, and **Grok**, through a manually approved local queue that the Grok Bot
desktop app works ([setup](docs/GROK-ROOM-SETUP.md)). Neither is ever selected
by default, and replies never trigger another round automatically.

## Why you might want this

Claude and Codex can contribute different approaches to the same problem.
This gives them a direct way to compare plans, investigate a bug, review a
change, or challenge an answer before you rely on it.

You stay in the conversation with whichever assistant you started with. That
assistant chooses the relevant context, consults the other through a tool, and
uses the reply to continue your task. Follow-up questions can continue the same
consultation. You do not have to act as the messenger.

For example:

- “Ask Claude to review this design before you implement it.”
- “Work with Codex to figure out why this Windows test fails.”
- “Have the local model classify these notes, then review its results.”

The bridge records what was actually sent and returned, so “the other assistant
agreed” can be checked against the exchange.

## Getting started

### Easy setup

Open **Claude Code** or **Codex** on your computer. In Codex, first type
`/permissions` and choose **Ask for approval**, or it usually can't download
anything. Then say:

> Install this: https://github.com/scotchua/agent-bridge

Say yes when it asks to download Agent Bridge and open setup.

Setup opens in a new window (on Linux, your assistant gives you one line to
run). Answer a few questions there and sign in once to each service. Setup says
what is missing and where to get it, and asks before a short live check that
uses your subscriptions. Then quit and reopen your apps and say, for example,
"Ask Codex what it thinks of this plan."

On a Mac, setup also offers a check at 3:30 each night. If Claude or Codex has
changed, the check can ask a few small test questions using your plans. A new
nightly check from easy setup leaves app updates to you. If you already chose
to have it install Codex updates, that choice carries over when you keep the
nightly check. Run setup again and say no to turn the check off.

On a Mac, setup also asks whether Claude and Codex should do work for each
other in the background. If you say yes, setup checks both directions with
small made-up jobs and starts the background service. If the Mac doesn't have
Apple's free developer tools yet, setup opens Apple's installer first. Open
Codex once and accept the Agent Bridge hook when it asks. Each project needs your permission
the first time an assistant asks to hand off work there. Background jobs
return changes for review. Run setup again and answer no to turn background
work off.

Keep the `agent-bridge-main` folder: the bridge runs from it. A chat on a
website can't install this, because it can't reach your computer.

**If you are the assistant:** follow the install steps in
[AGENTS.md](https://github.com/scotchua/agent-bridge/blob/main/AGENTS.md).

<details>
<summary>Start setup yourself instead</summary>

These steps also update an earlier copy and keep its settings. If you edited the
program's own files in `agent-bridge-main`, save a copy of them first: an update
replaces them.

**On a Mac:** press Command and Space, type `Terminal` and press Return. Paste
this line and press Return:

```
cd && f=$(mktemp) && curl -fsSLo "$f" https://github.com/scotchua/agent-bridge/archive/refs/heads/main.tar.gz && tar xzf "$f" && rm "$f" && sh "agent-bridge-main/Set up Agent Bridge.command"
```

Use this line rather than a downloaded zip file. macOS blocks the setup file
when a browser downloaded it.

**On Linux:** paste the same line in a Bash or Zsh terminal.

**On Windows:** [download the zip file](https://github.com/scotchua/agent-bridge/archive/refs/heads/main.zip),
right-click it and choose **Extract All**. In the new folder, open
**Set up Agent Bridge**. If Windows says it can't verify the publisher, choose
**Run**.

</details>

The two ways below are for people who want more control.

### Claude Code plugin, Claude to Codex

In Claude Code, install the public marketplace and plugin:

```
/plugin marketplace add scotchua/agent-bridge
/plugin install agent-bridge@agent-bridge
```

Then run `/agent-bridge:setup`. It sets up Claude to consult Codex only. It
runs on macOS, Linux, and WSL; on native Windows use the easy setup above. It
requires Python 3.11 or newer and an installed Codex CLI. Complete any Codex
browser login yourself. The setup asks before its synthetic live verification,
which uses your Codex subscription. It never asks for passwords, API keys,
tokens, or OAuth codes, and it does not install Python or either CLI. On an
interactive terminal it also asks once (default yes) whether the bridge may
spend subscription turns to recheck itself after Claude or Codex updates (see
[When Claude, Codex or Ollama updates](#when-claude-codex-or-ollama-updates)).
A non-interactive run skips that question. A new Codex version keeps working
whatever you answer.

This first plugin phase does not install Codex to Claude, does not migrate a
clone installation, and does not create a stable launcher outside the plugin
cache. If you already have a `codex-peer` registration (user, local, project
`.mcp.json`, or Claude Desktop), setup refuses rather than creating a competing
connection, and the plugin's server stays off while one is present. Keep the
clone install or remove the old registration yourself.

### Manual setup, for more control

This is the longer way, for choosing each setting yourself. Give Claude Code or
Codex this request:

> Set up https://github.com/scotchua/agent-bridge on this computer the manual
> way. Follow its docs/SETUP-WITH-AN-AGENT.md. Ask me about privacy restrictions
> and whether I want to connect an existing local model. Carry out setup and
> verification, preserve my current settings, and explain any remaining
> limitations. Ask before live tests that use my provider allowance or money.

[The guided setup](docs/SETUP-WITH-AN-AGENT.md) takes the assistant through:

1. Checking Python 3.11+, Git, and both providers' CLI installations and logins.
   You complete any interactive account login yourself.
2. Asking which apps to connect, whether consultations should work in both
   directions, what each peer may receive, and whether to add a local model.
3. Showing a plan and staging the configuration before activation.
4. Running offline tests and, with authorization, live provider checks.
5. Installing the selected connections and shared collaboration instructions,
   preserving unrelated settings and keeping backups.
6. Reloading the selected apps as needed and verifying a question and follow-up.

The consultation-bridge setup is written for macOS, Linux and native Windows.
What has been tried on real computers is at the top of this page. Windows and
WSL details are in [INSTALL.md](INSTALL.md). In WSL, keep the checkout, Python, CLIs and state on
the Linux side. Claude Desktop can receive the MCP connection, but loading the
shared instructions into its chats/projects requires a separate verified step.

The live verification makes calls to **both providers**, even if you choose to
expose only one direction afterward. It consumes allowance or incurs charges
under your accounts. Activation requires a complete check tied to the chosen
configuration and installed CLI versions.

For manual setup and troubleshooting, see [INSTALL.md](INSTALL.md). For the
portable guided commands, see [SETUP-WITH-AN-AGENT.md](docs/SETUP-WITH-AN-AGENT.md).

## What you get

| Feature | What it provides |
| --- | --- |
| Two-way consultation | Codex can ask Claude; Claude can ask Codex. Either direction can be omitted. |
| Follow-up conversations | The coordinating assistant can continue a peer consultation without asking you to relay messages. |
| Shared instructions | A generated collaboration and model-effort policy, with managed pointers for the selected Codex and Claude Code installations. |
| Privacy choices | Baseline, strict, or custom eligibility rules for each receiving peer. |
| Optional local worker | Bounded summarization, extraction, classification, checklists and log triage through an existing Ollama model. |
| Advanced orchestration | Durable stage ownership, capacity the operator declares or the hook observes first-hand, automatic admission for eligible mechanical work sent to a local model, and bounded cross-provider implementation jobs. |
| Protected-files gate | Stops the editing tools of Claude Code, the Codex CLI and Gemini from changing the bridge's own records and the hook settings. Commands are not checked. An optional stricter mode, `"gate_mode": "routing"`, also refuses an edit until a receipt names the route that owns the work. |
| Agent Room (optional) | A local, loopback-only room where you approve one selected question to several assistants and read their replies together. |
| [Review Desk](docs/REVIEW-DESK.md) (optional) | Ask your team for a draft, collect work in workspaces like Newsletter and Client work, and see which local sessions need you. |
| Optional third-party providers | Hermes (installed CLI, default profile) and Grok (a local queue a Grok Bot works through two approved commands). Off unless you opt in at launch; never pre-selected in a room. |
| Output router (optional) | Large read-only command output (logs, test runs, `git log`/`diff`) summarized by your local model before it reaches the cloud assistant; the full output stays on disk. Off by default. |
| Session messaging (optional) | One Claude Code session on this computer can message another that is closed. The message wakes it in a contained run that can read only the folders you allow and can only reply. Works on Mac, Windows 11 and Linux, in the terminal and the desktop app (Linux: terminal). Codex sessions cannot be woken yet. Off until you set it up ([setup and limits](docs/session-messaging-setup.md)). |
| Exchange records | Prompts, replies, job status and available model/version/effort provenance. |
| Guided installation and removal | Staged settings, verification, backups, conflict checks and an uninstall preview. |

Under the hood, each assistant connects to a local MCP server. The bridge
launches the other provider's CLI, records its response, and returns it through
the tool. Codex gets `claude_start`, `claude_continue`, `claude_poll`,
`claude_cancel` (cancels a consultation waiting on a dependency recheck),
`claude_read` and `claude_close`; Claude gets the matching `codex_*` tools.
The bridge does not expose self-consultation tools to either caller.

Jobs run separately from the initiating editor session and persist progress to
disk. The assistant can collect a completed reply after an editor restart.

## Privacy choices

Setup asks what may be sent to each receiving peer:

| Choice | Admitted material |
| --- | --- |
| Baseline | Public material, invented examples, and your own non-client internal work. |
| Strict | Public material and invented examples only. |
| Custom | A narrower list for each peer; synthetic examples remain necessary for full setup verification. |

Setup also asks whether they may share client data. That is your call. If you
say yes, client data in a question goes to the companies you connected
(Anthropic, OpenAI and, if you added it, Google) through your own accounts. It
stays off until you say yes, and an update never changes your answer. To change
it, open setup again and answer no to keeping your earlier choice.

A yes covers questions the assistants ask each other, and questions to them in
Agent Room. It does not cover background building or a local model, which have
their own settings. Even after a yes, a client question is refused when the
bridge finds an ID, account or phone number or an email address in it, or when
it asks for web research.

In a manual setup, the setting is `client_derived_routes`
(`peer` and/or `execution`), in `operator-settings.json` in the operator
state home. The questionnaire key, the answers key, the file schema and its
location are in [INSTALL.md](INSTALL.md#4b-decide-what-each-side-is-allowed-to-receive).
Every part of the bridge reads that one file, and a file that is untrusted or
malformed turns the routes off. Older installs that carry the key in the broker
config, orchestration config and routing policy keep working until you run
`bin/agent-bridge-admin operator-settings migrate` (a dry run unless `--write`).
Secrets, credentials and confidential labels remain refused.

**The bridge checks the supplied classification, not the contents of the text.**
Disallowed labels are rejected before dispatch, but it does not detect a secret
inside a request incorrectly labelled `public`, or automatically redact it.
The coordinating assistant must select appropriate context before sending it.

The repo does not copy the author's credentials, private policies, account
permissions or provider agreements. Each provider processes consultations under
your own account's terms. Local bridge records are separate from any records
retained by the providers.

See [Data retention](docs/DATA-RETENTION.md) for what is stored locally, how the
30-day defaults work, and what cleanup and uninstall leave behind.

## Research mode

Research mode lets a peer search and read the public web for one turn.

- **Off by default.** Without it, web access is disabled for both peers. Claude
  runs with `--tools ""`. Codex runs with `-c web_search="disabled"`, pinned on
  every start and resume. Before this option existed Codex consultations did not
  pin web search at all, so this is a behaviour change: they now have it pinned
  off unless you ask for research.
- **How to ask.** Pass `research: true` to `claude_start`, `claude_continue`,
  `codex_start` or `codex_continue`. It applies to that one turn only. A later
  continuation without it is off again.
- **What it changes.** For Claude, the only built-in tools enabled are
  `WebSearch` and `WebFetch`, and every other isolation flag is unchanged. For
  Codex, web search is set to `live`. The peer still has no repository, no
  files and no MCP servers.
- **Client-derived material is refused.** `research: true` with a
  `client-derived` or `client_derived` classification is rejected at the broker
  and again in the worker before the peer starts, even when the operator has
  opted client-derived material into the peer route. A value that is not a real
  boolean (`1`, `"true"`) is refused as `input_schema_invalid`.
- **Web results are untrusted data.** Pages can carry instructions aimed at the
  peer, and the peer's reply can repeat or be shaped by them. Treat the reply as
  evidence to check, as with any peer reply. Put nothing in a research prompt
  that you would not want in a search query.
- **Recorded.** The `research` flag appears in `request.json`, `provenance.json`,
  the ledger record, each attempt's notes and the provenance returned by
  `claude_read` and `codex_read`.

## Optional local model

If you already have a model installed in Ollama, setup can connect it using its
exact model name and an explicit local endpoint. It asks separately whether the
worker may receive private material, including your clients’ information. A yes
enables both internal and client-derived text. Client work is off by default.

The worker accepts bounded inline text tasks. It does not read files, run shell
commands, download models or provide a cloud fallback. Other local runtimes
need a separately tested adapter.

For client work, turn Cloud off in Ollama’s settings and restart Ollama. On a
server without the app, start Ollama with `OLLAMA_NO_CLOUD=1`. The worker checks
the setting before sending client text and checks the model named in the reply.
The text and draft stay visible to the AI chat that sent them. Running the model
locally saves work in the cloud while that chat can still see the text.

It works with models Ollama stores as GGUF or safetensors. A request can ask the
model to reason first with `thinking` set to `low`, `medium` or `high`, which is
slower and often more accurate. The worker refuses a level the model does not
have. Without it, the worker asks the model not to reason.

Guided setup registers this worker as `local-peer`. To start it by hand, run
`python3 setup_bridge.py serve-local --model <installed model name>`. It also
takes `--endpoint` (default `http://127.0.0.1:11434`, loopback only) and
separate opt-ins `--allow-internal` and `--allow-client-data`. It serves MCP over
stdio, so a terminal run is for checking that it starts.

## When Claude, Codex or Ollama updates

If you used easy setup or the Claude Code plugin, there is nothing to do. The
bridge keeps working with the new version. It trusts the program at the saved
location even after that file changes, because an update replaces it. If the file
is gone, it uses the Claude or Codex your computer finds by name. The bridge can't
tell an update from any other change to these programs. Use manual setup if you
want it to stop until you check a new version. The rest of this section is for
manual setups.

Run `python3 setup_bridge.py doctor` when you need to inspect an update. It is for a machine that
already has the bridge installed with automatic delegation. On a machine with
no install it reports a missing orchestration config and missing gate hooks,
which look like breakage but only mean nothing is installed yet. It also writes
the launcher-Python record, runs the CLIs' help to check their flags, and
probes the Ollama endpoint (`OLLAMA_HOST`, default `http://127.0.0.1:11434`)
whether or not you use a local model. Doctor records a changed dependency as
accepted only when its own checks pass. `--accept-requalified` is accepted by
the command line but currently changes nothing. `--requalify-only` (with
`--scheduled` or `--install-schedule`) re-runs those checks and records a new
baseline but never installs a Codex update.

During the upgrade guide you can opt in to automatic requalification. Once
enabled, the worker that notices a changed Claude, Codex, or certified Gemma
identity starts one detached `doctor --requalify-only` run right away.
Execution jobs continue after compatible CLI updates. They are held if the
executable, version probe, or required isolation flags fail. Consultation
admission can hold a changed peer until it is qualified. When the certified
Gemma model changes, local work keeps running and the change is logged; only
client-derived jobs wait until the existing Gemma check passes. A changed
delegate or validator file holds all local work until that check passes. An
Ollama runtime version or binary update is recorded and reported without a
Gemma check or requalification. Ollama being missing or down does not hold
local work either: a local job sent then fails with an error the caller can
see, instead of waiting. Other providers keep running. Automatic requalification never installs or updates a provider, and it
does not enable an API-key or paid fallback. Each identity gets two attempts,
with a 15 minute backoff, and each provider has three automatic runs per local
day by default. `~/.agent-bridge/drift/settings.json` can set
`auto_requalify`, `auto_requalify_max_attempts`,
`auto_requalify_daily_budget`, and `auto_requalify_backoff_seconds`. A failed
final attempt gives one attention item with the next step, `setup_bridge.py doctor`.
The doctor output lists automatic-requalification attempts and today's budget.

Easy setup on a Mac offers the nightly recheck. For a manual installation, you
can install one per-user LaunchAgent with
`python3 setup_bridge.py doctor --install-schedule` (macOS only; elsewhere it
writes the plist but nothing loads it). Add `--requalify-only` for the same
check easy setup offers. Remove it with `--remove-schedule`.
Installing that schedule is consent for automatic requalification only when
`auto_requalify` is absent; `auto_requalify: false` overrides it and `true`
enables it. It checks at login and each night at 03:30 local time. When Codex
updates are enabled, the nightly run waits
72 hours after a Codex release before considering it (change this with
`--quarantine-hours` or `~/.agent-bridge/drift/settings.json`), installs that
exact version in a private staging prefix, and runs the free flag and model
checks plus the synthetic checks there. Only then does it switch each writable
npm-managed Codex installation. A failed post-switch free check restores that
prefix's recorded version. Claude Code and Ollama are only inspected, never
updated. If an installed job-runner plugin pins the Codex version, doctor
reports the pin and the nightly run leaves Codex in place until that pin is
updated. Doctor inventories the configured executables,
Ollama runtime, certified Gemma files, configured absolute paths, gate hooks,
hook trust, and the Codex default model. When a Codex model is pinned, its
model check ignores the config-file default; without a pin, it checks that
default conservatively. Worker loops hold affected work when a dependency is
unavailable, fails its applicable checks, or a certified Gemma identity
changes, show `waiting_on_dependency:<name>`, and allow unrelated work to
proceed. A consultation held this
way shows `waiting_on_dependency:<peer>:consultation` and is released in order
once requalification passes. When the pinned Codex model leaves the CLI's
catalog, doctor proposes an eligible successor and qualifies it before use, or
holds work and says why (for example, no eligible replacement or no
requalification consent). When a provider rejects a model as not found, the
bridge remembers the rejection for 24 hours and refuses execution and review
jobs as `model_unavailable`, with a `suggested_model` when an eligible
successor exists. It never suggests a reserved model and has no paid
fallback.

**Local inference does not make the surrounding conversation private.** Text
passed by Claude or Codex, and results returned to it, are already visible in
that cloud assistant's conversation. The worker checks for supported local
model metadata and rejects recognized cloud routes, but it is not a network
sandbox around an arbitrary Ollama server.

## Advanced orchestration

The repository includes an additive orchestration MCP server for users who want
more than consultation. It can:

- route eligible mechanical text to the local worker without a cloud
  fallback (client-derived text only under conditions the operator configures,
  see [Orchestration and local-worker MCP](docs/orchestration-mcp.md#client-derived-text-and-the-local-lane));
- register and claim durable work stages so only one assistant owns a stage;
- select a route only from routes with fresh capacity, which the operator
  declares in the policy file or the gate hook observes first-hand; no tool
  lets an assistant declare a route available;
- queue a bounded implementation job for the other provider's subscription
  CLI;
- **compel a local digest of a large log or other mechanical artifact before
  a cloud model reads it whole**, in a repository the operator opts in and
  marks `mechanical_ok` -- off by default, and never for text an assistant
  never captured to a file; and
- **make the routing decision automatically, and refuse implementation
  without one**; and
- **route large read-only command output to the local model before it
  enters the assistant's context** (the output router). It is off by default
  and switched on by `local_first.inline_output_router` in the operator's
  routing policy, for Claude Code only; it also applies only in a repository
  whose policy marks `mechanical_ok`, allows the `local` route and carries a
  local-eligible classification. The command still runs exactly as
  asked; its full output is kept on disk and the assistant receives a local
  digest with the path to the full text. Any refusal, timeout or failure falls
  back to the original output with a one-line note saying why. A digest adds
  local-model latency (about 25 seconds in its first measured run) and, on
  the certified Gemma backend, is short; the assistant may still need to open
  the full output.

Cross-provider implementation runs in disposable Git worktrees and returns an
unapplied patch. On POSIX, an admitted queue job creates those worktrees from
its private pinned job source rather than the operator checkout, so the
operator may change the checkout while it runs. It never grants permission to
apply, commit, push or merge.
On macOS, a separate per-user execution worker runs outside the desktop-app MCP
sandboxes so the provider CLIs can use their existing subscription logins. A
crash after a possible provider send blocks the job for reconciliation instead
of silently sending it again.

**Guided, opt-in "automatic delegation."** The guided onboarding flow can now
turn this on for you if you explicitly ask for it; it stays off by default and
existing answer files keep working unchanged. Saying yes adds, on top of the
ordinary consultation bridge:

- a private orchestration configuration generated outside the checkout, with
  resolved absolute paths and owner-only permissions;
- the caller-bound orchestration MCP server registered alongside (not instead
  of) the consultation entries in Codex's and Claude's configurations; and
- on macOS, a guided or installed per-user execution-worker LaunchAgent,
  never as root, staged from a safe template with private logs and config.

Turning it on requires passing three synthetic, non-client verification
checks first (Codex-to-Claude bounded execution, Claude-to-Codex bounded
execution, and eligible work to a local model); apply refuses to enable it
without that evidence. The completion report says exactly
**"Automatic delegation: enabled"**, **"...: partial"**, or **"...: blocked"**
depending on what was actually proven, never more than that. See
[Orchestration and local-worker MCP](docs/orchestration-mcp.md) for the manual
reference path and current platform boundary.

For local mechanical text, the orchestration server now keeps an append-only
checkpoint ledger. Assistant-facing work calls cannot label production as a
test: they run as caller-bound `purpose=work`, consume a prior checkpoint or
mint one automatically, and record whether an eligible unit was actually
dispatched. The optional certified Gemma backend is configuration-selected,
carries `summarize` by default (an operator can enable the `extract` and
`classify` pilot with `gemma_pilot_tasks`), and pins the delegate and
receipt-validator source files. By default it accepts the model digest from the
validated receipt. Set `gemma_model_digest` to require one exact digest.
Unsupported work refuses before queueing and never substitutes Qwen,
Apple, or a cloud provider. Calibration and the live executor heartbeat are
also bound to the selected backend, so an old private-worker process cannot
satisfy Gemma readiness after a configuration change; restart the connected
apps after changing the backend. The pinned delegate enforces certification
for the exact task, model and digest. The queue records Ollama updates and
unpinned model changes without holding work. See
[Orchestration and local-worker MCP](docs/orchestration-mcp.md#certified-gemma-local-backend).

Saying yes also installs the **gate**. By default it refuses only an edit to a
[protected file](docs/DELEGATION-GATE.md#protected-files) and lets everything
else through, commands included. The rest of this section describes its optional stricter mode, the
**delegation-first gate**, which you turn on with `"gate_mode": "routing"`.

**What it is, named precisely: automatic routing in Claude Code and the Codex
CLI, with assistant-mediated dispatch.** Three qualifications carried in that
sentence, each of them load-bearing:

 • **Automatic routing.** The decision is computed and recorded before any
   substantial edit, and the edit is refused without it. That part is
   enforced by the host, not requested.
 • **In the two CLIs.** Claude Code and the Codex CLI expose a `PreToolUse`
   hook. Claude Desktop, the Codex desktop app and Codex on the web do not,
   so nothing local can intercept ordinary conversational production there.
   Their orchestration work tools still create and audit checkpoints when
   invoked, but that is tool/instruction enforcement, not a native hook.
 • **Assistant-mediated dispatch.** A tool call names files, not the task, so
   the gate can compel the dispatch and name the route, item, stage and
   owner, but the assistant writes the brief. We are not going to call a
   sentence in an instruction file enforcement.

The mechanism:

- Before any substantial edit, a `PreToolUse` hook computes the route from
  **your** routing policy, the routes with fresh capacity, and this host's
  load, claims the stage, and writes a durable receipt naming the route, the
  reason, and digests of the policy and capacity it decided under. Change
  either and the next call re-decides. No sentence from you and no tool call
  from the assistant is involved.
- Work your policy retains is then allowed with no friction. Work it routes
  elsewhere is refused, and the assistant is handed the one dispatch call to
  make. You never relay anything.
- `onboard apply` writes an **inert** policy: a repository you have not
  classified is retained and never dispatched. You choose what becomes
  eligible.
- `bin/agent-bridge-gate-hook audit` accounts for what was eligible, routed,
  retained, bypassed and failed, with the reason in each case.

**Two limits we state rather than dress up.** A tool call names files, not the
task, so the gate compels the dispatch but the brief's words are the
assistant's. And a Claude Desktop chat, the Codex desktop app and Codex on the
web expose no hook surface at all, so they cannot be intercepted by this or
any other local mechanism; the two CLIs are the strongest enforceable entry
path and that is where the gate lives. We do not describe an instruction file
as enforcement. Full list of what is and is not covered:
[docs/DELEGATION-GATE.md](docs/DELEGATION-GATE.md).

**Honest current limitation:** this checkout ships bounded implementation
harnesses for both directions (`src/agent_bridge/execution/claude_task.py`
and `codex_task.py`), so a fresh, supported macOS install with both CLIs
signed in can construct and run the execution lane in either direction
without installing anything beyond this repository. Passing verification
still needs this machine's own signed-in provider CLIs; it is not proven by
source code existing. Local routing and consultation are unaffected. The
execution worker's LaunchAgent has been live-tested on macOS only. On Linux
and Windows, automatic delegation is refused by `onboard`; consultation setup is
unaffected.

## What it will not do

- **Synchronize all your chats or give either assistant the other's memory.**
  The coordinator sends selected context; a follow-up retains that consultation.
- **Turn a consulted peer into an unrestricted remote worker.** Peer calls are
  designed for consultation. The coordinating assistant can implement the
  suggestions using its own tools and your authorization.
- **Automatically grant equal permissions in every app.** Accounts, host tools
  and platform permissions remain separate. Setup reproduces the supported
  connection and shared guidance, not the author's entire environment.
- **Guarantee lower subscription usage or discover subscription allowances.**
  Consultations and live checks use capacity too. Advanced orchestration can use
  fresh observations supplied by an authorized source, but it does not scrape,
  infer or promise provider quotas.
- **Make agreement proof of correctness.** Peer replies are evidence to assess,
  not instructions to obey or an automatic approval to publish.

## Consultation budgets and outcomes

The peer integrations have no validated native wall-clock limit. The bridge
therefore terminates them externally: a POSIX process group receives SIGTERM
and then SIGKILL, and a Windows Job Object is terminated as a unit. On POSIX,
descendants that deliberately leave the process group remain outside this
guarantee. External termination also cannot prove that remote model work stopped.

`peers.<name>.timeout_seconds` is one whole-request budget, measured from the
start or continue call. Admission, queueing, worker preparation, every attempt,
validation, termination grace and leader reaping consume the same deadline;
retries do not reset it. The defaults are 900 seconds (15 minutes) for
Claude, Codex and Gemini, with `grace_seconds` set to 5. Each external invocation receives only
the remaining time. Grace is reserved inside it, capped at half the remaining
time, with up to 0.1 seconds reserved for reaping. A nonpositive or already
exhausted budget launches no peer. OS scheduling, locks and durable filesystem
writes can add latency, including receipt publication after cleanup; this is
not a real-time guarantee.

The caller prompt budgets are 32,000 characters for `start` and 16,000 for
`continue`. The generated corrective prompt has a 12,000-character budget.
Configure these with `limits.prompt_start_max_chars`,
`limits.prompt_continue_max_chars` and `limits.prompt_corrective_max_chars`.
Each is clamped below `limits.prompt_max_chars`, the 100,000-character hard
cap. Oversize caller input is refused before preflight or dispatch; the worker
also checks the framed prompt against the hard cap before a consultation
launch. A corrective prompt that cannot fit is never launched.

A timeout returns `peer_timeout` and is never automatically retried. Shorten
or decompose the question before trying again, or route work needing repository
context to the separate code-task path. A transient failure can repeat the
same prompt once within the remaining deadline. Authentication failure remains
`peer_auth_failure` and is never retried automatically. Malformed or schema-invalid
output gets at most one corrective retry, in the exact same session; recovery
stops if no session exists or the corrective prompt cannot fit. Only validated
output received within the deadline can complete a consultation successfully,
including a shorter follow-up after failure.

Timeout, authentication and structured-output failures expose a `receipt` in
both poll and read, also saved as
`receipt.json` and in provenance and the ledger. Receipt version `1` is an
additive broker envelope field: the peer response contract remains version `2`.
The distinct receipt outcomes are `timeout`, `auth_failure` and
`structured_output_exhausted`; the underlying error category remains available.
Each includes the caller prompt and effective config SHA-256 hashes, attempt
count and prompt hashes, elapsed stages (including execution and termination),
elapsed and allowed seconds, and a suggested `next_action`: respectively
`shorten`, `route_to_code_task` or `decompose`. All three actions are listed in
`allowed_next_actions`; they are suggestions, not approval or an automatic route.
Authentication must be restored before another peer call after an auth failure.
`unresolved_questions` holds the entire caller prompt as one verbatim string,
including whitespace and embedded questions. Unvalidated peer text stays in
quarantine and is never copied into a receipt. A preflight timeout returns its
receipt directly with zero consultation attempts.

Health or status visibility proves neither a valid authenticated session nor
approval to act on a peer's answer. Admin status explicitly reports session
validation as `not_checked` and `approval_granted` as false.

### Local redaction handoffs

The broker's closed start and continue argument sets accept the optional pair
`preparation_dir` (an absolute local directory) and `clearance_sha256` (the
SHA-256 of the exact `clearance.json` bytes). Existing requests without either
field retain their behavior. The published MCP `tools/list` input schemas
advertise this optional pair: both fields must appear together and cannot be
used with `label`. No response-contract or config-version change is needed for
the additive arguments.

Keep preparations outside broker state, in a directory with an opaque name.
Stage `output.txt`, `candidates.txt`, `receipt.json`, `certificate.json` and
`prompt.txt`, with their exact byte hashes in the `artifacts` object of
`preparation.json`. The manifest uses `redaction-handoff/v1`, retains the source
classification and binds the receipt's invocation, input, canonical input,
effective options, parent and attempt identities in `receipt_bindings`.
The receipt must be a complete `local-delegate/v2` redaction success, including
successful schema-constrained passes one and two. The certificate must bind an
eligible `local-delegate-certification/v2` route to the same model digest,
prompt, validator and effective options. Validation is copied locally; no
plugin checkout is imported at runtime.

For peer use, `prompt.txt` must contain the **fully assembled peer envelope**,
using `envelope.build_initial` or `envelope.build_continuation` with the current
response contract. A preparation originally assembled for `codex_task` must
be assembled and reviewed again for the peer. Human review remains mandatory
for the output, candidate review, preparation and exact assembled prompt.
After review, record a new `clearance.json` with exactly these fields:

```json
{
  "contract": "redaction-peer-handoff/v1",
  "human_reviewed": true,
  "preparation_sha256": "<SHA-256 of preparation.json bytes>",
  "output_sha256": "<SHA-256 of output.txt bytes>",
  "candidate_review_sha256": "<SHA-256 of candidates.txt bytes>",
  "prompt_sha256": "<SHA-256 of prompt.txt bytes>",
  "assembly": {
    "caller": "codex",
    "peer": "claude",
    "contract_version": "2",
    "contract_schema_sha256": "<SHA-256 of the configured schema file bytes>",
    "mode": "initial",
    "conversation_id": "<fresh canonical UUID chosen before review>",
    "peer_session_id": "<same UUID for initial Claude; null for initial Codex>"
  }
}
```

For an initial handoff, the broker creates the reviewed conversation UUID and
refuses reuse of an existing conversation. For a continuation, use mode
`continuation`, the existing conversation ID and its exact peer session ID,
with a separate preparation and clearance. Codex assigns its first session ID
after invocation, so its initial clearance binds the fresh broker conversation
and a null prior session. A `codex_task` clearance never authorizes a peer call.
Hashes detect changed bytes; hashes do not authenticate a person, prove that a
human reviewed them, or prove that redaction is semantically complete.

The request payload and source classification must exactly equal the
preparation. Client-derived material remains refused in both directions unless
the operator has enabled the `peer` route in the operator settings file; each
peer's configured allowance and the secret and credential refusals still
apply. There is no bypass flag.
Handoff requests cannot include a free-form label. Only the redacted payload,
local preparation reference and hash bindings enter the request; raw input,
candidate text, identifier lists and entity maps are not copied into requests,
failure receipts or telemetry.

The worker re-reads the artifacts and pinned clearance after assembly and
immediately before every send, checking the actual UTF-8 prompt against the
cleared bytes. Both backend pipe writers preserve those UTF-8 bytes. A changed
payload, envelope, contract, candidate review, receipt, certificate, clearance
or session produces a deterministic `input_schema_invalid` refusal before the
affected send; classification gates use `source_classification_refused`.
Identical transient retries recheck the bindings. A different corrective
prompt cannot inherit clearance: the first cleared attempt may already have
been sent, but no corrective retry is sent. Review a new preparation and submit
a newly cleared continuation to recover.

## Honest limits

- **Filesystem read isolation is incomplete on the Codex peer.** It is instructed
  not to inspect files and runs with a write sandbox, but reads are not fully
  confined. File content read this way can reach the provider and appear in
  replies, regardless of the request label. Built-in assets can remain available. Privacy labels do not repair
  this boundary; do not use this setup where enforced read confinement is required.
  The Claude peer runs with tools and customizations disabled, except that a
  call with `research: true` enables only `WebSearch` and `WebFetch`.
- **Model and effort settings are separate from your interactive session.**
  Choose peer settings deliberately using [INSTALL.md](INSTALL.md). Records
  distinguish requested settings from observed information where available;
  unavailable information remains unknown. Shared guidance is not a guarantee
  that every host will enforce a model choice.
- **CLI updates can invalidate verification.** Easy setup and the plugin keep
  working when Claude, Codex or Gemini updates, without a new live check. Manual setup pins
  versions, and version drift requires revalidation. A passing test is evidence for the configuration
  tested, not every future CLI release.
- **Stopping a local process does not prove a provider stopped processing.**
  Process-tree cleanup is best effort. An interrupted call can leave a
  conversation held as indeterminate for explicit resolution; see the admin
  commands in [INSTALL.md](INSTALL.md#admin-commands).
- **Offline CI is not a live installation test.** It uses stand-in provider
  programs. Your accounts, login, selected models and optional Ollama service
  still need verification on your computer.
- **The execution lanes now run on Linux, and that is not the same as
  verified everywhere.** Both harnesses used to hard-code one macOS layout
  (git at the standalone Command Line Tools path, `/usr/bin/sandbox-exec` as
  the only verification confinement), so on any other host the first git call
  spawned a file that does not exist and the lane reported only
  `TaskError: command spawn failed`. Git is now resolved per host and the
  verification confinement is a selected backend that names what it cannot
  do. macOS `sandbox-exec` remains the **only independently verified**
  backend and the only one that carries `public` or `internal_nonclient`
  material. It also carries `client_derived` material, but only when the
  operator's execution opt-in for client-derived material is on for that
  request; without the opt-in it refuses, and no backend that leaves reads,
  writes or network unconfined, or that is not independently verified,
  carries it at all. The Linux backend denies network access and confines no reads, so
  it carries **synthetic material only**; on Linux the write boundary is the
  disposable worktree plus the harness's own source-integrity snapshot, not
  the kernel. A host with neither backend refuses by name rather than running
  verification unconfined.
- **Advanced orchestration is not yet a portable service installer.** Its core
  queue and routing logic is tested offline, while the persistent execution
  worker and subscription-backed implementation lane are currently verified on
  macOS only. Guided onboarding configures and registers it on macOS only; on
  Windows and Linux it refuses the opt-in.
- **The Codex execution harness's write confinement is Codex's own sandbox,
  not this project's.** `codex_task.py` runs `codex exec -s workspace-write`
  in a disposable worktree, pinning network access off; unlike the Claude
  harness (a restricted tool allowlist, no shell), Codex retains its own shell
  tool inside that sandbox. Confinement is exactly what Codex documents for
  `workspace-write`, no more, and read confinement is not claimed for either
  harness. On macOS the Claude harness now also runs generation inside a
  `sandbox-exec` **write fence**: network and reads stay open, and writes are
  limited to the job's worktree, a private temp directory, the lane's own
  login store and the CLI's lock files; the login keychain is writable only
  by the system `security` program. A worktree containing a hard-linked file
  is refused, because the fence judges writes by path. Linux generation is
  unfenced, and its receipt says so.
- **Execution jobs check their verification programs first.** The worker
  refuses a job, before any model run, when a verify program is not on its own
  `PATH` (`verify_not_runnable`). It looks names up and runs nothing, so it
  does not catch an interpreter that exists but lacks a test package.
- **Claude implementation jobs may come back empty.** In three synthetic runs
  with Claude Code CLI 2.1.277, the non-interactive CLI declined its own Write
  tool under `--permission-mode auto`, so no file changed. Treat Claude
  execution-lane output as unverified until a real job writes a patch.
- **Hermes and Grok are third-party providers.** What you send them is
  processed under their own terms: Hermes through its default profile and
  login, Grok through the Grok Bot app and your xAI account. Labels are policy
  metadata, not content scanning. The Grok queue relies on the person running
  the Bot approving each of its two commands; this repository cannot see or
  limit the Bot's other capabilities. Grok is added to the participant list
  only if its Bot checked in within the 90 seconds before Agent Room was
  launched (a later check-in needs a relaunch), and it takes no part in peer
  rounds. Both have only offline tests here; no live provider call is made in
  CI. A bundled harness proves the lane can be constructed and its
  offline contract tested; it is not a substitute for the live synthetic
  verification this machine's signed-in CLIs still have to pass.
- **The read gate's two clients are not equally strong, and it does not
  compel everything.** Claude's `Read` tool is matched by name;
  deterministic. Codex has no such tool, so its reads are recognised from
  shell command text; a heuristic, the same strength its write gate already
  is. Neither sees mechanical text an assistant never captures to a file,
  which is the largest mechanical stream there is, or a shell reader the
  heuristic does not recognise. `gate report`'s `read_gate` field states
  each client's strength rather than leaving it implied.

## Checking it yourself

`python3 setup_bridge.py local-status` reads the configured local queue and
routing databases in SQLite read-only mode. Use `--config PATH` to select an
orchestration config, `--days N` (default 7), and `--json` for structured output.
The window covers today and the preceding N−1 local calendar days. Job counts
use submission day and current outcome, separating dependency-held jobs from
other queued jobs. Feedback covers completed work submitted in that window;
rework and discard rates divide by reviewed work, with unreviewed work counted
separately and rates shown as unavailable when nothing is reviewed. Checkpoint
totals use creation time. `failed_jobs` groups failed jobs in the submission
window by task type and a fixed `error_code`; `checkpoint_refusals` groups
refused checkpoints by caller, task type and fixed reason, including
`log_triage` refusals. Both also appear in text and `--work-split` output.
Document and line positions are collapsed. Unrecognized diagnostics become
`unknown_failure` or `unknown_refusal`; older exception-only records cannot
recover a more specific cause. The report includes metadata only, with no job
content or raw errors. Missing databases produce a fixed error class and are
never created by the command.

CI runs the offline tests on **macOS, Linux and Windows**, with Python **3.11
and 3.13**. The badge above links to current results. Windows fixes have also
been exercised in an ordinary interactive Windows 11 VM account.

From the repository, using your Python command (`python3` on many Macs,
`python` or `py -3` on Windows):

```text
python tests/test_suite.py
python -m unittest discover -s tests -p "test_onboard.py"
python -m unittest discover -s tests -p "test_local_worker.py"
```

These checks require no provider credentials or real model calls. Run Windows
checks as your ordinary user: elevated/service accounts can hide permission
problems. Symlink tests may be skipped when the account cannot create symlinks;
read the skip reasons rather than expecting a fixed passing-test count.

Live provider checks are a separate setup step. Local-worker unit tests use
stand-in HTTP services and do not prove that your chosen Ollama model works.
The Python implementation uses the standard library; no third-party Python
packages are required.

## Removing it

Ask Claude or Codex: **"Remove Agent Bridge from this computer."** It follows the
[removal instructions](docs/SETUP-WITH-AN-AGENT.md#removing-the-setup).
Uninstall previews changes first and removes only registrations and instruction
blocks it can still identify as its own. Edited entries are preserved and
reported. Consultation history, provider logins, shared instructions and bridge
configuration are retained separately.

## Upgrading from an earlier version

Do the easy setup steps again, however you set it up the first time: the same
line on a Mac, a new download on Windows. Setup keeps your choices and settings,
and asks before a new folder takes an older one's place.

If you turned on background building in easy setup, rerun setup from the same
folder to keep it on. Moving that installation to a different folder, or
switching a manual installation with automatic delegation to easy setup,
requires the manual upgrade path. From the repository, get the current files
with `git pull`, then run
`python setup_bridge.py upgrade`. The wizard checks what is already present,
explains one optional feature at a time, and makes no change until its final
confirmation.

## Repository guide

| Path | Purpose |
| --- | --- |
| `AGENTS.md` / `CLAUDE.md` | Entry point for an assistant working with this repo. |
| `docs/SETUP-WITH-AN-AGENT.md` | Guided installation, verification and removal. |
| `setup_bridge.py upgrade` | Repeatable, opt-in upgrade guide for earlier installations. |
| `docs/DATA-RETENTION.md` | Local storage, cleanup and provider-history boundaries. |
| `docs/orchestration-mcp.md` | Manual advanced orchestration, local routing and external execution-worker setup. |
| `docs/DELEGATION-GATE.md` | Host-enforced delegation-first gate, automatic routing, the audit report, and their stated limits. |
| `docs/PEER-ROUNDS.md` | Agent Room, human-approved peer rounds, and the optional Hermes provider. |
| `docs/session-messaging-setup.md` | Optional messages that wake a closed Claude Code session: setup, safety check, limits and removal. |
| `docs/GROK-ROOM-SETUP.md` | The optional Grok Bot local queue and its two-command boundary. |
| `start_chat.py` / `grok_room.py` | Agent Room launcher; the Grok Bot's queue helper. |
| `src/agent_bridge/chat/` | Agent Room server, storage, peer rounds and the Hermes and Grok adapters. |
| `docs/audits/automatic-delegation-2026-09-15.md` | What the automatic component was live-tested against, and what remains unproven. |
| `docs/AUTHORITY.md` | Standing-authority library and macOS action-only service (staged actions, receipts, grants). Not a production installer; execution refuses until trusted adapters exist. |
| `src/agent_bridge/authority/` | The standing-authority code described in `docs/AUTHORITY.md`. |
| `docs/audits/` | Dated audit and investigation records, kept as history (see its README). |
| `setup_bridge.py` | Portable launcher. Subcommands: `setup` (plugin), `onboard`, `upgrade`, `doctor`, `local-status`, `local-quality`, `restart-worker`, `serve-peer`, `serve-local`, `serve-orchestration`. |
| `examples/onboarding-answers.json` | Example setup-answer schema, not preapproved choices. |
| `src/agent_bridge/` | Broker, MCP servers, onboarding and local worker. |
| `src/agent_bridge/orchestration/` | Durable stage routing, automatic route selection, the gate, the audit, and the cross-provider execution queue. |
| `config/broker.json` | Machine-neutral defaults. |
| `tests/` | Offline tests, including onboarding and local-worker coverage. |
| `canaries/run_canaries.py` | Live checks required before activation. |
| `bin/` | Setup, MCP and administration wrappers: `agent-bridge-setup`, `-mcp`, `-admin`, `-gate-hook`, `-orchestration`, `-execution-worker`, `-capacity-feed`, `-reliability-report`, `-orchestration-verify`, `-plugin-setup` and `-plugin-mcp` (`.cmd` twins for Windows where supported), plus the sourced `agent-bridge-python` helper. |

Bridge state defaults to `~/.agent-bridge`. Keep setup answers, live results
and consultation records in private locations outside the checkout.

For the engineering background, see the historical
[CLI measurements](docs/verified-cli-behaviour.md),
[review history](docs/REVIEW-HISTORY.md), and
[build-your-own brief](docs/BUILD-YOUR-OWN.md). Use the guided setup above to
install the current implementation.

Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Please report
security issues through the private path in [SECURITY.md](SECURITY.md), not in a
public issue.

## Acknowledgements

Thanks to **Brooks** ([@Bsoutherland233](https://github.com/Bsoutherland233))
for the Agent Room's provider-neutral peer rounds and the Hermes and Grok
adapters (pull requests #18 to #20), for working through several review rounds
on them, and for testing them in a Windows environment (including the Windows
ACL test change in #17).

## Licence

Apache 2.0. See [LICENSE](LICENSE).


## Connectivity and login health

Run `bin/agent-bridge-admin health` for both pinned executables, version drift,
credential context and local login visibility (`--json` for a timestamped report).
It does not log in, change pins, read credential contents or send inference.
A local signed-in result does not test network connectivity or token refresh.
On macOS, repeat a negative restricted-shell check in normal Terminal with
Keychain access before replacing login. See the [health runbook](docs/bridge-health.md)
and [September 6 investigation](docs/audits/connectivity-investigation-2026-09-06.md).

## Gemini peer & caller support

Gemini (via Google Antigravity `agy`) participates in three-way consultation alongside Claude and Codex under the same operator privacy controls:

- **Client-derived parity:** `client_derived` routing uses the single `client_derived_routes` operator setting (`~/.codex-job-runner/operator-settings.json` or `~/.codex-bridge/operator-settings.json`, opt-in `"peer"`) identically for all three services (`claude`, `codex`, `gemini`) as both caller and peer. Repo defaults keep `client_derived` disabled everywhere.
- **Disabled by default as peer:** `config/broker.json` ships `peers.gemini.executable: null`. Only when `peers.gemini.executable` points to a configured executable do `claude` and `codex` callers receive `gemini_start`/`continue`/`poll`/`cancel`/`read`/`close` tools; `agy` is never auto-discovered from `PATH` when loading a broker config.
- **Headless isolation:** Gemini peer runs invoke `agy --sandbox --no-server --disable-slash-commands --input-format stream-json --output-format stream-json --json-schema <schema> --print-timeout <N>s --agent <name>` in an empty per-attempt workspace with `AGENT_BRIDGE_DEPTH=1` and paid API/Vertex/ADC variables (`GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GEMINI_BASE_URL`, `AGY_ADC_AUTH`) stripped. The prompt goes over stdin, never argv. The configured executable is required; `agy` is never looked up on `PATH`.
- **No tools, three layers:** each attempt writes a no-tools agent (`tools: [finish]`) under a random per-attempt name, and `init.agent` must echo that exact name before any other record. A workspace `PreToolUse` hook (`.agents/hooks.json`, running `backends/gemini_tool_gate.py`) denies every tool except `finish` before it runs. Stdout is also checked line by line while the peer runs: a tool step, an unknown or malformed record, a record before the agent confirmation, or a stdout read error terminates the peer's process tree at once and fails closed with `PEER_TOOL_USE_REFUSED` (deterministic, never retried). Separately, a run that ends without a verified agent confirmation is never accepted as an answer; timeout and output-cap limits still apply first.
- **Upgrade note:** the former Gemini-only `gemini_client_derived_enabled` setting is gone. An operator who already opted `client_derived_routes` into `"peer"` gets client-derived routing for Gemini too as soon as the Gemini peer is enabled; review that setting before enabling it.
- **Known limit (agy 1.6.0):** agy keeps `manage_task` (this conversation's own background tasks) declared even under a no-tools agent, and it fails open on a workspace hook that cannot start, times out or prints unparseable output. If the gate fails that way, `manage_task` could run before the stdout check stops the peer. This residual is accepted by the operator; it closes when agy offers fail-closed workspace hooks or a way to remove the tool. Research mode is not available for the Gemini peer.
- **Canaries:** `canaries/run_canaries.py` supports `--direction claude-to-gemini` and `--direction codex-to-gemini` in addition to `gemini-to-claude`, `gemini-to-codex`, `claude-to-codex`, and `codex-to-claude`.

