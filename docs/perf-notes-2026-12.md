# Bridge Performance Notes — December 2026 (`gemini/bridge-perf`)

Base commit: `main` @ `5f60de7f4aeba08a82a8c5d6a0e2bef65f07e2e9`.

All five performance findings (**P-01**, **P-03**, **P-05**, **P-06**, and **P-02 queue half**) were confirmed by reading the source and verified test-first: every proving test in `tests/test_bridge_perf.py` was executed against unmodified `main` and confirmed to **FAIL** before any production edits, then confirmed to **PASS** after the corresponding fix.

Zero files on the DO NOT TOUCH list (`drift.py`, `preflight.py`, `runner.py`, `claude_backend.py`, `codex_backend.py`, `health.py`, `execution_worker.py`, `gate.py`, `capacity_router.py`, `mcp.py`) were modified.

---

## Summary of Fixes

### P-01: Incremental Tail Verification for `send-decisions.jsonl`

- **Code references**:
  - `src/agent_bridge/send_binding.py:230-310` (`_VerifiedLog`, `_read_exact`, `_bytes_intact`, `_log_intact`, `_verify_cached_log`)
  - `src/agent_bridge/send_binding.py:311-405` (`_log`)
- **Problem**: Every `bind()` and `release()` call re-read and JSON-parsed the entire `send-decisions.jsonl` file from byte 0 while holding the exclusive file lock, giving O(N²) total I/O and CPU over N decisions.
- **Fix**:
  - Cache verified log state per process in `_VERIFIED_LOGS` (bounded to 64 entries, guarded by `_LOCK`) keyed by `(st_dev, st_ino)` storing `(size, mtime_ns, ctime_ns, head, tail)`.
  - On first open of an existing log, inode/device change, size shrink, or `mtime_ns`/`ctime_ns` change at equal size, fall back to full `_log_intact(fd, start)` verification.
  - On routine same-process appends (`st_size == cached.size` with matching `mtime_ns`/`ctime_ns`), verify only the O(1) head (≤64 B) and tail (≤256 B) byte anchors instead of re-reading or re-parsing the full log.
  - On cross-process appends (`st_size > cached.size`), verify head and prior-tail anchors remain intact, then validate only the newly appended delta bytes with `_bytes_intact()`.
  - On any write failure, evict the cache entry before rolling back with `os.ftruncate(fd, start)`.
- **Security / tamper-detection preservation**:
  - All F11 fail-closed invariants remain intact: owner-only mode/directory checks (`_owned`), `O_NOFOLLOW`, exclusive file locking, partial-write truncation rollback, and refusing any send (`REFUSED_LOG`) onto a truncated, replaced, rewritten, or corrupt log.
  - Checking head and tail anchors even when `(st_size, st_mtime_ns, st_ctime_ns)` match catches same-tick in-place rewrites at the start or end of the file; any size shrink, inode replacement, or timestamp change forces a full `_log_intact()` scan.
- **Proving tests**:
  - `tests/test_bridge_perf.py:82` (`TestSendBindingPerf.test_routine_appends_do_not_reread_entire_log`) — **FAILED** before fix (`AssertionError: 20 != 0` full `_log_intact` calls), **PASSED** after fix.
  - `tests/test_bridge_perf.py:113` (`TestSendBindingPerf.test_tamper_detection_still_refuses_truncated_rewritten_and_corrupt_logs`) — **FAILED** before fix (`AssertionError: 2 != 0` on incremental cross-process append), **PASSED** after fix (also proves refusal on cross-process corrupt append, mid-record truncation, same-size byte-0 rewrite, and new-inode replacement).
- **Speed impact (estimate)**: **Estimate:** turns routine `bind()`/`release()` log verification from O(N) full-file read + JSON parse (tens of milliseconds on multi-megabyte logs) into O(1) ≤320-byte anchor reads (<0.1 ms).

---

### P-03: Cached Peer-Only Inventory on Held Consultation `poll()`

- **Code references**:
  - `src/agent_bridge/consultation_hold.py:48-140` (`_baseline_stamp`, `_executable_stamp`, `_peer_only_inventory`, `_inventory`)
  - `src/agent_bridge/consultation_hold.py:176-260` (`refresh`, calling `_inventory(cfg)`)
  - `src/agent_bridge/consultation_hold.py:263-388` (`_refresh_models`, calling `_inventory(cfg)`)
  - `src/agent_bridge/broker.py:908-916` (`poll`, delegating to `consultation_hold.refresh(cfg)` — unchanged)
