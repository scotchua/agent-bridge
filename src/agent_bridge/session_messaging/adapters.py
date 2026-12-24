"""Provider launch descriptions for verified wake routes."""
from dataclasses import dataclass
import os

from .wake_hook_client import CLAUDE_READ_TOOLS


# Launch.env is the COMPLETE wake environment. Only these names pass through
# from the parent; everything else (tokens, API keys, CLAUDE_CONFIG_DIR, host
# origin/entrypoint stamps) is dropped. U4-1, Claude review of u4.
INHERITED_ENV = ('PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TERM', 'TMPDIR')
ORIGIN_ENV = ('CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CONFIG_DIR')


def launch_env(overrides=None, parent=None, *, allowed_overrides=(*INHERITED_ENV, 'CODEX_HOME')):
    parent = os.environ if parent is None else parent
    env = {key: parent[key] for key in INHERITED_ENV if key in parent}
    env.update({key: value for key, value in (overrides or {}).items() if key in allowed_overrides})
    for key in ORIGIN_ENV:
        env.pop(key, None)
    return env


@dataclass(frozen=True)
class Launch:
    argv: tuple[str, ...]
    env: dict[str, str]
    cwd: str
    stdin: str
    provider: str | None = None
    session: object = None
    shared: tuple = ()  # set by the runner from the operator's folder list


class CodexAdapter:
    def __init__(self, home, model, *, runner=None):
        self.home, self.model, self.runner = str(home), model, runner

    def build(self, session_record, prompt, ceiling):
        if session_record.provider != 'codex' or ceiling != 'read-only' or not self.model:
            raise ValueError('unsupported Codex wake')
        return Launch(('codex', 'exec', 'resume', session_record.session_id,
                       '-m', self.model, '-c', 'sandbox_mode="danger-full-access"',
                       '-c', 'approval_policy="never"', '--json', '-'),
                      launch_env({'CODEX_HOME': self.home}, allowed_overrides=('CODEX_HOME',)), session_record.cwd, prompt, 'codex', session_record)

    def start(self, wake_id, session_record, prompt, ceiling):
        launch = self.build(session_record, prompt, ceiling)
        if self.runner is None or not hasattr(self.runner, 'start'):
            raise RuntimeError('wakes unavailable: launch not verified')
        return self.runner.start(launch, wake_id)

    def wait(self, handle, timeout):
        return self.runner.wait(handle, timeout)

    def abandon(self, handle):
        self.runner.abandon(handle)

    def run(self, wake_id, session_record, prompt, ceiling, timeout=1200):
        # Legacy callable contract for offline tests.
        if self.runner is None:
            raise RuntimeError('Codex wakes unavailable: launch not verified')
        outcome, reply = self.runner(self.build(session_record, prompt, ceiling), timeout)
        return outcome, reply, [None]


# A Claude wake's starting environment, fixed so it does not depend on what
# started the delivery process (a service has almost none) and so the safety
# check's evidence matches. The runner adds the account's home and user names
# and the wake's temporary folder.
CLAUDE_ENV = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'LANG': 'en_US.UTF-8', 'SHELL': '/bin/sh'}


# Spec r11 R11-1 (Scott 2026-12-17): Claude wakes run on the real Claude
# configuration and login. No CLAUDE_CONFIG_DIR override, no copied or second
# login. Files the wake profile must deny reading; the build adds any other
# file it measures as holding login state.
CLAUDE_CREDENTIAL_READ_DENY = ('~/.claude/.credentials.json',)


class ClaudeAdapter:
    def __init__(self, wake_dir, *, real_config_verified=False, runner=None, model=None):
        # The runner uses the private per-wake branch under this directory.
        self.wake_dir, self.real_config_verified, self.runner = (
            str(wake_dir), real_config_verified, runner)
        self.model = model

    def build(self, session_record, prompt, ceiling):
        verified = self.real_config_verified
        if (verified() if callable(verified) else verified) is not True:
            raise RuntimeError('Claude wakes unavailable: real config unverified')
        if session_record.provider != 'claude' or ceiling != 'read':
            raise ValueError('unsupported Claude wake')
        return Launch(('claude', '-p', '--no-session-persistence', '--add-dir', session_record.cwd,
                       # One token: the macOS process reader refuses an empty
                       # argument, so a bare '' would hide the wake process.
                       '--setting-sources=', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                       '--tools', ','.join(sorted(CLAUDE_READ_TOOLS)),
                       '--allowedTools', 'Read,Grep,Glob',
                       '--disallowedTools', 'Bash,Edit,Write,NotebookEdit,Agent,Task',
                       *(('--model', self.model) if self.model is not None else ()),
                       '--output-format', 'stream-json', '--verbose'),
                      dict(CLAUDE_ENV), self.wake_dir, prompt, 'claude', session_record)

    def start(self, wake_id, session_record, prompt, ceiling):
        launch = self.build(session_record, prompt, ceiling)
        if self.runner is None or not hasattr(self.runner, 'start'):
            raise RuntimeError('wakes unavailable: launch not verified')
        return self.runner.start(launch, wake_id)

    def wait(self, handle, timeout):
        return self.runner.wait(handle, timeout)

    def abandon(self, handle):
        self.runner.abandon(handle)

    def run(self, wake_id, session_record, prompt, ceiling, timeout=1200):
        launch = self.build(session_record, prompt, ceiling)
        if self.runner is None:
            raise RuntimeError('Claude wakes unavailable: launch not verified')
        outcome, reply = self.runner(launch, timeout)
        return outcome, reply, [None]


class ProviderAdapters:
    def __init__(self, adapters, runner):
        self.adapters, self.runner = adapters, runner

    def build(self, session_record, prompt, ceiling):
        return self.adapters[session_record.provider].build(session_record, prompt, ceiling)

    def start(self, wake_id, session_record, prompt, ceiling):
        return self.adapters[session_record.provider].start(wake_id, session_record, prompt, ceiling)

    def prepare(self, wake_id, session_record, prompt, ceiling):
        return self.runner.prepare(self.build(session_record, prompt, ceiling), wake_id)

    def start_prepared(self, prepared):
        return self.runner.start_prepared(prepared)

    def abandon(self, handle):
        self.runner.abandon(handle)

    def wait(self, handle, timeout):
        return self.runner.wait(handle, timeout)
