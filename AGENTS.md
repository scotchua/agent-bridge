# agent-bridge

## Installing or updating it for someone

If someone gives you this project's link and asks you to install, set up or
update it, do these steps on their computer. You do the download and open
setup. They answer its questions and sign in.

If your commands run in a sandbox, as Codex's do, run steps 1 and 2 outside it.
Inside it the download is blocked, and a setup window you open can't save
anything. Ask for that permission on each command (in Codex,
`sandbox_permissions: "require_escalated"`) and say in plain words what it does.
If Codex won't let you ask, tell the person to type `/permissions`, choose **Ask
for approval** and say "try again". If they say no, don't work around it. Point
them to "Start setup yourself instead" in [README.md](README.md).

1. Download it to their home folder. The same step updates an earlier copy and
   keeps its settings. If they have edited the program's own files in
   `agent-bridge-main`, ask first: the update replaces those edits.

   Mac or Linux:

   ```
   cd && f=$(mktemp) && curl -fsSLo "$f" https://github.com/scotchua/agent-bridge/archive/refs/heads/main.tar.gz && tar xzf "$f" && rm "$f"
   ```

   Windows, in PowerShell:

   ```
   $f = (New-TemporaryFile).FullName; curl.exe -fsSLo $f https://github.com/scotchua/agent-bridge/archive/refs/heads/main.tar.gz; if ($LASTEXITCODE -eq 0) { & "$env:SystemRoot\System32\tar.exe" -xzf $f -C $HOME }; if ($LASTEXITCODE -eq 0) { "Downloaded" } else { "The download failed" }; Remove-Item $f
   ```

2. Only if step 1 worked, open setup in its own window.

   Mac: `open "$HOME/agent-bridge-main/Set up Agent Bridge.command"`

   Windows: `Start-Process "$HOME\agent-bridge-main\Set up Agent Bridge.cmd"`

   Linux: you can't open it for them. Ask them to run this in a terminal:
   `sh "$HOME/agent-bridge-main/Set up Agent Bridge.command"`

3. Tell them where setup is running, and to answer its questions there.
   Don't run setup inside this chat, answer its questions for them, sign in for
   them, or ask for a password or code.
4. If setup stops, ask what its last lines say, help fix that, and open the same
   file again. It continues where it left off.
5. When setup says Done, ask them to quit and reopen the apps it names, then try
   it in a new chat: "Ask Codex what 6 times 7 is" in Claude, or "Ask Claude
   what 6 times 7 is" in Codex. It is working when the other one's answer comes
   back.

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
