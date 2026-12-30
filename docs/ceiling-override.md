# Ceiling override

`ceiling-override` lets the operator turn agent-bridge's usage ceiling from a
refusal into a warning for one provider (`codex`, `claude`, or `gemini`) for a
limited time.

## What it does

- Temporarily overrides the capacity feed's usage ceiling for one provider, from
  0.5 to 24 hours (default 2 hours).
- Auto-expires: the ceiling returns **10 minutes before the stated end** at the
  moment of the next dispatch decision, including after sleep and after `clear`,
  without waiting for a capacity-feed pass. It lasts at most 24 hours.
- While an override is active, the suspended over-ceiling window is recorded in
  the router database; once the override expires or is cleared, dispatch
  enforces the ceiling immediately and the feeder restores the refusal row until
  the original usage window resets (even if snapshots are stale or missing).
- Logs every `set` and `clear` to a root-owned audit log
  (`/Library/Application Support/agent-bridge/ceiling-overrides/audit.log`) and
  kicks the capacity feed to refresh ledger state.
- Paid fallback stays off.

## A simpler way for most people

`./bin/agent-bridge-admin approve-limit codex` raises the limit for one service to
100% with one typed yes and no administrator password. It starts at the
next usage check that has a current reading, usually within 10 minutes, and
lasts until about 10 minutes before the usage resets. If a check
runs late, for example after the computer slept, your limit returns with that
check. The service still stops at 100%.
The tradeoff is where the yes is kept: in
the router database, which belongs to your user, so a program running as you
could write one. Use `ceiling-override` if you want the stronger lock.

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
