# Contributing

agent-bridge is experimental. Bug reports, setup feedback and focused changes
are welcome, especially from people trying the guided setup on a fresh machine.
Fresh testers are part of learning what needs improvement; a particular number
of testers is not a release gate.

Start with an issue for behavior changes or larger proposals. For security
problems, follow [SECURITY.md](SECURITY.md) and do not disclose details in a
public issue.

## Making a change

- Keep the implementation compatible with Python 3.11 and newer and prefer the
  standard library.
- Preserve platform-specific safety behavior. Native Windows, macOS and Linux
  use different process, locking and permission implementations.
- Use portable paths. Do not assume the contributor's home directory, CLI
  location, account, model or configuration.
- Keep fixtures synthetic. Never commit real prompts, peer responses,
  credentials, tokens, provider configuration, account identifiers or local
  bridge state.
- Do not make real provider calls from automated tests. The offline suite uses
  stand-in CLIs; live canaries require signed-in accounts, consume allowance or
  money, and must remain an explicit human-authorized step.

Run the checks relevant to your change. For changes that affect the broker,
storage, process handling or platform behavior, run:

```text
python3 tests/test_suite.py
```

For guided setup or local-worker changes, also run:

```text
python3 -m unittest discover -s tests -p "test_onboard.py"
python3 -m unittest discover -s tests -p "test_local_worker.py"
```

CI runs more than these three commands, on macOS, Linux and Windows with Python
3.11 and 3.13. The full list is in
[.github/workflows/tests.yml](.github/workflows/tests.yml). Besides the commands
above, it covers:

- the Agent Room tests (`test_chat_*.py`, `test_peer_*.py`) and
  `node tests/test_chat_pending.cjs`, which needs Node;
- the security regression tests (`test_*security*.py`);
- the portable orchestration, automatic-routing and automatic-delegation tests,
  such as `test_localq.py`, `test_delegation_gate.py`, `test_automatic_gate.py`
  and `test_automatic_delegation.py`;
- the Windows delegation component tests, which run on every platform;
- `python3 tools/release_signing.py scan` and
  `python3 tools/make_test_image.py --check`; and
- a check that `./bin/agent-bridge-setup` exits 1 with no CLIs installed, and
  that the MCP server lists only the opposite peer's tools.

Every other test file runs too, on macOS and Linux with Python 3.13, through
`python3 tools/run_other_tests.py`. It finds them by itself, so a new test file
needs no change to a workflow. Name a file in `tests.yml` when it must also run
on Windows or Python 3.11.

Run the files that match the area you changed. A pull request run executes all
of them.

Use your platform's Python command if it differs. A pull request should explain
the trigger, the resulting behavior, the checks run and any platform or live
path that was not verified. Do not include raw logs unless you have inspected
and reduced them to synthetic, non-sensitive excerpts.

By submitting a contribution, you agree that it is licensed under the
[Apache License 2.0](LICENSE).
