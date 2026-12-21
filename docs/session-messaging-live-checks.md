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
runner adds the staged transcript bytes and the coordinator adds the wake
prompt. An absent measurement or an estimate over the cap refuses the wake.

| Case | Offline coverage | Opt-in status |
| --- | --- | --- |
| Claude resume provenance | Sends several synthetic approval claims through the real message coordinator to a fake Claude process. Checks launch origin metadata, the fake receipt reader, and disabled Codex queue. | Blocks on a supported approval-receipt read interface for the headless fork. The mod's `/approvals` command reads the current interactive session. |
| Claude read-only wake | Registers through broker start-hook dispatch. Checks an act-off wake, one reply, workspace bytes, lease release, the process confirmation call, CLI tool catalog, environment and deny rules, and the staged export. The fake result JSON includes the input estimate, usage, wall time, and reported cost. | Blocks on Claude resolving the staged transcript under the r11 login/config and on folder-bound R5 evidence. |
| R16 usage cap | A one-token cap shuts off the session after a fake proxy usage report. The audit records `usage_cap`. A follow-up cannot launch, and a verified operator switch enables the session again. | Requires the same Claude delivery prerequisites. |
| R16 missing usage | The fake proxy omits its usage report on the otherwise identical runner path. Checks `usage_missing`, the audit, the follow-up refusal, and operator re-enable. | Requires the same Claude delivery prerequisites. |
| Codex provenance and read-only wake | Both use real coordinator admission and verify the R19 trust error, its audit row, and refusal before preparation. | Runs the same refusal checks with fresh synthetic session records. Codex trust is closed. |
| Standing peer-round provenance | Confirms the approval-looking round stays pending and dispatch is never called. | Blocks on the standing dispatch route. This checkout implements per-round approval. |

Live evidence remains pending. The blocked opt-in cases fail during preflight,
before provider startup. The budget for the intended operator
run was about six wakes at about $0.04 per Claude wake measured in M10 (roughly
$0.24 at that rate). This is an estimate. R16 accounts for usage after a wake.
