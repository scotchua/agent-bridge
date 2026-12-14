# Documentation drift review, 2026-12-13

Compared the changes from `599acc3` through `ba2b5be` with the current
documentation. Line numbers in the finding column refer to `ba2b5be`, before
the fixes in this review. Historical measurements and plans are treated as
records of their dates, not as current operating instructions.

This review focused on the merged changes and related operational guidance. It
does not establish that every claim in every document and public CLI docstring
has been checked.

| ID | Documentation at baseline | What the code does | Severity | Fix |
| --- | --- | --- | --- | --- |
| DD-01 | `README.md:252` says the affected provider stays held until doctor passes; `README.md:278` says workers hold drifted dependencies and keep unrelated work queued. | `src/agent_bridge/drift.py:1376` identifies blocking CLI checks separately from drift; `src/agent_bridge/orchestration/execution_worker.py:430` holds the affected execution provider only for those failures or readiness. Consultation admission has its own qualification hold (`src/agent_bridge/consultation_hold.py:107`). | Material | Distinguish compatible execution updates from blocking checks and consultation qualification; say unrelated work can proceed. |
| DD-02 | `README.md:276` lists the Codex default model without explaining when it affects the model check. | `src/agent_bridge/drift.py:973` ignores the config-file default when a model is pinned, and checks it conservatively when unpinned. | Minor | Describe both cases. |
| DD-03 | `docs/orchestration-mcp.md:275` says a CLI missing from the worker PATH cannot be found and gives harness errors. | `src/agent_bridge/preflight.py:133` prefers a usable configured executable and falls back to PATH; `src/agent_bridge/orchestration/execution_queue.py:291` passes the resolved path or raises `provider_executable_unavailable`. | Material | Explain resolution and the actual dispatch refusal. |
| DD-04 | `docs/bridge-health.md:71` says the bridge keeps its tested pin when PATH differs, without the stale-pin exception. | `src/agent_bridge/preflight.py:133` falls back to PATH when the configured file is missing or unusable, with consultation version and identity checks at `src/agent_bridge/preflight.py:143`. | Material | State the fallback condition. |
| DD-05 | `docs/orchestration-mcp.md:252` discusses restart reconciliation but does not identify the incomplete keyed-admission refusal. | `src/agent_bridge/orchestration/execution_queue.py:676` serializes keyed admission across processes; `src/agent_bridge/orchestration/execution_queue.py:984` refuses an existing request without a receipt as `idempotency_incomplete_requires_reconciliation`. | Material | Document the refusal and preserve the request for reconciliation. |

Documents checked with accurate guidance for the indicated subjects:

- `docs/bridge-health.md`: execution drift holds and automatic requalification consent.
- `docs/orchestration-mcp.md`: verification allowlist, including `claude plugin test`.
- `docs/perf-notes-2026-12.md`: peer-only inventory, admission locking, incomplete requests, and removed caches.
- `docs/gate-corpus-baseline-2026-12.md`: corpus baseline and its offline limits.
