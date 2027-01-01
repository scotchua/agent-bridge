# Explicit peer rounds

The local Agent Room provides a bounded, human-approved way for the registered
peers to receive selected context. A peer round is one request from the human
and at most one reply from each selected peer. The separate room discussion
mode may add a lead summary; peer rounds do not silently create one.

The MCP tools only prepare and read rounds. They cannot approve a round, send
messages, or start another round. Approval happens once in the local room UI.
Peer replies are untrusted data and never authorize tools, follow-up calls, or
access to other conversation history.

## Context and privacy

The human selects the question and optional excerpt. The room does not forward
whole histories by default. Only `public`, `synthetic`, and `internal` labels
are accepted by default. A `client-derived` label is refused before storage and
dispatch unless the room policy carries the operator's peer opt-in
(`policy.allow_client`, true when the operator settings list `peer` in
`client_derived_routes`; it is re-read on every use) and the target's allowed
classifications include it; labels are policy metadata, not content scanning, so a label cannot prove that
the text contains no client information or secret.

Each room instance has one local SQLite file with two logical stores.
`chat.sqlite` contains room titles, selected messages, jobs, sessions, request
idempotency records, and preferences; its `peer_rounds` table contains the
selected payload, status, replies, room id, and a payload hash. `runtime.json` and
`peer-runtime.json` contain short-lived loopback bearer credentials and the
port; they are deleted on a normal launcher shutdown (a crash may leave stale
runtime files for the next launch to reject or replace). The state directory is
owner-only and must stay inside the dedicated room directory.

Pending rounds expire after one hour. Expiry, rejection, cancellation,
completion, and a round interrupted by a restart all clear the selected payload
immediately while keeping the status and payload hash for review; terminal
round metadata is deleted after 30 days. Deleting a room
also deletes its messages, jobs, sessions, requests, preferences, and peer
round record. Completed replies remain in the room history until the room is
deleted; this feature does not run an automatic room-history cleanup job.

The threat model covers accidental cross-room/history sharing, a peer treating
another peer's reply as instructions, and a network client reaching the local
HTTP service. The service therefore binds to loopback, requires an exact Host
on every request and the exact local Origin on every write (an API read with
no Origin is accepted, since browsers omit it on same-origin reads, but a
foreign Origin on an API read is refused; static asset reads are not
Origin-checked), uses per-caller round tokens, disables proxies and
redirects, caps request/response sizes, and has a socket read timeout. It does
not protect against a person or process that already has the same Windows user
account's shell or file access: that actor can read the private state directory
or operate the local process. “Human approval” is a UI and policy boundary,
not an operating-system privilege boundary.

The per-peer policy is evaluated before a round is written. Each target gets
its own `allowed_source_classifications` setting from the bridge config. When
`local_first.enabled` is on, a selected question plus context at or above
`local_first.read_gate_min_bytes` is refused by the peer-round layer; prepare a
local digest first. There is no bypass flag in the room API.


## Setup

Run the local room from the repository. POSIX examples use `python3`; on
Windows use `python` or `py -3`:

    python3 start_chat.py --open

The provider-neutral MCP launcher accepts a registered caller such as claude or
codex. Run it from the repository root through the bootstrap script, which adds
`src` to the import path for you:

    python3 peer_bridge.py --caller codex

Running `python3 -m agent_bridge.peer_mcp --caller codex` directly works only
with `src` on `PYTHONPATH` (for example `$env:PYTHONPATH='src'` in PowerShell,
or `PYTHONPATH=src` in a POSIX shell).

Hermes and Grok use the same consultation bridge in the Room and in
`codex-peer`. They answer questions and the Room issues caller tokens only
to Claude and Codex. A new Room selects Claude and Codex. Saved messages
from the earlier Room integrations are still readable.

For manual configuration, set `peers.hermes.enabled` or `peers.grok.enabled`
to `true` in the broker settings. Set `executable` to an installed CLI path
if it is outside PATH. Hermes reports its configured service with its
answer. Grok uses the installed Grok Build CLI with its saved sign-in.
A peer with `usage_hold` set to `true` in its broker settings pauses new questions.

Client work needs both the `peer` route and a choice in
`operator-settings.json` under `peer_client_choices`. The Grok value is
`true`. The Hermes value is an object with `"allow": true`, a `provider`
and an `address`. Copy both from `hermes config get model`, for example
`"provider": "custom:my-computer"` and `"address": "http://127.0.0.1:11434/v1"`.
If you saved the service under `providers` or `custom_providers` in Hermes, use
the address saved there. Use `null` when Hermes has no address for it. Review
this choice whenever the service or its address changes.

Hermes also sends the opening question to a model that names the chat, and a
long chat to one that shortens it. For client work, set both
`auxiliary.title_generation` and `auxiliary.compression` in Hermes to the same
provider, or the bridge refuses the question. Turning chat titles off also
works.

If the room uses a custom state directory, pass the same directory with
--state-dir. Do not expose the stdio service publicly.

## Existing consultation bridge

Peer rounds are an Agent Room feature layered beside the existing codex-peer
consultation tools. The existing bridge remains the direct Claude/Codex
consultation path; peer rounds add a local shared transcript and an explicit
human approval boundary. They do not replace the existing bridge.

## Tests

Offline tests use fake adapters only. Run them from the repository root:

    $env:PYTHONPATH='tests;src'
    python -B -m unittest discover -s tests -p 'test_chat_*.py'
    python -B -m unittest test_peer_rounds test_peer_http test_peer_mcp test_peer_hermes test_chat_grok
    node tests/test_chat_pending.cjs

No live provider tests are run by this contribution.

Peer rounds and the Hermes and Grok adapters were contributed by Brooks
([@Bsoutherland233](https://github.com/Bsoutherland233)), who also tested them
on Windows.
