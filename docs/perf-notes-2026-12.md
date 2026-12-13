# Bridge performance notes — December 2026

Base: `5f60de7`. Gemini authored the initial performance patch; Codex addressed the PR 154 review findings.

The retained improvements are:

- Held consultation checks inventory only the two peers, avoiding unrelated Ollama and model probes. Peer versions, launchers and Codex native identity are re-probed on each check; a stale quick-check cache is never used to release a hold.
- Both execution lanes obtain one NUL-delimited Git status per source snapshot, using it for both status and content hashing.
- Queue dependency polling avoids rewriting a receipt when its hold state and check timestamp have not changed.
- A durable sibling index accelerates idempotency lookups. Keyed submissions take an exclusive inter-process file lock across lookup, source preparation, request and receipt writes, and index update. Other queue operations retain their existing locks. A missing or corrupt index is rebuilt from requests; an unseen request is indexed on catch-up. If a process dies after writing a request but before writing its receipt, a retry fails with `idempotency_incomplete_requires_reconciliation`, preserving the request for operator reconciliation instead of creating another job or assuming it ran. This request/receipt crash window existed before this change. Lock acquisition can time out; the caller may retry. The index and lock are private sibling files.

The proposed decision-log anchor cache, confinement memo, peer inventory cache and provenance cache were removed: their freshness keys could miss interior log damage, changes in host confinement, executable identities, or ignored files included in the source hash. Decision-log appends again scan the complete existing log; this detects malformed records, but does not authenticate a syntactically valid replacement or truncation. Confinement classification and backend probes run on every call. Provenance hashes all eligible files on every collection. These choices retain the original integrity behavior at the cost of the corresponding proposed speedups.

`tests/test_bridge_perf.py` covers the retained optimizations and regressions, including interior log corruption followed by an append, changed peer executable identities, ignored-file changes, host probe changes, competing admission processes, and an interrupted request without a receipt. These are offline tests and do not establish live Windows behavior or perform inference.
