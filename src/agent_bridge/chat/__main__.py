"""Launch the local room; model calls remain gated by bridge evidence."""
import argparse
import copy
import json
import os
from pathlib import Path
import secrets
import threading
import urllib.request
import webbrowser
from .. import config, store as bridge_store
from .storage import PARTICIPANTS, RoomStore
from .dispatch import Dispatcher
from .adapters import BridgeAdapter, DeskAdapter
from .desk_api import DeskAPI
from .desk_run import DeskRunner
from .desk_store import DeskStore, desk_enabled
from .rounds import PeerRounds
from .policy import RoomPolicy, room_config
from .server import create_server
from .windows_security import prepare_private_directory, verify_private_directory

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def _local_opener():
    # The room bearer token must never go through an environment proxy.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def build_app(root: Path, allow_client: bool = False):
    bridge_store.set_umask()
    root = Path(root).resolve()
    prepare_private_directory(root)
    state = root / 'bridge'
    prepare_private_directory(state)
    candidate = root / 'broker.json'
    if candidate.exists():
        cfg = config.load(str(candidate))
        if Path(cfg.state_root).resolve() != state:
            raise ValueError('Room bridge state must stay inside its dedicated private directory')
        # Older Room configs did not have entries for these consultation peers.
        active = config.load()
        for peer in config.ANSWER_ONLY_PEERS:
            if peer in active.raw["peers"]:
                cfg.raw["peers"].setdefault(peer, active.peer(peer))
    else:
        raw = copy.deepcopy(config.load().raw)
        raw['state_root'] = str(state)
        cfg = config.Config(raw, str(candidate))
    policy = RoomPolicy(cfg, allow_client)
    cfg = room_config(cfg, policy)
    participants = (*PARTICIPANTS, *(p for p in config.ANSWER_ONLY_PEERS if cfg.peer_enabled(p)))
    verify_private_directory(root)
    adapters = {p: BridgeAdapter(cfg, p, root / 'canary-results.json') for p in participants}
    room_store = RoomStore(root / 'chat.sqlite', max_chars=min(12000, cfg.prompt_budget('start') - 2000), participants=tuple(participants))
    if not room_store.rooms():
        room_store.create_room('My agents')
    room_store.recover_interrupted()
    dispatcher = Dispatcher(room_store, adapters)
    token = secrets.token_urlsafe(32)
    rounds = PeerRounds(room_store, adapters, policy)
    rounds_token = {caller: secrets.token_urlsafe(32) for caller in PARTICIPANTS}
    messaging = cfg.raw.get('session_messaging', {})
    messaging = messaging if isinstance(messaging, dict) else {}
    enabled = messaging.get('enabled') is True
    from ..session_messaging.launcher import build_coordinator, deliver_once
    desk = None
    if desk_enabled(root):
        desk_store = DeskStore(root / 'desk.sqlite')
        try:
            active = config.load()
        except (OSError, ValueError, KeyError, TypeError):
            active = None
        targets = ('claude', 'codex')
        if active is not None and active.peer_enabled('gemini'):
            targets += ('gemini',)
        desk = DeskAPI(desk_store, DeskRunner(desk_store, {p: DeskAdapter(p) for p in targets}), bridge_state=active)
    server = create_server(room_store, dispatcher, token, policy=policy, rounds=rounds, rounds_token=rounds_token,
                           session_messaging_enabled=enabled,
                           session_coordinator_factory=lambda: build_coordinator(messaging, cfg.local_first_min_bytes()),
                           desk=desk)
    coordinator = getattr(server, 'session_coordinator', None)
    if coordinator is not None:
        session_closed = threading.Event()
        def session_loop():
            while not session_closed.wait(1):
                try:
                    deliver_once(coordinator, session_closed)
                except Exception:
                    continue
        session_thread = threading.Thread(target=session_loop, daemon=True)
        session_thread.start()
        original_close = server.server_close
        stoppers = []

        def close():
            # S1R-33: delivery stops between messages; a wake still running is
            # cancelled and reconciled (terminated, accounted) before the
            # lifecycle lock is released. If it cannot be reconciled in time,
            # ownership is kept so no other worker can race it.
            try:
                session_closed.set()
                session_thread.join(timeout=2)
                if session_thread.is_alive():
                    def stop_wakes():
                        try:
                            wakes = coordinator.lifecycle.active_wakes()
                        except Exception:
                            wakes = []  # S1R-40: still close the server below
                        for wake in wakes:
                            try:
                                coordinator.stop(wake)
                            except Exception:
                                pass
                    # S1R-33 round 2: a stop blocked on a stalled launch can
                    # never hold the server open; both waits are bounded.
                    stopper = threading.Thread(target=stop_wakes, daemon=True)
                    stoppers.append(stopper)
                    stopper.start()
                    stopper.join(timeout=30)
                    session_thread.join(timeout=30)
            finally:
                close_server()

        def close_server():
            try:
                original_close()
            finally:
                # S1R-33/40: ownership is released only when no thread can
                # still change wake state, the stopper included.
                if not session_thread.is_alive() and not any(t.is_alive() for t in stoppers):
                    coordinator.lifecycle.close()
        server.server_close = close
    if desk is not None:
        desk.folders.start()
        close_with_desk = server.server_close

        def close_desk():
            try:
                desk.folders.close()
            finally:
                close_with_desk()

        server.server_close = close_desk
    server.peer_rounds, server.rounds_token = rounds, rounds_token
    return server, room_store, dispatcher, token


