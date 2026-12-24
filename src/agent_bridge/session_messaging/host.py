"""What setup, status and the operator commands know about this computer.

Everything outside the process is reached through a Host, so tests can supply a
temporary home and a fake service manager.
"""
from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import sys

from . import account, install_paths, linux_sandbox, safe_edit
from .profile import check_shared_folders

# Set by the assistant programs in the shells they run.
AGENT_ENV = ('CLAUDECODE', 'CODEX_SANDBOX', 'GEMINI_CLI')
PROGRAM_NAMES = frozenset(('claude', 'codex', 'gemini', 'agy'))
_APPS = ('/claude.app/', '/codex.app/', '/chatgpt.app/', '/gemini.app/')
_PACKAGES = ('@anthropic-ai/claude-code', '@openai/codex', '@google/gemini-cli')


def process_rows():
    """{pid: (ppid, program path, command line)} for every process, from ps,
    which can also read the root-owned login process in a terminal's chain."""
    if sys.platform == 'win32':
        return _windows_rows()

    def ps(column):
        done = subprocess.run(['/bin/ps', '-axww', '-o', f'pid=,ppid=,{column}='],
                              capture_output=True, timeout=30, check=True, shell=False)
        for line in done.stdout.decode('utf-8', 'replace').splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3:
                yield int(parts[0]), int(parts[1]), parts[2].strip()

    programs = {pid: (ppid, text) for pid, ppid, text in ps('comm')}
    commands = {pid: text for pid, _, text in ps('command')}
    return {pid: (ppid, program, commands.get(pid, '')) for pid, (ppid, program) in programs.items()}


def _windows_rows():
    """The same for this process and those above it. The last one's parent is 0,
    as Windows keeps the number of a parent that has ended."""
    from . import win_process
    rows, pid = {}, os.getpid()
    while pid and pid not in rows:
        found = win_process.facts(pid)
        if found is None:
            if not rows:
                raise OSError('process facts unavailable')
            rows[pid] = 0, win_process.image_name(pid) or '', ''
            break
        rows[pid] = found[0], found[2], ' '.join(found[3])
        pid = found[0]
    return rows


def is_provider_program(program, command):
    from .providers import executable_matches
    if (_name(program) in PROGRAM_NAMES
            or executable_matches(program, 'claude')):
        return True
    lowered = command.lower()
    if any(mark in program.lower() or mark in lowered for mark in _APPS):
        return True
    if any(mark in lowered for mark in _PACKAGES):
        return True
    return any(_name(token) in PROGRAM_NAMES for token in lowered.split()[:2])


def _name(program):
    return os.path.basename(program).lower().lstrip('-').removesuffix('.exe')


