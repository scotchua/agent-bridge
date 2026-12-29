# agent-bridge

## Installing or updating it for someone

If someone gives you this project's link and asks you to install, set up or
update it, do these steps on their computer. You do the download and open
setup. They answer its questions and sign in.

**In Codex, or any assistant whose commands run in a sandbox:** run steps 1 and 2
outside the sandbox. Inside it the download is blocked and setup can't save
anything. Ask for permission on each command (in Codex,
`sandbox_permissions: "require_escalated"`) and say in plain words what it does.

If Codex isn't allowed to ask for that permission, don't hand them commands to
run. Stop and tell them only this:

> I need your OK to install this. Type `/permissions`, choose **Ask for
> approval**, then say "try again".

If they say no to a command, `/permissions` doesn't offer that choice, or
another assistant can't ask, don't work around it. Point them to "Start setup
yourself instead" in [README.md](README.md).

Use the commands below as written.

1. Download it to their home folder. If `agent-bridge-main` is already there,
   this updates it, so ask first: "May I replace the program files in your
   agent-bridge-main folder with the newest version? Your settings stay. Changes
   you made to those files don't."

   Mac or Linux, in Bash or Zsh:

   ```
   cd && f=$(mktemp) && curl -fsSLo "$f" https://github.com/scotchua/agent-bridge/archive/refs/heads/main.tar.gz && tar xzf "$f" && rm "$f"
   ```

   Windows, in PowerShell:

   ```
   $ok = $false; $f = (New-TemporaryFile).FullName; curl.exe -fsSLo $f https://github.com/scotchua/agent-bridge/archive/refs/heads/main.tar.gz; if ($?) { & "$env:SystemRoot\System32\tar.exe" -xzf $f -C $HOME; $ok = $? }; Remove-Item $f; if ($ok) { "Downloaded" } else { "The download failed" }
   ```

   If it fails, an earlier copy may be only partly updated. Help fix the cause,
   often the internet or a full disk, and run the same line again.

2. Only if step 1 worked, open setup in its own window.

   Mac: `open "$HOME/agent-bridge-main/Set up Agent Bridge.command"`

   Windows: `Start-Process "$HOME\agent-bridge-main\Set up Agent Bridge.cmd"`

   Linux: you can't open it for them. Ask them to run this in a terminal:
   `sh "$HOME/agent-bridge-main/Set up Agent Bridge.command"`

3. Tell them where setup is running, and to answer its questions there.
   Don't run setup inside this chat, answer its questions for them, sign in for
   them, or ask for a password or code. One question is whether to share client
   data. It is their decision: if they ask, say it would go to the companies they
   connected, through their own accounts, and let them answer.
4. If setup stops, ask what message it shows, and tell them to leave out any
   sign-in link or code. Help fix that, and open the same file again. It
   continues where it left off. If it says Agent Bridge is already set up another
   way, setup left their settings and connections alone: tell them so, and leave
   them that way. The Claude Code plugin updates from `/plugin`. For a manual
   setup, see [INSTALL.md](INSTALL.md).
5. When setup says Done, ask them to quit and reopen the apps it names, then try
   it in a new chat: "Ask Codex what 6 times 7 is" in Claude, or "Ask Claude
   what 6 times 7 is" in Codex. It is working when the other one's answer comes
   back.

If they later want to change what may be shared, client data included, open setup
again as in step 2. They answer no to keeping the earlier choice, then choose.
Don't change that setting for them.

Use [the manual setup](docs/SETUP-WITH-AN-AGENT.md) only if they ask to choose
each setting themselves.

## Working on the code

Orchestration-specific rules (gate, autoroute, autodecide, audit): see
[src/agent_bridge/orchestration/CLAUDE.md](src/agent_bridge/orchestration/CLAUDE.md).
Execution-specific rules (hostenv, execution lanes): see
[src/agent_bridge/execution/CLAUDE.md](src/agent_bridge/execution/CLAUDE.md).

For code changes: preserve existing work, use standard-library Python 3.11+
and portable paths, and exercise tests/test_onboard.py and
tests/test_local_worker.py plus the existing offline suite when relevant.
Do not change the current user's actual assistant configuration while
testing; use an isolated temporary home. No real inference is needed for
offline tests.
