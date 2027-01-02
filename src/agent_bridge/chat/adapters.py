"""Bridge adapters for the Agent Room and Review Desk."""
from pathlib import Path
from .. import broker, config, health, preflight, setup_cmd, store
from ..errors import BrokerError, ErrorCategory
from .desk_rules import TOO_LONG


class BridgeAdapter:
    def __init__(self, cfg, target: str, evidence: Path):
        if target not in ('claude', 'codex', *config.ANSWER_ONLY_PEERS):
            raise ValueError('Unsupported bridge target')
        self.cfg, self.target, self.evidence = cfg, target, evidence
        self.caller = 'codex' if target == 'claude' else 'claude'
        self.timeout = cfg.request_timeout(target) + 15

    def status(self) -> dict:
        if self.target in config.ANSWER_ONLY_PEERS:
            if not self.cfg.peer_enabled(self.target):
                category = ErrorCategory.PEER_TURNED_OFF
            elif not preflight.resolve_executable(self.cfg, self.target):
                category = ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING
            else:
                return {'state': 'ready'}
            return {'state': 'not_set_up', 'detail': broker.error_response(category, peer=self.target)['error_hint']}
        try:
            setup_cmd.validate_promotion(self.cfg, store.read_json(str(self.evidence)))
        except (OSError, ValueError, KeyError, TypeError):
            return {'state': 'verification_required', 'detail': 'Bridge setup and full live verification are required before this agent can reply.'}
        try:
            report = health.inspect_peer(self.cfg, self.target)
            if report.get('auth', {}).get('state') != 'signed_in':
                return {'state': 'login_required', 'detail': 'Sign in to the bridge provider profile.'}
        except Exception:
            return {'state': 'failed', 'detail': 'Provider preflight failed. Check bridge setup.'}
        return {'state': 'ready'}

    def _admit(self):
        state = self.status()
        if state['state'] != 'ready':
            raise ValueError(state['detail'])

    def _check_local_first(self, prompt: str):
        if self.cfg.local_first_enabled() and len(prompt.encode('utf-8')) >= self.cfg.local_first_min_bytes():
            raise ValueError('Prompt is above the local_first limit; prepare a local digest before peer dispatch')

    def start(self, prompt: str, classification: str) -> dict:
        self._check_local_first(prompt)
        self._admit()
        return self._call(broker.start, {'prompt': prompt, 'source_classification': classification})

    def continue_(self, conversation_id: str, prompt: str, classification: str) -> dict:
        self._check_local_first(prompt)
        self._admit()
        return self._call(broker.continue_, {'conversation_id': conversation_id, 'prompt': prompt, 'source_classification': classification})

    def poll(self, job_id: str) -> dict:
        return self._call(broker.poll, {'job_id': job_id})

    def read(self, job_id: str) -> dict:
        return self._call(broker.read, {'job_id': job_id})

    def cancel(self, job_id: str) -> dict:
        return self._call(broker.cancel, {'job_id': job_id})

    def _call(self, operation, args):
        options = {'peer': self.target} if self.target in config.ANSWER_ONLY_PEERS else {}
        try:
            return operation(self.cfg, self.caller, args, **options)
        except BrokerError as exc:
            return broker.error_response(exc.category, peer=self.target, **exc.size_details())


_SETUP = 'Open "Set up Agent Bridge" in the Agent Bridge folder.'


class DeskAdapter:
    """Use the active installation and its own consultation history."""

    def __init__(self, target: str):
        if target not in ('claude', 'codex', 'gemini'):
            raise ValueError('Unsupported bridge target')
        self.target = target
        self.caller = 'codex' if target == 'claude' else 'claude'

    def _status(self, cfg):
        if ('internal' not in {label.lower() for label in cfg.peer_allowed_classifications(self.target)}
                or 'internal' in {label.lower() for label in cfg.refused_classifications}):
            return {'state': 'not_allowed', 'detail': 'Agent Bridge is set not to share your own work with this tool.',
                    'next_step': _SETUP + ' It asks what may be shared.'}

        if (not cfg.peer(self.target).get('executable') or
                (self.target == 'gemini' and not cfg.peer_enabled(self.target))):
            return {'state': 'not_set_up', 'detail': 'Agent Bridge is not set up on this computer yet.',
                    'next_step': _SETUP}

        report = health.inspect_peer(cfg, self.target)
        if report.get('preflight') == ErrorCategory.PREFLIGHT_VERSION_MISMATCH.value:
            return {'state': 'updated', 'detail': 'This tool was updated, and your bridge settings allow only the earlier version.',
                    'next_step': 'If you used "Set up Agent Bridge", open it once. After that, updates work by '
                                 'themselves. If you chose the version yourself, check the new one and update your settings.'}
        if report.get('preflight') != 'ok':
            return self._failed()
        state = report.get('auth', {}).get('state')
        if state == 'signed_in':
            return {'state': 'ready', 'detail': 'This tool is ready.',
                    'next_step': 'You can send a request.'}
        if state == 'not_signed_in':
            return {'state': 'signed_out', 'detail': 'This tool is signed out.',
                    'next_step': _SETUP + ' It helps you sign in.'}
        return self._failed()

    @staticmethod
    def _failed():
        return {'state': 'failed', 'detail': 'The bridge could not check this tool.',
                'next_step': 'Check bridge setup and try again.'}

    def status(self):
        try:
            return self._status(config.load())
        except Exception:
            return self._failed()

    @property
    def timeout(self):
        return config.load().request_timeout(self.target) + 15

    def ask(self, prompt, *, admit=None):
        cfg = config.load()
        if len(prompt) > cfg.prompt_budget('start'):
            raise ValueError(TOO_LONG)
        state = self._status(cfg)
        if state['state'] != 'ready':
            raise ValueError(state['detail'] + ' ' + state['next_step'])
        args = {'prompt': prompt, 'source_classification': 'internal', 'label': 'review-desk'}
        if cfg.local_first_enabled() and len(prompt.encode('utf-8')) >= cfg.local_first_min_bytes():
            args['local_first'] = {'bypass': 'needs_judgment'}
        if admit is not None:
            admit()
        return broker.start(cfg, self.caller, args, **self._peer_option())

    def _peer_option(self):
        return {'peer': 'gemini'} if self.target == 'gemini' else {}

    def poll(self, job_id):
        return broker.poll(config.load(), self.caller, {'job_id': job_id}, **self._peer_option())

    def read(self, job_id):
        return broker.read(config.load(), self.caller, {'job_id': job_id}, **self._peer_option())
