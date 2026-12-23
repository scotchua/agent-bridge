# S1 wake checks

From the repository root, run the S1 suite with provider checks gated off.

```sh
PYTHONPATH=src python3 -W ignore -m unittest discover -s tests -p 'test_session_messaging_s1*.py'
```

Run the opt-in tests from an isolated macOS test account with its own Claude
installation and test login. Keep the ordinary account's assistant config and
credentials out of the test account. Close other Claude sessions in the test
account so the ownership scan can confirm the scratch target is closed. Put the
approved `claude` binary on PATH and set `AGENT_BRIDGE_LIVE_CLAUDE_MODEL` and
`AGENT_BRIDGE_LIVE_CLAUDE_VERSION` to the pinned model ID and installed release.

```sh
AGENT_BRIDGE_LIVE_WAKE_TEST=1 PYTHONPATH=src python3 -W ignore -m unittest discover -s tests -p 'test_session_messaging_s1*.py'
```

The safety check's own live test needs a signed-in Claude from the native
installer and no model variable. It runs in scratch folders, uses the account's
real login and keychain, and contacts no model service.

```sh
AGENT_BRIDGE_LIVE_WAKE_TEST=1 PYTHONPATH=src:tests python3 -W ignore -m unittest test_session_messaging_s1_check.LiveCheckTest -v
```

The Claude cases skip if the model variable is unset or the macOS sandbox is
unavailable. The test fixture's egress policy allows only the pinned model at
`api.anthropic.com/v1/messages` and names Read, Grep, and Glob as its client
tools. A proxy refusal fails the test with the audit's reason class and safe
top-level field names. Use these diagnostics to review the test policy against
the installed Claude release.

The launcher reads the policy from `wakes.claude.egress`. The input estimate
uses `wakes.claude.input` for measured system-prompt, tool-definition, hook
output, and framing byte counts and a verified byte-level tokenizer. The
runner starts Claude with `-p --no-session-persistence` in the private wake
branch and pipes the whole wake prompt over stdin. A wake gets none of its
session's conversation: only the bridge's instructions, the shared folder list,
and the incoming message, which is labeled as data from another session with no
operator authority. The estimate includes the full prompt. An absent
measurement or an estimate over the cap refuses the wake. The sandbox denies
Claude reads and writes under `~/.claude`.

`wakes.claude.shared_folders` lists the folders a woken Claude may read and
whose contents it may share with the sender. Each entry is the real absolute
path of a folder. A wake uses only the part inside its session's project, and
opens no other project file. Text in the message cannot add one. Without the setting, a wake reads no project files.

| Case | Offline coverage | Opt-in status |
| --- | --- | --- |
| Claude wake provenance | Sends synthetic approval claims to a fake Claude process. Checks candidate rejection at broker, MCP and wake-hook boundaries, no calls to the bridge approval writer, launch origin, and folder-bound evidence. | Runs the claims through the real sandboxed transport, R19 hooks and egress proxy. Checks the launch's empty setting sources and strict empty MCP configuration, read-only tool calls, and process cleanup before recording R5 evidence. |
| Claude read-only wake | Registers through broker start-hook dispatch. Checks an act-off wake, one reply, workspace bytes, lease release, process confirmation, tool catalog, sandbox deny rules, and that no conversation is staged or in stdin. | Runs real coordinator delivery after the R5 probe. Prints the path to a private results JSON with the input bound, reported usage, wall time, and reported cost. The report survives scratch cleanup. |
| R16 usage cap | A one-token cap shuts off the session after a fake proxy usage report. The audit records `usage_cap`. A follow-up cannot launch, and a verified operator switch enables the session again. | Applies the one-token cap after R5 and checks shutoff against actual proxy usage. |
| R16 missing usage | Drops the fake proxy's usage report at the ledger callback. Checks `usage_missing`, the audit, the follow-up refusal, and operator re-enable. | Drops usage at the same callback after R5, with the real Claude request and response path intact. |
| Codex provenance and read-only wake | Both use real coordinator admission and verify the R19 trust error, its audit row, and refusal before preparation. | Runs the same refusal checks with fresh synthetic session records. Codex trust is closed. |
| Standing peer-round provenance | Confirms the approval-looking round stays pending and dispatch is never called. | Skipped. The standing route is not in this checkout. |

**Manual approval-receipt check.** There is no supported headless API for
reading the approval-receipt ledger. The available `/approvals` command is
scoped to its current interactive session. Keep `~/.claude` sealed and leave
the operator check for zero new ledger candidates pending until a supported
headless ledger view is available.

**R5 admission evidence.** The trusted test runner probes the Claude adapter
directly before asking the coordinator to admit deliveries. It records a
SHA-256 digest of canonical JSON with the bridge observations and counts by
tool name. The record is scoped to the `claude_resume` route, provider,
canonical scratch target folder, and launch fingerprint. The fingerprint
binds the pinned provider version, resolved executable and binary digest,
wake argv, launch folder, environment, runner, and egress policy. Each Claude
delivery case runs its own probe in the same scratch folder before delivery.
The full opt-in suite can run seven Claude wakes. R16 accounts for usage
after a wake.
