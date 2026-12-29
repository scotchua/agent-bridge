# Review Desk

Review Desk brings requests and drafts together so you can review them in one
place. Use **Agent Room** in the menu to get back to your chats.

## Open or close the desk

In the Agent Bridge folder, run:

```sh
python3 start_chat.py --desk --open
```

Use `python` on Windows. To turn the desk off, stop the launcher with Ctrl+C
and run `python3 start_chat.py --no-desk --open`. Your desk data stays on disk.
The launcher remembers your choice the next time.

## Ask the team

On **Home**, type what you're working on. The desk suggests a workspace and
shows who will write and who will review. You can pick the workspace and lead
yourself. Gemini is available if you've enabled it in Agent Bridge. Select a
tool under **Your team** to check its status and see what to do if it isn't
ready.

Use **See what will be sent** to read the first request. The first time you send
work from a workspace, the desk asks you to agree to send it to the named tools
and shows their companies. Reviewers receive the request and draft. If they
leave notes, the writer gets one chance to revise using those notes. On the
item, you can read the notes, see the text sent for each step, and edit the
draft. The writer's last changes haven't been reviewed, so read the final draft
yourself before using it.

The desk can't recognize client or private information. Use **Keep private**
on an item or mark a workspace private in **Edit workspace** to block sends.
Items in **Unsorted** stay on the desk until you move them.

Updating Claude, Codex or Gemini doesn't stop the desk from using it, unless
you set up Agent Bridge by hand and fixed the versions it may use.

## Organize your work

Make workspaces such as **Newsletter** or **Client work** from **Add a
workspace**. Give each one a color and add words or phrases that should pick
it automatically. Mark a workspace as a backlog to keep its active items off
Home. Removing a workspace moves its items and sources to **Unsorted**.

Open an item from a list to work on it. **Approve** moves it to **Done** on
the desk. **Not needed** moves it to **Passed**. To come back to an item
tomorrow, next Monday, or on a date you choose, use **Later**. **Bring back**
returns it early. Use **Move to a workspace** to change where it belongs.
For incoming drafts, new drafts from the same source will go there too.

## See what's working

**Working now** shows requests the desk is working on. Choose **Show my
sessions** to also see recent Claude and Codex sessions on this computer.
The desk reads session names and status. Nothing is sent to an AI. Use
**Hide my sessions** to turn this off. Cloud sessions don't show. Gemini shows only
work it does through Agent Bridge.

## Bring drafts to the desk

- From a chat, say “add this to my desk.” Move the first draft out of
  **Unsorted** to choose where future drafts from that source should go.
- From **Add to desk**, paste a draft or choose a Markdown or text file.
  Give it a title and choose a workspace.
- Under **Sources and connections**, use **Make a drafts folder for me**
  or **Use another folder**. The desk reads Markdown and text files at the top
  level. New versions appear on the same item for you to compare. Removing a
  folder from the desk keeps the drafts already there.

**Sources and connections** shows when each source last added an item. You
can change its workspace or turn it off. Add links there to open them from
Home.

To send a draft from a scheduled job, call the Agent Bridge tool `add_to_desk`
with `title`, `draft`, `job` (the job's name), and `item_id` (the same ID for
new versions of a draft). You can include an HTTP or HTTPS `link` to the
source. The desk must be on. You can close the page while the job runs.

## Where the data is

The chat state folder is `~/.agent-bridge/chat` by default. `desk.json` saves
your on or off choice. `desk.sqlite` keeps requests, drafts, notes, exact
prompts, decisions and desk settings. Chat history stays in `chat.sqlite`.
The bridge also keeps its own records of tool calls. Anyone signed in as you
can read these files. Scheduled jobs use the default chat state folder.

## What has been tested

The desk has been run with real Claude, Codex and Gemini on a Mac with Apple
silicon, and with Claude and Codex on Windows 11 for Arm in a virtual machine.
Gemini has not been tested with the desk on Windows. The desk has not been
tested on a computer with an Intel or AMD processor.