@dataclass
class Host:
    home: Path
    repo: Path
    config_path: Path
    python: str
    manager: object
    platform: str = sys.platform
    stdin: object = None
    stdout: object = None
    env: object = None
    rows: object = process_rows
    pid: int = field(default_factory=os.getpid)
    durable: object = None
    tools: object = None  # claude_tools.ClaudeTools, or None to leave Claude's tools alone
    packaged: bool = False
    sandbox_problem: object = linux_sandbox.problem  # asked on Linux only

    def __post_init__(self):
        self.home = Path(os.path.realpath(self.home))
        self.repo = Path(self.repo)
        self.config_path = Path(self.config_path)
        self.stdin = sys.stdin if self.stdin is None else self.stdin
        self.stdout = sys.stdout if self.stdout is None else self.stdout
        self.env = os.environ if self.env is None else self.env
        if self.durable is None:
            from ..setup_cmd import is_durable
            self.durable = is_durable

    def say(self, text=''):
        print(text, file=self.stdout)

    @property
    def program(self):
        return self.repo / 'bin' / ('agent-bridge.cmd' if self.platform == 'win32' else 'agent-bridge')

    @property
    def starter(self):
        """Windows: what a task and the hook start, with Python and no shell."""
        return self.repo / 'bin' / 'agent-bridge.py'

    @property
    def tools_command(self):
        return [self.python, str(self.repo / 'peer_bridge.py'), '--caller', 'claude', 'mcp']

    @property
    def claude_settings(self):
        return self.home / '.claude' / 'settings.json'

    def state_dir(self, block):
        # A damaged setting leads to the default folder, so off and uninstall work.
        value = block.get('state_dir')
        return Path(value if value and isinstance(value, str)
                    else self.home / '.agent-bridge' / 'session-messaging')

    def socket(self, block):
        value = block.get('socket')
        return Path(value if value and isinstance(value, str)
                    else self.home / '.agent-bridge' / 'session-socket' / 'broker.sock')

    def block(self):
        """The session_messaging settings in the machine-local config file."""
        value = safe_edit.json_object(safe_edit.read(self.config_path)).get('session_messaging', {})
        if not isinstance(value, dict):
            raise safe_edit.Refused('session_messaging in the local config is not an object')
        return value

    def agent_refusal(self):
        """Why this looks like an assistant's shell, or None. This stops
        accidents and agent mistakes, not a hostile program."""
        if any(self.env.get(name) for name in AGENT_ENV):
            return 'this shell was started by an assistant program'
        try:
            table = self.rows()
            pid, seen = table[self.pid][0], set()
            while pid > 1 and pid not in seen:
                seen.add(pid)
                pid_parent, program, command = table[pid]
                if is_provider_program(program, command):
                    return 'an assistant program is running this command'
                pid = pid_parent
        except Exception:
            return 'the programs above this command could not be checked'
        return None

    def confirm(self, phrase):
        """A person at a terminal types the phrase. Returns False otherwise."""
        try:
            terminal = self.stdin.isatty() and self.stdout.isatty()
        except (AttributeError, ValueError):
            terminal = False
        if not terminal:
            self.say('Refused: run this yourself in an interactive terminal (input or output is not a terminal).')
            return False
        reason = self.agent_refusal()
        if reason:
            self.say(f'Refused: {reason}.')
            return False
        self.say(f'Type "{phrase}" to go ahead, anything else to stop:')
        self.stdout.flush()
        if self.stdin.readline().strip() != phrase:
            self.say('Stopped. Nothing changed.')
            return False
        return True

    def check_folder(self, folder, block):
        """A folder the operator named, or Refused. Home, anything above it and
        anything holding credentials or bridge state are never shared."""
        if not os.path.isabs(folder):
            raise safe_edit.Refused(f'Name the folder by its full path: {folder}')
        folder = os.path.normpath(folder)
        try:
            check_shared_folders([folder])
        except ValueError as exc:
            raise safe_edit.Refused(f'{folder}: {exc}') from None
        if not os.path.isdir(folder):
            raise safe_edit.Refused(f'{folder} is not an existing folder')

        def same(a, b):
            try:
                return os.path.samefile(a, b)
            except OSError:
                return False

        if any(same(folder, above) for above in (self.home, *self.home.parents)):
            raise safe_edit.Refused(f'{folder} is your home folder or above it')
        # Neither profile.check_shared_folders nor home-folder refusal covers
        # these. The wake sandbox denies only some of them again (.claude,
        # .codex, .ssh, .config, the keychains), so this is often the only check.
        protected = [self.home / name for name in
                     ('.claude', '.codex', '.gemini', '.ssh', '.config', '.agent-bridge', 'Library/Keychains',
                      '.aws', '.azure', '.gnupg', '.kube', '.docker', '.netrc', '.local/share/claude',
                      '.git-credentials', '.npmrc', '.pypirc', 'Library/Application Support/Claude',
                      'Library/Cookies', 'AppData/Roaming', 'AppData/Local/Microsoft',
                      'AppData/Local/Claude-Data', 'AppData/Local/Claude', 'AppData/Local/Packages',
                      '.local/share/keyrings', '.mozilla', '.pki', '.password-store', 'snap', '.var/app')]
        # The checkout's config folder holds the settings this check protects.
        protected += [self.repo / 'config', self.state_dir(block), self.socket(block).parent]
        for private in protected:
            # Also where a link leads: the data is as private there.
            for target in {Path(private), Path(os.path.realpath(private))}:
                if (any(same(above, target) for above in (Path(folder), *Path(folder).parents))
                        or any(same(folder, above) for above in target.parents)):
                    raise safe_edit.Refused(f'{folder} overlaps {private}, which holds private data')
        return folder


def real_host():
    from .. import config, packaged
    from .services import LaunchctlManager, SystemdManager, TaskManager
    from .claude_tools import ClaudeTools
    home = install_paths.account_home()
    if sys.platform == 'win32':
        manager = TaskManager()
    else:
        manager = (SystemdManager if sys.platform.startswith('linux') else LaunchctlManager)(os.geteuid())
    return Host(home=home, repo=config.REPO_ROOT, tools=ClaudeTools(home),
                config_path=config.local_config_path(),
                # A Windows virtual environment's python only starts this one.
                python=account.python() if sys.platform == 'win32' else sys.executable,
                manager=manager, packaged=packaged.enabled())
