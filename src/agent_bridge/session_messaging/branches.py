"""Private, disposable copies of injected session record files."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile


def _digest(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('session record must be a regular file')
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.digest(), path.stat().st_size


class BranchStore:
    def __init__(self, source, root):
        self.source, self.root = Path(source), Path(root)
        self.path = None
        self.original = None

    def create(self):
        if self.path is not None:
            raise RuntimeError('branch already exists')
        self.original = _digest(self.source)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = Path(tempfile.mkdtemp(prefix='wake-', dir=self.root))
        try:
            target = self.path / self.source.name
            shutil.copyfile(self.source, target, follow_symlinks=False)
            os.chmod(target, 0o600)
            if _digest(self.source) != self.original or _digest(target) != self.original:
                raise RuntimeError('original session record changed during copy')
            return target
        except BaseException:
            self.delete()
            raise

    def delete(self):
        if self.path is not None and self.path.exists():
            shutil.rmtree(self.path)

    def verify_gone(self):
        return self.path is not None and not self.path.exists()

    def verify_original(self):
        return self.original is not None and _digest(self.source) == self.original


def private_directory(path):
    info = path.lstat()
    if sys.platform == 'win32':
        # A new folder copies the rules of the state folder it lies in.
        from .win_files import is_private
        if not stat.S_ISDIR(info.st_mode) or not is_private(path, inherited=True):
            raise ValueError('Wake directory is not private')
        return path
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('Wake directory is not private')
    return path


def _make(path, **options):
    # On Windows a mode would replace the rules taken from the state folder.
    path.mkdir(**options, **({} if sys.platform == 'win32' else {'mode': 0o700}))


def _export(path):
    """Open only an explicitly exported transcript, without following links."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('Transcript export must be an absolute path')
    if any(part.lower() in {'.codex', '.claude', '.claude.json', 'keychains'}
           for part in path.parts):
        raise ValueError('Transcript export must be outside provider configuration')
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        source = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        info = os.fstat(source)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            os.close(source)
            raise ValueError('Transcript export must be a private, single-link file')
        return os.fdopen(source, 'rb')
    finally:
        os.close(fd)


def _snapshot(source, target=None):
    digest, size = hashlib.sha256(), 0
    for chunk in iter(lambda: source.read(65536), b''):
        digest.update(chunk)
        size += len(chunk)
        if target is not None:
            target.write(chunk)
    return [digest.hexdigest(), size]


def _writable(remove, path, error):
    """Windows does not delete a file marked read-only."""
    if not isinstance(error, PermissionError):
        raise error
    os.chmod(path, stat.S_IWRITE)
    remove(path)


class WakeBranchStore:
    """A durable lease names the private per-wake directory before it exists."""

    def __init__(self, root):
        self.root = Path(root)
        _make(self.root, exist_ok=True)
        private_directory(self.root)

    def _path(self, wake):
        private_directory(self.root)
        return self.root / hashlib.sha256(wake.encode()).hexdigest()

    def directory(self, wake):
        return private_directory(self._path(wake))

    def create(self, wake):
        path = self._path(wake)
        _make(path)
        for name in ('branch', 'tmp', 'capture'):
            _make(path / name)

    def stage(self, wake, provider, session, source):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', session):
            raise ValueError('Invalid transcript session')
        directory = self.directory(wake)
        branch = private_directory(directory / 'branch')
        name = Path(source).name
        if provider == 'codex':
            match = re.fullmatch(r'rollout-(\d{4})-(\d{2})-(\d{2})T\d{2}-\d{2}-\d{2}-'
                                 + re.escape(session) + r'\.jsonl', name)
            if match is None:
                raise ValueError('Invalid Codex rollout export name')
            folder = branch.joinpath('sessions', *match.groups())
            folder.mkdir(mode=0o700, parents=True)
        else:
            raise ValueError('Only a Codex wake stages a transcript')
        target = folder / name
        with _export(source) as original, os.fdopen(
                os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as copy:
            baseline = _snapshot(original, copy)
        with _export(source) as original:
            if not baseline[1] or _snapshot(original) != baseline:
                raise ValueError('Transcript export is empty or changed during staging')
        # Outside all sandbox write roots. Rename only after the full record
        # is durable so recovery can distinguish interrupted preparation.
        pending = directory / 'original.pending'
        with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as state:
            json.dump([os.fspath(source), baseline], state)
            state.flush()
            os.fsync(state.fileno())
        pending.rename(directory / 'original.json')
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return target

    def verify_original(self, wake):
        path = self._path(wake) / 'original.json'
        try:
            with path.open() as state:
                source, baseline = json.load(state)
        except FileNotFoundError:
            return True  # preparation did not complete, or recovery already cleaned
        with _export(source) as original:
            return _snapshot(original) == baseline

    def delete(self, wake):
        path = self._path(wake)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if sys.platform == 'win32':
            # Every process of the wake has ended, so nothing can swap a folder
            # for a link here; rmtree removes a link without following it.
            private_directory(path)
            shutil.rmtree(path, onexc=_writable)
            return
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError('Invalid wake directory')
        if not shutil.rmtree.avoids_symlink_attacks:
            raise RuntimeError('Safe wake deletion unavailable')
        shutil.rmtree(path)

    def verify_gone(self, wake):
        try:
            self._path(wake).lstat()
        except FileNotFoundError:
            return True
        return False
