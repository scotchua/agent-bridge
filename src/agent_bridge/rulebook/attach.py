"""Build a bounded, manifest-verified team-rules attachment."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

from .. import send_binding
from .check import inside_policy, read_bytes, read_manifest

_scan_cache = {}
DISPATCH_DIGEST = 'AGENT_BRIDGE_RULEBOOK_DIGEST'


def dispatch_digest(brief_sha256, section):
    return hashlib.sha256(brief_sha256.encode('ascii') + section).hexdigest()


def read_dispatch(brief):
    """Consume only the queue's private stdin snapshot, tied to this brief."""
    expected = os.environ.pop(DISPATCH_DIGEST, None)
    if expected is None:
        return b''
    section = sys.stdin.buffer.read()
    if dispatch_digest(hashlib.sha256(brief).hexdigest(), section) != expected:
        raise ValueError('rulebook dispatch digest mismatch')
    return section


def release_payload(prompt, section, release, *args, exception_id=None, encode=None, **kwargs):
    """Bind the wire payload, preserving single-use approvals of the original."""
    combined = section + prompt if section else prompt
    payload = encode(combined) if encode else combined
    if section and exception_id:
        # An exception covers only the previously approved bytes. Never
        # apply it to the operator's independently scanned section.
        release(section, *args, exception_id=None, **kwargs)
        release(encode(prompt) if encode else prompt, *args, exception_id=exception_id, **kwargs)
    else:
        release(payload, *args, exception_id=exception_id, **kwargs)
    return payload


def skipped(reason):
    return {'rulebook_status': reason, 'attached': False, 'byte_length': 0,
            'manifest_version': None, 'file_hashes': {}, 'scan_result': None,
            'scan_cache_key': None}


class _QuietReport:
    def add(self, *args):
        pass


def build(config):
    """Return (section, provenance); failures leave the original brief intact."""
    path = config.get('path')
    if not path:
        return '', skipped('unset')
    evidence = skipped('unset')
    try:
        root = Path(os.path.expanduser(path)).resolve()
        manifest = read_manifest(root / 'reference/manifest.json', 'manifest', _QuietReport())
        if manifest is None or not manifest['Version'].isprintable():
            raise ValueError('missing or invalid manifest')
        evidence['manifest_version'] = manifest['Version']
        # Verify every manifest entry, even if it is not included in the brief.
        contents = {}
        for name, record in manifest['files'].items():
            raw = read_bytes(inside_policy(root, name))
            if hashlib.sha256(raw).hexdigest() != record['sha256']:
                raise ValueError('manifest hash mismatch')
            contents[name] = raw
        names = config.get('brief_files', manifest['always_load'])
        if (not isinstance(names, list) or not names
                or any(not isinstance(n, str) or n not in contents for n in names)
                or len(names) != len(set(names))):
            raise ValueError('brief_files must name manifest files')
        cap = config.get('max_brief_bytes', 24000)
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 75:
            raise ValueError('invalid max_brief_bytes')
        hashes = {name: record['sha256'] for name, record in manifest['files'].items()}
        key = hashlib.sha256(json.dumps([manifest['Version'], hashes], sort_keys=True).encode()).hexdigest()
        if key not in _scan_cache:
            classes = set()
            sensitive_names = set()
            for name, raw in contents.items():
                # The filename also appears in the outbound heading.
                findings = send_binding.identifier_classes(name)
                if findings:
                    classes.update(findings)
                    sensitive_names.add(name)
                classes.update(send_binding.identifier_classes(raw.decode('utf-8')))
            _scan_cache[key] = sorted(classes), sensitive_names
        classes, sensitive_names = _scan_cache[key]
        evidence.update(scan_cache_key=key, scan_result=classes)
        if classes:
            safe_hashes = {hashlib.sha256(name.encode()).hexdigest() if name in sensitive_names else name: digest
                           for name, digest in hashes.items()}
            return '', {**evidence, 'rulebook_status': 'scan_flagged', 'file_hashes': safe_hashes}
        header = '## Team rules\n[BEGIN RULES]\n'
        footer = '[END RULES]\n\n'
        pieces = []
        loaded = {}
        for name in names:
            document = contents[name].decode('utf-8')
            piece = f'\n### {name}\n{document}\n'
            pieces.append(piece)
            loaded[name] = manifest['files'][name]['sha256']
        section = header + ''.join(pieces) + footer
        if len(section.encode()) > cap:
            return '', {**evidence, 'rulebook_status': 'oversized'}
        return section, {**evidence, 'rulebook_status': 'ok', 'file_hashes': loaded,
                         'attached': True, 'byte_length': len(section.encode())}
    except OSError:
        return '', {**evidence, 'rulebook_status': 'missing or unreadable rulebook file'}
    except (ValueError, TypeError, RuntimeError, OverflowError) as exc:
        return '', {**evidence, 'rulebook_status': str(exc) or type(exc).__name__}
