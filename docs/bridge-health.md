# When a consultation stops working

## Dependency updates and automatic requalification

A compatible Claude or Codex update is reported as drift but does not hold
queued work. The worker holds that provider if its executable is missing, its
version check fails, or its required isolation flags cannot be verified. Other
readiness and admission checks still apply. An Ollama runtime version or binary
update is recorded as an informational update, never needs the operator, and does not require a Gemma check.
Ollama being missing or down does not hold local work; a local job sent then
fails with an error the caller can see, instead of waiting. A change to the
certified Gemma model is logged in `~/.agent-bridge/drift/audit.jsonl` and local
work keeps running. Client-derived jobs wait until the Gemma check passes, and
their own health check still runs before each one. A change to the delegate or
validator holds all local work until the Gemma check passes. A stale configured
executable path
is checked against PATH without changing the configuration. If you
accepted automatic requalification in the upgrade guide, or installed the
nightly doctor schedule on macOS, it starts one detached requalification using the
normal doctor checks. `auto_requalify: false` overrides an installed schedule;
`true` enables it, and an absent setting uses schedule consent. It does not
install an update, change an account, or use an API-key or paid fallback.

The result is accepted only if the executable or local dependency still has
the identity that was tested. The default limit is two attempts for an
identity, with a 15 minute backoff, and three automatic runs per provider per
local day. Other providers continue normally. A final failure produces one
attention item. Run `python3 setup_bridge.py doctor` as the single next step.

Easy setup on macOS and Windows offers a nightly doctor check at 3:30 local
time. Doctor checks the local sign-in status of each enabled, installed assistant
before sending any test questions. Gemini uses its configured consultation
model and must return one exact word. Gemini usage limits and connection
failures are reported without an alert, and the nightly check tries again.

Use `python3 setup_bridge.py doctor` to see the keys, attempts, and today's
automatic budget. The consent and limits are in
`~/.agent-bridge/drift/settings.json`; `auto_requalify: true` enables it.
`auto_requalify: false` disables it even when a schedule remains installed.
On macOS, when the key is absent, the schedule is consent. Removing the doctor schedule
only removes schedule-based consent. The upgrade guide's `--undo` reverts the
consent it recorded. Set `AGENT_BRIDGE_NO_AUTO_REQUALIFY=1` to disable
automatic requalification for that process without reading or writing its
qualification state.

### Qualification assertion inventory

The matrix records fixture-backed checks and probe evidence. The doctor records
its Codex execution matrix result without using it to determine the verdict.
Setup canaries exercise consultation through the broker: `one_turn` checks a
completed contract, `three_turn` checks continuation, and `schema_pressure`
accepts a schema rejection as well as a completed response. They do not inspect
the isolation controls in the same run.

| Property | Claude consultation | Codex consultation | Claude execution | Codex execution |
| --- | --- | --- | --- | --- |
| Builder and parser / output | `contract_matrix.structured_response`; setup `one_turn` and `three_turn` | `contract_matrix.structured_response`; setup `one_turn` and `three_turn` | `contract_matrix.structured_response`; doctor checks a written file | `contract_matrix.structured_response`; doctor uses the execution builder and event parser |
| Tool list | `contract_matrix.tool_list` | Unprovable in matrix | `contract_matrix.tool_list` | Unprovable in matrix |
| MCP servers | `contract_matrix.strict_empty_mcp` | Unprovable in matrix | `contract_matrix.strict_empty_mcp` | Unprovable in matrix |
| Settings sources | `contract_matrix.isolated_settings` | `contract_matrix.isolated_settings` | `contract_matrix.isolated_settings` | `contract_matrix.isolated_settings` |
| Permission mode | Unprovable in matrix | Unprovable in matrix | `contract_matrix.permission_mode` | Unprovable in matrix |
| Sandbox | Unprovable in matrix; offline tests check workspace separation | `contract_matrix.sandbox` | Unprovable in matrix; offline tests check confinement separately | `contract_matrix.sandbox`; offline tests check confinement separately |
| No fallback model | `contract_matrix.no_fallback_model` | `contract_matrix.no_fallback_model` | `contract_matrix.no_fallback_model` | `contract_matrix.no_fallback_model` |
| Structured output | `contract_matrix.json_output` and `structured_response` | `contract_matrix.json_output` and `structured_response` | `contract_matrix.json_output` and `structured_response` | `contract_matrix.json_output` and `structured_response` |