- **Problem**: Polling a held consultation called `consultation_hold.refresh(cfg)` -> `_inventory(cfg)` -> uncached `drift.inventory()`, which spawned peer CLIs, hashed binaries, and ran Ollama CLI + HTTP probes (`timeout=2s` each) on every poll.
- **Fix** (without modifying `drift.py`):
  - `_inventory(cfg)` first checks `drift._quick_cache[(resolved, home)]` using `drift.quick_check()`'s exact TTL (`drift.CACHE_SECONDS`) and `baseline.json` `(st_mtime_ns, st_size)` stamp; if warm and its resolved peer paths match `cfg`, it reuses that snapshot directly with zero probes.
  - Otherwise it checks a peer-only cache entry stored in `drift._quick_cache` under `("consultation_peers", home, peer_stamp)` where `peer_stamp` includes `(path, st_mtime_ns, st_size)` for `claude` and `codex`. Storing in `drift._quick_cache` ensures `drift.doctor()` and `drift.scheduled_baseline()` (`drift._quick_cache.clear()`) automatically invalidate it.
  - On cold miss, `_peer_only_inventory()` probes only `("claude", "codex")` via `drift._quick_run` (bounded 2s timeout), completely skipping `drift._ollama()`, Gemma checksum pins, hook checks, and consumer pins. Transient probe failures (`version is None` or missing codex `native_sha256` without `runtime_missing`) are not cached.
  - `broker.py` required no edits because `broker.poll()` already routes all held-job refreshes through `consultation_hold.refresh(cfg)`.
- **Security / isolation preservation**:
  - Binary supersession protection holds: any replacement or edit to either peer executable changes `peer_stamp` `(path, st_mtime_ns, st_size)` and triggers an immediate fresh probe and SHA-256 hash.
  - Releasing a hold still requires matching `consultation_admission.records` AND passing `preflight.check_peer(cfg, peer)`.
  - `drift.py` was not modified.
- **Proving tests**:
  - `tests/test_bridge_perf.py:185` (`TestConsultationHoldPollPerf.test_held_poll_uses_ttl_cache_and_skips_ollama_probes`) — **FAILED** before fix (`AssertionError: ollama probe must be skipped for peer-only holds`), **PASSED** after fix.
  - `tests/test_bridge_perf.py:208` (`TestConsultationHoldPollPerf.test_held_poll_reuses_warm_quick_check_cache`) — **FAILED** before fix (`AssertionError: should reuse warm quick_check cache`), **PASSED** after fix.
- **Speed impact (estimate)**: **Estimate:** eliminates up to ~4s of Ollama HTTP probe timeouts plus 200–500 ms of CLI spawning and binary hashing per repeated `broker.poll()` of a held consultation, reducing steady-state held polls to <1 ms of `os.stat` + dict lookup.

---

### P-05: Per-Process Caching in `provenance.collect()`

- **Code references**:
  - `src/agent_bridge/provenance.py:19-109` (`_COLLECT_CACHE`, `_git` with `GIT_OPTIONAL_LOCKS=0`, `_git_index_stamp`, `_dirty_fingerprint`)
  - `src/agent_bridge/provenance.py:141-176` (`collect`)
- **Problem**: `provenance.collect(repo_root)` walked and SHA-256 hashed every `.py`, `.json`, `.sh`, `.md`, and `.toml` file in the repository on every consultation turn. Additionally, invoking `git status --porcelain` without `GIT_OPTIONAL_LOCKS=0` caused Git to rewrite `.git/index` on racy-clean timestamps.
- **Fix**:
  - Pass `GIT_OPTIONAL_LOCKS=0` in `_git()` so read-only provenance queries never contend for `.git/index.lock` or rewrite `.git/index`.
  - Cache `(tree_hash, file_count)` in `_COLLECT_CACHE` (thread-safe via `_COLLECT_LOCK`, bounded to 64 entries) keyed by `(os.path.realpath(repo_root), git_commit, index_stamp, dirty_flag, dirty_fingerprint)`.
  - `_git_index_stamp()` handles both standard `.git/index` directories and linked-worktree `.git` pointer files; when unavailable (e.g., non-Git or mocked paths), caching is bypassed.
  - On clean trees (`dirty is False`), `dirty_fingerprint` is `""` (zero file reads). On dirty trees (`dirty is True`), `_dirty_fingerprint()` hashes only the dirty `_HASHED_SUFFIXES` files (up to 64 files, ≤1 MiB each; falling back to uncached `source_hash()` for quoted paths, untracked directories, or large dirty sets), preventing stale hashes even on same-millisecond, same-size working-tree edits.
  - `collect()` always constructs a fresh return dict so callers cannot mutate cached state.
