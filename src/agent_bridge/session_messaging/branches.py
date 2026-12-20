"""Private, disposable copies of injected session record files."""
import hashlib
import os
from pathlib import Path
import shutil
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
