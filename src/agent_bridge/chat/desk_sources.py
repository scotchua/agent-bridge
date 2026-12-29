"""Read drafts folders and deliver files through the desk's incoming path."""
from collections import Counter
import os
from pathlib import Path
import sqlite3
import stat
from threading import Event, Thread
from time import time

from .desk_store import UNSORTED, _set_setting, _setting

_MAX_CHARS = 40_000
_MAX_BYTES = 4 * _MAX_CHARS


def _file_version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _draft(path, before):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) |
                              getattr(os, 'O_NONBLOCK', 0)), 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or _file_version(opened) != _file_version(before):
                return None, 'File changed during the scan.'
            raw = stream.read(_MAX_BYTES + 1)
            if _file_version(os.fstat(stream.fileno())) != _file_version(before):
                return None, 'File changed during the scan.'
    except OSError:
        return None, 'File could not be read.'
    if len(raw) > _MAX_BYTES:
        return None, 'File is longer than 40,000 characters.'
    try:
        text = raw.decode('utf-8')
    except UnicodeError:
        return None, 'File is not valid UTF-8.'
    if len(text) > _MAX_CHARS:
        return None, 'File is longer than 40,000 characters.'
    return text, ''


def _scan_folder(store, folder, now, stopped, delivered):
    skipped = Counter()
    candidates = []
    try:
        if Path(folder).resolve() != Path(folder):
            return {}, 'Folder location changed.'
        with os.scandir(folder) as entries:
            for entry in entries:
                if stopped.is_set():
                    return {}, ''
                try:
                    if entry.name.startswith('.'):
                        skipped['Hidden file.'] += 1
                    elif entry.is_symlink():
                        skipped['Link.'] += 1
                    elif not entry.is_file(follow_symlinks=False):
                        skipped['Only files at the top level are read.'] += 1
                    elif (path := Path(entry.path)).suffix.lower() not in ('.md', '.txt'):
                        skipped['Only Markdown and text files are read.'] += 1
                    else:
                        info = path.stat(follow_symlinks=False)
                        hidden = (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_HIDDEN
                                  or getattr(info, 'st_flags', 0) & getattr(stat, 'UF_HIDDEN', 0))
                        if hidden:
                            skipped['Hidden file.'] += 1
                        elif not stat.S_ISREG(info.st_mode):
                            skipped['File changed during the scan.'] += 1
                        elif info.st_mtime > now - 3:
                            skipped['File changed in the last three seconds.'] += 1
                        else:
                            candidates.append((path, info))
                except OSError:
                    skipped['File could not be read.'] += 1
    except (FileNotFoundError, NotADirectoryError):
        return {}, 'Folder is missing.'
    except (OSError, RuntimeError):
        return {}, 'Folder could not be read.'
    candidates.sort(key=lambda entry: (entry[1].st_mtime_ns, entry[0].name), reverse=True)
    if len(candidates) > 200:
        skipped['Only the newest 200 files are read.'] = len(candidates) - 200
    for path, info in candidates[:200]:
        if stopped.is_set():
            break
        if delivered.get(path) == _file_version(info):
            continue
        text, reason = _draft(path, info)
        if reason:
            skipped[reason] += 1
            continue
        try:
            store.receive('folder', folder, path.name, path.stem, text)
        except ValueError as exc:
            skipped[str(exc)] += 1
        else:
            delivered[path] = _file_version(info)
    return dict(skipped), ''


class FolderScanner:
    def __init__(self, store, home):
        self.store, self.home = store, Path(home)
        # Unchanged files are not read or saved again on every scan.
        self._delivered = {}
        self._stop = Event()
        self._thread = None

    def add(self, *, path=None, make=False):
        if type(make) is not bool or (make and path is not None):
            raise ValueError('Choose a full folder path or make a drafts folder.')
        if make:
            candidate = self.home / 'Review Desk Drafts'
        elif isinstance(path, str) and Path(path).is_absolute():
            candidate = Path(path)
        else:
            raise ValueError('Use the full path to a drafts folder.')
        try:
            folder = candidate.resolve()
            data = self.store.path.parent.resolve()
            if folder == data or data in folder.parents:
                raise ValueError('Use a folder outside the Review Desk data folder.')
            with self.store.db(write=True) as db:
                folders = _setting(db, 'folders', [])
                full_path = str(folder)
                if any(row['path'] == full_path for row in folders):
                    raise ValueError('This drafts folder is already on the desk.')
                if len(folders) >= 10:
                    raise ValueError('Keep at most 10 drafts folders.')
                if make:
                    folder.mkdir(exist_ok=True)
                if not folder.is_dir():
                    raise ValueError('Choose an existing folder.')
                row = {'path': full_path, 'last_scan': None, 'skipped': {}, 'message': ''}
                folders.append(row)
                _set_setting(db, 'folders', folders)
                db.execute("""INSERT INTO sources(app,job,workspace) VALUES('folder',?,?)
                              ON CONFLICT(app,job) DO UPDATE SET enabled=1""", (full_path, UNSORTED))
                return row
        except (OSError, RuntimeError):
            raise ValueError('The drafts folder could not be opened.') from None

    def remove(self, path):
        if not isinstance(path, str):
            raise ValueError('Choose a drafts folder.')
        with self.store.db(write=True) as db:
            folders = _setting(db, 'folders', [])
            remaining = [row for row in folders if row['path'] != path]
            if len(remaining) == len(folders):
                raise ValueError('Drafts folder not found.')
            _set_setting(db, 'folders', remaining)
            db.execute("UPDATE sources SET enabled=0 WHERE app='folder' AND job=?", (path,))

    def scan(self, now):
        with self.store.db() as db:
            folders = _setting(db, 'folders', [])
            enabled = {row[0] for row in db.execute("SELECT job FROM sources WHERE app='folder' AND enabled=1")}
        for row in folders:
            if self._stop.is_set():
                break
            path = row['path']
            if path not in enabled:
                continue
            skipped, message = _scan_folder(self.store, path, now, self._stop, self._delivered)
            if self._stop.is_set():
                break
            with self.store.db(write=True) as db:
                current = _setting(db, 'folders', [])
                for folder in current:
                    if folder['path'] == path:
                        folder.update(last_scan=now, skipped=skipped, message=message)
                        _set_setting(db, 'folders', current)
                        break

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.scan(time())
            except (OSError, sqlite3.OperationalError):
                pass
            self._stop.wait(15)

    def start(self):
        self._thread = Thread(target=self._loop, name='desk-drafts', daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