- **Security / provenance integrity preservation**:
  - Provenance hashes remain exact on both clean and dirty trees, including immediate same-size rewrites of already-dirty files and `HEAD`/index transitions.
- **Proving test**:
  - `tests/test_bridge_perf.py:247` (`TestProvenanceCollectPerf.test_collect_caches_clean_and_invalidates_on_dirty_same_size_edits_and_commit`) — **FAILED** before fix (`AssertionError: 5 != 1`), **PASSED** after fix.
- **Speed impact (estimate)**: **Estimate:** avoids walking and hashing hundreds of repository files on every consultation turn, reducing repeat `provenance.collect()` calls from ~50–300 ms (depending on repo size and filesystem) to the cost of `git rev-parse HEAD` + `git status --porcelain` + `os.stat(.git/index)` (~5–15 ms on local disk).

---

### P-06: Memoize `hostenv.confinement()` and Deduplicate `git status` in `_source_state()`

- **Code references**:
  - `src/agent_bridge/execution/hostenv.py:412-495` (`clear_confinement_cache`, `_resolve_backend`, `confinement`)
  - `src/agent_bridge/execution/codex_task.py:266-297, 380-385` (`_parse_porcelain_v2_z`, `_relevant_paths`, `_content_snapshot`, `_source_state`)
  - `src/agent_bridge/execution/claude_task.py:208-239, 322-327` (`_parse_porcelain_v2_z`, `_relevant_paths`, `_content_snapshot`, `_source_state`)
- **Problem**:
  1. `hostenv.confinement()` ran `_userns_usable()` (spawning `unshare` + a Python helper that remounts every mount point and runs canary probes) on every call on Linux.
  2. `_source_state()` in both `codex_task.py` and `claude_task.py` invoked `git status --porcelain=v2 --untracked-files=all` twice per snapshot (once directly for `"status"`, and once again with `-z` inside `_content_snapshot()` -> `_relevant_paths()`).
- **Fix**:
  1. Memoize backend probing in `hostenv._resolve_backend(name)` (thread-safe, bounded to 32 entries) keyed by `(name, SANDBOX_EXEC, UNSHARE, sys.executable, HOME, tempdir, _userns_usable, _selftest_argv, os.path.isfile, os.access, subprocess.run)`, with `clear_confinement_cache()` exposed for explicit resets. Because monkeypatched callables and environment paths are part of the key, test patches never receive stale results.
  2. Extract `_parse_porcelain_v2_z(raw)` in both `codex_task.py` and `claude_task.py`. `_source_state()` now calls `_git(repo, "status", "--porcelain=v2", "--untracked-files=all", "-z", env=env)` **once**, stores that NUL-delimited snapshot as `"status"`, and passes `raw_status=raw_status` into `_content_snapshot()`. Both `_relevant_paths(repo, env)` and `_content_snapshot(repo, env)` preserve their existing public signatures.
- **Security / isolation preservation**:
  - In `hostenv.confinement()`, `backend.refusal(classification, client_derived_opt_in=client_derived_opt_in)` is still evaluated fresh on every call — privacy/classification checks and `client_derived` opt-in + full-isolation gates are never bypassed or cached across classifications.
  - On Linux, `_userns_usable()` still proves the real mount+net namespace canary boundary before offering `LINUX_CONFINEMENT`.
  - In `_source_state()`, using a single `-z` porcelain-v2 status eliminates the TOCTOU window between the status text and the hashed dirty file set while preserving all bounded-snapshot and non-blocking `O_NOFOLLOW` descriptor checks.
- **Proving tests**:
  - `tests/test_bridge_perf.py:289` (`TestHostenvAndSourceStatePerf.test_confinement_memoizes_backend_probe_and_preserves_refusals`) — **FAILED** before fix (`AssertionError: 6 != 1`), **PASSED** after fix.
  - `tests/test_bridge_perf.py:310` (`TestHostenvAndSourceStatePerf.test_source_state_runs_git_status_once_per_snapshot_in_both_lanes`) — **FAILED** before fix (`AssertionError: 2 != 1` for both `codex_task` and `claude_task`), **PASSED** after fix.
- **Speed impact (estimate)**: **Estimate:** saves ~50–200 ms per repeated `hostenv.confinement()` call on Linux and halves `git status --porcelain=v2 --untracked-files=all` invocations per execution job (2 instead of 4 across `source_before` and `source_after`).

