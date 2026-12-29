# agent-bridge

## Installing or updating it for someone

If someone gives you this project's link and asks you to install, set up or
update it, do these steps on their computer. You do the download and open
setup. They answer its questions and sign in.

1. Download it to their home folder. The same step updates an earlier copy.

   Mac or Linux:

   ```
   cd && f=$(mktemp) && curl -fsSLo "$f" https://github.com/scotchua/agent-bridge/archive/refs/heads/main.tar.gz && tar xzf "$f" && rm "$f"
   ```

   Windows, in PowerShell:

   ```
   cd $HOME; curl.exe -fsSLo agent-bridge.tar.gz https://github.com/scotchua/agent-bridge/archive/refs/heads/main.tar.gz; if ($?) { tar -xzf agent-bridge.tar.gz; Remove-Item agent-bridge.tar.gz }
   ```

2. Open setup in its own window.

   Mac: `open "$HOME/agent-bridge-main/Set up Agent Bridge.command"`

   Windows: `Start-Process "$HOME\agent-bridge-main\Set up Agent Bridge.cmd"`

   Linux: ask them to run this in a terminal:
   `sh "$HOME/agent-bridge-main/Set up Agent Bridge.command"`

3. Tell them setup is open in a new window, and to answer its questions there.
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
