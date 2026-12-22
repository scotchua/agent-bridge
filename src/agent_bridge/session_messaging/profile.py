"""Build the outer wake sandbox command. Live evidence is checked separately."""
import os
from pathlib import Path
import sys


SANDBOX_EXEC = '/usr/bin/sandbox-exec'
SYSTEM_READ_DIRS = ('/System/Library', '/usr/lib', '/usr/share')


def _path(value):
    path = Path(value)
    if not path.is_absolute() or any(c in str(path) for c in '\\"\n\r\x00'):
        raise ValueError('unsupported sandbox path')
    resolved = str(path.resolve())
    if any(c in resolved for c in '\\"\n\r\x00'):
        raise ValueError('unsupported resolved sandbox path')
    return resolved


SECURITY_BIN = '/usr/bin/security'


def generate_profile(*, cwd, branch, temp, read_files=(), read_dirs=(), port,
                     record_dir=None, hook_socket=None, deny_reads=(), provider=None,
                     keychain_dir=None, approved_reads=(), exec_files=()):
    """approved_reads and exec_files bound a Claude wake; Codex reads its cwd."""
    cwd, branch, temp = map(_path, (cwd, branch, temp))
    if any(Path(p) == Path(cwd) or Path(cwd) in Path(p).parents or Path(p) in Path(cwd).parents for p in (branch, temp)):
        raise ValueError('writable paths overlap session directory')
    if branch == temp or Path(branch) in Path(temp).parents or Path(temp) in Path(branch).parents:
        raise ValueError('Branch and temporary directory must be separate')
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('invalid egress port')
    reads = [('subpath', p) for p in (branch, temp)]
    metadata = set()
    if provider == 'claude':
        # Loading an @-mention or running a tool can reach only these paths,
        # whatever the model or the hook decides.
        for approved in map(str, approved_reads):
            entry, folder = _path(approved), approved.endswith('/')
            if Path(cwd) not in Path(entry).parents:
                raise ValueError('Approved read is outside the session directory')
            if entry != approved.rstrip('/') or not (os.path.isdir if folder else os.path.isfile)(entry):
                raise ValueError('Approved read changed after it was approved')
            reads.append(('subpath' if folder else 'literal', entry))
            metadata.update(map(str, Path(entry).parents))
        metadata.update((cwd, *map(str, Path(cwd).parents)))
    else:
        reads.insert(0, ('subpath', cwd))
    reads += [('literal', _path(p)) for p in read_files]
    reads += [('subpath', _path(p)) for p in read_dirs]
    writes = [temp]
    if record_dir is not None:
        record_dir = _path(record_dir)
        if Path(branch) not in Path(record_dir).parents:
            raise ValueError('Record writes must stay inside the branch')
        writes.append(record_dir)
    if hook_socket is not None:
        reads.append(('literal', _path(hook_socket)))
    rules = ['(version 1)', '(allow default)', '(deny file-read*)',
             '(deny file-write*)', '(deny network*)',
             '(deny mach-lookup)',
             '(allow file-read* (literal "/"))',
             '(allow file-read* ' + ' '.join(f'({kind} "{p}")' for kind, p in reads) + ')',
             '(allow file-write* ' + ' '.join(f'(subpath "{p}")' for p in writes) + ')',
             '(deny file-write* (regex #"/([.]git|[.]codex|[.]claude|hooks|plugins|skills|agents)(/|$)" '
             '#"/(settings[^/]*[.]json|hooks[.]json|config[.]toml|auth[.]json|CLAUDE[.]md|[.]mcp[.]json)$"))',
             f'(allow network-outbound (remote tcp "localhost:{port}"))']
    # Loaders resolve each allowed file's real path, which needs a stat of
    # every parent directory (metadata only: no contents, no listing).
    parents = sorted(({str(q) for kind, p in reads if kind == 'literal' for q in Path(p).parents} | metadata) - {'/'})
    if parents:
        rules.insert(rules.index('(allow file-write* ' + ' '.join(f'(subpath "{p}")' for p in writes) + ')'),
                     '(allow file-read-metadata ' + ' '.join(f'(literal "{d}")' for d in parents) + ')')
    if provider == 'claude':
        rules.append('(deny process-exec*)')
        if exec_files:
            rules.append('(allow process-exec* ' + ' '.join(f'(literal "{_path(p)}")' for p in exec_files) + ')')
        rules.append('(allow mach-lookup (require-all (global-name "com.apple.SecurityServer") '
                     f'(process-path "{SECURITY_BIN}")))')
    if deny_reads:
        rules.append('(deny file-read* ' + ' '.join(f'(subpath "{_path(p)}")' for p in deny_reads) + ')')
    if keychain_dir is not None:
        if provider != 'claude':
            raise ValueError('Keychain login is Claude only')
        # The real login (spec r11) lives in the login keychain. Only Apple's
        # security tool may read it, read-only, after every other read denial;
        # Claude's own Read tool runs in the Claude process and stays denied.
        # What remains: a rule cannot name one keychain item, so security could
        # ask for others. Claude has no shell tool, the hook runs one fixed
        # script, and the keychain files are not writable.
        rules.append(f'(allow file-read* (literal "{SECURITY_BIN}"))')
        rules.append(f'(allow file-read* (require-all (subpath "{_path(keychain_dir)}") '
                     f'(process-path "{SECURITY_BIN}")))')
    if hook_socket is not None:
        rules.append(f'(allow network-outbound (remote unix-socket (literal "{_path(hook_socket)}")))')
    return '\n'.join(rules) + '\n'


def validate_profile(text, **kwargs):
    """Only accept the exact canonical profile for the supplied inputs."""
    return text == generate_profile(**kwargs)


def sandbox_command(argv, **profile):
    if sys.platform != 'darwin' or not os.access(SANDBOX_EXEC, os.X_OK):
        raise RuntimeError('Verified wake sandbox backend unavailable')
    if not argv or not Path(argv[0]).is_absolute():
        raise ValueError('Provider executable must be pinned to an absolute path')
    return (SANDBOX_EXEC, '-p', generate_profile(**profile), *argv)
