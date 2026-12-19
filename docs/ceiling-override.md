# Ceiling override

`ceiling-override` lets the operator turn agent-bridge's usage ceiling from a
refusal into a warning for one provider (`codex`, `claude`, or `gemini`) for a
limited time.

## What it does

- Temporarily overrides the capacity feed's usage ceiling for one provider, from
  0.5 to 24 hours (default 2 hours).
- Auto-expires: the ceiling returns **10 minutes before the stated end** (one
  feed interval early) so it is back on time even if a feed pass runs late. It
  lasts at most 24 hours.
- If the override expires or is cleared while snapshots are stale or missing,
  the feeder automatically restores the suspended refusal until the original
  usage window resets.
- Logs every `set` and `clear` to a root-owned audit log
  (`/Library/Application Support/agent-bridge/ceiling-overrides/audit.log`) and
  kicks the capacity feed so the change applies right away.
- Paid fallback stays off.

## What it does and does not protect

- **Protected:** agents run as your macOS user without a password or TTY, so
  they cannot run `sudo`, cannot write to the root-owned override directory, and
  cannot edit the installed root-owned command (which uses isolated Python
  `-I` and imports nothing from this repository).
- **Not protected:** the capacity feed, its snapshot files, and the router
  SQLite database are user-owned files, so a user-level process could still
  tamper with the feed or database directly. This guards the override switch,
  not the whole capacity system.

## One-time install

The repository copy is writable by your user, and so by any agent. So the
install copies it as root into a root-only staging file first, checks that
copy against the reviewed SHA-256, and only then makes it the live command.
Take `REVIEWED_SHA256` from the reviewer in chat, not from this file.

```sh
sudo sh -c 'set -eu; D="/Library/Application Support/agent-bridge"; B="$D/bin"; for p in "$D" "$B"; do if [ -L "$p" ]; then echo "refusing: $p is a link"; exit 1; fi; done; mkdir -p "$B"; chown root:wheel "$D" "$B"; chmod 755 "$D" "$B"; install -o root -g wheel -m 600 "$1" "$B/.ceiling-override.new"; echo "$2  $B/.ceiling-override.new" | shasum -a 256 -c - || { rm -f "$B/.ceiling-override.new"; exit 1; }; chmod 755 "$B/.ceiling-override.new"; mv -f "$B/.ceiling-override.new" "$B/ceiling-override"; echo installed' sh "$HOME/Claude/agent-bridge/tools/ceiling-override" REVIEWED_SHA256
```

Run the same command again after any reviewed change to the tool.

## Usage

```sh
sudo "/Library/Application Support/agent-bridge/bin/ceiling-override" set codex --hours 2
sudo "/Library/Application Support/agent-bridge/bin/ceiling-override" clear codex
"/Library/Application Support/agent-bridge/bin/ceiling-override" status
```
