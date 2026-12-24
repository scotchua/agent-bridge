# Install

For the easier conversational path, start with
[Set this up with Claude or Codex](docs/SETUP-WITH-AN-AGENT.md). The steps below
remain the lower-level verification and troubleshooting reference.

The guided installer covers consultation and its optional local worker. It can
also, on explicit opt-in, enable "automatic delegation": the durable stage
router and bounded cross-provider implementation lane described in
[Orchestration and local-worker MCP](docs/orchestration-mcp.md). This stays off
unless you say yes during `onboard questionnaire` or set
`automatic_delegation.enabled: true` in your answers file; every existing
answers file without that key keeps working and stays disabled. See
[Automatic delegation](#automatic-delegation-optional-opt-in) below. It is
available on macOS only: its persistent execution-worker service is verified
there and nowhere else, and `onboard` refuses it on Windows and Linux.

Written for someone who is comfortable in a terminal but is not a developer. If
any step fails, the failure message is meant to tell you what to do; if it does
not, that is a bug worth reporting.

## What you need first

- **macOS, Linux, or Windows.** WSL remains an alternative on Windows; see
  [Windows](#windows) for the differences between native Windows and WSL.
  The consultation bridge runs on all three. Automatic delegation runs on
  macOS only.
- **Git**, to clone the repository. macOS offers it when you first run `git`.
  On Windows, use [Git for Windows](https://gitforwindows.org/).
- **Python 3.11 or newer.** Check with `python3 --version`. The `python3` that
  comes with macOS may be older, in which case install a newer one from
  [python.org](https://www.python.org/downloads/). No packages to
  install: this uses only the standard library on purpose, so there is nothing
  to keep updated and nothing new to trust.
- **The Claude Code CLI**, signed in. Install it from the
  [Claude Code setup guide](https://code.claude.com/docs/en/setup).
- **The Codex CLI**, signed in. Install it from the
  [Codex CLI guide](https://developers.openai.com/codex/cli).

Both CLIs are paid products on their own subscriptions. This tool does not
change what they cost; it just lets them talk to each other.

The commands below use `python3`. On Windows, type `python` or `py -3`
instead.

## Windows

Native Windows is supported using built-in Windows facilities only: byte-range
locks, Job Objects for process trees, and `icacls` for state ACLs. Startup
fails closed unless the ACL proves that no principal other than the owner,
SYSTEM, and Administrators has any access. Separately, the POSIX guarantee is
that state directories have mode exactly `0700` and files exactly `0600`.
Unlike the POSIX implementation, Windows uses bounded pipe-reader threads and
immediate Job Object termination (no graceful console signal). A process
deliberately escaping its Job Object is outside the process-tree guarantee,
just as a POSIX process deliberately starting a new session escapes its
original group.

Use PowerShell and install the native Windows builds of the Claude and Codex
CLIs. The numbered steps below are written for a POSIX shell (macOS, Linux or
WSL). In PowerShell, make these substitutions:

- Type `python` or `py -3` where a command says `python3`, and use backslashes
  in paths inside the checkout, for example `python tests\test_suite.py`.
- Run `bin\agent-bridge-setup.cmd` where a step says `./bin/agent-bridge-setup`.
  The same holds for `agent-bridge-admin`, `agent-bridge-gate-hook` and
  `agent-bridge-orchestration-verify`, each of which has a `.cmd` launcher in
  `bin\`. The `./bin/...` shell scripts do not run in PowerShell.
- Run the canaries with `python canaries\run_canaries.py`, since they are a
  Python script. Pass `--config` and `--out` paths such as
  `"$env:USERPROFILE\.agent-bridge\candidates\effective.json"`.
- Where a step sets an environment variable in front of a command, as in
  `CODEX_HOME=... <command>`, set it first and clear it afterwards:

  ```
  $env:CODEX_HOME = "$env:USERPROFILE\.agent-bridge\codex-home"
  & "<the path it printed>" login
  Remove-Item Env:CODEX_HOME
  ```

- Use `$env:USERPROFILE` where a step writes `~`.

Automatic delegation steps (the "Automatic delegation" section below) do not
apply on native Windows, because that feature is refused there.

**What has actually been run on Windows, and what has not.** The offline suite
has been run by hand on Windows 11 with CPython 3.12 as an ordinary interactive
user, and CI runs it on Windows with CPython 3.11 and 3.13. An ordinary Windows
account without symlink privileges skips the checks that require them.
Use the summary printed by your checkout as the authority: every
executed check must pass, and only explicitly explained skips are acceptable.
This covers the process-tree, locking and ACL code directly with stand-in CLIs.

The full live native-Windows setup remains unverified. Steps 2, 4, 5 and 6 need
both vendors' CLIs installed and signed in, which the test machine did not
have. If you walk the whole install on Windows, watch CLI discovery and pinning
in step 2 and use the `.cmd` launchers shown in step 5. Please report what you
find either way.

**Automatic delegation is not available on Windows.** `onboard questionnaire`
does not offer it here, and `onboard plan` and `apply` refuse it, because no
Windows machine carries the boundary-verification record it requires. Its
persistent execution worker is verified on macOS only. So on Windows today:
consultation works, the offline suite passes, and automatic delegation does
not turn on.

Two things that are easy to read as a contradiction, so stated plainly:

 • **The gate is a separate component from the execution lane.** The hook
   installer writes a `.cmd` launcher for Windows, and the gate's own logic
   is portable. That launcher has never been run under either host, so we do
   not describe the Windows gate as working. It is written, not verified.
 • **The WSL2 paragraphs below describe provisioning work in progress**, not
   a feature you can enable. The design is that jobs would run in an
   ephemeral WSL2 guest and you would not install WSL yourself: setup detects
   what is missing, enables the Windows features, installs or updates WSL,
   installs the pinned guest image, and verifies the containment boundary,
   asking separately before anything needing an administrator and before
   anything that restarts the machine, then resuming itself afterwards.
   `onboard plan` and `onboard status` report the current stage under
   `windows_setup`. None of that path has been run on a live Windows host,
   and delegation stays off until every stage is satisfied, which no machine
   has reached.

The command that does it is `bin\agent-bridge-windows-setup` (equivalently
`python setup_bridge.py windows-setup`). `plan` shows where you are, `step`
does the single next thing and takes the consent flags, `status` shows the
resume record and the logon task, and `resume` is what the logon task runs for
you after a restart. Consents are separate flags and none of them survives a
reboot: a resumed stage that needs one waits for you. It has not been run on a
live Windows host.

`validate` reads the machine and prints one JSON report, writing nothing:

```text
bin\agent-bridge-windows-setup validate --report validation.json
```

Every check is named, says what it proves and what it does not, and a check
that could not run is reported as blocked rather than skipped, so the verdict
is `ready` only when all of them passed. Two runs on an unchanged machine
produce the same checks, so you can diff one against the last. Attach the
report when you tell somebody the lane works; it is the only form of that
claim anybody can check.

Delegation on Windows does not run Claude Code or Codex jobs yet. The mechanism
is there: the guest is handed a memory-only session capsule for the job's
lifetime, never an API key and never a copy of your credential store. What has
not been observed on a real machine is whether a session minted on your host is
accepted from inside the guest, and how one that expires mid-job behaves. Until
a verification run on your own machine records both, provider jobs are refused
by name. See [docs/WINDOWS-DELEGATION.md](docs/WINDOWS-DELEGATION.md) for the
full boundary, the setup ladder and what is still open, and
[docs/WINDOWS-ROOTFS.md](docs/WINDOWS-ROOTFS.md) for building the guest image.

The guest blocks the host filesystem completely and blocks every route to your
host and local network, but it does have outbound internet access, because the
provider CLIs need it. None of it has been validated on a live Windows host.

WSL is also supported for the consultation bridge and provides the POSIX
implementation. It counts as Linux, so automatic delegation is refused there
too. To use it:

**1. Install WSL.** Open PowerShell as Administrator and run:

```
wsl --install
```

Reboot when it asks. On first launch it will ask you to create a Linux username
and password. That password is only for Linux and is separate from your Windows
login. Microsoft's own guide is at
<https://learn.microsoft.com/windows/wsl/install>.

**2. Open the Linux terminal.** Search your Start menu for "Ubuntu", or run
`wsl` from PowerShell. Everything from here happens in that window, not in
PowerShell or Command Prompt.

**3. Install the two CLIs INSIDE Linux.** This is the step people get wrong.
A Claude or Codex CLI installed on Windows is not visible to the Linux side.
Install both from inside the Ubuntu window, following each vendor's Linux
instructions, and sign in from there too. When you sign in, the browser window
that opens is your normal Windows browser, which is expected.

**4. Keep everything on the Linux side of the filesystem.** Do not put this
tool, or its state directory, under `/mnt/c` or any other `/mnt/` path. Those
are your Windows drives seen from Linux, and they do not keep Linux file
permissions: the tool would ask for owner-only and silently get
world-readable. Consultation history would not be private.

The tool checks this at startup and refuses rather than storing your history
somewhere it cannot protect. If you see a message about the state directory not
keeping owner-only permissions, this is why. Your Linux home directory, which
is where you start, is the right place, and the default `~/agent-bridge` and
`~/.agent-bridge` are already correct.

Then continue with step 1 below, in the Ubuntu window. The `/mnt/` filesystem
warning applies to WSL only, not a native Windows installation.

## 1. Get the code

```
git clone https://github.com/scotchua/agent-bridge.git ~/agent-bridge
cd ~/agent-bridge
```

On WSL, `~` is your Linux home directory, which is correct. Do not substitute a
`/mnt/c/...` path here.

## 2. Find and pin your CLIs

```
./bin/agent-bridge-setup
```

This looks for both CLIs, tells you which versions it found and whether each one
is signed in, and shows you what it would pin. It does not change
`config/local.json` or pin anything yet. It does create a few things on first
run: the owner-only directory `~/.agent-bridge/codex-home` (the isolated Codex
home you sign in to below), and `~/.agent-bridge/launcher-python`, a record of
the Python interpreter that ran setup. The POSIX `bin/` launchers reuse that
interpreter later, so run setup with the Python 3.11 or newer you want them to keep using.
Setting `AGENT_BRIDGE_PYTHON` overrides the record.

It is normal to have more than one Claude install. Setup prefers one that is
signed in, because a second copy that has never been logged in will fail every
single call, and the error looks like a bug in this tool rather than a login
problem.

If it reports something is not signed in:

```
<the path it printed> auth login
```

and for Codex, signing in to the **isolated** home this tool uses:

```
CODEX_HOME=~/.agent-bridge/codex-home <the path it printed> login
```

Then, when both are signed in, stage a complete effective configuration:

```
./bin/agent-bridge-setup --candidate ~/.agent-bridge/candidates/effective.json
```

This does not change the active `config/local.json`. The candidate is one
complete, validated effective config: committed defaults plus the current local
overlay and the proposed executable/version pins. After either CLI updates, the
active pin refuses the new version until it is requalified. Run
`python3 setup_bridge.py doctor` (see "When Claude, Codex or Ollama updates" in
the README), or re-run this to stage and verify a new candidate by hand. For an
installation from an earlier version, `python3 setup_bridge.py upgrade` is the
guided path.

## 3. Check it works without spending anything

```
python3 tests/test_suite.py
```

Expect `passed: N  failed: 0`. This uses stand-in programs pretending to be the
two CLIs, so it makes no network calls and costs nothing. Some checks may report
`skipped` if your system restricts `ps`; that is fine.

On native Windows, run it as yourself rather than elevated. Expect every
executed check to pass. Symlink checks may be skipped when an ordinary account
cannot create symlinks unless Developer Mode is on; read the printed skip
reasons rather than expecting a fixed count.

## 4. Check it works for real

```
./canaries/run_canaries.py \
  --config ~/.agent-bridge/candidates/effective.json \
  --direction both \
  --out ~/.agent-bridge/canary-results/latest.json
```

This makes multiple real calls to both models and consumes allowance or incurs
charges under your own provider accounts. Obtain authorization before running it. It tries one cheap call first
and stops early if a CLI is not usable, rather than running the whole matrix
into a wall.

Read the four numbers it prints: how many replies were valid, how many worked
first time, how long they took, and whether every follow-up landed on the
intended conversation. One success proves nothing, which is why it runs forty.

The result file records the effective-config hash, configured and observed
versions, requested and executed controls, and the final verdict. It must be on
durable storage, not under a temporary directory. Skipping the timeout canary
records `INCOMPLETE`, never `PASS`.

Only promote the candidate after reviewing a `PASS` result:

```
./bin/agent-bridge-setup \
  --promote ~/.agent-bridge/candidates/effective.json \
  --results ~/.agent-bridge/canary-results/latest.json
```

Promotion rechecks the candidate hash, both configured/observed version
bindings, and the control counts. It then atomically writes only the derived
overlay fragment to `config/local.json`; a missing, incomplete, failed, or
version-mismatched result is refused.

## 4b. Decide what each side is allowed to receive

Before you turn it on, read the **Privacy choices** section of the README. The short
version: this sends your text to two different companies under two different
agreements, and it was built assuming both of your plans protect data equally.
If yours do not, you can allow one side less than the other by adding this to
`config/local.json`:

```json
{
  "peers": {
    "codex": { "allowed_source_classifications": ["public", "synthetic"] }
  }
}
```

Keep `"synthetic"` in the list. The canaries and the verification checks send
synthetic prompts to each peer, so a list that allows only `"public"` makes
verification fail for that peer.

Substitute whichever peer is on the weaker plan. Doing nothing keeps both sides
equal, which is the right default only if your plans really are equal.

**Client-derived material is off by default.** Turn it on only if your
provider agreements allow it. Three places are involved, and the same choice
applies to Claude and Codex:

- **Questionnaire.** `onboard questionnaire` asks "Allow client-derived work to
  go to Claude and Codex through this bridge". The default is no.
- **Answers file.** The answer is stored under `client_derived_routes`, a list
  drawn from `"peer"` (consultations) and `"execution"` (implementation jobs).
  `[]`, or leaving the key out, keeps both off. Any other value is refused.
  `"execution"` carries client-derived material only on macOS under the
  verified sandbox backend; other platforms and backends still refuse it.
  Example: `"client_derived_routes": ["peer"]`.
- **Operator settings file.** `onboard apply` writes the result to
  `operator-settings.json` in the operator state home. That is the one file
  every part of the bridge reads. Its schema is
  `{"version": 1, "client_derived_routes": ["peer", "execution"]}`, with an
  optional `"allow_client_derived"` key that belongs to a separate job runner
  and never widens anything here. The state home is `$CODEX_JOB_RUNNER_STATE`
  when that is set. Otherwise it is `~/.codex-job-runner`, or `~/.codex-bridge`
  if only that older folder exists. The file must be a regular file owned by
  you, not writable by group or others, and not a symlink. A file that is
  untrusted, unreadable or malformed turns the routes off. With no file, the
  routes stay off unless an older install still carries the key in its own
  configuration (`bin/agent-bridge-admin operator-settings migrate` folds that
  into the file). On Windows a present file is treated as unsupported and
  the routes stay off.

Labels are still checked rather than content. Secrets and credentials stay
refused whatever you choose. The local worker has its own conditions for
client-derived text; see
[Orchestration and local-worker MCP](docs/orchestration-mcp.md#client-derived-text-and-the-local-lane).

## 4c. Decide how hard each side should think

Optional, and worth thirty seconds. Neither peer inherits a reasoning setting
from your own configuration: the Codex peer deliberately ignores your personal
config file, and the Claude peer is started fresh. Left alone, both run at their
own default.

If you are using this for review work, where the whole point is catching what
you missed, higher effort is usually worth the extra cost and time. Add to
`config/local.json`:

```json
{
  "peers": {
    "claude": { "reasoning_effort": "xhigh" },
    "codex":  { "reasoning_effort": "xhigh" }
  }
}
```

Accepted values are `low`, `medium`, `high`, `xhigh` and `max`. They can differ
per side. Whatever you choose, including choosing nothing, is recorded on every
consultation in the ledger, so you can always tell later how hard the model was
asked to think about an answer you relied on.

### A stronger model for one consultation

Consultations run on the model set for that peer in your config. When a
question carries a specific risk the usual model may miss, the caller can add
`named_risk` with a few words naming it. That conversation then uses the
`review.named_risk` row and the model lists described below, for example Opus
at high effort for Claude. Reserved and excluded models are never chosen. The
reply to the start call says which model was picked, or that the configured
one was used because no stronger model could be chosen.

A Claude or Gemini conversation can name the risk in a later question too. A
Codex conversation stays on the model it started with, so name the risk when
you start it. Reservations are checked again on every question.

A stronger model costs more per answer. If Claude consultations with a named
risk stop at the spending limit, raise `peers.claude.max_budget_usd`.

### Automatic dispatch settings

`execution_dispatch` and `review_dispatch` accept `auto` or omission for
either model or effort. They use a shared [work profile table](docs/orchestration-mcp.md#dispatch-model-and-effort)
and separate ordered model lists for each subscription provider.
The shipped defaults are in [config/broker.json](config/broker.json).
To change a row or a list, merge a fragment like this into your broker
overlay (`config/local.json` for a checkout).

```json
{
  "dispatch_selection": {
    "table": {"production.hard": ["top", "high"]},
    "candidates": {
      "claude": {"top": ["opus", "sonnet"]},
      "codex": {"standard": ["gpt-6-sol", "gpt-sol"]}
    },
    "profile_candidates": {
      "gemini": {"production.hard": {"top": ["neon"]}}
    }
  }
}
```

Each `kind.difficulty` row is a pair of tier (`light`, `standard`, `top`)
and effort (`low`, `medium`, `high`, `xhigh`, `max`). The merged configuration
must cover all 15 profiles and every provider and tier. Invalid entries
fail configuration loading. Each list replaces the entire tier's preferences.
An empty list skips that tier.

Use Claude aliases (`haiku`, `sonnet`, `opus`), catalog IDs, or family tokens.
For example, `gpt-sol` matches versioned IDs such as `gpt-6-sol`,
and Gemini `pro` and `flash` select compatible effort variants.
Candidate order wins, then CLI catalog order within a family.
Optional `profile_candidates` entries replace the provider's tier lists for
the specified work profile. Each entry maps tiers to ordered lists. The bridge
skips omitted or empty tiers and still applies the work profile's tier floor.
Gemini profile lists use exact lowercase name tokens such as `neon`.
Providers and profiles without an entry use the regular `candidates` lists.
The existing `no_auto_models` list in `operator-settings.json` excludes IDs
from automatic selection. Operator model reservations still apply. When a
tier has no eligible candidate, the bridge tries lower tiers at the same
effort and records why. A fallback within a refined tier also records the
unavailable preferences. If none qualify, it refuses the dispatch with
`auto_model_unavailable`. Consultation settings above are independent.

## 4d. Web access (research mode)

Nothing to configure. Both peers run with web access disabled, and a caller can
pass `research: true` on a single `*_start` or `*_continue` call to let the peer
search and read public web pages for that turn. It is refused for client-derived
material. See [Research mode](README.md#research-mode).

Upgrade note: Codex consultations now carry `-c web_search="disabled"` on every
call. Earlier versions left web search to the Codex CLI's own default.

## Plugin install (Claude only)

For a Claude Code plugin install, run these commands in Claude Code:

```
/plugin marketplace add scotchua/agent-bridge
/plugin install agent-bridge@agent-bridge
/agent-bridge:setup
```

The plugin sets up Claude to consult Codex. It runs on macOS, Linux, and WSL;
on native Windows use the clone install below. It requires Python 3.11+ and an
already installed Codex CLI. A Codex browser login may be needed. The setup
does not use API keys and never installs Python or a CLI. It runs a synthetic
live verification after you confirm it may use your Codex subscription. In an
interactive terminal it also asks once, default yes, whether the bridge may
spend subscription turns to recheck itself after updates; it skips that
question when there is no terminal.

This is Claude to Codex only. It does not register the reverse Codex to Claude
connection, migrate an existing clone install, or create a stable launcher.
Use the clone instructions below when you need those features. If a
`codex-peer` registration already exists at any scope (user, local for any
project, the current project's `.mcp.json`, or Claude Desktop), plugin setup
refuses and the plugin's server will not start, so the two instances cannot
conflict. Keep the clone install or remove the old registration yourself.

## 5. Turn it on

Only after step 4 passes. These two commands change your MCP configuration.

```
codex mcp add claude-peer -- ~/agent-bridge/bin/agent-bridge-mcp --caller codex
```

```
claude mcp add --scope user codex-peer -- ~/agent-bridge/bin/agent-bridge-mcp --caller claude
```

Two things about the first command. Run it with your **normal** Codex setup, not
with `CODEX_HOME` set to the isolated directory: pointing it at the isolated home
would hand the consulted model this very bridge, and it would be able to consult
back in a loop. The tool refuses to run at all if it detects that, but the
simplest protection is not to create it.

On **Windows (PowerShell)**, use the `.cmd` launcher instead, because a `/bin/sh` script
cannot be executed there:

```
codex mcp add claude-peer -- "$env:USERPROFILE\agent-bridge\bin\agent-bridge-mcp.cmd" --caller codex
```

```
claude mcp add --scope user codex-peer -- "$env:USERPROFILE\agent-bridge\bin\agent-bridge-mcp.cmd" --caller claude
```

**Restart the Codex desktop app** after adding it, or the new tools will not
appear in a new task.

## 6. Try it

In a new Codex task:

> Use claude_start to ask Claude: "A job queue retries failed jobs with a fixed
> one second backoff, forever. Name the single worst failure mode and the minimum
> change that fixes it." Set source_classification to synthetic. Then poll and
> read, and show me Claude's response verbatim.

In a new Claude Code session, the same thing with `codex_start`.

You get a job id back immediately, then wait somewhere between fifteen seconds
and a minute or so.

## Turning it off

```
codex mcp remove claude-peer
```

```
claude mcp remove --scope user codex-peer
```

Restart the Codex app. Your history stays in `~/.agent-bridge` until you delete
it, and `~/.agent-bridge/ledger/exchanges.jsonl` is the record of every
consultation you ever ran.

## Automatic delegation (optional, opt-in)

The default bridge above installs consultation only: either assistant can ask
its peer a question and get an answer back. Automatic delegation is a
separate, advanced opt-in that adds durable stage ownership, a queue for
bounded cross-provider implementation jobs, and automatic local routing for
eligible mechanical text. The local lane takes client-derived text only under
conditions you configure; see
[Orchestration and local-worker MCP](docs/orchestration-mcp.md#client-derived-text-and-the-local-lane).
It never applies, commits, pushes, or merges on its own, and it never silently
falls back from local processing to a cloud model or a paid API.

**This section is macOS only.** On Windows and Linux, `onboard questionnaire`
does not ask the question and `onboard plan` and `onboard apply` refuse it.
Consultation setup is unaffected.

Both bounded implementation harnesses (Claude and Codex) already ship in this
checkout; nothing extra needs installing for either direction. The Codex
execution harness signs in through the same isolated `CODEX_HOME`
(`~/.agent-bridge/codex-home`) documented above for consultation, so the
`codex login` you already ran covers this too. It never copies credentials
and never falls back to your default `~/.codex` home.

**The Claude execution lane needs its own login, once.** It uses one dedicated
configuration directory, `~/.agent-bridge/claude-home`, and refuses to run
against anything else. That is not a preference: the default `~/.claude` store
is the one the desktop app and interactive sessions refresh, and a concurrent
invalid-grant cleanup there signs the lane out. The lane refuses the shared
store by name, refuses any link or alias that resolves to it, refuses any
other directory, and refuses a directory other accounts can read.

```
mkdir -p ~/.agent-bridge/claude-home && chmod 700 ~/.agent-bridge/claude-home
CLAUDE_CONFIG_DIR=~/.agent-bridge/claude-home claude /login
```

Sign in there with the same subscription. Never copy credentials into it: a
copied session is one the provider cannot see you revoke. Onboarding writes
`claude_config_dir` into the private config and reports
`claude_config_dir_ready` separately from `execution_complete`, because the
harness files ship with this checkout and the login does not.

**Turn it on:**

```
python3 setup_bridge.py onboard questionnaire --answers /absolute/private/answers.json
```

Answer yes to "Enable automatic delegation?" (or set
`"automatic_delegation": {"enabled": true}` directly in the answers file).
Optionally name an already-built, compliant private local-worker executable
with `local_worker_executable` if you want the local-model lane checked too;
omit it and that lane is honestly reported `not_configured` rather than
guessed at.

**Verify before applying.** This is a live check against your own signed-in
CLIs; it never applies a patch, commits, pushes, merges, downloads a model, or
enables paid fallback, and it only ever uses synthetic, disposable content.
Run it against the delegation config that `onboard stage` wrote next to your
candidate (`<candidate>.orchestration.json`). Apply rebuilds the same config
and refuses unless its hash matches the one you verified, so this works on a
first install, before any live config exists. If you change the answers or
the worker path after staging, run stage and verify again:

```
./bin/agent-bridge-orchestration-verify \
  --config /absolute/private/candidate.json.orchestration.json \
  --callers codex,claude \
  --out ~/.agent-bridge/orchestration/delegation-verify.json
```

**Apply with the evidence:**

```
python3 setup_bridge.py onboard apply \
  --answers /absolute/private/answers.json \
  --candidate /absolute/private/candidate.json \
  --results /absolute/private/canaries.json \
  --delegation-results ~/.agent-bridge/orchestration/delegation-verify.json
```

Apply refuses to enable automatic delegation without valid, matching evidence,
and refuses outright if nothing required was actually proven. Otherwise the
completion report says exactly `"Automatic delegation: enabled"`,
`"...: partial"`, or `"...: blocked"`, matching what the evidence showed. A
`"partial"` result commonly means the local-model lane was not configured, or
one direction's live provider CLI is not signed in or not authorized on this
machine (see the honest limitations in the README about the two harnesses'
different confinement).

**On macOS**, apply stages a private, owner-only LaunchAgent template for the
execution worker but does not silently load it. Load it into the login GUI
domain yourself, never as root:

```
python3 setup_bridge.py onboard activate-launch-agent --apply
```

Without `--apply` this only prints the exact command it would run. Loading is
idempotent: an already-active agent is reported as such and never re-loaded.

**Check, disable, or remove it:**

```
python3 setup_bridge.py onboard uninstall --answers /absolute/private/answers.json --delegation-only
python3 setup_bridge.py onboard uninstall --answers /absolute/private/answers.json --delegation-only --apply
python3 setup_bridge.py onboard deactivate-launch-agent --apply
```

Uninstall removes only the orchestration MCP registrations and LaunchAgent
file it can still identify as its own, leaving the ordinary consultation
bridge installed and untouched. It does not remove the delegation-first gate
hook; remove that separately with
`./bin/agent-bridge-gate-hook install --root . --config <orchestration.json> --remove --apply`.
The private orchestration configuration and its receipt are retained for
inspection, matching how consultation's shared instructions, `config/local.json`,
`operator-settings.json` and the answers file are retained.

**Windows and Linux** do not get automatic delegation at all. The persistent
execution worker has only been independently verified on macOS, so
`onboard questionnaire` does not offer the choice, and `onboard plan` and
`onboard apply` refuse it with the message "automatic delegation is currently
available only on macOS". On Windows the refusal lifts only when a boundary
verification record exists on the machine; the project's documented live
Windows validation has not produced one. The
consultation bridge stays available on both platforms. The Windows provisioning
work is described in the [Windows](#windows) section and is not a feature you
can turn on.

## Delegation-first gate

`onboard apply` installs this for you when you enable automatic delegation.
The steps below are the manual path, and what to do next either way.

By default the hook refuses only an edit to a
[protected file](docs/DELEGATION-GATE.md#protected-files). It does not check
commands, and there is nothing to set up after installing it. Add `gemini` to `--clients` to cover Gemini too.

With `"gate_mode": "routing"` in the orchestration configuration, the hook makes the routing decision mandatory *and* automatic.
Claude Code and the Codex CLI refuse to edit a repository unless a durable
receipt names the route that owns the work, and when there is no receipt the
hook computes one itself from your routing policy, the routes with fresh
capacity, and this host's load. You are never asked to say "send this to
Codex".

Install by hand with:

```
./bin/agent-bridge-gate-hook install --root . --config <orchestration.json> --apply
```

Without `--apply` this is a dry run. `--clients claude,codex` is the default.
Add `--include-post` to also register the optional PostToolUse entry that
measures inline command output for the output router. It applies to Claude
Code only and is off by default. A later install without the flag leaves an
entry you already registered as it is. `--remove` uninstalls the hook.

Codex shows "New hook - review required" the next time it starts. Accept the
hook in its `/hooks` view. Until then it does not run for Codex.

That is all, unless you use `"gate_mode": "routing"`. That mode also needs
these steps, in this order:

1. **Classify the repositories you want delegated**, in
   `<state_root>/routing/routing-policy.json`. `onboard apply` writes an inert
   scaffold with the shape and a worked example in it. A repository with no
   entry is retained and never dispatched, so until you edit this file the
   gate records decisions and changes nothing about where work runs.
2. **Start Codex once and accept the new hook** in its `/hooks` view. Until
   then Codex shows "New hook - review required", the hook does not run, and
   every Codex call is un-gated. `gate report` shows the trust state.
3. **List the routes installed on this machine** under `declared_available`
   in that same file. A route with no fresh capacity is not eligible, so a
   machine nobody has declared anything for retains everything. There are
   two ways a route gets there and no third: you declare it in the policy
   file, or it has itself run the gate hook in the last fifteen minutes. No
   assistant can declare itself or its peer available; the tool that used to
   allow that is gone.

Check what it did:

```
./bin/agent-bridge-gate-hook report --config <orchestration.json>
./bin/agent-bridge-gate-hook audit  --config <orchestration.json>
```

`report` is the status page: which clients hold the hook, whether each one is
running with automatic routing on, the policy summary, live receipts and
recent events. `audit` is the accounting: eligible, routed, retained,
bypassed, failed, and the reason in each case. Add `--since-hours 0` for
everything on record and `--json` for the full document.

`--no-automatic-routing` on the hook command reverts to the stricter posture:
a repository with no receipt is refused outright and a route must be claimed
explicitly. More friction, no silent allows.

What it covers and what it cannot (desktop and web chats have no hook
surface; a tool call does not contain the brief; mechanical work an assistant
does in its own context produces no tool call to intercept) is in
[docs/DELEGATION-GATE.md](docs/DELEGATION-GATE.md).

## Day to day

```
./bin/agent-bridge-admin status
```

Shows how many consultations have run and warns you if any conversation is
being held for review. `ledger --tail 20` shows recent activity, and `cleanup`
removes old material but is a dry run until you add `--apply`.

### Admin commands

Run these as `./bin/agent-bridge-admin <command>`. On Windows use
`bin\agent-bridge-admin.cmd`.

- `status`, `health`, `ledger` and `cleanup`: described above and in
  [docs/bridge-health.md](docs/bridge-health.md).
- `indeterminate`: lists conversations held because an interrupted call left
  the peer's state unknown. Read-only.
- `resolve <conversation_id>`: shows the held conversation and any peer process
  that could not be verified as stopped. It is a dry run until you add
  `--apply`. If a peer process may still be alive, `--apply` is refused until
  you confirm it is gone and add `--acknowledge-live-process`. Check whether
  the peer finished that turn before you resolve.
- `reporting [--peer claude|codex] [--min-sample N]`: how often a peer's CLI
  reported its model and cost. Below the sample size it prints counts, not a
  rate.
- `local-first [--peer claude|codex]`: counts `local_first` declarations on
  consultations, by peer and reason. This is accountability, not enforcement.
- `archive (--item ID ... | --closed-tasks DIR) [--stage S] [--reason TEXT]`:
  archives finished stage history. A dry run until you add `--apply`. It reads
  the orchestration config, so it applies only where automatic delegation is
  set up.
- `approve-review JOB_ID`: allows one client-derived code review that was
  blocked because something in it looks like a real identifier, such as an
  invented Social Security number in a test. It lists the file and line of each
  match, never the value, and asks you to type `allow once`. Then have the same
  review sent again unchanged. The approval covers that exact brief, commit
  range and reviewer, works for one send and expires after 7 days.
- `claude-token`: shows or maintains the non-secret Claude token date record
  (`status`, `mark-set`, `clear-date`). See
  [docs/bridge-health.md](docs/bridge-health.md).
- `stage-reconcile`: lists expired stage owners or plans one release. A dry run
  until you add `--apply`. See
  [Orchestration and local-worker MCP](docs/orchestration-mcp.md#operator-stage-reconciliation).
- `operator-settings migrate [--dry-run | --write]`: folds older
  `client_derived_routes` keys into the operator settings file. A dry run
  unless you pass `--write`. See
  [4b](#4b-decide-what-each-side-is-allowed-to-receive).

### Reliability report

`./bin/agent-bridge-reliability-report [--days N] [--json] [--ci --repo OWNER/NAME]`
prints a content-free weekly summary of execution, consultations, the local
queue and stage health. It reads existing state and exposes no request text.
`--days` defaults to 7, and `--ci` adds GitHub Actions results for the named
repository. This launcher has no Windows `.cmd`; run
`python -m agent_bridge.reliability_report` with `PYTHONPATH` set to `src`.

### Choosing the Python the launchers use

The POSIX launchers pick an interpreter in this order: `AGENT_BRIDGE_PYTHON`
if set, then the owner-only record at `~/.agent-bridge/launcher-python` that
setup writes, then the first Python 3.11 or newer on `PATH`. Set
`AGENT_BRIDGE_PYTHON` to an absolute path to force one. The reliability-report
launcher is the exception: it uses `AGENT_BRIDGE_PYTHON`, and otherwise
`python3`, without the other two steps. The Windows `.cmd` launchers use
`AGENT_BRIDGE_PYTHON`, and otherwise `python`.