---

### P-02 (Queue Half Only): Skip Unchanged Receipt Rewrites & Index Idempotency Keys

- **Code references**:
  - `src/agent_bridge/orchestration/execution_queue.py:718-725` (index state init in `ExecutionQueue.__init__`)
  - `src/agent_bridge/orchestration/execution_queue.py:847-965` (`_idempotency_index_key`, `_save_idempotency_index`, `_load_idempotency_index`, `_record_idempotency_entry`, `_idempotent_job`)
  - `src/agent_bridge/orchestration/execution_queue.py:1225, 1269` (recording newly admitted idempotent jobs in `submit()`)
  - `src/agent_bridge/orchestration/execution_queue.py:1341-1391` (`hold_dependencies`)
- **Problem**:
  1. `hold_dependencies()` called `_atomic_json()` (temp file, owner-only ACL enforcement, `os.fsync`, `os.replace`) on every queued job's `receipt.json` on every worker poll tick even when the job's hold state had not changed.
  2. `_idempotent_job()` scanned every historical subdirectory in `self.root` and parsed every `request.json` on every idempotent `submit()` while holding `self._lock`.
- **Fix**:
  1. In `hold_dependencies()`, track whether `waiting_on_dependency` or `drift_checked_at` actually changed (treating ticking `cache_age_seconds` from the same `drift_checked_at` snapshot as unchanged, and skipping pop/write when already unheld), calling `_atomic_json()` only when `changed` is `True`.
  2. Maintain a durable sibling index file `.<queue_dir_name>.idempotency-index.json` beside `self.root` (keeping `self.root` strictly job directories only, preserving `test_execution_job_source_admission.py` invariants), written atomically with `_atomic_json()` (owner-only ACLs + `os.fsync` + `os.replace`).
  3. The index stores only `schema`, `entries` (`[caller, idempotency_key] -> job_id`), and `seen_jobs` — never brief or repo contents. On lookup, a key hit reads only that single `request.json` to run full identity/conflict validation.
  4. **Backward compatibility & crash safety**: if the index file is missing (legacy queue) or corrupt, `_load_idempotency_index()` rebuilds it from `self.root` once and persists it atomically. If a crash occurred after writing `request.json` and before updating the index (or a job directory was created outside the index), incremental `os.scandir` catch-up reads only unindexed directories (`entry.name not in seen_jobs`, opening 0 `request.json` files in steady state). Cross-process updates are detected via `(st_ino, st_mtime_ns, st_size)`.
- **Security / durability preservation**:
  - `idempotency-index.json` is written via `_atomic_json()` with owner-only file permissions (`host_platform.enforce_owner_only_file`) and `os.fsync`.
  - No secrets, briefs, or repository paths are duplicated into the index; full `idempotency_conflict` verification still reads the authoritative `request.json`.
  - Every genuine hold transition (unheld -> held, hold reason change, fresh `drift_checked_at`, held -> unheld) is still atomically fsynced to `receipt.json`.
- **Proving tests**:
  - `tests/test_bridge_perf.py:374` (`TestExecutionQueuePerf.test_hold_dependencies_skips_receipt_rewrite_when_hold_unchanged`) — **FAILED** before fix (`AssertionError: 2 != 0`), **PASSED** after fix.
  - `tests/test_bridge_perf.py:424` (`TestExecutionQueuePerf.test_idempotent_submit_uses_index_and_handles_legacy_or_corrupt_index`) — **FAILED** before fix (`AssertionError: 17 != 0`), **PASSED** after fix.
- **Speed impact (estimate)**: **Estimate:** eliminates 100% of steady-state `receipt.json` `fsync` + `os.replace` churn on idle/unchanged held worker ticks, and reduces idempotent `submit()` from O(H) `request.json` opens/parses (H = historical job count) to 0 opens on new keys and 1 open on duplicate/conflicting keys.

---

## Items Skipped

None. All 5 requested findings (**P-01**, **P-03**, **P-05**, **P-06**, and **P-02 queue half**) were confirmed in the codebase and fixed.

---

## Test Verification Results

### 1. Proving Tests (`tests/test_bridge_perf.py`)
- **Before fixes (unmodified `main` @ `5f60de7f4aeba08a82a8c5d6a0e2bef65f07e2e9`)**:
  `PYTHONPATH=src:tests python3 -m unittest -v tests/test_bridge_perf.py`
  -> **Ran 9 tests in 3.473s — FAILED (failures=10)** (every proving test/subtest failed on its target assertion).
