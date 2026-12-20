# Shared rulebook

A rulebook holds editable team guidance in a common directory. Its manifest records the version and SHA-256 of each file. The three always-load files are TEAM-POLICY.md, MODEL-AND-EFFORT.md and FOLLOW-THROUGH.md. RECORDS.md and COMMUNICATION.md hold optional guidance. The adapters directory contains startup pointers for each provider, and reference/manifest.json records the file inventory.

Create a starter with `python3 setup_bridge.py rulebook init PATH`. The command refuses to overwrite existing starter files; pass `--force` to replace them. Review and edit the placeholders before using them. Update each file's Version line as appropriate, then run `python3 setup_bridge.py rulebook manifest PATH` to refresh the manifest. The manifest command does not choose version numbers for you.

Run `python3 setup_bridge.py rulebook check PATH` to check pointers, versions, hashes, rule IDs and repeated wording. By default it checks the starter adapters as pointers. To check installed pointers, supply `--pointer PROVIDER=PATH` once for each provider. A failure produces a nonzero exit status. Add `--memory-dir PATH` to check a registered migration map against feedback memories. Without a memory directory, the result is NO EVIDENCE. Use `--proposed` to warn instead of failing on proposed shared-rule migrations. The deterministic checker cannot tell whether differently worded rules have the same meaning.

Record the files read at startup with `python3 setup_bridge.py rulebook receipt PATH --provider PROVIDER --runtime LABEL`. Receipts are stored under the bridge state directory and are private to the current user. Use `--receipt-dir PATH` to select another receipt directory for recording or checking. A receipt is evidence of the files reported by the command, not proof that an assistant followed their contents. If no receipts exist, the checker reports NO EVIDENCE.

## Consultation and dispatch

Set `rulebook.path` in the broker configuration to the directory containing the rulebook. With the path unset, the provider receives exactly the same bytes as before. For example, this local configuration selects two files in order.

```json
{
  "rulebook": {
    "path": "/path/to/rulebook",
    "brief_files": ["TEAM-POLICY.md", "FOLLOW-THROUGH.md"],
    "max_brief_bytes": 24000
  }
}
```

Omit `brief_files` to use the manifest's always-load list. The default limit of 24,000 UTF-8 bytes includes headings and markers. If the section exceeds the limit, the bridge attaches nothing and records `oversized`.

After clearance, consultation starts and continuations receive a separate **Team rules** section between `[BEGIN RULES]` and `[END RULES]` before the cleared prompt. For queued execution and review, the worker takes a snapshot after admission checks. The harness verifies the snapshot against the admitted brief and places the rules before the task or review instructions. The original brief, its hash and the clearance files stay unchanged. An execution job that continues across multiple rounds gets the section with its initial brief. A new dispatch checks the files again.

The bridge checks every manifest file against its SHA-256 and scans the files for sensitive identifiers, including files omitted from the brief. It reuses scan results in the same process only for the same manifest version and file hashes. A finding, missing file, unreadable file or hash mismatch leaves the rules out and the job proceeds. The scan records finding classes only. Review your guidance before sharing it because the detector cannot recognize every kind of private information.

Look under `rulebook` in consultation `provenance.json` or the queue job's `receipt.json`. The record includes `rulebook_status`, `manifest_version`, `file_hashes`, `scan_cache_key`, `scan_result`, and `byte_length`. Consultation records use `attached`; the queue uses `offered`, and the harness records `attached` when it consumes the section. A clean scan has an empty list of findings. A skipped scan has a null result. On success the hashes identify the included files.

## Doctor

`python3 setup_bridge.py doctor` prints one rulebook line. It reports `unset`, `ok` with the manifest version, `flagged (scan_flagged)`, or `broken` with a reason. For a flag, remove sensitive identifiers. For a broken rulebook, check the path, permissions and file contents. After reviewing intended edits, refresh the manifest and run doctor again.

## Daily check

To run a daily check, schedule the command with your usual scheduler. For example, a crontab entry can run it at 8:00 each morning, using absolute paths for both the Python interpreter and bridge checkout:

```cron
0 8 * * * /path/to/python3 /path/to/agent-bridge/setup_bridge.py rulebook check /path/to/rulebook >> /path/to/rulebook-check.log 2>&1
```

Choose a log location accessible to the account running the check. This example does not install a schedule.
