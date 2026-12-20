"""Create an editable starter rulebook."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ALWAYS = ['TEAM-POLICY.md', 'MODEL-AND-EFFORT.md', 'FOLLOW-THROUGH.md']
FILES = ALWAYS + ['RECORDS.md', 'COMMUNICATION.md', 'adapters/CLAUDE.md',
                  'adapters/CODEX.md', 'adapters/GEMINI.md']


def initialize(root: Path, force: bool = False) -> None:
    targets = [root / name for name in FILES] + [root / 'reference/manifest.json']
    if not force and any(path.exists() or path.is_symlink() for path in targets):
        raise FileExistsError('rulebook file already exists')
    records = {}
    for index, name in enumerate(FILES, 1):
        title = Path(name).stem.replace('-', ' ').title()
        content = (f'# {title}\n\nVersion: 1\n\nPurpose: Edit the {title.lower()} guidance.\n\n'
                   f'## Rule {index}\n\n<!-- Rule ID: STARTER-{index} -->\n'
                   f'[PLACEHOLDER: Add the guidance for {title.lower()}.]\n')
        if name.startswith('adapters/'):
            content += '\n' + ''.join(f'- ../{item}\n' for item in ALWAYS)
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        records[name] = {'version': '1', 'sha256': hashlib.sha256(content.encode()).hexdigest()}
    manifest = {'Version': '1', 'policy_root': '..', 'always_load': ALWAYS, 'files': records}
    target = root / 'reference/manifest.json'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
