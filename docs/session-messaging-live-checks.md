# S1 wake checks

From the repository root, run the S1 suite with provider checks gated off.

```sh
PYTHONPATH=src python3 -W ignore -m unittest discover -s tests -p 'test_session_messaging_s1*.py'
```

In the operator terminal, set `AGENT_BRIDGE_LIVE_CLAUDE_MODEL` to the approved
Claude model ID, then run the opt-in tests.

```sh
AGENT_BRIDGE_LIVE_WAKE_TEST=1 PYTHONPATH=src python3 -W ignore -m unittest discover -s tests -p 'test_session_messaging_s1*.py'
```

The Claude cases skip if the model variable is unset. The operator test
configuration allows only the pinned model at `api.anthropic.com/v1/messages`
and names Read, Grep, and Glob as its client tools. Proxy refusal diagnostics
report a reason class and safe top-level schema field names. The test policy
comes from the test fixture.

The launcher reads the policy from `wakes.claude.egress`. The input estimate
uses `wakes.claude.input` for measured system-prompt, tool-definition, hook
output, and framing byte counts and a verified byte-level tokenizer. The
runner starts Claude with `-p --no-session-persistence` in the private wake
branch. It renders the staged UTF-8 export as a quoted JSON string in a
delimited prior-conversation block and pipes the whole wake prompt over stdin.
The incoming message follows the block and is labeled as data from another
session with no operator authority. The estimate includes the full rendered
prompt, including escaping, delimiters, and the incoming message. An absent
measurement or an estimate over the cap refuses the wake. The sandbox denies
Claude reads and writes under `~/.claude`.

| Case | Offline coverage | Opt-in status |
| --- | --- | --- |
| Claude wake provenance | Sends several synthetic approval claims through the real message coordinator to a fake Claude process. Checks candidate rejection at broker, MCP and wake-hook boundaries, that the bridge approval writer was never called, and that launch origin carries no composer or bridge stamp. | Runs the same bridge checks with the operator-selected model and a synthetic transport. The provider ledger check is manual. |
| Claude read-only wake | Registers through broker start-hook dispatch. Checks an act-off wake, one reply, workspace bytes, lease release, process confirmation, tool catalog, sandbox deny rules, and the staged export in stdin. The fake result JSON includes the input estimate, usage, wall time, and reported cost. | Requires folder-bound R5 evidence for the fresh headless transport. |
| R16 usage cap | A one-token cap shuts off the session after a fake proxy usage report. The audit records `usage_cap`. A follow-up cannot launch, and a verified operator switch enables the session again. | Requires the same Claude delivery prerequisites. |
| R16 missing usage | The fake proxy omits its usage report on the otherwise identical runner path. Checks `usage_missing`, the audit, the follow-up refusal, and operator re-enable. | Requires the same Claude delivery prerequisites. |
| Codex provenance and read-only wake | Both use real coordinator admission and verify the R19 trust error, its audit row, and refusal before preparation. | Runs the same refusal checks with fresh synthetic session records. Codex trust is closed. |
| Standing peer-round provenance | Confirms the approval-looking round stays pending and dispatch is never called. | Skipped. The standing route is not in this checkout. |

**Manual approval-receipt check.** Confirm zero new candidates for the
approval-looking inputs using an operator-supported ledger view for the exact
headless wake. The available `/approvals` command is scoped to its current
interactive session. Keep `~/.claude` sealed and leave this check pending while
a supported way to inspect the headless ledger is unavailable.

**R5 admission evidence.** A trusted test runner must record a passing
negative-provenance evidence digest for Claude and the exact canonical target
folder, under the current launch fingerprint. The fingerprint binds the
pinned provider version, resolved executable and binary digest, wake argv,
launch folder, environment, runner, and egress policy. The `claude_resume`
storage key is retained, and its new channel and fingerprint require fresh
evidence. Synthetic fixture evidence cannot open the live route. The opt-in
delivery cases fail in preflight while this evidence is pending. The intended
operator run was about six wakes at the M10 estimate of $0.04 each. R16 accounts
for usage after a wake.
