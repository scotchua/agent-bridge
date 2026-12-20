"""Command line entry point for rulebook maintenance."""
import argparse
import hashlib
import json
from pathlib import Path
from . import check, init, receipt


def refresh(root):
    path = root / 'reference/manifest.json'
    manifest = check.read_manifest(path, str(path), check.Report())
    if manifest is None:
        raise ValueError('invalid manifest')
    for name, record in manifest['files'].items():
        raw = check.inside_policy(root.resolve(), name).read_bytes()
        versions = [check.VERSION.fullmatch(line) for line in raw.decode('utf-8').splitlines() if line.startswith('Version:')]
        if len(versions) != 1 or not versions[0]:
            raise ValueError(f'invalid version: {name}')
        record['version'] = versions[0][1]
        record['sha256'] = hashlib.sha256(raw).hexdigest()
    path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='setup_bridge.py rulebook')
    sub = parser.add_subparsers(dest='command', required=True)
    create = sub.add_parser('init')
    create.add_argument('path', type=Path)
    create.add_argument('--force', action='store_true')
    for command in ('check', 'manifest', 'receipt'):
        p = sub.add_parser(command)
        p.add_argument('path', nargs='?', type=Path)
        if command == 'check':
            p.add_argument('--memory-dir', type=Path)
            p.add_argument('--proposed', action='store_true')
            p.add_argument('--pointer', action='append', type=check.pointer_argument, default=[])
            p.add_argument('--receipt-dir', type=Path)
            p.add_argument('--prior-manifest', type=Path, action='append', default=[])
            p.add_argument('--session-log', action='append', default=[])
            p.add_argument('--receipts', action='append', default=[])
        if command == 'receipt':
            p.add_argument('--provider', required=True)
            p.add_argument('--runtime', required=True)
            p.add_argument('--receipt-dir', type=Path)
    args = parser.parse_args(argv)
    try:
        config = None
        if args.command != 'init' and (args.path is None or (args.command in ('check', 'receipt') and args.receipt_dir is None)):
            from agent_bridge import config as config_module
            config = config_module.load()
        root = args.path or Path(config.raw.get('rulebook', {}).get('path') or '')
        if args.command != 'init' and args.path is None and not config.raw.get('rulebook', {}).get('path'):
            raise ValueError('rulebook path is not configured; supply a path')
        if args.command == 'init':
            init.initialize(root, args.force)
        elif args.command == 'manifest':
            refresh(root)
        else:
            directory = args.receipt_dir or Path(config.state_root) / 'rulebook' / 'receipts'
            if args.command == 'check':
                if len(dict(args.pointer)) != len(args.pointer):
                    raise ValueError("duplicate pointer provider")
                return check.check(root, args.memory_dir, directory, dict(args.pointer) if args.pointer else None, args.proposed, args.prior_manifest, args.session_log, args.receipts)
            print(receipt.write(root, directory, args.provider, args.runtime))
    except (OSError, ValueError, UnicodeError) as exc:
        parser.exit(1, f'{exc}\n')
    return 0
