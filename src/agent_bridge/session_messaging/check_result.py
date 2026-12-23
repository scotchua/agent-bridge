"""What the last safety check found, and whether it still covers what is installed.

Kept in the private state folder. A stored result never admits a wake by
itself: that takes the evidence in the provenance gate, which only the check
writes. Everything here reads; only ``write`` changes anything.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

from .. import store
from . import install_paths
from .claude_egress import DEFAULT_CLAUDE_MODEL, claude_egress

MINIMUM = 'Claude wakes need Claude Code 2.1.295 or later'
_DIGESTS = {}


def _path(root, name='safety-check.json'):
    return os.path.join(root, 'host', name)


def read(root):
    try:
        with open(_path(root), 'rb') as handle:
            value = json.loads(handle.read(1024 * 1024))
    except (OSError, ValueError):
        return None
    if (not isinstance(value, dict) or value.get('version') != 1 or type(value.get('passed')) is not bool
            or not isinstance(value.get('folders'), list) or not isinstance(value.get('reasons'), list)):
        return None
    return value


def write(root, value):
    store.secure_mkdir(os.path.join(root, 'host'))
    store.atomic_write_json(_path(root), {**value, 'version': 1})


def stamp(root):
    """Changes whenever a new result is written."""
    try:
        info = os.stat(_path(root))
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


@contextmanager
def lock(root):
    """One check at a time. Yields False when another one holds it."""
    if fcntl is None:
        yield False
        return
    store.secure_mkdir(os.path.join(root, 'host'))
    with os.fdopen(os.open(_path(root, 'safety-check.lock'), os.O_RDWR | os.O_CREAT, 0o600), 'r+b') as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def running(root):
    """Whether a check holds the lock now. Creates nothing."""
    try:
        with open(_path(root, 'safety-check.lock'), 'rb') as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except (OSError, AttributeError):
        return True
    return False


def claude_entry(cfg):
    wakes = cfg.get('wakes', {})
    entry = wakes.get('claude', {}) if isinstance(wakes, dict) else {}
    return entry if isinstance(entry, dict) else {}


def program(home, entry):
    """The program a wake would run, or None. A configured program in the
    installer's version folder follows the newest version there. No other can
    run a wake: the desktop app's copy lies in a folder wakes may not read."""
    configured = entry.get('executable')
    if configured and not install_paths.is_installer_layout(configured, home):
        return None
    return install_paths.newest_installer(home)


def digest(path):
    """SHA-256 of the program, hashed again only when the file changes."""
    info = os.stat(path)
    key = (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if key not in _DIGESTS:
        with open(path, 'rb') as binary:
            _DIGESTS[key] = hashlib.file_digest(binary, 'sha256').hexdigest()
    return _DIGESTS[key]


def with_defaults(entry):
    """The model and filter a Claude wake uses: the operator's, else ours."""
    egress = entry.get('egress')
    models = egress.get('models') if isinstance(egress, dict) else None
    model = entry.get('model')
    if model is None:
        model = models[0] if isinstance(models, list) and len(models) == 1 else DEFAULT_CLAUDE_MODEL
    return {**entry, 'model': model, 'egress': egress if egress is not None else claude_egress(model)}


def policy_identity(enabled):
    return json.dumps({name: entry.get('egress') for name, entry in enabled.items()}, sort_keys=True)


def enabled_entries(cfg):
    """The wake entries as they are once wakes are on, so a check made before
    "on" still covers them afterwards."""
    wakes = cfg.get('wakes', {})
    enabled = {name: entry for name, entry in wakes.items()
               if isinstance(entry, dict) and entry.get('enabled') is True} if isinstance(wakes, dict) else {}
    enabled['claude'] = with_defaults(claude_entry(cfg))
    return enabled


def identity(cfg):
    """The bridge code and settings the delivery runner would report."""
    from . import runner
    return runner.identity(True, True, policy_identity(enabled_entries(cfg)))


def resolve(root, home, entry):
    """The Claude wake entry to run with, or None to leave Claude wakes out.
    A passing check of the installed program supplies program, version and
    input sizes. Without one, only a hand-written version is left as it was,
    and the gate still refuses it for want of evidence."""
    result = read(root)
    if result and result['passed']:
        path = program(home, entry)
        if path is not None and result.get('program') == path and result.get('digest') == digest(path):
            return {**with_defaults(entry), 'executable': path, 'provider_version': result.get('claude_version'),
                    'input': result.get('input')}
    return entry if 'provider_version' in entry else None


def cause(root, home, cfg):
    """None when a passing check covers what is installed, else why not."""
    entry = claude_entry(cfg)
    path = program(home, entry)
    if path is None:
        return ('Claude program not found' if not entry.get('executable') else
                'Claude program not found: the configured one is missing or is not from the native installer')
    result = read(root)
    if result is None:
        return 'not checked yet; run "agent-bridge session-messaging check"'
    installed = install_paths.version_of(path, home)
    if result.get('program') != path or result.get('digest') != digest(path):
        return (f'not checked since the update: checked {result.get("claude_version") or "nothing"}, '
                f'installed {installed or "unknown"}')
    if not result['passed']:
        return (f'the check failed for Claude {result.get("claude_version") or installed}: '
                f'{"; ".join(map(str, result["reasons"][:4])) or "no reason recorded"}')
    if result.get('identity') != identity(cfg):
        return 'not checked since the bridge, its Python or the wake settings changed'
    return None


def covered(result, folder):
    return os.path.realpath(folder) in result['folders']


def allowed_folders(cfg):
    folders = claude_entry(cfg).get('shared_folders', [])
    return [f for f in folders if isinstance(f, str)] if isinstance(folders, list) else []


def installed_version(home, cfg):
    path = program(home, claude_entry(cfg))
    return install_paths.version_of(path, Path(home)) if path else None
