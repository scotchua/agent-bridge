"""Offline launch descriptions. These adapters do not enable a wake route."""
from dataclasses import dataclass
import os


def launch_env(overrides=None):
    env = os.environ.copy()
    env.update(overrides or {})
    for key in ('CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_SESSION_ID'):
        env.pop(key, None)
    return env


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
                      launch_env({'CODEX_HOME': self.home}), session_record.cwd, prompt)

    def run(self, wake_id, session_record, prompt, ceiling, timeout=1200):
        # Launch verification, hook checks, R16 accounting and lifecycle tracking
        # are not implemented. A runner here is an offline test double only.
        raise RuntimeError('Codex wakes unavailable: launch not verified')


# Spec r11 R11-1 (Scott 2026-12-17): Claude wakes run on the real Claude
# configuration and login. No CLAUDE_CONFIG_DIR override, no copied or second
# login. Files the wake profile must deny reading; the build adds any other
# file it measures as holding login state.
CLAUDE_CREDENTIAL_READ_DENY = ('~/.claude/.credentials.json',)


class ClaudeAdapter:
    def __init__(self, wake_dir, *, real_config_verified=False, runner=None):
        # wake_dir: the unique wake-owned cwd (R11-1a); the fork lands in the
        # projects subdirectory that path maps to.
        self.wake_dir, self.real_config_verified, self.runner = (
            str(wake_dir), real_config_verified, runner)

    def build(self, session_record, prompt, ceiling):
        if not self.real_config_verified:
            # Stays False until R11-1 (a)-(e) are measured and reviewed; the
            # flag is not evidence.
            raise RuntimeError('Claude wakes unavailable: real config unverified')
        if session_record.provider != 'claude' or ceiling != 'read':
            raise ValueError('unsupported Claude wake')
        return Launch(('claude', '-p', '--resume', session_record.session_id,
                       '--fork-session', '--add-dir', session_record.cwd,
                       '--allowedTools', 'Read,Grep,Glob',
                       '--disallowedTools', 'Bash,Edit,Write,NotebookEdit,Agent,Task',
                       '--output-format', 'stream-json', '--', prompt),
                      launch_env(), self.wake_dir, '')

    def run(self, wake_id, session_record, prompt, ceiling, timeout=1200):
        launch = self.build(session_record, prompt, ceiling)
        raise RuntimeError('Claude wakes unavailable: launch not verified')
