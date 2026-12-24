"""One use of a SQLite database, closed at once (internal_nonclient).

``with sqlite3.connect(...)`` ends a transaction but leaves the file open until
Python's garbage collector runs. A service that polls would run out of files.
"""
from contextlib import closing, contextmanager
import sqlite3


@contextmanager
def connect(path, **options):
    with closing(sqlite3.connect(path, **options)) as db, db:
        yield db
