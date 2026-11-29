"""Private consent and one-time setup notice for packaged requalification."""
from __future__ import annotations

from typing import Any

from . import store


def read(cfg: Any) -> str | None:
    try:
        value = store.read_json(cfg.state("requalify-consent.json"))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict) or value.get("consent") not in ("granted", "declined"):
        raise ValueError("invalid requalification consent")
    return value["consent"]


def record(cfg: Any, granted: bool) -> None:
    with store.file_lock(cfg.state("requalify-consent.lock")):
        if read(cfg) is None:
            store.atomic_write_json(cfg.state("requalify-consent.json"),
                                    {"consent": "granted" if granted else "declined"})


def notice_once(cfg: Any) -> bool:
    with store.file_lock(cfg.state("requalify-consent.lock")):
        if read(cfg) is not None:
            return False
        try:
            store.read_json(cfg.state("requalify-notice.json"))
            return False
        except FileNotFoundError:
            pass
        store.atomic_write_json(cfg.state("requalify-notice.json"), {"shown": True})
        return True
