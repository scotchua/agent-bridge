"""Record the files read at startup."""
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .check import Report, inside_policy, read_manifest, VERSION


def write(root, directory, provider, runtime):
    root = Path(root).resolve()
    manifest = read_manifest(root / 'reference/manifest.json', 'manifest', Report())
    if manifest is None:
        raise ValueError('invalid manifest')
    loaded = []
    for name in manifest['always_load']:
        raw = inside_policy(root, name).read_bytes()
        lines = [VERSION.fullmatch(line) for line in raw.decode('utf-8').splitlines() if line.startswith('Version:')]
        if len(lines) != 1 or not lines[0]:
            raise ValueError(f'invalid version: {name}')
        loaded.append({'path': name, 'version': lines[0][1], 'sha256': hashlib.sha256(raw).hexdigest()})
    row = {'provider': provider, 'runtime': runtime, 'manifest_version': manifest['Version'],
           'time': datetime.now(timezone.utc).isoformat(), 'loaded': loaded}
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='receipt-', suffix='.json', dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(row, stream, indent=2)
            stream.write('\n')
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name)
