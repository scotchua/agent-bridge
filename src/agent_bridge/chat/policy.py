"""Room policy preserves the bridge's client-data refusal."""
from pathlib import Path
from ..config import Config
from .storage import LABELS
from .windows_security import verify_private_directory


class RoomPolicy:
    def __init__(self, cfg=None, allow_client: bool = False, *, current=None):
        # Keep the old RoomPolicy(False) test/fixture shape while allowing the
        # running room to enforce the bridge's per-peer classification policy.
        if isinstance(cfg, bool) and allow_client is False:
            allow_client, cfg = cfg, None
        self.cfg = cfg
        # Reads the bridge's settings as they are now, for a room that uses them.
        self.current = current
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
        allowed = self._labels(self.cfg, target)
        if self.current is not None:
            # A no in setup counts in a room that is already open.
            try:
                now = self.current()
                refused = {label.lower() for label in now.refused_classifications}
                allowed = tuple(label for label in allowed if label in self._labels(now, target) and label not in refused)
            except (OSError, ValueError, KeyError, TypeError):
                return ()
        return allowed

    @staticmethod
    def _labels(cfg, target: str) -> tuple[str, ...]:
        if target in ('hermes', 'grok'):
            return cfg.allowed_classifications
        return tuple(cfg.peer_allowed_classifications(target))

    def effective_classification(self, labels: list[str]) -> str:
        if any(label not in LABELS for label in labels):
            raise ValueError('Client material, credentials and secrets cannot be shared')
        if 'client-derived' in labels:
            if not self.allow_client:
                raise ValueError('Room policy refuses this classification')
            return 'client-derived'
        return next((label for label in ('internal', 'synthetic') if label in labels), 'public')

    def authorize(self, target: str, classification: str) -> None:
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
