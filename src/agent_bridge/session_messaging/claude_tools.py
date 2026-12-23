"""The messaging tools' entry in Claude Code, added and removed by Claude itself.

Claude rewrites ~/.claude.json while it runs, so only its own "mcp" command
changes that file. Here it is only read, and only this one entry of it.
"""
import json
from pathlib import Path
import subprocess

from . import install_paths
from .safe_edit import Refused

NAME = 'session-messaging'


class ClaudeTools:
    def __init__(self, home, run=subprocess.run):
        self.home, self.run = Path(home), run

    def program(self):
        """The Claude to ask, or None."""
        return install_paths.newest_installer(self.home)

    def current(self):
        """[command, *arguments] of the entry for every project, or None."""
        try:
            document = json.loads((self.home / '.claude.json').read_bytes())
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise Refused(f'{self.home / ".claude.json"} could not be read') from None
        servers = document.get('mcpServers') if isinstance(document, dict) else None
        entry = servers.get(NAME) if isinstance(servers, dict) else None
        if entry is None:
            return None
        if not isinstance(entry, dict) or not isinstance(entry.get('args', []), list):
            return ['an entry of an unexpected shape']
        return [str(entry.get('command') or entry.get('url')), *map(str, entry.get('args', []))]

    def _claude(self, *arguments):
        program = self.program()
        if program is None:
            raise RuntimeError('No Claude program from the native installer was found')
        done = self.run([program, 'mcp', *arguments], capture_output=True, timeout=60, cwd=self.home,
                        stdin=subprocess.DEVNULL,
                        env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'})
        if done.returncode:
            raise RuntimeError(f'Claude could not {arguments[0]} the {NAME} tools')

    def add(self, command):
        self._claude('add', '--scope', 'user', NAME, '--', *command)
        if self.current() != command:
            raise RuntimeError(f'Claude did not keep the {NAME} tools')

    def remove(self):
        self._claude('remove', '--scope', 'user', NAME)
