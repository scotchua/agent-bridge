"""The messaging tools' entry in Claude Code, added and removed by Claude itself.

Claude rewrites ~/.claude.json while it runs, so only its own "mcp" command
changes that file. Here it is only read, and only this one entry of it.
"""
from pathlib import Path
import subprocess
import sys
import tempfile

from . import install_paths, safe_edit
from .safe_edit import Refused

NAME = 'session-messaging'
CHANGED = 'an entry setup did not write'


class ClaudeTools:
    def __init__(self, home, run=subprocess.run):
        self.home, self.run = Path(home), run

    def program(self):
        """The Claude to ask, or None."""
        return install_paths.newest_installer(self.home)

    def current(self):
        """[command, *arguments] of the entry for every project, or None. An
        entry with anything setup does not write is someone's own, so it never
        equals a command of ours."""
        path = self.home / '.claude.json'
        servers = safe_edit.json_object(safe_edit.read(path)).get('mcpServers', {})
        if not isinstance(servers, dict):
            raise Refused(f'mcpServers in {path} is not an object')
        if NAME not in servers:
            return None
        entry = servers[NAME]
        if (not isinstance(entry, dict) or set(entry) - {'type', 'command', 'args', 'env'}
                or entry.get('type', 'stdio') != 'stdio' or entry.get('env') not in (None, {})
                or not isinstance(entry.get('args', []), list)):
            return [CHANGED]
        command = [entry.get('command'), *entry.get('args', [])]
        return command if all(isinstance(part, str) for part in command) and command[0] else [CHANGED]

    def _claude(self, *arguments):
        program = self.program()
        if program is None:
            raise RuntimeError('No Claude program from the native installer was found')
        env, options = {'HOME': str(self.home), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}, {}
        if sys.platform == 'win32':
            from .win_sandbox import environment
            env = environment(self.home, tempfile.gettempdir())
            options['creationflags'] = subprocess.CREATE_NO_WINDOW
        done = self.run([program, 'mcp', *arguments], capture_output=True, timeout=60, cwd=self.home,
                        stdin=subprocess.DEVNULL, env=env, **options)
        if done.returncode:
            raise RuntimeError(f'Claude could not {arguments[0]} the {NAME} tools')

    def add(self, command):
        self._claude('add', '--scope', 'user', NAME, '--', *command)
        if self.current() != command:
            raise RuntimeError(f'Claude did not keep the {NAME} tools')

    def remove(self):
        self._claude('remove', '--scope', 'user', NAME)
