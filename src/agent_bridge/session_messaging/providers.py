"""Default provider configuration; launch paths remain unverified until measured."""
from pathlib import Path
from .broker import Provider

SHELLS = frozenset(('sh', 'bash', 'zsh', 'fish', 'dash', 'ksh'))


def _classify(process, ancestors, *, provider, headless, resume, is_provider):
    modes = set()
    args = process.argv[1:]
    if any(f'/{provider}.app/' in p.executable.lower() for p in ancestors):
        modes.add('desktop')
    if headless(args):
        modes.add('headless')
    if resume(args):
        modes.add('resume')
    if any(is_provider(p) for p in ancestors):
        modes.add('nested')
    if not modes and ancestors and Path(ancestors[0].executable).name in SHELLS:
        modes.add('tui')
    return modes


def claude_modes(process, ancestors, *, is_provider=lambda p: False):
    return _classify(process, ancestors, provider='claude', headless=lambda a: '-p' in a or '--print' in a, resume=lambda a: '-r' in a or '--resume' in a, is_provider=is_provider)


def codex_modes(process, ancestors, *, is_provider=lambda p: False):
    return _classify(process, ancestors, provider='codex', headless=lambda a: 'exec' in a and not (len(a) >= 2 and a[:2] == ('exec', 'resume')), resume=lambda a: bool(a) and (a[0] == 'resume' or a[:2] == ('exec', 'resume')), is_provider=is_provider)


def default_providers(stores):
    return {name: Provider(lambda path, name=name: Path(path).name == name, stores[name], classifier)
            for name, classifier in (('claude', claude_modes), ('codex', codex_modes))}


VERIFIED_LAUNCH_PATHS = {}
