#!/usr/bin/env python3
"""Refuse if the working tree holds anything that looks like a private key.

Run in CI: ``python3 tools/private_key_scan.py``. Exits 1 and names each
candidate file, by name or by content.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

REPO = Path(__file__).resolve().parents[1]

#: Assembled from fragments rather than written out, so that this file, and
#: the tests that exercise it, do not themselves match the scanner. A scanner
#: that flags its own definition is a scanner people learn to ignore.
_SECRET = "PRIV" + "ATE " + "KEY"
PRIVATE_KEY_MARKERS = (
    _SECRET,
    "BEGIN OPENSSH " + _SECRET,
    "BEGIN EC " + _SECRET,
    "BEGIN RSA " + _SECRET,
    "BEGIN PGP " + _SECRET + " BLOCK",
    "BEGIN ENCRYPTED " + _SECRET,
)

#: Filenames that are private keys by convention. Refused by name as well as
#: by content: an encrypted or binary key may contain none of the markers.
PRIVATE_KEY_NAMES = re.compile(
    r"(^|[._-])(id_(rsa|ed25519|ecdsa|dsa)|.*\.(pem|key|p12|pfx|jks)|"
    r"private[._-]?key)$", re.IGNORECASE)


def scan_tree(root: Path) -> list[str]:
    """Anything in the working tree that looks like a private key."""

    found: list[str] = []
    skip = {".git", "__pycache__", "build", "node_modules"}
    for path in root.rglob("*"):
        if any(part in skip for part in path.parts):
            continue
        if not path.is_file() or path.is_symlink():
            continue
        if PRIVATE_KEY_NAMES.search(path.name):
            found.append(str(path.relative_to(root)))
            continue
        try:
            head = path.read_bytes()[:4096]
        except OSError:
            continue
        text = head.decode("utf-8", "replace")
        if any(marker in text for marker in PRIVATE_KEY_MARKERS):
            found.append(str(path.relative_to(root)))
    return sorted(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=REPO)
    found = scan_tree(parser.parse_args(argv).root)
    print(json.dumps({"private_key_candidates": found}, indent=2, sort_keys=True))
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
