"""Room policy preserves the bridge's client-data refusal."""
from pathlib import Path
from ..config import Config
from .storage import LABELS
from .windows_security import verify_private_directory

SETTINGS_CHANGED = ("Your settings changed, so nothing more is sent from here. "
                    "Copy anything you haven't sent, then open Agent Room again.")


class RoomPolicy:
    def __init__(self, cfg=None, allow_client: bool = False, *, changed=None):
        # Keep the old RoomPolicy(False) test/fixture shape while allowing the
        # running room to enforce the bridge's per-peer classification policy.
        if isinstance(cfg, bool) and allow_client is False:
            allow_client, cfg = cfg, None
        self.cfg = cfg
        self.changed = changed or (lambda: False)
        if allow_client and not self.allow_client:
            raise ValueError('Client-derived material is not enabled')

    @property
    def allow_client(self) -> bool:
        # Read on every use, so revoking the peer route in the operator
        # settings file takes effect without restarting the room.  A settings
        # error refuses.
        if self.cfg is None:
            return False
        try:
            return "peer" in self.cfg.client_derived_routes
        except ValueError:
            return False

    def _allowed(self, target: str) -> tuple[str, ...]:
        if self.cfg is None:
            return LABELS
        if target in ('hermes', 'grok'):
            return self.cfg.allowed_classifications
        return tuple(self.cfg.peer_allowed_classifications(target))

    def effective_classification(self, labels: list[str]) -> str:
        if any(label not in LABELS for label in labels):
            raise ValueError('Client material, credentials and secrets cannot be shared')
        if 'client-derived' in labels:
            if not self.allow_client:
                raise ValueError('Room policy refuses this classification')
            return 'client-derived'
        return next((label for label in ('internal', 'synthetic') if label in labels), 'public')

    def authorize(self, target: str, classification: str) -> None:
        if self.changed():
            raise ValueError(SETTINGS_CHANGED)
        if self.cfg is not None:
            if target not in ('hermes', 'grok'):
                try:
                    self.cfg.peer(target)
                except (KeyError, ValueError):
                    raise ValueError('Unknown peer') from None
        elif target not in ('claude', 'codex', 'hermes', 'grok'):
            raise ValueError('Unknown peer')
        normalized = 'client_derived' if classification == 'client-derived' else classification
        if (classification not in LABELS
                or normalized not in self._allowed(target)
                or (classification == 'client-derived' and not self.allow_client)):
            raise ValueError('Room policy refuses this classification')


def room_config(cfg: Config, policy: RoomPolicy) -> Config:
    verify_private_directory(Path(cfg.state_root))
    return cfg
