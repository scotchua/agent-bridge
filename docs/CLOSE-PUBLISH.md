# Nightly close publisher

`src/agent_bridge/orchestration/close_publish.py` publishes one verified
nightly close into `task.json` for one task only,
`gemma-packet-product-baseline-20261016`. It writes only `task.json` and its
same-folder temporary `.task.json.<YYYYMMDD>.close-publish-tmp`. It never
writes the queue, stop files, native state, evidence or the ledger, and it
never allocates or runs inference.

## Canonical command

```
/usr/bin/env -i LANG=en_US.UTF-8 <gate python> -I -S -B <checkout>/src/agent_bridge/orchestration/close_publish.py publish --tasks-root <TR> --capacity-db <DB> --task gemma-packet-product-baseline-20261016 --revision <workload revision> --date <YYYY-MM-DD>
```

* `inspect` with the same flags runs the identical derivation and writes nothing.
* The gate admits only this literal form (`close_publish` or
  `close_publish_inspect`), only for the gate's own interpreter, publisher,
  task root and ledger, and only on the route that live-owns the task's claim
  at that revision. Other literal launches are denied (`close_publish_unresolved`).
  No other command's enforcement changes.
* Run as a file, the publisher loads its sibling `release_install.py` by
  absolute no-follow path. It refuses a non-isolated interpreter and any
  import path holding the current folder or its own folder.

## Deploy (once, then after any change to either file)

1. Land this change in the checkout the gate hook imports. The gate pins
   `close_publish.py` beside its own `release_install.py`.
2. Review both files at that commit and record their hashes:
   `shasum -a 256 src/agent_bridge/orchestration/close_publish.py src/agent_bridge/orchestration/release_install.py`
3. In the operator's own terminal (not one an agent can drive), copy both
   files unchanged to a root-owned folder and grant:

   ```
   sudo install -d -o root -g wheel -m 0755 /usr/local/libexec/agent-bridge-close-publish
   sudo install -o root -g wheel -m 0644 src/agent_bridge/orchestration/close_publish.py src/agent_bridge/orchestration/release_install.py /usr/local/libexec/agent-bridge-close-publish/
   shasum -a 256 /usr/local/libexec/agent-bridge-close-publish/*.py
   sudo <root-owned python3> -I -S -B /usr/local/libexec/agent-bridge-close-publish/close_publish.py grant --tasks-root <TR>
   sudo -k
   ```

   The hashes must equal step 2. `<root-owned python3>` must be root-owned
   and not agent-writable (check with `ls -l`). `<TR>` is the literal output
   of `python3 -c 'import os;print(os.path.realpath(os.path.expanduser("~/Claude/team-state/tasks")))'`
   run as the ordinary account.
4. The grant is a root-owned file in `/etc/agent-bridge/close-publish-grants/`.
   It binds the publisher version, the sha256 of both files, the task root
   and the one task. It covers every future date. Release-install approvals
   live in a different folder and are never read as this grant.
5. Changing either file's bytes voids the grant (`operator_approval_untrusted`
   or `operator_approval_unavailable`). Repeat steps 2 to 4 after review.
6. Revoke with `sudo rm` of the grant path printed by step 3.

## Each night, after the real run closes

The session that owns the task's claim on the ledger builds the literal
command and pastes the printed line unchanged (shell variables do not qualify
for the gate's exemption):

```
PY=<realpath of the gate hook interpreter>
"$PY" -I -S -B -c 'import shlex,sys;print(shlex.join(sys.argv[1:]))' /usr/bin/env -i LANG=en_US.UTF-8 "$PY" -I -S -B "<checkout>/src/agent_bridge/orchestration/close_publish.py" inspect --tasks-root "<TR>" --capacity-db "<DB>" --task gemma-packet-product-baseline-20261016 --revision "<REV>" --date "<D>"
```

Run the printed `inspect` line, expect `"status": "ready"`, then the same
line with `publish`. Output is one JSON line: `published`, `ready`,
`already_published`, or `{"status": "refused", "code": ...}` with exit 2.

## What one run verifies

Under the task's three locks (owner, queue, claim, in `release_install`'s
order), every input read twice and compared before the single atomic write:

* Live claim owner and stage, workload revision, ledger ownership.
* Assignment for `--date` D is pending (or already closed by this same
  evidence). No `STOP` or `SAFETY_STOP.json`.
* Every ref is absolute under `<TR>/<task>/nightly/`, reached component by
  component without following links, and hash-verified. Foreign roots,
  relative paths, `..`, empty segments, locks and the native database refuse.
* Outcome at `nightly/<mondd>-overnight-outcome-YYYYMMDD.json`: status, date,
  shift binding to the assignment, integer `backup_restorations`.
* Native `nightly/state/state.sqlite3`, read-only and target-shift only: D is
  the latest shift, its stored data equals `outcome.shift`, and no key's last
  `started`/`completed`/`uncertain`/`not_dispatched` status is `started`.
* Reservation (`id`, entire `original_shift`), proof (`shift` id string,
  `original_shift`, `reservation`, `checked_wall` after `wall_end`, zero open
  attempts, no stop files, idle lease and observations), activation (entire
  shift, reservation, plan), handoff ack (`clean_exit_requested`) and request.
* Each `proof.restorations` entry against its exact journal pause and resume
  records by path and hash, count equal to `backup_restorations`, the last
  resume equal to `outcome.last_restore`.
* Cleanup is `outcome.final_frozen_tail`: one dispatched batch ref whose file
  verifies and whose compact sorted JSON plus LF is exactly `nightly/queue.jsonl`.
* Next instruction at
  `nightly/coordination/<mondd>-preparation/next-preparation-after-close.json`.

Report and forecast pointers never move to an older date. The forecast
baseline and all other fields are preserved. A replay of the same close writes
nothing; different closed evidence refuses.

## Known limit

`current_<mondd>_runtime_outcome` carries no year. The same calendar day a
year later refuses with `previous_evidence_present` until that field naming
is decided.
