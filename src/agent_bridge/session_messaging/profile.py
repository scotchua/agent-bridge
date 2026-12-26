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
# In the home folder: what may never be shared, nor hold a session that a wake
# answers for. The wake sandbox itself denies only some of them again.
PRIVATE_FOLDERS = (
    '.claude', '.codex', '.gemini', '.ssh', '.config', '.agent-bridge', 'Library/Keychains',
    '.aws', '.azure', '.gnupg', '.kube', '.docker', '.netrc', '.local/share/claude',
    '.git-credentials', '.npmrc', '.pypirc', 'Library/Application Support/Claude',
    'Library/Cookies', 'AppData/Roaming', 'AppData/Local/Microsoft',
    'AppData/Local/Claude-Data', 'AppData/Local/Claude', 'AppData/Local/Packages',
    '.local/share/keyrings', '.mozilla', '.pki', '.password-store', 'snap', '.var/app')


def private_paths(home, repo, state, socket):
    """All that setup never shares and a wake never opens."""
    # The checkout's config folder holds the settings these checks protect.
    return (*(Path(home) / name for name in PRIVATE_FOLDERS), Path(repo) / 'config', Path(state), Path(socket).parent)


def overlaps(folder, private):
    """Whether one holds the other. Asks the file system, since one folder can
    have several names: a link, or other capitals on macOS and Windows."""
    def same(a, b):
        try:
            return a == b or os.path.samefile(a, b)
        except OSError:
            return False

    folder = Path(folder)
    # Also where a link leads: the data is as private there.
    return any(same(above, target) for target in {Path(private), Path(os.path.realpath(private))}
               for above in (folder, *folder.parents)) or any(
        same(folder, above) for target in {Path(private), Path(os.path.realpath(private))}
        for above in target.parents)


def check_shared_folders(folders):
    """The operator's list of folders a Claude wake may read and share."""
    if not isinstance(folders, (list, tuple)) or not all(
            isinstance(f, str) and os.path.isabs(f) and os.path.dirname(f) != f and os.path.normpath(f) == f
            and not any(c in f for c in ('"\n\r\x00' if os.sep == '\\' else '\\"\n\r\x00')) for f in folders):
        raise ValueError('Shared folders must be a list of absolute folder paths')
    for folder in folders:
        if os.path.exists(folder) and (os.path.realpath(folder) != folder or not os.path.isdir(folder)):
            raise ValueError('A shared folder must be a real folder, named by its real path')
    return tuple(folders)


def shared_folders(folders, cwd):
    """The part of the operator's list inside this session's project. A folder
    that is missing or now leads elsewhere is left out."""
    cwd = os.path.realpath(cwd)
    found = set()
    for folder in folders:
        if os.path.realpath(folder) != folder or not os.path.isdir(folder):
            continue
        if folder == cwd or folder.startswith(cwd + os.sep):
            found.add(folder)
        elif cwd.startswith(folder + os.sep):
            found.add(cwd)
    return tuple(sorted(found))


def generate_profile(*, cwd, branch, temp, read_files=(), read_dirs=(), port,
                     record_dir=None, hook_socket=None, deny_reads=(), provider=None,
                     keychain_dir=None, shared=(), exec_files=()):
    """shared folders and exec_files bound a Claude wake; Codex reads its cwd."""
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
        for folder in shared:
            if folder != cwd and Path(cwd) not in Path(folder).parents:
                raise ValueError('Shared folder is outside the session directory')
            if _path(folder) != folder or not os.path.isdir(folder):
                raise ValueError('Shared folder changed')
            reads.append(('subpath', folder))
            metadata.update(map(str, Path(folder).parents))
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
        # subpath also matches the folder's own path, so a file that later
        # takes the folder's place would otherwise be readable.
        rules += [f'(deny file-read* (require-all (literal "{folder}") (require-not (vnode-type DIRECTORY))))'
                  for folder in shared]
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
