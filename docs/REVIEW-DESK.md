# Review Desk

Use Review Desk to write and check a draft. Type a request and the desk shows
who will write and who will review. The reviewer gets one pass. If it has
notes, the writer revises once and says what it did with each note. You can edit
the draft as you read it. Approve marks it done on your desk. Nothing is sent
or published when you approve.

## Open or close the desk

In the Agent Bridge folder, run:

```sh
python3 start_chat.py --desk --open
```

Use `python` on Windows. The browser opens the desk. You can still get to your
chats from the **Agent Room** link. To turn the desk off, stop the launcher
with Ctrl+C and run `python3 start_chat.py --no-desk --open`. Your desk data
stays on disk. The launcher remembers your choice the next time.

## What goes to a tool

Use **See what will be sent** to read the first request. The first time you
send work from My work, the desk asks you to agree to send it to the named
tools and shows their companies. The review needs the request and draft.
The revision needs those and the notes. The item shows the text sent for
each step. The desk uses a tool when Agent Bridge is set up, you allow
sharing with that tool, and it runs and is signed in. Updating Claude or
Codex doesn't stop it, unless you set up Agent Bridge by hand and fixed the
versions it may use.

The desk can't tell if you typed client or private information. Check **Keep
private** on an item, or mark all of **My work** private at the top of the
page, to block sends. Nothing in **Unsorted** can go to a tool. Read the
final draft yourself. The writer's last changes have not been reviewed.

## Add a draft from a scheduled job

Have your job call the Agent Bridge tool `add_to_desk` with `title`, `draft`,
`job` (the job's name), and `item_id` (an ID the job uses for the same draft
every time). It can also give an HTTP or HTTPS `link` back to its source.
The desk must be on, and the page can be closed. New sources go to Unsorted.
Use **Move to My work** to put the item and future drafts from its job there.
The desk waits for you to click **Get a review**. If a new version arrives,
you can compare it with your draft and choose which to keep.

## Where the data is

The chat state folder is `~/.agent-bridge/chat` by default. `desk.json` saves
your on or off choice. `desk.sqlite` keeps requests, drafts, notes, exact
prompts and decisions. Chat history stays in `chat.sqlite`. The bridge also
keeps its own records of tool calls. Anyone signed in as you can read these
files. Scheduled jobs use the default chat state folder.

## What has been tested

The desk has been run with real Claude and Codex on a Mac with Apple silicon,
and on Windows 11 for Arm in a virtual machine. It has not been tested on a
computer with an Intel or AMD processor.
