"""Offline launch descriptions. These adapters do not enable a wake route."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Launch:
    argv: tuple[str, ...]
    env: dict[str, str]
    cwd: str
    stdin: str


class CodexAdapter:
    def __init__(self, home, model, *, runner=None):
        self.home, self.model, self.runner = str(home), model, runner

    def build(self, session_record, prompt, ceiling):
        if session_record.provider != 'codex' or ceiling != 'read-only' or not self.model:
            raise ValueError('unsupported Codex wake')
        return Launch(('codex', 'exec', 'resume', session_record.session_id,
                       '-m', self.model, '-c', 'sandbox_mode="danger-full-access"',
                       '-c', 'approval_policy="never"', '--json', '-'),
                      {'CODEX_HOME': self.home}, session_record.cwd, prompt)

    def run(self, wake_id, session_record, prompt, ceiling, timeout=1200):
        # Launch verification, hook checks, R16 accounting and lifecycle tracking
        # are not implemented. A runner here is an offline test double only.
        raise RuntimeError('Codex wakes unavailable: launch not verified')


class ClaudeAdapter:
    def __init__(self, home, *, login_copy_verified=False, runner=None):
        self.home, self.login_copy_verified, self.runner = str(home), login_copy_verified, runner

    def build(self, session_record, prompt, ceiling):
        if not self.login_copy_verified:
            raise RuntimeError('Claude wakes unavailable: login copy unverified')
        if session_record.provider != 'claude' or ceiling != 'read':
            raise ValueError('unsupported Claude wake')
        return Launch(('claude', '-p', '--resume', session_record.session_id,
                       '--fork-session', '--allowedTools', 'Read,Grep,Glob',
                       '--disallowedTools', 'Bash,Edit,Write,NotebookEdit,Agent,Task',
                       '--output-format', 'stream-json', '--', prompt),
                      {'CLAUDE_CONFIG_DIR': self.home}, session_record.cwd, '')

    def run(self, wake_id, session_record, prompt, ceiling, timeout=1200):
        launch = self.build(session_record, prompt, ceiling)
        raise RuntimeError('Claude wakes unavailable: launch not verified')
