# Explicit Aider implementation execution

The operator may add `aider` to a classified repository's `allowed_routes`,
claim an implementation stage on `aider`, then call `execution_dispatch`
with `provider: "aider"`, a brief, an explicit model and `verify_argv`.
Aider is a paid route for small, well-specified implementation fixes. It is
never automatically selected and is never a reviewer or review peer.
Its constant classification cap is `synthetic`, `public`, `internal_nonclient`;
`client_derived` and `unclassified` always refuse, including with both
client-data opt-ins enabled. Classification describes the whole source
repository made available to Aider, not just the declared edit list.

This first lane requires macOS, Aider on the worker's PATH and the existing
Keychain item (service `openrouter-api-key`, account `scottedwards`). It does
not install Aider, alter the account, or copy credentials into configuration.
The executable is resolved by the worker; no caller executable or endpoint
argument is exposed through dispatch.

The optional orchestration setting `aider_config` is an absolute path to an
operator-owned file named `aider.json` outside the repository. Its default is
`~/.agent-bridge/aider.json`; an absent default uses:

```json
{"models": ["openrouter/deepseek/deepseek-v4-pro"],
 "per_job_usd": 1, "per_day_usd": 10}
```

An explicitly configured unreadable file refuses. Only listed model names
are accepted; weak/editor requests use that same model. Every listed model
gets the worker's provider settings (`data_collection: deny`, ignoring
DeepSeek, Moonshot AI, Alibaba, SiliconFlow, Baidu and Zhipu).
The lane fixes `OPENROUTER_API_BASE` to `https://us.openrouter.ai/api/v1`.
Before every generation it sends a synthetic one-token request to the regular
address; only a 403 mentioning the data-region restriction permits work.
Success, generic 403, auth failure, redirect and network failure all refuse.
An explicit User-Agent avoids the known default-urllib WAF refusal.

The brief must start with an exact JSON declaration, for example:

```text
AIDER_FILES: ["sample.py", "tests/test_sample.py"]
Fix the synthetic example and its regression test.
```

The lane refuses `.env`, `.aider.conf.yml`, `.aider.model.settings.yml` and
`.aider/oauth-keys.env` at the real home, original repository root, launch
working directory and generation root. It uses an isolated home, a minimal
environment, explicit settings, disabled Git integration, and both
`--no-auto-commits` and `--no-dirty-commits`. Generation is write-fenced;
verification uses the existing network-denying confinement. Git and tests
receive no API key. Child stdout/stderr are redacted; temporary Aider history
is removed. The source and worktree metadata checks and exact fresh-worktree
patch replay use the existing lane primitives.

A shared UTC-day spend ledger beside the config reserves the entire per-job
cap before generation. The lock covers generation to serialize key usage
deltas; a concurrent attempt refuses rather than sharing a delta. A crash
keeps the reservation. OpenRouter key usage delta determines the final charge;
unreadable cost retains the full cap. A measured job overrun refuses that
result and all new jobs for the UTC day. The daily cap also refuses jobs whose
full reservation would exceed it. These are admission/accounting limits:
an in-flight API request can overshoot the per-job cap before usage becomes
observable. There is no claim of a server-enforced billing ceiling.

Empty diffs, undeclared edits, empty/deleted/nonregular files, unresolved edit
markers, invalid Python, token-limit diagnostics and loss of more than half
an existing file refuse. Large legitimate reductions need a different lane.
No general algorithm can prove arbitrary text is semantically complete;
explicit passing tests and independent review remain necessary. The exact
patch is replayed and the brief's explicit test argv must succeed. Receipts
record `route: aider`, patch SHA-256, verification evidence, cost source and
`permission_to_land: false`. Every accepted patch goes to Claude for
independent review before landing. Aider does not receive the Codex-specific
automatic landing exemption.
