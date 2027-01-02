# Local-first settings

## Consultation accountability

In the broker config, `local_first.enabled` is off by default. When enabled,
a peer start or continue prompt at or above `read_gate_min_bytes` (default
8,000 UTF-8 bytes) requires a `local_first` declaration. Supply either
`{"digest_receipt_id": "..."}` from a successful `work_route_local` intake
decision or a `bypass` reason of `needs_judgment`, `not_mechanical`, or
`local_unavailable`. The broker verifies the receipt in the intake database
under the configured absolute `local_queue_root`. A receipt can be used once
and must be within `receipt_max_age_seconds` (default 900).

The declaration records how the consultation was prepared. Source
classification and the operator's client-data policy govern what can be sent.
`agent-bridge-admin local-first` counts declarations by peer and reason.
[Peer rounds](PEER-ROUNDS.md#context-and-privacy) also apply the prompt limit.

## Certified extraction and classification

In the routing policy, `local_first.enabled` authorizes certified file
intake for repositories that set `mechanical_ok`, allow the local route,
and select files through `extract_globs` or `classify_globs`. Both glob
lists default to empty. The pilot excludes client-derived input, and
the backend must explicitly enable the task.

`extract_document_separator` is optional and matches one exact full line.
With no separator, one file is one document. The adapter makes one
delegate call per document and preserves zero or multiple candidates.
Occurrence spans record where text appears. Review the full source to
verify correctness.