def main(argv=None):
    parser = argparse.ArgumentParser(description='Local internal agent room')
    parser.add_argument('--open', action='store_true')
    desk_flags = parser.add_mutually_exclusive_group()
    desk_flags.add_argument('--desk', dest='desk', action='store_true', help='Turn on Review Desk')
    desk_flags.add_argument('--no-desk', dest='desk', action='store_false', help='Turn off Review Desk and keep its data')
    parser.set_defaults(desk=None)
    parser.add_argument('--state-dir', type=Path, default=Path.home() / '.agent-bridge' / 'chat')
    # Old launchers still open their Rooms; provider settings now come from the bridge.
    parser.add_argument('--hermes-executable', help=argparse.SUPPRESS)
    parser.add_argument('--grok-state-dir', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = args.state_dir.resolve()
    prepare_private_directory(root)
    runtime_path = root / 'runtime.json'
    # A protected instance lock keeps a second launch from recovering live jobs.
    try:
        lock = bridge_store.file_lock(str(root / 'instance.lock'), timeout=0.2)
        lock.__enter__()
    except Exception:
        if args.desk is not None and args.desk != desk_enabled(root):
            raise SystemExit('Stop the open room before changing the Review Desk setting.')
        try:
            runtime = json.loads(runtime_path.read_text())
            url = f"http://127.0.0.1:{int(runtime['port'])}"
            request = urllib.request.Request(url + '/api/rooms', headers={'Authorization': 'Bearer ' + runtime['token']})
            with _local_opener().open(request, timeout=3) as response:
                if response.status != 200:
                    raise ValueError('Existing room is not responding')
            if args.open:
                webbrowser.open(url + '/#token=' + runtime['token'])
            return 0
        except Exception:
            raise SystemExit('Another room instance is starting or not responding. Retry shortly.')
    server = dispatcher = None
    try:
        if args.desk is not None:
            desk_enabled(root, args.desk)
        server, _, dispatcher, token = build_app(root)
        bridge_store.atomic_write_json(str(runtime_path), {'port': server.server_port, 'token': token})
        bridge_store.atomic_write_json(str(root / 'peer-runtime.json'), {'port': server.server_port, 'tokens': server.rounds_token, 'participants': list(server.peer_rounds.participants)})
        thread = threading.Thread(target=dispatcher.loop, daemon=True)
        thread.start()
        threading.Thread(target=server.peer_rounds.loop, daemon=True).start()
        if args.open:
            webbrowser.open(f'http://127.0.0.1:{server.server_port}/#token={token}')
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if dispatcher:
            dispatcher.closed.set()
        if server:
            server.peer_rounds.closed.set()
            server.server_close()
        runtime_path.unlink(missing_ok=True)
        (root / 'peer-runtime.json').unlink(missing_ok=True)
        lock.__exit__(None, None, None)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
