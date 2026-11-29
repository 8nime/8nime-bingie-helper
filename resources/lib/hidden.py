# -*- coding: utf-8 -*-
"""Titles the user removed from Continue Watching.

Keyed by AniList id. Each record stores the progress the title had when it was hidden:
    {str(anilist_id): {"progress": int, "ts": float}}

A hidden title stays hidden while its progress is still at or below that mark. Once the
user watches further (progress > progress at hide), it comes back on its own, so hiding
never hides future viewing. Persisted with the shared store helpers (hidden.json).
"""
import time

from resources.lib import store


def _store_path():
    return store.store_path("hidden.json")


def _load():
    raw = store.read_json(_store_path(), {}) or {}
    out = {}
    for key, val in raw.items():
        if not isinstance(val, dict):
            continue
        try:
            out[str(key)] = {"progress": int(val.get("progress") or 0),
                             "ts": float(val.get("ts") or 0.0)}
        except (TypeError, ValueError):
            continue
    return out


def _save(data):
    store.atomic_write_json(_store_path(), data)


def hide(anilist_id, progress_at_hide):
    """Hide a title from Continue Watching until its progress exceeds `progress_at_hide`."""
    if not anilist_id:
        return False
    try:
        progress = int(progress_at_hide or 0)
    except (TypeError, ValueError):
        progress = 0
    data = _load()
    data[str(int(anilist_id))] = {"progress": progress, "ts": time.time()}
    _save(data)
    return True


def is_hidden(anilist_id, current_progress):
    """True when the title is hidden and the user has not watched past the hidden mark."""
    if not anilist_id:
        return False
    record = _load().get(str(int(anilist_id)))
    if record is None:
        return False
    try:
        current = int(current_progress or 0)
    except (TypeError, ValueError):
        current = 0
    return current <= record["progress"]


def unhide(anilist_id):
    """Remove the hide mark for a title. Returns True when one was removed."""
    if not anilist_id:
        return False
    data = _load()
    if data.pop(str(int(anilist_id)), None) is None:
        return False
    _save(data)
    return True