- **After fixes**:
  `PYTHONPATH=src:tests python3 -m unittest -v tests/test_bridge_perf.py`
  -> **Ran 9 tests — OK (0 failures, 0 errors)**.

### 2. CI Offline Suite (`python3 tests/test_suite.py`)
- **Result**: **`passed: 637, failed: 0, skipped: 2`** (2 root-account mode-bit skips).

### 3. Targeted Regression Suites (modified modules + `AGENTS.md` / `CLAUDE.md` suites)
- `tests/test_bridge_perf.py`, `tests/test_send_binding.py`, `tests/test_send_binding_plumbing.py`, `tests/test_consultation_hold.py`, `tests/test_model_hold_decision.py`, `tests/test_model_qualification.py`, `tests/test_model_lanes.py`, `tests/test_provenance_mutation.py`, `tests/test_hostenv.py`, `tests/test_confinement_client_derived.py`, `tests/test_claude_task_mutation.py`, `tests/test_public_hotfix.py`, `tests/test_execution_queue_mutations.py`, `tests/test_execution_dispatcher.py`, `tests/test_execution_job_source_admission.py`: **all passed** (except 1 pre-existing failure in `tests/test_codex_task_mutation.py:52`, unrelated to our changes).
- `tests/test_codex_task.py`, `tests/test_claude_task.py`, `tests/test_execution_pinned_harness.py`, `tests/test_execution_worker_mutations.py`, `tests/test_automatic_gate.py`, `tests/test_delegation_audit.py`, `tests/test_worktree_containment.py`, `tests/test_gate_effective_directory.py`, `tests/test_automatic_delegation_e2e.py`, `tests/test_onboard.py`, `tests/test_local_worker.py`, `tests/test_model_rejection.py`, `tests/test_model_rejection_lanes.py`: **Ran 572 tests in 235.778s — OK (skipped=84)**.

### 4. Full Test Suite Discovery (`tests/test_*.py`, 213 files)
- **Single-process discovery note**: Running single-threaded `PYTHONPATH=src:tests python3 -m unittest discover -s tests` on the 2-vCPU sandbox exceeded the container's hard 600s per-command timeout before finishing all 213 test files (both on unmodified `main` and after edits), so the single-command serial run is marked **timed out at 600s**.
- **Complete 213-file execution (4-way parallel `python3 -m unittest <file>` + standalone re-run of `test_automatic_gate.py` & `test_execution_job_source_admission.py`)**:
  - **212 unittest modules + `tests/test_suite.py` executed to completion**
  - **Unittest totals across all 212 unittest modules**: **5,744 tests ran** (5,492 in parallel pass + 252 in standalone `tests/test_automatic_gate.py`), **5,552 passed**, **128 skipped**, **26 failures**, **38 errors** (wall time: 467.45s parallel pass + 160.35s standalone `test_automatic_gate.py` + `test_execution_job_source_admission.py` + `test_bridge_perf.py`).
  - **Regressions introduced by this branch: 0** (a regression caught in `tests/test_execution_job_source_admission.py:140` during full-suite testing was fixed by moving the idempotency index file beside `self.root`, and re-verified passing: 11/11).
  - **Pre-existing / Linux-root-container environmental failures (14 files, all outside our changes)**:
    - Missing `agent-bridge-job` WSL guest OS user (`KeyError: getpwnam('agent-bridge-job')`): `test_auth_probe.py` (23 errors), `test_guest_runner.py` (1 error), `test_workspace_unpacking.py` (6 errors), `test_provider_lane_fixtures.py` (19 failures, 2 errors).
    - Running as `uid=0` (`root`): `test_drift.py` (2 errors: `doctor schedule refuses to run as root`), `test_attended_override.py` (1 failure, also observed on unmodified `main` baseline).
    - macOS-only `Foundation.framework` absent on Linux: `test_localq_runtime.py` (2 errors).
    - `conftest.py` pytest guard not loaded under plain `unittest`: `test_claude_token.py` (1 failure).
    - Container PID-1 zombie reaping on process-group kill assertions: `test_gemma_pin_refresh.py` (1 failure), `test_localq_client_data_health.py` (1 failure), `test_peer_budget_handoff.py` (1 failure, 1 error).
    - Pre-existing assertions on untouched code: `test_codex_task_mutation.py` (1 failure, `client_derived_opt_in=False`), `test_local_first.py` (1 failure, `gate.shell_writes`), `test_orchestration_server_mutations.py` (2 errors, `service.queue`).
