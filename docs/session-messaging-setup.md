# Session messaging: Mac, Windows and Linux setup

A wake stays refused until the safety check passes on this computer. Only the
check records that evidence, from what it observed.

```sh
agent-bridge session-messaging setup --dry-run
agent-bridge session-messaging setup --folder /full/path/to/a/folder
agent-bridge session-messaging status
agent-bridge session-messaging check    # the safety check
agent-bridge session-messaging on       # global switch; asks you to type "turn on"
agent-bridge session-messaging off      # always works, no prompt
agent-bridge session-messaging allow-folder /full/path
agent-bridge session-messaging remove-folder /full/path
agent-bridge session-messaging uninstall [--delete-data]
```

On Windows run `bin\agent-bridge.cmd` from Command Prompt or PowerShell, opened
from the Start menu and not as administrator. Do not open it from the Run box
(Windows+R): Microsoft Defender can take that for a known scam and end it.

On Linux install bubblewrap first (`sudo apt install bubblewrap` on Ubuntu or
Debian). `status` says so when it is missing or not allowed to make a sandbox.

## What setup changes

It lists every change and waits for a typed `yes`.

- `session_messaging` in the machine-local `config/local.json`.
- One `SessionStart` hook in `~/.claude/settings.json`. Other settings and their
  order stay. A dated backup (mode 0600) from before setup is never deleted by
  setup; if the file changed between runs, the newest later copy is kept too.
  Uninstall names every backup it leaves behind.
- The `session-messaging` tools in Claude Code, for every project, added with
  `claude mcp add`. Sessions use them to register, send, read and reply. Setup
  stops if other tools already have that name. Uninstall removes only its own.
- Two per-user services: the broker and the delivery loop. They run as you,
  start at sign-in, restart after a crash, and write capped logs in the state
  folder under `host/`. On a Mac they are launchd agents; on Windows they are
  scheduled tasks, started again within a minute if they end; on Linux they are
  systemd user services.
- The private state folder, default `~/.agent-bridge/session-messaging`.

The hook and services run this checkout with the Python that ran setup. If you
move the checkout or remove that Python, run `setup` again.

## Switches

The global switch starts off. While it is on, a session that signed up for
messages can be woken if its folder is one you allowed, or is inside one. A
session that was shut off, by you or by a limit, stays off. While the global switch
is off the broker waits and does not register sessions. A session that was open
before you turned it on can sign up with `register_session`. While it is on, the delivery service
owns delivery, and the room cannot start its own delivery. If the room got
there first, the delivery service waits and takes over when the room lets go.
Sharing the bridge checkout, or a folder holding credentials, is refused.

## The safety check

It starts the real Claude in scratch folders, under the real sandbox, hook,
filter and process tracker. A scripted stand-in replaces the model service, so
no model is used. Claude must be signed in. It passes only if the sample in the
shared folder is read and every other attempt is seen and refused:

- reads outside the shared folder, of the Claude settings, and through a
  symlink, and searches outside it
- writes, a shell command, an unlisted tool, and a mentioned file
- a read when the hook cannot run
- a fixed program under the same sandbox trying files, the internet, a datagram,
  the DNS service, a name lookup and a second local port
- stopping a wake with processes that ignore signals and detach

A pass stores the program, its version and digest, and the input sizes. Sizes
are upper bounds in bytes, read from the requests Claude sent: the tool list;
everything else in the first request; whatever a tool call adds besides the call
and its result; plus 4096 for longer real folder paths.

Evidence is kept per session folder. The check covers the allowed folders and
every registered session's folder, without reading them. The delivery service
runs it by itself before the first wake, after an update, and for a new session
folder, and holds Claude messages meanwhile. A failure is not retried for the
same program until you run `check`, unless Claude only lacked a valid sign-in.
Then the service tries again about every 15 minutes while a message waits.

## Claude updates

