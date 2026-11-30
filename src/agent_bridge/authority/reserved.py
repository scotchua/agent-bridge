"""Reserved path policy with portable, case-sensitive POSIX glob matching."""

from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Iterable

from .errors import ReservedListError


RESERVED_LIST_NAME = "reserved-paths.txt"


def _validate_path(path: str) -> None:
    if (not isinstance(path, str) or not path or path.startswith("/")
            or ".." in path or "\\" in path or "\x00" in path):
        raise ReservedListError("expected a POSIX relative path without traversal")


def is_reserved(path: str, patterns: Iterable[str]) -> bool:
    _validate_path(path)
    normalized = PurePosixPath(path).as_posix()
    return any(fnmatchcase(normalized, PurePosixPath(pattern).as_posix())
               for pattern in patterns)


def load_reserved(policy_dir: str | Path) -> tuple[str, ...]:
    try:
        lines = (Path(policy_dir) / RESERVED_LIST_NAME).read_text(
            encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ReservedListError("cannot read reserved-path list") from exc
    patterns = tuple(line.split("#", 1)[0].strip() for line in lines
                     if line.split("#", 1)[0].strip())
    for pattern in patterns:
        _validate_path(pattern)
    if RESERVED_LIST_NAME not in patterns:
        raise ReservedListError("reserved-path list must explicitly reserve itself")
    return patterns