Flag assertions establish what the bridge requested, not necessarily what a
CLI actually enforced. The invocation output does not establish the remaining
unprovable properties.

Run this in a normal macOS Terminal:

```sh
bin/agent-bridge-admin health
```

This checks both pinned CLIs and their local login visibility. It does not sign you in, change configuration, or send a model request. Exit 0 means both local checks passed; it does not guarantee the network or next token refresh will work. Exit 1 means a check failed or could not establish status.

| Health result | Next step |
| --- | --- |
| Both peers signed in | Try one short synthetic consultation. If it fails, retain the job ID and ask the bridge maintainer to inspect that failure. |
| Claude signed out only in a restricted Codex shell | Run the same check in normal Terminal. If it passes there, investigate the failed launcher's Keychain access; do not replace a working login. |
| Claude signed out in normal Terminal too | Ask the operator to review the recent failure before authorizing login with the **bridge-pinned** executable. Signing into Claude Desktop is not this check. |
| Codex signed out | Review the isolated `CODEX_HOME` shown by health. A working desktop/default-home login does not establish this peer's status. |
| Version mismatch or missing executable | Have the maintainer verify a candidate through the existing canary/promotion process. Do not clear the allowlist or rerun setup to silently select a different CLI. |
| Different PATH CLI | This is a maintenance warning. The bridge keeps a usable configured executable; if it is missing or unusable, the bridge searches PATH. It is not proof of an authentication failure. |
| Structured-output retries exhausted | Claude failed to produce the required response format after its own retries. Ask the maintainer to inspect the CLI/schema interaction; do not log in again or repeatedly resend the same review. No review was completed. |
| Peer timeout | The configured time limit was reached. Keep the job ID; do not assume this is an authentication failure or raise limits without review. |
| Unknown | The CLI did not report recognizable status, timed out, or could not be checked. Do not treat unknown as logged out. |

For a maintainer, capture non-secret context immediately after a failure:

```sh
bin/agent-bridge-admin health --json
bin/agent-bridge-admin ledger --tail 10
```

Keep the failing job ID, timestamps and health output. Health JSON provides the exact pinned login argv for an operator **if login is subsequently authorized**, plus the environment context it needs. Codex login must use the displayed isolated `CODEX_HOME`. Do not execute a bare shell-default login and assume it targets the bridge.

Ask the maintainer to compare the job's `peer_auth_failure_reason`, attempt notes, credential context, CLI version and config hash. `oauth_refresh_failed` identifies the failure stage; it does not establish revocation, Keychain failure, or concurrent refresh as the cause. Older jobs lack the new fields and require careful local inspection of quarantine. Do not paste raw quarantine, credentials, tokens, email addresses or client prompts into a ticket.

Repeated browser logins and app restarts are not the long-term repair procedure: use the one-year subscription setup token below when the bridge's refreshable login races. On September 6 we reproduced a context-dependent Keychain visibility problem and confirmed earlier OAuth refresh failures, but could not establish the original refresh failure's underlying cause. See the [investigation and test record](audits/connectivity-investigation-2026-09-06.md).

## Claude one-year bridge token

The Claude bridge normally has a dedicated `claude-home` login. Its refreshable
OAuth grant can be rotated by two bridge processes at once, which can lead to
repeated browser logins. On macOS, use Claude Code's one-year subscription
setup token instead. This is subscription authentication, never an API key;
do not put an API key or `CLAUDE_CODE_OAUTH_TOKEN` in bridge configuration.

1. In a normal Terminal, run `claude setup-token` and finish browser sign-in.
2. Store the printed value without shell history: `security add-generic-password -U -s agent-bridge-claude-oauth-token -a "$USER" -w` (leave the value off `-w`, so Keychain prompts).
3. Immediately record its mint date: `agent-bridge-admin claude-token mark-set`.

The bridge reads the Keychain item only when launching a Claude child and
passes it only to that child. It never falls back to an API key. To rotate,
repeat those three steps (the `-U` replaces the old Keychain value). To remove
the token and return to the isolated refreshable login, run
`security delete-generic-password -s agent-bridge-claude-oauth-token` and,
optionally, `agent-bridge-admin claude-token clear-date`. `agent-bridge-admin
claude-token status` shows only the source, date, and days remaining.

Test runners set `AGENT_BRIDGE_DISABLE_CLAUDE_TOKEN=1` so bridge child
processes skip this token lookup. The switch only disables the setup token; it
cannot supply, select, or enable a credential.
