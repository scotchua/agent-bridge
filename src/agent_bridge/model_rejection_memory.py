"""Best-effort, short-lived memory of provider model rejections."""
from __future__ import annotations

import os
import time
from . import store

TTL = 24 * 60 * 60


def _path(root):
    return os.path.join(root, 'model_rejections.json')


def active(root, provider, now=None):
    if not root:
        return set()
    doc = store.read_json_or_none(_path(root))
    rows = doc.get('records', []) if isinstance(doc, dict) else []
    if not isinstance(rows, list):
        return set()
    now = time.time() if now is None else now
    return {r['model'] for r in rows if isinstance(r, dict)
            and r.get('provider') == provider and isinstance(r.get('model'), str)
            and type(r.get('rejected_at')) in (int, float)
            and 0 <= now - r['rejected_at'] < TTL}


def record(rejection, root=None):
    """A failed write must never change the harness outcome."""
    try:
        if root is None:
            root = os.environ.get('AGENT_BRIDGE_STATE_ROOT')
            if not root:
                from . import config
                root = config.load().state_root
        now = time.time()
        store.secure_mkdir(root)
        with store.file_lock(os.path.join(root, 'model_rejections.lock'), timeout=2.0):
            doc = store.read_json_or_none(_path(root))
            rows = doc.get('records', []) if isinstance(doc, dict) else []
            if not isinstance(rows, list):
                rows = []
            rows = [r for r in rows if isinstance(r, dict)
                    and type(r.get('rejected_at')) in (int, float)
                    and 0 <= now - r['rejected_at'] < TTL
                    and (r.get('provider'), r.get('model')) != (rejection['provider'], rejection['model'])]
            rows.append({'provider': rejection['provider'], 'model': rejection['model'], 'rejected_at': now})
            store.atomic_write_json(_path(root), {'records': rows})
    except Exception:
        pass