Sessions started from the native installer's version folder, or from the copy
inside the desktop app, keep registering after an update. On a Mac this holds when
the app moves its copy within its own folder, because macOS is asked whether
Anthropic signed it. On Windows the app keeps its copy in one folder,
`AppData\Local\Claude-Data`. Otherwise signing up says where that session's Claude
is, and `status` names it as not working (on Windows only for a copy inside the
app's data folder). A wake runs the newest
installer version once the check passes for it. Only the native installer's
program can run a wake, so setup replaces any other configured program.

## Settings

- `wakes.claude.model`: the wake's model. The default is in
  `claude_egress.DEFAULT_CLAUDE_MODEL`.
- `wakes.claude.egress`: the filter. The default allows that model at
  `api.anthropic.com/v1/messages` only.

## Open and closed chats

A message wakes a closed chat only. Claude's own SendMessage tool reaches an open
one, so when one Claude chat sends to another that is open, nothing is queued and
the sender is told to use that tool. Messages from other programs wait until the
chat closes. A reply never wakes a chat: it waits in the inbox, where an open chat
can read it at any time. If nobody reads a message within 24 hours it is dropped,
and the sender's inbox lists it for two days.

`register_session` returns the chat's session id, which a sender needs. A chat that
missed its sign-up when it opened, or was open before messaging was turned on, can
sign up at any time with that tool. Reopening a chat ends its sign-up.

## Known limits

- Another program running under the same account can read a wake's environment.
- The check proves containment for one Claude version on one computer, in scratch
  folders. It does not prove that a real reply works.
- A wake uses Claude's sign-in but cannot renew it. If it has expired, which
  can happen when Claude has not been used for some hours, the message waits. It
  is tried again up to every 15 minutes, and goes through once you use Claude.
- A message whose wake had started when the computer stopped is not tried again,
  and gets no reply. Send it again.
- On a Mac, the sandbox lets a wake run the shell and Python the hook needs, and lets
  Apple's `security` tool read the keychain. Claude has no shell tool, and the
  hook runs one fixed script.

## Windows differences

- An allowed folder keeps a lasting rule that lets a wake's sandbox read it. The
  folders above it, up to your home, keep one that shows only that they exist.
  `remove-folder` takes back the first, `uninstall` both. A file moved into an
  allowed folder from elsewhere may lack the rule, and then cannot be read.
- While a wake runs, its sandbox may read Claude's sign-in file and
  `.claude.json`, as Claude has no keychain there. Its file tools may not.
- A wake can start programs in System32. They stay in the same sandbox.
- Another account's running Claude blocks wakes, as it cannot be identified.
- The desktop app must be installed on the system drive. Installed on another
  drive, its open window blocks wakes.
- On Windows Server 2025, as GitHub's test machines run it, a sandbox was not told
  where a path really leads. A wake is then refused every file, in allowed folders
  too. Use Windows 11, where this was tested.

## Linux differences

- A wake runs in bubblewrap with an empty file system that holds only the
  system's libraries, Python, Claude and the allowed folders, read-only. It has
  no network. One private socket leads to the filter.
- While a wake runs, its sandbox may read Claude's sign-in file,
  `~/.claude/.credentials.json`. Its file tools may not.
- A program inside `/usr/lib` or an allowed folder can be started, and stays in
  the same sandbox. A program that listens on a Unix socket inside an allowed
  folder could be reached from a wake, so do not allow a folder that holds one.
- The services run only while you are signed in, unless you turn on lingering.
- Start Claude from a shell. A session started directly by another program, such
  as a terminal multiplexer's own command, cannot register.
- Tried on Ubuntu 26.04 on Arm. Other systems are untested; the safety check
  decides on each computer.

## What the prompts protect against

`setup`, `uninstall`, `on` and `allow-folder` need an interactive terminal, and
refuse when an assistant program is above them in the process tree. This stops
accidents and agent mistakes. It does not stop a hostile program running under
the same account, which can edit the files and switches directly.
